# Spring 三账号并发单章与 Word 隔离复核

2026-12-05 在本机工作树 `codex/direct-spring-workbench` 完成。三个合成账号各持一个 JWT，同时经 Spring 公共 HTTP 入口申请单章。三个任务同时处于 `running` 时，三个新建 HTTP 会话均找回了自己的任务和进度。最终数据库有 3 个单章任务、3 个导出任务，每个项目各 1 个，两类任务的 `business_runtime` 均为 `spring-boot`。

## 三份下载的 Word

三人选择推免赛道，使用相同项目标题、模板文件名、章节 ID 和幂等键。每个账号上传自己的 DOCX 表单，并通过事实表单录入独有的科研经历。合成模型从起草请求的实际消息中读取该标记，评审请求也检查标记的归属。下表是分页修复后同一轮下载的结果。

| 账号 | 模板中的段落 | “科研经历”单元格中的正文标记 | 下载字节数 | Word SHA-256 |
| --- | --- | --- | ---: | --- |
| 青禾 | 材料编号-青禾 | 访谈记录-青禾 | 37,282 | `5da85332e4f9c72562cee7d3472b6e0a189062d92a549baed4aa20d616460cf8` |
| 白榆 | 材料编号-白榆 | 访谈记录-白榆 | 37,282 | `a96b980367dd7a8b89ab3ecb931c497e03212a66f7bce31bb0b25ea6dc35fa66` |
| 紫荆 | 材料编号-紫荆 | 访谈记录-紫荆 | 37,282 | `9fdb44ee7d22ea2549a79e99e00765a54eeb1169820d52e7d8c528cdffe9818f` |

逐字节核对了每人上传和重新下载的原始模板。导出的 Word 以 DOCX 解析，逐一核对模板段落、目标表格单元格与已保存章节原文，并扫描正文 XML 的全部文本节点。三个占位符均已被替换，每份文件只包含本人的两种标记。文件哈希用于识别此轮样本，重新生成时可因 DOCX 元数据变化而改变。

## 三账号同时生成一章的耗时

本机为 10 核 M1 Pro、32 GiB 内存的 MacBook Pro。以下为同一轮的累计秒数，从客户端发起章节 HTTP 请求计时。三个账号并发提交，章节起草并行执行，三份 Word 分别由独立的本地 Worker 进程渲染。模型返回确定性测试文本，Word 使用真实模板和渲染器。测试在三份输入都进入起草后才统一放行，并在导出前核对章节和重试结果。

| 账号 | 首次收到任务状态 | 进入起草模型 | 刷新读到新正文 | 完整收到 Word |
| --- | ---: | ---: | ---: | ---: |
| 青禾 | 0.953 | 1.611 | 3.702 | 9.679 |
| 白榆 | 0.943 | 1.612 | 3.689 | 9.679 |
| 紫荆 | 0.915 | 1.607 | 3.702 | 9.650 |

重复导出暴露过 PDFium 在同一进程并发渲染时的原生崩溃。导出和扫描件解析现共用进程内的 PDFium 锁，MuPDF 版式检查也串行访问其原生库。独立 Worker 仍可同时生成和导出。另用三份不同颜色的 PDF 验证同进程并发提取与预览的内容归属，以及异常后原生资源的关闭。

每份 Word 包含本次生成的一章。此轮覆盖并发隔离、进度恢复与文件正确性。整份材料逐章生成、真实 DeepSeek 响应时间以及腾讯云同机余量需要单独测量。

## 请求和断言

下表中的 `P` 为 `/api/projects/{projectId}`，`J` 为 `P/material/jobs`。公共请求只携带用户 JWT。

| 操作 | 实际 Spring 端点 | 已验证结果 |
| --- | --- | --- |
| 建项目、持久化输入 | `POST /api/projects`、`GET P/outline/recommend`、`PUT P/outline`、`POST P/documents?kind=template`、`PUT P/facts/form` | 三个项目标题相同，模板 ID 和已确认事实各自独立 |
| 并发申请 | `POST J` 分别提交 `kind=section` 和 `kind=export` | 每类都由三个账号同时提交，每人并发提交两遍。每类 6 个响应均为 202，每人两次获得同一任务 ID，三人获得三个不同 ID |
| 刷新、进度与应用 | `GET J/by-request/{key}`、`GET J/{jobId}`、`POST J/{jobId}/apply`、`GET P` | 三个单章均观察到 pending、running、completed。新会话只凭 JWT 和项目内的请求键找回任务。重复应用后项目版本相同，持久化正文与任务结果一致 |
| 导出恢复与下载 | `GET P/material/exports/by-request/{key}`、`GET J/{exportId}/files/proposal.docx?current=true`、`GET /api/documents/{documentId}/file` | 每人用新会话找回已完成的单章和导出任务，下载自己的原件和 Word 并核对内容 |
| 所有权 | `GET /api/projects`、`GET P` 及上述文件、任务查询端点 | 每个账号的列表只含自己的项目。6 组有方向的跨账号组合，各尝试读他人项目、原件、单章、本人项目下的他人任务 ID、单章恢复、导出恢复、Word，共 42 次，全部得到 403 或 404 |
| 计费 | 临时 PostgreSQL 中的积分流水和积分钱包 | 流水表 0 条，各钱包累计支出合计为 0 |

## 创建与列表契约

- `POST /api/projects` 接受空 JSON 对象，默认创建“我的大创项目”，赛道为 `innovation-research`。
- `POST /api/projects/conversation` 返回“新对话”，带一条助手开场消息。创建、详情刷新和列表中的 `skill_id`、`skill_name`、`skill_category` 均为空字符串。刷新后消息与创建响应一致。首次 `POST P/skill` 成功，再选一次返回 409。
- `POST /api/projects/start` 保留已有的大创引导形状，状态中省略 `skill_id`，模板偏好为 `not_asked`，开场消息可重新读取。
- 修复前给真实 PostgREST 设置 2 行上限，同一账号的 3 个项目只返回 2 个。复用了原有 `CloudProjects.list`，现在按不可变的项目 ID 逐页读取，直到读到空页，再按更新时间降序返回。修复后的 Spring 以原有 `{"projects": [...]}` 形状返回全部 4 个本人项目。同一更新时间的项目按 ID 升序排列，其他账号仍只看到自己的项目。

## 运行范围与复现

验收脚本为 `scripts/test_direct_project_isolation.py`。它复用 `scripts/test_direct_workbench.py` 的引擎边界、应答检查和模型配置，并在 `scripts/cloud_tracks_fixture.py` 的两个原有账号上增加第三个用户。运行需要本机 JDK、Python 依赖、已缓存的容器镜像和对应工作树版本的 JAR。

```sh
python scripts/test_direct_project_isolation.py
```

本轮使用 JDK 21 在隔离工作树离线构建，151 项 Java 测试全部通过，包含 Java 与 Python 材料快照对照。实际运行的 JAR SHA-256 为 `da57286e3007b5530610a7e715ec9ce50f6d297b311fd5a6b70418a9ad718f79`。Spring、PostgreSQL、PostgREST、Python worker 和 Word 渲染均为真实本地进程。Auth 与对象存储由本机 HTTP fixture 提供，模型回复由确定性函数提供。刷新通过新建 HTTP 客户端复现，验证范围为 API 会话恢复与 DOCX 正文，不含浏览器界面渲染或远程服务性能。临时数据库和文件随 fixture 关闭而释放。
