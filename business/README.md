# 大创创新训练工作台

这个单用户本地版本让 Spring Boot 接收现有工作台的浏览器请求。大创章节的生成、轮询、额度预留、回执结算和版本冲突由 Java 处理。上传、目录编辑、手动保存、版本恢复、Word 渲染和其他赛道的现有接口，由 Java 网关转发给原 FastAPI 应用。

## 在本机启动

需要 JDK 21、Maven、Python 3.12 和一个已安装模型的 Ollama。从仓库根目录运行以下命令。将模型名换成 `ollama list` 中的名称。

```bash
uv sync --locked --extra full --group test
mvn -f business/pom.xml package
OLLAMA_MODEL=qwen2.5:7b .venv/bin/python business/run.py
```

启动时输入至少 12 位密码。打开 <http://127.0.0.1:8080>，用户名为 `student`。选择“大创·创新训练”，上传并核对材料，保存已确认的项目信息和目录，再点“生成草稿”。编辑后点“保存”，即可在“质检与导出”下载 Word。按 Ctrl+C 会退出本次启动的三个进程。

项目和额度保存在 `.agent-data/java-workbench/`。可以通过 `PROPOSAL_AGENT_DATA_DIR` 指定独立目录。用户和 Worker 使用不同的凭据与接口。每个实例对应一位用户的工作区。入口和 Python 服务仅监听回环地址，默认端口为 8080、8101，可以通过 `STARDUST_PORT`、`STARDUST_PYTHON_PORT` 修改。

## 任务与额度

- 默认提供 50 次本地章节生成额度，启动时可设置 `STARDUST_CHAPTER_LIMIT`。提交预留一次，交付正文或备选草稿后消费一次。缺少资料返回补充清单时释放额度。页内显示剩余次数和预留次数。真实货币、平台积分和云端账户继续使用原有系统。
- Java 在同一 SQLite 写事务中冻结输入、登记请求和预留额度。同一项目、章节最多有一个活跃任务。同一次点击保留稳定的请求编号，网络中断后可以在原标签页刷新并查询结果。用户在取回上一轮结果后再次点击会发起新一轮。
- Python Worker 从 Java 领取冻结的材料，在临时项目中执行现有检索、Ollama 写作和评审。Worker 将回执落盘后发送，Java 在同一事务中保存版本、记录模型用量并结算额度。中途发生手动编辑时，自动结果可从“历史版本”查看和恢复。
- Worker 中断超过五分钟会进入 `needs_review`，继续保留额度。原 Worker 恢复后可以补交落盘回执。若执行期间崩溃且尚无回执，核对日志和项目历史后，可以关闭该任务并释放预留。使用当前用户身份调用 `POST /api/projects/{project}/sections/{section}/jobs/{job}/cancel?release_uncertain=true`。主动关闭后，该任务后续回执会被丢弃。排队中的任务用同一路径取消即可。
- 按任务查询使用 `GET /api/projects/{project}/sections/{section}/jobs/{job}`，查询本地额度使用 `GET /api/innovation/quota`。Spring Boot 将其他工作台请求转给带独立访问凭据的 FastAPI 实例。

## 验证

```bash
mvn -f business/pom.xml package
.venv/bin/python -m pytest -q business/tests
```

Maven 测试模拟数据库写入中断和服务重启。跨服务测试启动临时数据库、Spring Boot 和 FastAPI，验证并发提交、回执重放、租约过期、额度和 Word 正文。设置 `STARDUST_TEST_MODEL` 可增加真实 Ollama 用量核验。安装 Playwright 并设置 `STARDUST_TEST_CHROME` 为 Chrome 可执行文件路径后，还会通过浏览器操作原有页面生成、编辑、保存和下载 Word。
