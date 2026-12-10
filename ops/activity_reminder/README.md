# 工作台连续 24 小时无人使用邮件提醒

Mac 每晚 21:00 检查星尘工作台过去 24 小时的生产记录。Cloudflare 入口和工作台业务日志都没有登录或使用记录时，脚本会给已连接的 Gmail 账号发一封邮件。有人回来使用后重新计时。只有会话认证、无法区分登录和自动续期时，脚本暂缓提醒。数据查询失败时保留上次状态。

## 安装

在长期保留的仓库目录中运行以下命令，将示例邮箱换成 Codex CLI 已连接的 Gmail 账号。需要 Python 3.11+、Node.js、具有该站点分析读取权限的 Wrangler，以及已初始化的 [StardustOps 日志工具](../../docs/observability-archive.md)。

```sh
npm ci --prefix infra/storage-worker
python3 ops/activity_reminder/install_macos.py --email you@example.com
```

安装器把定时配置写入当前用户的 `~/Library/LaunchAgents`。macOS 按系统时区调度，睡眠后唤醒会补查。邮件中的统计窗口使用北京时间。脚本通过 Codex CLI 调用 Gmail 工具，全程无需模型推理。

## 查看运行结果

`~/Library/Application Support/StardustActivity/daily-last.json` 记录最近一次成功检查的时间、活跃状态和邮件处理结果。失败原因写入同目录的 `daily-errors.log`。实际收件地址保存在本机的 LaunchAgent 配置中。
