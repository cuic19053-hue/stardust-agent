# Spring 业务 HTTPS 转发

当前生产入口见 [CH 隧道](../ch-ingress/README.md)。以下内容记录云服务器备用路径及旧部署方式。直接执行旧发布命令前请核对线上入口和所需的密钥绑定。

`stardust-business-relay` 绑定 `https://agent.stardust.website/stardust-business/v1/*`，按代码中的 Spring POST 路由清单转发至固定上游 `https://moblm.com/stardust-business/v1/`。请求体限 16 MiB UTF-8 JSON 对象。Worker 只传入调用方的 `X-Stardust-Business` 和 Bearer 凭证，并设置 JSON 类型。登录前的 `/v1/auth/exchange` 允许省略 Bearer。Spring 负责鉴权和计费。TLS 在 Cloudflare 边缘终止，Worker 无需配置业务密钥。

## 验证和部署

从仓库根目录运行 Node 回归。打包和部署复用 storage Worker 锁文件中的 Wrangler，两者使用各自的脚本名和路由配置。

```sh
node --test infra/cloud-business-edge/worker.test.mjs
npm ci --prefix infra/storage-worker
infra/storage-worker/node_modules/.bin/wrangler deploy --dry-run --config infra/cloud-business-edge/wrangler.json
```

获准部署时，从同一目录执行以下命令。部署此路由与切换 Vercel 流量是两个独立操作。

```sh
infra/storage-worker/node_modules/.bin/wrangler deploy --config infra/cloud-business-edge/wrangler.json
```

先在两台 Vercel 出网实例分别向候选入口的 `/v1/session` 发送 `{}`，使用格式正确但无效的合成服务凭证和 Bearer。Spring 返回 403 和“服务身份无效”可确认请求抵达 JVM。再使用授权测试账号验证只读 session。

灰度时只调整 Vercel 服务端 `STARDUST_BUSINESS_URL=https://agent.stardust.website/stardust-business`，客户端会追加 `/v1/…`。回退时恢复 `https://moblm.com/stardust-business`。Worker 单次转发并禁止跟随重定向，写入超时后应先用原请求键查询结果。配置关闭 Worker 日志与追踪，响应使用 `private, no-store`。验证仅记录状态、响应类别和耗时。
