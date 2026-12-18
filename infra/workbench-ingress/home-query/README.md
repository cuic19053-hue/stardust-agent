# 带查询参数的工作台首页

[Cloudflare 路由匹配规则](https://developers.cloudflare.com/workers/configuration/routing/routes/#matching-behavior)按完整网址匹配。原有的精确首页规则无法处理 `/?pilot=1`。此 Worker 仅将首页 GET 和 HEAD 交给现有的 stardust-workbench，浏览器仍保留原参数。它不持有 CH 入口密钥。现有更具体的 API、文件上传、登录、静态资源和业务路由继续独立处理请求。其余请求原样回源。

先用 `node --test worker.test.mjs` 和 `wrangler deploy --dry-run --config wrangler.json` 检查。发布后对比首页与带参数首页的内容、路由头以及静态文件版本，复核上传、登录和业务入口。回退时仅移除 stardust-workbench-home-query 对应的通配路由，保留原有精确首页规则。
