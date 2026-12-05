# 各赛道共享的 Spring Boot 业务后端

直连模式由 Spring Boot 提供现有工作台页面和同源 `/api/**`。35 个注册赛道共用账号、项目、权限、任务队列和额度账本。赛道标识、材料规则、学校模板和提示词保留在原项目数据和技能库中。该模式默认关闭。

| 用户操作 | Spring Boot 的职责 | Python 的职责 |
| --- | --- | --- |
| 登录、注册、刷新会话 | 通过 Supabase Auth 验证用户，管理工作台账号、模型设置、额度和支付回执 | 执行模型连接测试 |
| 打开和编辑项目 | 按已验证账号限定数据范围，校验版本，保存目录、正文和历史记录 | 分析草稿、提供编辑建议 |
| 上传材料、材料问答 | 校验项目和文件归属，保存校对结果和索引，登记对话任务及调用回执 | 解析文档，检索已确认材料，调用模型并核对引用 |
| 生成章节、导出 Word | 冻结任务输入，检查权限、额度和重复请求，提供任务状态和受权限控制的下载 | Worker 按租约执行推理、渲染 Word，返回计算结果与用量 |
| 结算与恢复 | 通过数据库事务处理预留、结算、退款和超时回执，按请求编号避免重复扣费 | 从模型响应提取用量依据，向 Java 回报 |

Supabase Auth 签发会话，PostgreSQL 的 RLS 和事务负责最终的数据隔离和原子性。浏览器沿用当前用户的 bearer token。Java 根据验证得到的用户身份确定项目和账本归属。Python 可以用当前用户身份读取检索语料，并通过 Java 的内部命令提交状态和账务变更。

## 隔离环境的服务连接

- **浏览器入口**指向 Spring Boot。JAR 包含原工作台静态资源。Java 端设置 `STARDUST_DIRECT_WORKBENCH=true` 和 `STARDUST_AI_ENGINE_URL=http://127.0.0.1:8000`，默认监听 `127.0.0.1:8090`。浏览器以 `GET /api/config` 中的 `direct_spring` 选择同源登录、上传、生成、轮询和下载。
- **推理与文档引擎**使用 `STARDUST_ENGINE_ONLY=true`、`STARDUST_BUSINESS_URL=http://127.0.0.1:8090` 和与 Java 相同的服务凭据 `STARDUST_BUSINESS_SECRET`。引擎与 Java 可以运行在同一主机的不同端口。如果使用独立容器，按容器网络设置受保护的 HTTPS 服务地址。推理引擎校验服务凭据，用户计算操作另需用户会话。
- **材料 Worker**使用已有受限 Worker 凭据向 Java 领取任务及上报进度。在直连 Worker 上显式设置 `STARDUST_AI_ENGINE_URL` 指向私有推理服务，以及 `STARDUST_BUSINESS_URL` 指向 Java。Worker 的 `STARDUST_BUSINESS_SECRET` 使用 Java 配置的 Worker 专用传输凭据。平台模型和自带模型继续使用已有的授权、加密和开关。页面在 Worker 不可用时显示任务暂不可用。
- **业务配置**沿用同一隔离 Supabase 项目和存储桶。Java 持有 `STARDUST_JAVA_SUBMISSION_SECRET`、`MATERIAL_SUBMIT_SECRET`、`WORKBENCH_BACKEND_SECRET` 等各自作用域的数据库凭据。配置个人模型时 Java 与引擎需要相同的 `USER_CONFIG_ENCRYPTION_KEY`。发布浏览器配置的字段只包含公开 Auth 配置、公开站点密钥和功能开关。
- **数据版本**需要数据库已应用仓库迁移，包括 `20261205040000_confirm_chat_draft.sql`。它在同一事务中备份被替换的章节并保存用户确认的草稿。验证脚本在临时 PostgreSQL 容器中应用迁移。

### 用 Spring AI 做材料问答

登录直连工作台后，如果当前账号已保存官方 DeepSeek 的文本配置，材料面板会显示“用我的 DeepSeek 回答”。Spring 先验证项目归属，再用这个账号的配置调用官方接口。问题和当前项目已确认材料中匹配的原句会发送给 DeepSeek，由该账号的 API Key 付费。工作台记录 token 用量。用户刷新后可通过原请求编号查看结果。

在 Spring 直连工作台的隔离环境中，可使用 Spring AI 和本机已安装的 Ollama 模型回答项目材料问题。先用 `ollama list` 查看模型，再在 **Spring 进程**设置 `STARDUST_MATERIAL_QA_MODEL` 为完整名称（例如 `qwen2.5:0.5b`）。Java 使用 `127.0.0.1:11434`，其他本地端口可用 `STARDUST_MATERIAL_QA_OLLAMA_PORT` 指定。建议在 Ollama 服务开启 `OLLAMA_NO_CLOUD=1`。模型配置留空时，工作台隐藏对应按钮。

