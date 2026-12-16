# CH 直连入口

工作台及内部 Spring 业务从 Cloudflare 的两个现有 Worker 直接转发到 ch-origin.stardust.website。Cloudflare Tunnel 仅连接 CH 的 127.0.0.1:18095。该端口只接收匹配的域名及专用入口凭据，限制请求路径，并在转给 Spring 前移除该凭据。18096 仅供本机检查。业务数据库、登录、上传服务、私有计算和旧版材料回调各有独立迁移步骤。

只有工作台 GET 和 HEAD 在连接失败或指定网关错误时回到云端旧入口。认证拒绝、限流、所有写入和内部调用均不重发。供监测使用的 X-Stardust-Source 响应头在直连时为 ch-tunnel。X-Stardust-Route 在正常直连时为 primary。原网关只能用于应急或回退。

## 配置与验证

1. 管理端为这个项目建立专用命名隧道。管理证书只保留在管理端。私有目录应归当前用户所有、权限 0700，内含仅当前用户可读的 tunnel.json 与 keys.json。后者只包含 CH_GATEWAY_KEY，使用独立随机的 32 字节小写十六进制值。运行 python3 -B render.py 加上私有目录的路径产生配置，不要上传 keys.json 到代码库。
2. 在 CH 使用通过校验的 Linux amd64 cloudflared 和 Ubuntu nginx 可执行文件。将二者置于 /opt/stardust-ingress，私有目录 private 限 root，内含 tunnel.json 与 nginx.conf，均为 0600。tunnel.yml 仅含隧道标识和本机路由。两个单元经 systemd-analyze verify 后安装，先启动 origin 再启动 link。先验证本机凭据限制、隧道健康和公网候选路径，再启用自启动。
3. 两个 Worker 都需通过版本上传的 secrets-file 选项绑定 CH_GATEWAY_KEY。保持 DNS、域名、Worker 路由和其他变量不变。记录两个旧版本，确认没有并行发布。先切内部转发，再切工作台。若入口签名缺失、响应异常或正文不匹配，使用对应 Worker 原版本恢复 100% 流量。
4. 工作台验证覆盖首页、静态资源、35 个赛道、登录设置、未授权拦截、专用账号读和退出。服务间回调使用模拟无效凭据验证 403。定期复查 127.0.0.1:18096/ready 和材料轮询。切换未重置密码或替换原系统的模型凭据。

## CH 材料任务轮询

stardust-queue-local.socket 在本机私有目录接受 UID 10001 的连接。systemd-socket-proxyd 转至 CH 的 127.0.0.1:18092，Spring 继续验证服务身份和任务租约。容器增加只读的套接字目录和一个只读 Python 模块。只有开启 STARDUST_CH_QUEUE 且目标为固定回环地址时，任务客户端才会走本机连接，仅允许领取、心跳、检查点和完成操作。网络故障不会自动把同一个写请求转到公网。旧版直连数据库的任务、推理和结算仍须另行迁移。

交接脚本限本次 4ced29d 容器和核对过的源模块。先在 CH 私有发布目录校验文件，启用 socket，再执行 python3 -I -B worker_switch.py prepare。临时容器只使用模拟无效凭据，正式候选容器创建后先不运行。确认备用站消费者没有启动后，通过 systemd-run 执行 activate，交接只发生在空闲期。保留原容器和原始挂载。需要回退时在同一目录对活动版本执行 restore，再复核轮询。任何时候有任务执行都须等它结束，禁止重放领取或计费请求。
