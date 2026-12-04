# 大创创新训练工作台

这个单用户本地版本让 Spring Boot 接收现有工作台的浏览器请求。大创章节的生成、轮询、额度预留、回执结算和版本冲突由 Java 处理。上传、目录编辑、手动保存、版本恢复、Word 渲染和其他赛道的现有接口，由 Java 网关转发给原 FastAPI 应用。

云端多用户服务使用 Supabase 会话与云端账本，见 [Spring Boot 云端业务模块](../cloud-business/README.md)。下方启动器会为本机 Java 网关与 Python 后端生成临时令牌 `STARDUST_LOCAL_GATEWAY_TOKEN`，仅在本地模式启用该校验。

## 在本机启动

需要 JDK 21、Maven、Python 3.12 和一个已安装模型的 Ollama。从仓库根目录运行以下命令。将模型名换成 `ollama list` 中的名称。

```bash
uv sync --locked --extra full --group test
mvn -f business/pom.xml package
OLLAMA_MODEL=qwen2.5:7b .venv/bin/python business/run.py
```

启动时输入至少 12 位密码。打开 <http://127.0.0.1:8080>，用户名为 `student`。选择“大创·创新训练”，上传并核对材料，保存已确认的项目信息和目录，再点“生成草稿”。编辑后点“保存”，即可在“质检与导出”下载 Word。按 Ctrl+C 会退出本次启动的三个进程。

项目和额度保存在 `.agent-data/java-workbench/`。可通过 `STARDUST_JAVA_DATA_DIR` 指定试点专用目录。若之前用 `PROPOSAL_AGENT_DATA_DIR` 为 Java 试点单独建过目录，请将 `STARDUST_JAVA_DATA_DIR` 指向原试点目录，即可继续使用其中的项目、回执和额度。常规 Python 工作台仍使用 `PROPOSAL_AGENT_DATA_DIR`。

用户和 Worker 使用不同的凭据与接口。每个实例对应一位用户的工作区。入口和 Python 服务仅监听回环地址，默认端口为 8080、8101，可以通过 `STARDUST_PORT`、`STARDUST_PYTHON_PORT` 修改。

## 任务与额度

- 默认提供 50 次本地章节生成额度，启动时可设置 `STARDUST_CHAPTER_LIMIT`。提交预留一次，交付正文或备选草稿后消费一次。缺少资料返回补充清单时释放额度。页内显示剩余次数和预留次数。真实货币、平台积分和云端账户继续使用原有系统。
- Java 在同一 SQLite 写事务中冻结输入、登记请求和预留额度。同一项目、章节最多有一个活跃任务。关闭标签页后重新打开项目，单章和批量入口都可查看已有任务。需要再次生成时，可以在取回上一轮结果后提交。
- 生成期间将章节移出目录后，草稿页会按原章节标题显示仍在进行的任务。可在这里查询状态，并在任务过期后确认释放预留。若要将章节放回文档，可在申报大纲的“已移出的章节”中恢复并保存目录。
- 删除整个项目会释放未结算任务的预留，已消费次数继续计入总额。如果本地附件暂时无法删除，页面会提示重试清理；工作台下次启动时也会继续处理。
- 如果另一窗口移出了正在编辑的章节，可以在原标签页的“已移出的章节”中查看和复制未保存的手稿。同一标签页刷新后也能从这里找回浏览器已保留的文字。
- Python Worker 按提交时的项目、已确认材料及对话要求起草和评审。Java 在同一事务中保存版本、记录模型用量并结算额度。生成期间修改正文、撤回材料或追加写作要求，旧稿会进入“历史版本”，可在那里查看和恢复。
- 如果本地 Ollama 回传了起草文字但缺少完成标记，工作台会在“历史版本”保留可核对的草稿并释放本次预留。原章节正文继续用于导出，用户可以手动恢复备选稿。用量只累计模型已报告的部分。
- 替换或清空已保存的正文时，工作台会保留此前还没有历史副本的旧稿。在“历史版本”中选择“查看更早版本”，可以找到较早的手稿，放入编辑器或恢复并保存。
- Worker 中断超过五分钟会进入 `needs_review`，继续保留额度。原 Worker 恢复后可以补交落盘回执。核对章节历史后，可在页面选择“关闭任务并释放预留”。确认关闭后，Java 会释放该任务的预留，并丢弃后续到达的回执。通过 API 操作可调用 `POST /api/projects/{project}/sections/{section}/jobs/{job}/cancel?release_uncertain=true`。
- 按任务查询使用 `GET /api/projects/{project}/sections/{section}/jobs/{job}`，查询本地额度使用 `GET /api/innovation/quota`。Spring Boot 将其他工作台请求转给带独立访问凭据的 FastAPI 实例。

## 验证

```bash
uv sync --locked --extra full --extra worker --group test
mvn -f business/pom.xml package
STARDUST_TEST_CHROME="$(command -v google-chrome)" .venv/bin/python -m pytest -q -rs business/tests
```

Linux 使用上例中的 `google-chrome`。在 macOS 上，将 `STARDUST_TEST_CHROME` 设为 Chrome 可执行文件的完整路径，例如 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`。

PR 的 Required CI 使用 JDK 21 构建 JAR，通过 Maven 测试验证事务回滚与服务重启。跨服务验收用临时数据库核验任务、额度和版本，浏览器用例通过真实 Chrome 验证章节恢复、编辑与 Word 下载。CI 要求浏览器用例实际执行。设置 `STARDUST_TEST_MODEL` 可选测真实 Ollama 用量。
