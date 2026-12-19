# Stardust Agent · 大学生申报材料工作台

<img align="right" src="./assets/logo.png" width="72" height="72" alt="Stardust Agent">

把学校通知、项目记录和申请表放进同一个项目，边查原文边写申报书。Stardust Agent 帮你整理材料、起草章节和核对草稿。你决定采用哪些内容，最后导出可编辑的 Word。

用户已通过 Stardust Agent 生成 **20+ 份真实申报材料**。

[打开在线工作台](https://agent.stardust.website) · [下载大创 Word 样例](./examples/demos/demo_innovation_research.docx) · [下载桌面版](https://github.com/cuic19053-hue/stardust-agent/releases/latest) · [English](./README_EN.md)

## 从一份大创申请开始

假设你要申报「校园食堂食物浪费调查」，手上有一份学校通知和一份访谈计划。

1. **建项目，放材料。** 登录工作台，选择「大创 · 创新训练」。上传通知和访谈计划，在材料卡片核对识别出的文字，点击「核对并确认入库」。
2. **带着问题查原文。** 在项目对话里问「按这份计划，我们准备访谈谁？请引用原句」。写研究背景时，点「查相关前沿论文」，工作台会按项目主题查询 Crossref。已有关键词也可以在「学术文献与通知」里点「检索学术论文」。引用前打开 DOI 或来源链接核对原文，部分题录缺少摘要。
3. **写一章，核对一章。** 先让 Agent 根据访谈计划起草「研究方法」。如果计划写的是「拟访谈三位老师」，草稿却写成「已访谈三位老师」，事实检查可以标出这类进度差异。对照原句编辑，保存你认可的正文。
4. **导出学校要的 Word。** 有学校的 DOCX 空表时，可以上传后把已保存章节填入对应栏目。导出提示会列出哪些章节附在表后，方便你在 Word 里调整。提交前按本校当年通知复核金额、字数和格式。[模板填写与事实核对说明](./server/README.md)

大创资助通知中途修订时，可上传并确认新旧两版，在「质检与导出 → 通知变更与改稿」预览预算修改建议，再逐项决定是否写回草稿。规则预览免费，模型协作可按需开启。

## 可以准备哪些材料？

| 申报方向 | 可以从这里开始 |
| --- | --- |
| 科研立项 | [大创创新训练申报书](./examples/demos/demo_innovation_research.docx) · [校级科研立项申报书](./examples/demos/demo_university_research.docx) |
| 竞赛与创业 | [挑战杯申报书](./examples/demos/demo_challenge_cup.docx) · [中国国际大学生创新大赛商业计划书](./examples/demos/demo_internet_plus.docx) |
| 奖助学金与评优 | [国家奖学金申请书](./examples/demos/demo_national_scholarship.docx) · [国家助学金指南](./subskills/grant-application/SKILL.md) |
| 升学与交流 | [保研推免材料](./examples/demos/demo_graduate_recommendation.docx) · [国家公派留学申请书](./examples/demos/demo_csc_scholarship.docx) |
| 社会实践 | [三下乡社会调研指南](./subskills/social-survey/SKILL.md) · [支教项目指南](./subskills/volunteer-teaching/SKILL.md) |

仓库收录 **35 个赛道指南**。工作台为大创创新训练提供专用封面和材料要求，其余赛道提供可编辑大纲和通用 Word 草稿。样例使用演示数据，可以先下载看看成品结构。具体支持等级和验收边界见[赛道支持矩阵](./docs/SUPPORT_MATRIX.md)。[完整赛道及支持范围](./subskills/README.md) · [全部 Word 样例](./examples/demos/)

## 在线、桌面与端侧口述

- **在线工作台**适合直接建项目。使用平台模型按页面显示的试用额度和积分计费，也可以配置自己的模型 API Key，由服务商计费。[进入工作台](https://agent.stardust.website)
- **桌面版**在本机保存项目、原件和草稿，支持 macOS、Windows 和 Linux。AI 对话可连接本机 Ollama 或兼容接口。[下载与模型配置](./desktop/README.md)
- **浏览器口述提取**适合先理清经历。把中文自述粘贴进去，微调的 Qwen2.5-0.5B 会列出候选字段、计划或自述状态以及对应原话，你可以勾选后复制。无需登录，首次约下载 320 MB，需要支持半精度 WebGPU 的浏览器。模型就绪后可断网提取。[试用口述提取](https://agent.stardust.website/student-intake/local) · [查看 7B 微调回放](https://agent.stardust.website/student-intake)

## 从源码运行

先安装 uv，再从终端运行下列命令。uv 按仓库配置安装 Python 3.12 和锁定的依赖。[uv 安装说明](https://docs.astral.sh/uv/getting-started/installation/)

```bash
git clone https://github.com/cuic19053-hue/stardust-agent.git
cd stardust-agent
uv python install
uv sync --locked --extra full --extra review --group test
uv run --no-sync uvicorn server.app:app --host 127.0.0.1 --port 8765
```

打开本机工作台，在「模型配置」选择已安装的 Ollama 模型或填写兼容接口。本机项目默认保存在 `.agent-data/`。[打开本机工作台](http://127.0.0.1:8765) · [模型与存储配置](./server/README.md)

| 开发入口 | 用途 |
| --- | --- |
| [Skills](./SKILL.md) | 查找赛道路由，或在支持 Skills 的客户端加载单个赛道的写作指南。 |
| [项目 MCP 服务](./server/mcp_server.py) | 在仓库根目录用 `uv run --no-sync python server/mcp_server.py --transport stdio` 启动，从 MCP 客户端检索本机工作台的项目材料。 |
| [Spring Boot 业务后端](./cloud-business/README.md) | 可选的多用户直连模式管理账号、项目、任务和额度。Python 负责材料检索、章节生成和 Word 渲染。直连模式默认关闭，文档提供隔离环境的验收步骤。 |
| [质量回归](./server/evals/CI_QUALITY.md) | 查看口述提取、章节起草和预审如何用合成样例评测，以及已知的误报和遗漏。 |
| [赛道支持矩阵](./docs/SUPPORT_MATRIX.md) | 查看专门工作流与通用草稿的边界，避免把指南覆盖误解为完整交付。 |

<details>
<summary>查看 35 个赛道的目录名与指南大小</summary>

| 序号 | 赛道 | 目录名 | 指南大小 |
| --- | --- | --- | --- |
| 1 | 大创 · 创新训练项目 | `innovation-research` | 64 KB |
| 2 | 大创 · 创业训练项目 | `entrepreneurship-training` | 47 KB |
| 3 | 大创 · 创业实践项目 | `entrepreneurship-practice` | 53 KB |
| 4 | 校级科研立项 | `university-research` | 62 KB |
| 5 | 院级科研立项 | `college-research` | 80 KB |
| 6 | 挑战杯 · 课外学术科技作品 | `challenge-cup` | 82 KB |
| 7 | 互联网+ · 商业计划书 | `internet-plus` | 76 KB |
| 8 | 互联网+ · 红旅赛道 | `internet-plus-red-tour` | 65 KB |
| 9 | 国家级项目立项逻辑评测 | `national-project-eval` | 44 KB |
| 10 | 国家奖学金（10000 元） | `national-scholarship` | 38 KB |
| 11 | 国家励志奖学金（6000 元） | `motivation-scholarship` | 48 KB |
| 12 | 校级奖学金 | `university-scholarship` | 44 KB |
| 13 | 企业专项奖学金 | `enterprise-scholarship` | 50 KB |
| 14 | 单项奖学金 | `single-scholarship` | 46 KB |
| 15 | 国家助学金 | `grant-application` | 14 KB |
| 16 | 优秀毕业生 | `outstanding-graduate` | 46 KB |
| 17 | 优秀学生 / 三好学生 / 优秀团员 | `outstanding-student` | 61 KB |
| 18 | 优秀学生干部 | `outstanding-cadre` | 72 KB |
| 19 | 文明大学生 | `civilized-student` | 62 KB |
| 20 | 优秀班集体 | `class-collective` | 57 KB |
| 21 | 优秀毕业设计 / 论文 | `outstanding-thesis` | 65 KB |
| 22 | 三下乡 · 社会调查 | `social-survey` | 47 KB |
| 23 | 三下乡 · 支教 | `volunteer-teaching` | 53 KB |
| 24 | 三下乡 · 政策宣讲 | `policy-lecture` | 56 KB |
| 25 | 三下乡 · 科技服务 | `tech-service` | 67 KB |
| 26 | 西部计划 | `western-plan` | 65 KB |
| 27 | 入团申请书 | `youth-league-application` | 62 KB |
| 28 | 阶段汇报 / 思想汇报 | `summary-report` | 30 KB |
| 29 | 转正申请书 | `youth-league-conversion` | 30 KB |
| 30 | 保研推免申请 | `graduate-recommendation` | 46 KB |
| 31 | 选调生申请 | `selected-graduate` | 64 KB |
| 32 | CSC 国家公派留学 | `csc-scholarship` | 61 KB |
| 33 | 交流项目申请 | `exchange-program` | 74 KB |
| 34 | 转专业申请 | `major-transfer` | 67 KB |
| 35 | 应征入伍申请书 | `military-enlistment` | 62 KB |

</details>

## 社区与联系

项目源于团队参加挑战杯时反复修改申报书的经历。感谢 [@richyhu](https://github.com/richyhu) 对项目的贡献。如果你遇到学校表格填错栏、引文找不到等问题，欢迎附上脱敏样例反馈。[贡献指南](./CONTRIBUTING.md) · [项目演示视频](https://www.douyin.com/video/7692700167341985051)

> 下次写申报书或准备答辩可能用得上？**欢迎点个 ⭐ Star**，回头找起来更方便。[在 GitHub 点 Star](https://github.com/cuic19053-hue/stardust-agent)

### 联系方式

- **大学生科创交流群**：交流大创、挑战杯、大学生创新大赛备赛与申报材料准备。
- **合作咨询**：交流立项思路、技术路线、商业计划书等具体需求。

<div align="center">
  <img src="./assets/stardust-wechat.jpg" width="320" alt="stardust 的微信二维码">
  <p>👉 扫码加微信（进群备注 <b>进群</b> ｜ 合作私聊 <b>合作+具体需求</b>）</p>
</div>

项目采用 MIT 许可证。[LICENSE](./LICENSE)
