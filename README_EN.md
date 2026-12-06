# Stardust Agent · Student Application Workbench

<img align="right" src="./assets/logo.png" width="72" height="72" alt="Stardust Agent">

Prepare a research proposal, scholarship application or competition entry using your school's notice, your own records and the form you need to submit. Stardust Agent helps you find supporting passages and draft one section at a time. You choose what to keep and export the saved text to an editable Word document.

Users have generated **20+ documents for real applications** with Stardust Agent.

[Open the workbench](https://agent.stardust.website) · [Download a sample proposal](./examples/demos/demo_innovation_research.docx) · [Get the desktop app](https://github.com/cuic19053-hue/stardust-agent/releases/latest) · [简体中文](./README.md)

## Write your first proposal

Suppose you are applying for undergraduate research funding to study food waste in campus dining halls. You have a call for applications and an interview plan. The interface is in Chinese.

1. **Create a project and add the sources.** Choose the undergraduate innovation research track (大创 · 创新训练). Upload the notice and the plan. Check the extracted text and select **核对并确认入库** to make it available for project searches.
2. **Find the evidence.** Ask “Who do we plan to interview? Quote the relevant line.” For background reading, select **查相关前沿论文** to search Crossref using the project topic. To supply your own keywords, open **学术文献与通知** and select **检索学术论文**. Some records lack abstracts. Open the DOI or source link before citing a paper.
3. **Draft and check a section.** Ask for a methods section based on the plan. If the source says “we plan to interview three teachers” and the draft says “we interviewed three teachers,” the fact check can flag that change in status. Compare the wording and save your edits.
4. **Export to Word.** If your school provides a blank DOCX form, upload it to fill supported fields with saved sections. Export warnings identify sections appended after the form. Check the figures, word limits and layout against the current notice. [Forms and fact checks (Chinese)](./server/README.md)

If the funding cap changes, confirm both versions of the notice and open **质检与导出 → 通知变更与改稿**. Preview the suggested budget edits and choose which to apply. The rules preview is free. Model-assisted revision is optional.

## Find a guide or sample

| Application | Starting points |
| --- | --- |
| Research funding | [Undergraduate innovation proposal](./examples/demos/demo_innovation_research.docx) · [University research proposal](./examples/demos/demo_university_research.docx) |
| Competitions and entrepreneurship | [Challenge Cup entry](./examples/demos/demo_challenge_cup.docx) · [China International College Students’ Innovation Competition business plan](./examples/demos/demo_internet_plus.docx) |
| Scholarships and aid | [National Scholarship application](./examples/demos/demo_national_scholarship.docx) · [Financial aid guide](./subskills/grant-application/SKILL.md) |
| Graduate and overseas study | [Graduate recommendation application](./examples/demos/demo_graduate_recommendation.docx) · [China Scholarship Council application](./examples/demos/demo_csc_scholarship.docx) |
| Community projects | [Field survey guide](./subskills/social-survey/SKILL.md) · [Volunteer teaching guide](./subskills/volunteer-teaching/SKILL.md) |

The catalog covers **35 application tracks**. Undergraduate innovation research has a dedicated cover and track-specific source requirements. The other tracks offer editable outlines and a general Word draft. The downloadable samples use illustrative data. [Track catalog and support levels](./subskills/README.md) · [All Word samples](./examples/demos/)

## Choose where to work

- **Online workbench.** Sign in to create a project. The hosted model uses the trial allowance and credits shown in the interface. If you bring an API key, your provider bills for its use. [Open the workbench](https://agent.stardust.website)
- **Desktop app.** Keep projects, source files and drafts on your Mac, Windows or Linux computer. Connect local Ollama or a compatible API for AI chat. [Downloads and setup](./desktop/README.md)
- **On-device transcript extractor.** Paste a short account in Chinese. A fine-tuned Qwen2.5-0.5B model suggests fields with a status and a supporting quote. Review and copy the entries you want to keep. It runs without sign-in in a browser with half-precision WebGPU support. The first download is about 320 MB. Once the model is ready, extraction works offline. [Try the extractor](https://agent.stardust.website/student-intake/local) · [Watch the 7B fine-tuning replay](https://agent.stardust.website/student-intake)

## Run from source

Install uv, then run the following commands. The repository pins Python 3.12 and locks the dependencies. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```bash
git clone https://github.com/cuic19053-hue/stardust-agent.git
cd stardust-agent
uv python install
uv sync --locked --extra full --extra review --group test
uv run --no-sync uvicorn server.app:app --host 127.0.0.1 --port 8765
```

Open the local workbench and choose an installed Ollama model or enter a compatible API in **模型配置**. Local project data is stored in `.agent-data/` by default. [Local workbench](http://127.0.0.1:8765) · [Model and storage configuration](./server/README.md)

| Developer resource | What it covers |
| --- | --- |
| [Skills entry point](./SKILL.md) | Route a request to a track, or load an individual guide such as `subskills/innovation-research/SKILL.md` in a compatible client. |
| [Project MCP server](./server/mcp_server.py) | Run `uv run --no-sync python server/mcp_server.py --transport stdio` from the repository root to use the local workbench's project tools from an MCP client. |
| [Spring Boot backend](./cloud-business/README.md) | An optional multi-user mode for accounts, project access, jobs and quotas. Python handles retrieval, section generation and Word rendering. This mode is disabled by default. The module guide explains how to test it in isolation. |
| [Quality evaluations](./server/evals/CI_QUALITY.md) | Synthetic test cases for transcript extraction, drafting and review, with examples of missed facts and unsupported claims. |

## Community

The project grew out of the team's experience revising Challenge Cup proposals. Thanks to [@richyhu](https://github.com/richyhu) for their contributions. If a school form fills the wrong field or a citation points to the wrong passage, a de-identified example helps us reproduce it. [Contributing](./CONTRIBUTING.md) · [Demo video](https://www.douyin.com/video/7692700167341985051)

> Preparing another proposal or presentation later? Star the repository to find it again. [⭐ Star on GitHub](https://github.com/cuic19053-hue/stardust-agent)

Scan the WeChat code to contact the maintainer. Include **进群** to join the student research and competition group, or **合作+具体需求** followed by a short description for collaboration inquiries.

<div align="center">
  <img src="./assets/stardust-wechat.jpg" width="320" alt="WeChat QR code for stardust">
</div>

Released under the MIT license. [LICENSE](./LICENSE)