在项目中上传并确认资料，在材料面板输入问题，点击“用本地模型回答”。Python 沿用项目检索与隐私设置。Spring AI 返回简短的原文答案和候选句编号。Java 校验编号并检查答案确实出现在所选句中，Python 再按已确认材料的原文和来源位置校验引文。回复显示文件名和段落或页码。资料不足时会提示缺少依据；部分可答时会标明覆盖范围。答案随项目聊天记录保存，使用原请求编号可恢复。本地回答不消耗平台积分或试用次数。私有资料的向量检索仍遵循工作台独立的授权开关。

离线验收脚本使用两个合成账号、隔离数据库和模拟的 Ollama 接口。要复现本机真实模型结果，使用第二条命令。两种方式都需要先构建 JAR 并准备下文所列的测试依赖。

```sh
uv run --no-sync python scripts/test_spring_material_questions.py
uv run --no-sync python scripts/test_spring_material_questions.py --model qwen2.5:0.5b
```

### 预审和计费调度

直连工作台启用预审或计费调度前，应用迁移 `20261205050000_direct_scheduler_origins.sql`，并在 Spring 进程设置 `STARDUST_SCHEDULER_PUBLIC_ORIGIN`。值为该工作台由管理员控制、可从数据库访问的公开 HTTPS origin，例如 `https://workbench.example.org`。可指定 HTTPS 端口。仅接受 DNS 域名，路径由服务固定为 `/api/reviews/internal/tick` 和 `/api/admin/reconcile-usage`。

缺少有效配置时，启用接口返回 503。预审仍可停用。修改环境变量后需重新调用相应的启用接口，成功后同名 cron 任务使用新地址。直连预审只向与本机配置及 worker 凭据匹配的队列提交任务。迁移本身保留已有任务的目的地，已入队的 HTTP 请求也保留原地址。

### 项目配图恢复

`POST /api/projects/{id}/images/generate` 接受 `prompt` 和 `idempotency_key`。从 `20261205050000_direct_scheduler_origins.sql` 起按文件名顺序加载迁移，图片登记使用 `20261205060000_project_image_intents.sql`。隔离 fixture 会检查版本号唯一性，再按版本执行。图片 RPC 同时校验用户 JWT、项目归属和 Java 提交凭据。

浏览器在本地存储中按账号、项目和提示词摘要保存意图编号，刷新页面或重新打开标签页后仍可恢复。遇到超时、连接中断或项目版本冲突，请保留原提示词并再次点击生成，或者用原编号重发同一 POST。Java 会继续上传已暂存的原图，或将已上传的文件应用到当前项目。确认成功后，用户再次主动点击可申请一张新图。早期调用方省略编号时，同一账号、项目和提示词复用首次结果。

同一请求仍在处理中时返回 409。如果模型可能已执行、Java 尚未持久化图片，返回 503 并显示“生图结果待核对”、项目编号和请求编号。进程意外终止时，已认领超过五分钟的请求也显示此提示。原编号始终只查询该意图；请保存编号并联系支持人员，按项目、账号、认领时间核对用量记录及文件。上游回执和文件同时丢失时，系统无法自动重建图片。返回 410 表示已完成的配图后来被移除。Python 渲染不可用时，手工图表仍保存可编辑步骤，并在响应中返回预览警告。

## 离线验收

在准备好依赖、JDK 和本机 Docker 镜像后，从仓库根目录运行。

```sh
mvn -f cloud-business/pom.xml package
uv run --no-sync python scripts/test_direct_workbench.py
uv run --no-sync python scripts/test_direct_images.py
```

脚本经真实 HTTP 调用 Spring、PostgREST 和私有 Python 引擎，验证注册赛道、任务恢复、权限和 Word 内容。模型回复、身份供应商和文件存储使用隔离测试资源。使用 `--track innovation-research` 可以限定赛道，使用 `--audit-only` 可以只核对工作台的 Spring 路由。

现有生产 Nginx 配置只将 `/stardust-business/v1/` 转发给 Java。以后切换浏览器入口时，需要在同一工作台域名把页面、`/static/` 和 `/api/` 路由到 Spring，并让引擎和服务间命令继续使用各自的鉴权入口。当前本地验收直接使用 Spring 的监听地址。

兼容模式保留 Vercel 的原工作台入口，通过 `STARDUST_BUSINESS_URL` 调用内部 `/v1` 业务接口。单用户 SQLite 工作台另有启动方式。[本地工作台](../business/README.md)

## 构建

在仓库根目录使用 Maven 和 JDK 17 或 21 运行以下命令。产物以 Java 17 为运行基线。

```sh
mvn -f cloud-business/pom.xml clean package
```

产物是 `cloud-business/target/cloud-business.jar`。服务部署和回退步骤见 [云端部署说明](../infra/cloud-business/README.md)。API、Worker 和 Spring Boot 可以逐步切换，复用已有的 Supabase 项目、任务及账本。
