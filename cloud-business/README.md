# 各赛道共享的云端业务服务

现有工作台通过 Vercel 同源 API 发送请求。启用 `STARDUST_BUSINESS_URL` 后，Vercel 将账号、项目和已注册赛道的材料任务命令递交给 Spring Boot。浏览器继续使用原有页面、Supabase 账号和项目 ID。Java 使用当前用户的访问令牌读写数据库，PostgreSQL 的行级权限和事务继续生效。

| 操作 | 执行方式 |
| --- | --- |
| 登录、刷新会话、查看余额 | Spring Boot 调用 Supabase Auth 并按已验证身份查询账本。Supabase 管理密码和会话签发。 |
| 打开、创建和修改项目 | Java 根据账号限定读写范围。保存已有项目时使用当前材料版本，数据库事务负责检测并发修改。 |
| 提交章节、查看进度和应用结果 | Python 准备已确认的材料快照。Java 校验项目、目录、版本与任务参数，使用同一队列登记任务。同时生成同一章的请求共用一个任务，每个请求编号都可以找回它。 |
| 问已确认材料 | 原工作台的“用当前模型回答”复用已有登录、模型配置和对话恢复机制。Java 校验当前用户对项目的访问权。Python 检索本项目已确认的材料，用当前模型选取原文并逐条核对出处。缺少依据会在答复中标明。 |
| 生成章节、导出 Word | Python Worker 领取任务，执行检索、推理或文档渲染，回报执行状态。生成期间用户所做的编辑受版本检查保护。 |
| 平台扣费与自带模型 | Java 处理任务的额度预留、结算、退款及自带模型调用授权。推理端提供用量回执，账本按请求编号入账。 |

云端按项目保存的赛道和已确认目录受理任务。各赛道保留自己的材料字段、生成规则和学校模板。原本的单用户 SQLite 工作台有独立的启动方式。[本地工作台](../business/README.md)

## 构建

在仓库根目录使用 Maven 和 JDK 17 或 21 运行以下命令。产物以 Java 17 为运行基线。

```sh
mvn -f cloud-business/pom.xml clean package
```

产物是 `cloud-business/target/cloud-business.jar`。服务部署和回退步骤见 [云端部署说明](../infra/cloud-business/README.md)。API、Worker 和 Spring Boot 可以逐步切换，复用已有的 Supabase 项目、任务及账本。
