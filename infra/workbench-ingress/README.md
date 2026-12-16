# 工作台的 Spring 生产入口

当前生产入口见 [CH 隧道](../ch-ingress/README.md)。以下内容记录云服务器备用路径及旧部署方式。直接执行旧发布命令前请核对线上入口和所需的密钥绑定。

Cloudflare 使用同一工作台域名将页面、静态资源、账号和业务接口转发给 `moblm.com` 上的 Nginx，再由 Nginx 访问直连实例的 `127.0.0.1:18092`。现有大文件上传和内部业务转发继续使用各自的路由，旧 Worker 的四个带租约回调沿用 Vercel。

1. 用 `infra/cloud-business/package.py --mode direct` 生成直连发布包。先在回环地址验证当前项目的账号、模型配置、兑换能力、任务受理和私有引擎。生产数据库的 Java 专用计费迁移会改变旧 Worker 的结算权限，须与队列排空及 Worker 版本交接一起安排。
2. 将 `nginx-location.conf` 加到原有 `moblm.com` 的 HTTPS server。在候选地址读取 `/stardust-workbench/api/ping` 和 `/stardust-workbench/api/config`，核对发布提交、直连标志和业务开关。确认自带模型账号可读、普通账号仍可使用平台额度。
3. 从仓库根目录执行 `node --test infra/workbench-ingress/worker.test.mjs`，再通过 `infra/storage-worker/node_modules/.bin/wrangler deploy --dry-run --config infra/workbench-ingress/wrangler.json` 检查边缘入口。删除 `--dry-run` 会切换配置中列出的公网路由。
4. 切换后通过工作台域名核对 `/api/ping` 的 `business_runtime`、`/api/skills` 的 35 个赛道和 `/api/config` 的 `direct_spring`。在验收项目逐项检查有引文的问答、章节任务、刷新及 Word 下载。

回退时移除这个 Worker 配置列出的工作台路由，复核域名回到之前的 Vercel 部署。在已有 Java 计费任务完成交接前，保留能结清这批任务的 Worker、凭据和受理记录。
