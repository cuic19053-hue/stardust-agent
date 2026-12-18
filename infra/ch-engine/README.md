# CH 私有计算候选版

这一目录只提供构建、预检和可选的服务单元。提交、构建和拷贝到验收目录都不会切换线上服务。取得专用服务账号授权并完成真实验收前，保留当前计算服务、材料消费者、域名和入口配置。不要在试验环境挂载生产队列或调用付费模型。

## 请求路径

| 调用方 | CH 目标 | 用途 |
| --- | --- | --- |
| 公网入口 | Spring 回环端口 18092 | 工作台、登录、业务、聊天流 |
| Spring | 回环端口 18100 经 socket 代理至引擎 | 私有模型、计费代理、文档 |
| 引擎 | `/run/ch-callback/business.sock` 转至独立 Spring 端口 18192 | 会话校验和业务回调 |
| 材料消费者 | `/run/ch-worker/business.sock` 转至 18092 | 领取、心跳、检查点、完成 |
| 材料消费者 | `/run/ch-engine/engine.sock` | 持租约的模型、图像、结算 |
| 运维入口 | `/run/stardust-ch-ops/ops.sock` | 独立运维应用，数据库逐次核验调用方权限 |

入口的流式请求会占用 Spring 线程。引擎向同一个线程池请求会话信息时，入口和回调可能相互等待。因此两组 Spring 实例使用同一个 JAR、不同端口和独立线程池。回调实例不执行后台对账。两组进程的 `TasksMax` 均为 192，此项是系统任务数限制，不代表用户并发数。

引擎和运维应用都仅监听 Unix 套接字。引擎运行两个 Uvicorn 进程，容器最多使用 2 核和 1536 MiB。两个进程依次初始化临时任务缓存，之后并行处理请求。服务启动时检查应用响应，消费者在每次领取前确认引擎套接字已接受连接。模型推理仍由已配置的供应商完成，身份、数据和存储仍沿用现有 Supabase 项目。公网入口沿用 Cloudflare 隧道。

## 构建与预检

从仓库根目录检查工作区。若有未提交修改，先安全保留工作进度再拉取。每次发布前都要在最新基线上重新测试和构建。

```sh
git status --short --branch
test -z "$(git status --porcelain)" && git pull --rebase origin main
.venv/bin/python -IB infra/ch-engine/test_ch_release.py
.venv/bin/python -m pytest -q tests
node --test infra/ch-ingress/edge.test.mjs infra/workbench-ingress/worker.test.mjs \
  infra/workbench-ingress/home-query/worker.test.mjs infra/cloud-business-edge/worker.test.mjs \
  infra/storage-worker/worker.test.mjs
```

在构建机用 JDK 21 构建面向 Java 17 的 Spring JAR，执行 `mvn -f cloud-business/pom.xml clean verify` 和 `python3 infra/cloud-business/package.py --mode direct`。单独构建引擎，`CH_IMAGE_ID` 来自 CH 上已核验的 Linux amd64、Python 3.12 材料镜像完整 ID。

```sh
.venv/bin/python -B infra/ch-engine/package.py --image-id "$CH_IMAGE_ID"
```

引擎包只取受版本控制的应用目录和启动文件，第三方库来自带哈希的锁文件。Spring、引擎和边缘代码应来自同一提交。离线验收目录与生产路径分开。核对每个包的 `SHA256SUMS` 摘要与构建端记录，再执行 `sha256sum --quiet -c SHA256SUMS`。包由 root 管理，服务用户只能读取。不要把测试夹具、凭据或本机环境文件混入发布物。

## 配置门槛

* `stardust-ch-engine.service` 通过 systemd 获取项目地址、公钥、内部服务身份及原有两把配置加密密钥。必须使用可读取既有账号模型配置和兑换记录的原密钥。仅验证长度无法证明匹配。
* `engine.py` 中的 `SETTINGS` 列出另需提供的 38 项。由获授权的配置管理端提供 JSON 对象，值均为字符串，开关使用 `true` 或 `false`。只将经 systemd 加密并绑定本机的 `engine.json.cred` 放在 `/etc/stardust-ch-private/`。避免在聊天、命令行和日志中出现明文。缺失或脱敏值会阻止启动。
* 用单元对应的凭据目录执行 `python3 -IB start.py --check`。它只验证结构。另行核对 Wopally 低权限服务账号、主备模型密钥及各自 ID、官方备用模型、日志写入授权、审核与调度身份。不得用管理员账号或短期令牌冒充生产服务账号。
* `stardust-ch-ops.service` 只使用项目地址与公钥。其预检命令为 `python3 -IB start.py --ops --check`。运维读取、归档和上传日志仍须分别验证调用权限。

## 隔离验收、切换与回退

1. 在隔离网络中用合成身份、模拟上游和临时数据运行候选版。覆盖未授权拒绝、跨账号拒绝、长短对话、首段延迟、断流取消、幂等重放及进程资源峰值。独立记录模拟并发，不能据此推算真实供应商限额。
2. 真实验收使用获授权的测试账号和测试项目。核验登录、原模型配置读取、预设和自带模型、流式断开与重连、Word 导出、任务租约、用量查询、测试结算和兑换对账。用测试渠道验证备用模型和原有日志权限。不得对真实用户发起消费、兑换或清理。每个有副作用的请求仅提交一次，结果未知时先查账。
3. 验收通过后再准备切换。引擎指向 `/opt/stardust-ch-engine/current`，回调实例指向 `/opt/stardust-engine-business/current`。先校验单元及本机私有套接字，再验证真实引擎与独立回调。主站只在最终切换时更新直连 JAR 和 `50-ch-engine.conf`。保留原有文档与读取配置，确认最终引擎地址为回环 18100。
4. 材料交接只允许一个活跃消费者。新容器保留已验证镜像、限制、原队列身份和 `/run/ch-worker` 挂载。只读挂载新版包的 `app` 至 `/app`，移除会覆盖新版模块的旧 `queue-transport.py` 挂载。把 `/run/stardust-ch-engine` 只读挂载至 `/run/ch-engine`。设置 `STARDUST_CH_QUEUE=1`、`STARDUST_CH_ENGINE=1`、`STARDUST_BUSINESS_URL=http://127.0.0.1:18092` 和 `STARDUST_AI_ENGINE_URL=http://127.0.0.1:18100`。确认旧任务及租约已排空、旧消费者已停且无自动重启，再启动新消费者。保留旧容器以便回退。
5. 运维路由在新目录使用 `infra/ch-ingress/render.py --ch-ops` 生成，验证 Nginx 配置、鉴权和日志读写。确认没有旧的外部调用方或未结清的任务，再给工作台边缘版本绑定 `STARDUST_CH_ONLY=1`。该开关会关闭公网私有计算入口、旧材料回调及备用站读取，运维请求只发往 CH。默认不设置该开关。验收前不可删除 Vercel 项目或密钥。
6. 公网复测首页、静态资源、健康、配置、登录和测试项目，监控首段延迟、超时、任务积压及账本。核实正常请求不再访问旧计算域名。若任何门槛失败，保持原路由或恢复已记录的边缘版本和网关，排空新任务后停止新消费者，恢复原直连 JAR、配置和唯一旧消费者。再复核健康、对账和日志。禁止重放未决的收费请求。
