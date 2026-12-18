// Run with node --test tests/browser/direct-spring-workbench.cjs and Playwright on NODE_PATH.
// CHROME_BIN optionally selects an installed Chromium executable. Every route is local to this fixture.
const assert = require("node:assert/strict");
const { readFile } = require("node:fs/promises");
const path = require("node:path");
const { test } = require("node:test");
const { chromium, webkit } = require(process.env.STARDUST_PLAYWRIGHT_MODULE || "playwright");

const root = path.resolve(__dirname, "../..");
const origin = "http://127.0.0.1:37921";
const uid = "12345678-1234-4234-8234-123456789abc";
const pid = "a".repeat(32);
const jid = "b".repeat(32);
const base = `/api/projects/${pid}`;
const prefix = "/api/storage/proxy/object/stardust-project-files/";
const selector = { provider: "openai_compatible", model: "deepseek-chat", base_url: "https://api.deepseek.com" };
const sessionKey = "sb-fixture-auth-token";
const user = { id: uid, aud: "authenticated", email: "student@example.invalid" };

function session(sequence) {
  const exp = Math.floor(Date.now() / 1000) + 3600;
  const encode = value => Buffer.from(JSON.stringify(value)).toString("base64url");
  const jwt = [encode({ alg: "HS256", typ: "JWT" }), encode({ sub: uid, exp, iat: exp - 3600, seq: sequence }), "Zml4dHVyZQ"].join(".");
  return { access_token: jwt, token_type: "bearer", expires_in: 3600, expires_at: exp,
    refresh_token: "refresh-" + sequence, user };
}

async function setup(t, direct, savedDeepSeek = false) {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  const calls = [], errors = [];
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on("pageerror", error => errors.push(error.message));
  await page.addInitScript(() => localStorage.setItem("stardust_onboarding_dismissed", "1"));
  const catalogue = JSON.parse(await readFile(path.join(root, "index.json"))).skills
    .map(({ name, display_name }) => ({ id: name, name: display_name }));
  let token, sequence = 0, doc;
  let modelConfig = savedDeepSeek ? { ...selector, has_api_key: true, deepseek_ready: true,
    has_image_api_key: true, image_model: "fixture-image", image_reuse_text: false } : null;
  const accessTokens = new Set();
  const project = { id: pid, title: "测试申请", state: { skill_id: "national-scholarship", skill_name: "国家奖学金" },
    material_revision: 1, material: { enabled: true, worker_ready: true }, outline: [{ id: "one", title: "第一章" }],
    sections: { one: "测试正文" }, messages: [], diagrams: [], documents: [] };
  const job = { id: jid, project_id: pid, kind: "export", status: "pending", target: "" };
  await context.route("**/*", async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname;
    const json = (data, status = 200) => route.fulfill({ status, json: data });
    const auth = req.headers().authorization;
    calls.push({ p, query: url.search, method: req.method(), auth });
    if (url.origin !== origin) {
      errors.push("外部请求 " + url.origin);
      return route.abort();
    }
    if (p === "/" || p.startsWith("/static/")) {
      const filename = p === "/" ? "index.html" : p.slice(8);
      return route.fulfill({ path: path.join(root, "server/static", filename) });
    }
    if (p === "/api/config") return json({ ...(direct ? { direct_spring: true, spring_material_qa: !savedDeepSeek } : { cloud_mode: true }),
      supabase_url: "https://fixture.supabase.invalid", supabase_publishable_key: "sb_publishable_fixture",
      storage_upload_endpoint: "/uploads/resumable", max_upload_bytes: 50000000 });
    if (p === "/api/skills") return json({ skills: catalogue });
    if (p === "/api/models/preset") return json({ models: [] });
    if (p === "/api/auth/proxy/token") {
      const grant = url.searchParams.get("grant_type"), data = req.postDataJSON();
      if (grant === "password") assert.equal(data.email, user.email);
      else {
        assert.equal(grant, "refresh_token");
        assert.equal(data.refresh_token, "refresh-" + sequence);
      }
      token = session(++sequence);
      accessTokens.add("Bearer " + token.access_token);
      return json(token);
    }
    if (!accessTokens.has(auth)) {
      errors.push("缺少当前 JWT " + p);
      return json({}, 401);
    }
    if (p === "/api/auth/proxy/logout") {
      assert.equal(auth, "Bearer " + token.access_token);
      assert.equal(url.searchParams.get("scope"), "global");
      token = null;
      return route.fulfill({ status: 204 });
    }
    if (p === "/api/auth/proxy/user") return json(user);
    if (p === "/api/user/balance") return json({ user_id: uid, credits: 0, transactions: [] });
    if (p === "/api/user/llm-config") {
      if (req.method() === "POST") {
        const { api_key, image_api_key, ...fields } = req.postDataJSON();
        modelConfig = { ...fields, has_api_key: Boolean(api_key || modelConfig?.has_api_key),
          has_image_api_key: Boolean(image_api_key || modelConfig?.has_image_api_key), deepseek_ready: true };
        return json({ saved: true });
      }
      return json({ config: modelConfig });
    }
    if (p === "/api/model-config/test") return json({ success: true, model: req.postDataJSON().model });
    if (p === "/api/reviews/capabilities") return json({ enabled: true, ai_available: true });
    if (p === base + "/reviews") return json(req.method() === "POST" ? { id: jid } : { items: [], current_fingerprint: "fixture-draft" });
    if (p === "/api/projects") return json({ projects: [project] });
    if (p === "/api/health") return json({});
    if (p === base) return json(project);
    if (p === base + "/material") return json({ context: { revision: 1, requirements: { priority: [] } },
      requirements: [], plans: [], jobs: [], worker_ready: project.material.worker_ready });
    if (p === base + "/chat") {
      const body = req.postDataJSON();
      if (body.message === "普通会话测试") assert.deepEqual(body.llm_config, selector);
      else {
        assert.equal(body.message, (modelConfig ? "DeepSeek 材料问答：" : "本地材料问答：") + "实验用什么传感器？");
        assert.ok(!("llm_config" in body));
      }
      assert.ok(body.idempotency_key && body.stream);
      const message = "“使用光照传感器。”〔实验记录.txt · 段落 1〕";
      return route.fulfill({ contentType: "text/event-stream", body:
        "event: done\ndata: " + JSON.stringify({ type: "done", message }) + "\n\n" });
    }
    if (p === base + "/chat-drafts") return json({ items: [] });
    if (p === base + "/material/jobs") {
      const body = req.postDataJSON();
      if (body.kind === "section") {
        assert.equal(body.confirm_paid, true);
        assert.deepEqual(body.llm_config, selector);
        return json({ ...job, kind: "section", status: "completed", result: { content: "测试章节", review_incomplete: true } });
      }
      assert.equal(body.kind, "export");
      assert.equal(body.confirm_paid, false);
      assert.match(body.idempotency_key, /^[a-f0-9]{32}$/);
      return json(job);
    }
    if (p === base + "/material/jobs/" + jid) return json({ ...job, status: "completed" });
    if (p.endsWith("/files/proposal.docx")) {
      assert.equal(p, base + "/material/jobs/" + jid + "/files/proposal.docx");
      return route.fulfill({ contentType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        body: Buffer.concat([Buffer.from("504b0304", "hex"), Buffer.alloc(64)]) });
    }
    if (p.startsWith(prefix + uid + "/" + pid + "/")) {
      assert.equal(req.method(), "POST");
      assert.match(req.headers()["content-type"], /multipart\/form-data; boundary=/);
      assert.ok(req.postDataBuffer().includes(Buffer.from("local file contents")));
      return json({ Key: p.slice(prefix.length) });
    }
    if (p === base + "/documents/from-storage") {
      const data = req.postDataJSON();
      assert.equal(data.storage_path, `${uid}/${pid}/${data.document_id}.txt`);
      doc = { id: data.document_id, original_name: data.original_name, kind: "source", storage_path: data.storage_path };
      return json({ documents: [{ document: doc }] });
    }
    if (doc && p === "/api/documents/" + doc.id + "/process") {
      doc.extraction_status = "ready";
      project.documents = [doc];
      return json({ documents: [{ document: doc }] });
    }
    if (doc && p === "/api/documents/" + doc.id + "/file") return route.fulfill({ contentType: "text/plain", body: "local file contents" });
    errors.push("意外的工作台路由 " + p);
    return json({}, 404);
  });
  return { page, calls, errors, project, getDoc: () => doc };
}

for (const direct of [true, false]) {
  test(direct ? "direct Spring browser contract with SDK storage and a Word job" : "legacy cloud SDK session contract", async t => {
    const { page, calls, errors, getDoc } = await setup(t, direct);
    await page.goto(origin);
    await page.locator("#authEmail").fill(user.email);
    await page.locator("#authPassword").fill("fixture-only");
    await page.locator("#authSubmitBtn").click();
    await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
    assert.equal(await page.locator("#projectSkill optgroup option").count(), 35);
    // Recover an expired persisted session with the bundled SDK on a full page reload.
    await page.evaluate(key => {
      const restored = JSON.parse(localStorage.getItem(key));
      restored.expires_at = Math.floor(Date.now() / 1000) - 10;
      localStorage.setItem(key, JSON.stringify(restored));
    }, sessionKey);
    await page.reload();
    await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
    assert.ok(calls.some(c => c.query === "?grant_type=refresh_token"));
    await page.locator("#materialSearch summary").click();
    const localQuestion = page.getByRole("button", { name: "用本地模型回答", exact: true });
    assert.equal(await localQuestion.isVisible(), direct);
    if (direct) {
      await page.locator("#privateRagQuery").fill("实验用什么传感器？");
      await localQuestion.click();
      await page.locator("#chatMessages").getByText("“使用光照传感器。”〔实验记录.txt · 段落 1〕").waitFor();
      await page.locator("#fileInput").setInputFiles({ name: "fixture.txt", mimeType: "text/plain",
        buffer: Buffer.concat([Buffer.alloc(4_000_001, 32), Buffer.from("local file contents")]) });
      await page.waitForFunction(() => document.querySelector("#uploadResult")?.textContent.startsWith("上传结果"));
      assert.equal(getDoc()?.extraction_status, "ready", await page.locator("#uploadResult").textContent());
      await page.locator("#documentsList").getByText("预览文件").dispatchEvent("click");
      const original = page.waitForEvent("download");
      await page.locator("#downloadDocumentBtn").click();
      assert.equal((await original).suggestedFilename(), "fixture.txt");
      assert.ok(calls.some(c => c.p === "/api/documents/" + getDoc().id + "/file"));
      await page.locator("#documentPreviewDialog").evaluate(el => el.close());
      const download = page.waitForEvent("download");
      await page.locator("#exportBtn").dispatchEvent("click");
      assert.match((await download).suggestedFilename(), /\.docx$/);
      assert.equal(calls.filter(c => c.p === base + "/material/jobs" && c.method === "POST").length, 1);
    }
    await page.locator("#signOutBtn").dispatchEvent("click");
    await page.locator("#authGate").waitFor({ state: "visible" });
    assert.equal(await page.evaluate(key => localStorage.getItem(key), sessionKey), null);
    assert.deepEqual(errors, []);
  });
}

async function openFirstChapter(page) {
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.locator('[data-target="draft-panel"]').click();
  const editor = page.locator("#draftSections textarea").first();
  await editor.waitFor();
  return editor;
}

test("GitHub shortcut keeps the unsaved chapter open on desktop and mobile", async t => {
  const { page, errors } = await setup(t, true);
  const repo = "https://github.com/cuic19053-hue/stardust-agent";
  const visits = [];
  await page.context().route(repo, route => {
    visits.push(route.request().method());
    return route.fulfill({ contentType: "text/html", body: "<title>Repository</title>" });
  });
  const editor = await openFirstChapter(page);
  const draft = "这段文字还没有保存。";
  await editor.fill(draft);
  assert.equal(await page.locator("#cloudStorageLabel").isVisible(), true);
  assert.equal(await page.locator("#localStorageLabel").isVisible(), false);
  await page.locator("#sidebarContactDevBtn").click();
  await page.locator("#contactDevDialog[open]").waitFor();
  await page.locator("#closeContactDevBtn").click();
  assert.deepEqual(visits, []);

  const shortcut = page.getByRole("link", { name: /Star on GitHub/ });
  assert.equal(await shortcut.locator(".github-label").innerText(), "Star on GitHub");
  await page.locator("#sidebarContactDevBtn").focus();
  await page.keyboard.press("Tab");
  assert.ok(await shortcut.evaluate(node => document.activeElement === node));
  await page.waitForFunction(() => {
    const fill = document.querySelector(".github-star .star-fill");
    return fill.getBBox().width > 0 && getComputedStyle(fill).opacity === "1";
  });

  for (const mobile of [false, true]) {
    if (mobile) {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.locator('[data-mobile-target="draft-panel"]').click();
      await page.locator("#mobileMenuBtn").click();
    }
    // An external SVG can occupy space even when the symbol failed to load.
    await page.waitForFunction(() => {
      const icons = document.querySelectorAll(".github-star svg");
      return icons.length === 2 && [...icons].every(icon => icon.getBBox().width > 0);
    });
    const [tab] = await Promise.all([
      page.waitForEvent("popup"),
      mobile ? shortcut.click() : shortcut.press("Enter"),
    ]);
    await tab.waitForURL(repo);
    assert.equal(await tab.evaluate(() => window.opener === null), true);
    await tab.close();
    if (mobile) await page.locator("#closeMobileMenuBtn").click();
    assert.equal(await editor.inputValue(), draft);
  }
  assert.deepEqual(visits, ["GET", "GET"]);
  assert.deepEqual(errors, []);
});

test("local workbench follows the backend model until a user saves a preference", async t => {
  const { page, errors } = await setup(t, false);
  let model = "qwen2.5:1.5b";
  await page.route(origin + "/api/config", route => route.fulfill({ json: { cloud_mode: false, ollama_model: model } }));
  await page.route(origin + "/api/health", route => route.fulfill({ json: {
    ollama_available: true, ollama_local: true, ollama_model_installed: true, ollama_model: model,
  } }));
  await page.route(origin + "/api/projects", route => route.fulfill({ json: { projects: [] } }));
  await page.route(origin + "/api/user/balance", route => route.fulfill({ json: { credits: 0 } }));
  async function openSettings() {
    await page.goto(origin);
    await page.locator("#welcome").waitFor();
    await page.locator("#modelSettingsBtn").click();
    return page.locator("#localModelName").inputValue();
  }
  assert.equal(await openSettings(), model);
  model = "qwen2.5:0.5b";
  assert.equal(await openSettings(), model);
  await page.locator("#localModelName").fill("custom:latest");
  await page.locator("#saveModelConfigBtn").click();
  assert.equal(await openSettings(), "custom:latest");
  assert.deepEqual(errors, []);
});

test("contact dialog copies the correct WeChat notes and recovers from clipboard denial", async t => {
  const { page, errors } = await setup(t, false);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript(() => {
    window.contactNotes = [];
    Object.defineProperty(navigator, "clipboard", { value: {
      async writeText(note) {
        if (window.blockClipboard) throw new DOMException("Denied", "NotAllowedError");
        window.contactNotes.push(note);
      },
    } });
  });
  await openFirstChapter(page);
  const trigger = page.locator("#sidebarContactDevBtn");
  const dialog = page.getByRole("dialog", { name: "咨询与交流" });
  const hint = dialog.getByRole("status");
  const copy = note => dialog.getByRole("button", { name: "复制备注「" + note + "」" });
  await trigger.click();
  const card = dialog.getByRole("img", { name: "stardust 的微信二维码" });
  await card.evaluate(img => img.decode());
  const cardPath = new URL(await card.getAttribute("src"), origin).pathname;
  const publicCard = await readFile(path.join(root, "assets/stardust-wechat.jpg"));
  assert.ok(publicCard.equals(await readFile(path.join(root, "server", cardPath))),
    "The workbench should use the same WeChat card as the GitHub README");
  const instructions = await hint.innerText();
  await page.keyboard.press("Tab");
  assert.ok(await copy("进群").evaluate(node => document.activeElement === node));
  await page.keyboard.press("Enter");
  assert.match(await hint.innerText(), /已复制「进群」/);
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.ok(await trigger.evaluate(node => document.activeElement === node));

  await page.locator("#creditsBadgeBtn").click();
  await page.locator("#rechargeContactDevBtn").click();
  assert.equal(await hint.innerText(), instructions);
  assert.equal(await page.locator("#rechargeDialog").isVisible(), false);
  await copy("售后").click();
  await page.locator("#closeContactDevBtn").click();

  await page.setViewportSize({ width: 320, height: 568 });
  await page.locator("#mobileMenuBtn").click();
  await page.locator("#contactDevBtn").click();
  const body = dialog.locator(".contact-dialog-body");
  assert.ok(await body.evaluate(el => el.scrollWidth <= el.clientWidth));
  const height = await body.evaluate(el => el.scrollHeight);
  await copy("合作+需求").click();
  assert.equal(await body.evaluate(el => el.scrollHeight), height);
  assert.deepEqual(await page.evaluate(() => window.contactNotes), ["进群", "售后", "合作+需求"]);
  await page.evaluate(() => { window.blockClipboard = true; });
  await copy("进群").click();
  assert.match(await hint.innerText(), /手动填写备注「进群」/);
  assert.equal(await dialog.locator(".copied").count(), 0);
  assert.deepEqual(errors, []);
});

test("sidebar actions stay aligned and usable at the narrowest width with reduced motion", async t => {
  const { page, errors } = await setup(t, false);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await openFirstChapter(page);
  const handle = page.locator("#navResizeHandle");
  for (let i = 0; i < 5; i++) await handle.press("ArrowLeft");
  await page.waitForFunction(() => document.querySelector("#sidebar").offsetWidth === 180);
  const shortcut = page.locator(".github-star");
  const contact = await page.locator("#sidebarContactDevBtn").boundingBox();
  const box = await shortcut.boundingBox();
  assert.equal(box.x, contact.x);
  assert.equal(box.width, contact.width);
  assert.ok(box.height >= 44);
  assert.ok(await shortcut.evaluate(node => node.scrollWidth === node.clientWidth));
  await shortcut.hover();
  assert.equal(await shortcut.locator(".star-action").evaluate(node => getComputedStyle(node).transform), "none");
  assert.equal(await shortcut.locator(".star-fill").evaluate(node => getComputedStyle(node).opacity), "1");
  assert.deepEqual(errors, []);
});

test("workbench controls use plain labels and chapter folding preserves the original text", async t => {
  const { page, project, errors } = await setup(t, false);
  const editor = await openFirstChapter(page);
  const controls = page.locator("button, .brand-mark, .agent-avatar, .message-avatar, .panel-icon");
  assert.doesNotMatch((await controls.allTextContents()).join(""), /[\p{Emoji_Presentation}\uFE0F]/u);
  const fold = page.locator("#draftSections .fold-toggle-btn").first();
  await fold.click();
  assert.equal(await fold.getAttribute("aria-expanded"), "false");
  assert.equal(await editor.evaluate(el => el.closest(".draft-section-body").inert), true);
  await editor.waitFor({ state: "hidden" });
  await fold.click();
  assert.equal(await fold.getAttribute("aria-expanded"), "true");
  assert.equal(await editor.evaluate(el => el.closest(".draft-section-body").inert), false);
  assert.equal(await editor.inputValue(), project.sections.one);
  assert.deepEqual(errors, []);
});

test("the assistant respects reduced motion and stays usable when switching to mobile", async t => {
  const { page, errors } = await setup(t, false);
  await page.setViewportSize({ width: 1366, height: 870 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  const editor = await openFirstChapter(page);
  const toggle = page.locator("#toggleChatBtn");
  await editor.fill("未保存的文字");
  const initial = (await editor.boundingBox()).width;
  await toggle.click();
  assert.equal(await page.locator("#assistantColumn").isVisible(), false);
  assert.ok((await editor.boundingBox()).width > initial);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('[data-mobile-target="chat"]').click();
  await page.locator("#chatInput").fill("手机对话草稿");
  await page.setViewportSize({ width: 1366, height: 870 });
  assert.equal(await toggle.getAttribute("aria-expanded"), "false");
  await toggle.click();
  assert.equal(await page.locator("#chatInput").inputValue(), "手机对话草稿");
  assert.equal(await editor.inputValue(), "未保存的文字");
  assert.equal((await editor.boundingBox()).width, initial);
  assert.deepEqual(errors, []);
});

test("mobile drafts open below the tabs, with project controls still reachable above", async t => {
  const { page, errors } = await setup(t, false);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  const workflow = page.locator("#materialPilot > details");
  await workflow.waitFor();
  assert.equal(await workflow.evaluate(el => el.open), false);
  await workflow.locator(":scope > summary").click();
  await page.locator('[data-mobile-target="draft-panel"]').click();
  const editor = page.locator("#draftSections textarea").first();
  const nav = await page.locator(".mobile-workspace-nav").boundingBox();
  const top = (await editor.boundingBox()).y;
  assert.ok(top > nav.y + nav.height && top < 420, "the first draft should start within half a screen");
  await page.locator("#toggleAllSectionsBtn").click();
  await editor.waitFor({ state: "hidden" });
  assert.equal((await page.locator(".mobile-workspace-nav").boundingBox()).y, nav.y);
  await page.evaluate(() => window.scrollTo(0, 0));
  assert.ok((await page.locator("#renameProjectBtn").boundingBox()).y > nav.y);
  assert.equal(await workflow.evaluate(el => el.open), true);
  assert.deepEqual(errors, []);
});

test("finished material history stays compact while active and unreviewed work remains visible", async t => {
  const { page, errors } = await setup(t, false);
  const jobs = Array.from({ length: 3 }, (_, i) => ({ id: String(i + 1).repeat(32), kind: "section",
    target: "one", status: "completed", step: "saving_artifacts", result: { applied: true } }));
  await page.route(origin + base + "/material", route => route.fulfill({
    json: { context: { revision: 1, requirements: { priority: [] } }, requirements: [], plans: [], jobs, worker_ready: true },
  }));
  await page.setViewportSize({ width: 1366, height: 870 });
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  const workflow = page.locator("#materialPilot > details");
  await workflow.waitFor();
  assert.match(await workflow.locator(":scope > summary").innerText(), /已完成 3 项/);
  assert.equal(await workflow.evaluate(el => el.open), false);
  await page.waitForFunction(() => document.querySelector("#chatForm").getBoundingClientRect().bottom <= innerHeight);
  await page.setViewportSize({ width: 768, height: 1024 });
  const composer = await page.locator("#chatForm").boundingBox();
  assert.ok(composer.x > 380 && composer.y + composer.height <= 1024);
  await page.locator("#toggleChatBtn").click();
  await page.locator("#assistantColumn").waitFor({ state: "hidden" });
  assert.ok((await page.locator("#panel-materials").boundingBox()).width > 700);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('[data-mobile-target="panel-materials"]').click();
  const file = await page.locator("#chooseFileBtn").boundingBox();
  assert.ok(file.y > 100 && file.y + file.height <= 844);
  await workflow.locator(":scope > summary").click();
  assert.equal(await workflow.locator(".material-history .material-job:visible").count(), 3);
  assert.equal(await workflow.locator(".material-job").first().innerText(), "章节 · 第一章 · 已完成");
  jobs.push(
    { id: "4".repeat(32), kind: "section", target: "one", status: "running", step: "model_request" },
    { id: "5".repeat(32), kind: "section", target: "one", status: "failed", error: "本轮执行失败" },
    { id: "6".repeat(32), kind: "section", target: "one", status: "completed", result: { review_incomplete: true } },
    { id: "7".repeat(32), kind: "export", status: "completed", result: { report: { warnings: ["请核对表格"] } } },
  );
  await page.reload();
  await workflow.getByText(/等待模型响应/).waitFor();
  assert.equal(await workflow.locator(".material-history .material-job:visible").count(), 0);
  assert.equal(await workflow.getByText("本轮执行失败").isVisible(), true);
  assert.equal(await workflow.getByText("使用此草稿").isVisible(), true);
  assert.equal(await workflow.getByText("请核对表格").isVisible(), true);
  assert.deepEqual(errors, []);
});

test("draft totals follow local edits, restore the right chapter and update the export summary", async t => {
  const { page, project, errors, calls } = await setup(t, true);
  project.outline.push({ id: "two", title: "调研方法" });
  await page.route(origin + base + "/sections/two", async route => {
    const req = route.request();
    assert.equal(req.method(), "PUT");
    assert.deepEqual(req.postDataJSON(), { base_content: "", content: "两次调研", expected_revision: 1 });
    project.sections.two = req.postDataJSON().content;
    await route.fulfill({ json: { material_revision: ++project.material_revision } });
  });
  await page.route(origin + base + "/material", route => route.fulfill({
    json: { context: { revision: project.material_revision, requirements: { priority: [] } },
      requirements: [], plans: [], jobs: [], worker_ready: true },
  }));
  await openFirstChapter(page);
  const badge = page.locator("#draftStatsBadge");
  const area = page.locator("#draft-sec-two textarea");
  assert.match(await page.locator("#exportMissing").textContent(), /调研方法/);
  await area.fill("两次调研");
  assert.equal(await badge.innerText(), "1 章未保存 · 8 字");
  assert.equal(await page.locator("#draftNotice").isVisible(), false);
  assert.equal(project.sections.two, undefined);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await page.locator('[data-mobile-target="draft-panel"]').click();
  const restored = page.locator("#draftNotice");
  assert.match(await restored.innerText(), /已恢复「调研方法」/);
  await page.locator("#toggleAllSectionsBtn").click();
  await area.waitFor({ state: "hidden" });
  await restored.click();
  assert.equal(await area.evaluate(el => el === document.activeElement), true);
  assert.equal(await area.inputValue(), "两次调研");
  await page.locator('[data-mobile-target="finish-panel"]').click();
  assert.equal(await page.locator("#exportSummary").innerText(), "已写 2 / 2 章 · 8 字");
  assert.match(await page.locator("#exportMissing").innerText(), /先保存修改/);
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 Word 草稿", exact: true }).click();
  assert.match((await download).suggestedFilename(), /\.docx$/);
  assert.equal(project.sections.two, "两次调研");
  assert.equal(await badge.textContent(), "2/2 章节 · 共 8 字");
  assert.equal(await page.locator("#exportMissing").textContent(), "");
  assert.equal(await restored.isVisible(), false);
  assert.equal(calls.filter(c => c.p === base + "/material/jobs" && c.method === "POST").length, 1);
  assert.deepEqual(errors, []);
});

test("project menu preserves delete confirmation and collapsed creation fields still submit", async t => {
  const { page, project, errors, calls } = await setup(t, false);
  await openFirstChapter(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('[data-mobile-target="panel-materials"]').click();
  const trigger = page.locator("#projectActionsBtn");
  const remove = page.locator("#deleteProjectBtn");
  assert.equal(await remove.isVisible(), false);
  await trigger.press("ArrowUp");
  assert.equal(await remove.evaluate(el => el === document.activeElement), true);
  await page.keyboard.press("Escape");
  assert.equal(await trigger.evaluate(el => el === document.activeElement), true);
  await trigger.click();
  assert.equal(await page.locator("#headingExportBtn").innerText(), "导出 Word 草稿");
  let message;
  page.once("dialog", dialog => { message = dialog.message(); return dialog.dismiss(); });
  await remove.click();
  assert.match(message, /确定删除“测试申请”/);
  assert.equal(calls.some(call => call.method === "DELETE"), false);
  assert.equal(await remove.isVisible(), false);

  await page.locator("#mobileMenuBtn").click();
  await page.locator("#newProjectBtn").click();
  const submit = page.locator("#createForm button[type=submit]");
  const box = await submit.boundingBox();
  assert.ok(box.y + box.height <= 844);
  assert.equal(await page.locator("#projectSchool").isVisible(), false);
  await page.locator("#projectSkill").selectOption("national-scholarship");
  await page.locator("#projectExtras summary").click();
  await page.locator("#projectSchool").fill("测试大学");
  await page.locator("#projectLevel").selectOption("校级");
  await page.locator("#projectExtras summary").click();
  await page.route(origin + "/api/projects", route => route.request().method() === "POST"
    ? route.fulfill({ json: project }) : route.fallback());
  const request = page.waitForRequest(req => req.url() === origin + "/api/projects" && req.method() === "POST");
  await submit.click();
  assert.deepEqual((await request).postDataJSON(), { title: "", level: "校级", discipline: "", school: "测试大学",
    has_template: false, skill_id: "national-scholarship", initial_request: "" });
  await page.locator("#workspace").waitFor();
  assert.deepEqual(errors, []);
});

test("chapter controls follow the current folds and reveal edits made from a preview", async t => {
  const { page, project, errors } = await setup(t, false);
  project.outline.push({ id: "two", title: "第二章" });
  await page.route(origin + base + "/sections/one/versions", route => route.fulfill({
    json: { versions: [{ content: "较早版本", source: "user_edit" }] },
  }));
  const editor = await openFirstChapter(page);
  const all = page.locator("#toggleAllSectionsBtn");
  const section = page.locator("#draft-sec-one");
  const fold = section.getByRole("button", { name: "第一章", exact: true });
  assert.equal(await all.innerText(), "折叠全部");
  await section.getByText("第一章", { exact: true }).click();
  assert.equal(await fold.getAttribute("aria-expanded"), "false");
  assert.equal(await all.innerText(), "折叠全部");
  await all.click();
  assert.equal(await all.innerText(), "展开全部");
  await section.getByText("历史版本").click();
  await section.getByText("较早版本").waitFor();
  assert.equal(await all.innerText(), "折叠全部");
  await editor.fill("保留手写正文");
  await editor.press("End");
  await section.getByText("预览排版").click();
  await section.locator(".placeholder-btn").click();
  assert.equal(await editor.evaluate(el => el === document.activeElement), true);
  const edited = await editor.inputValue();
  assert.ok(edited.startsWith("保留手写正文【待补充"));
  await all.click();
  await all.click();
  assert.equal(await editor.inputValue(), edited);
  assert.equal(await page.locator("#draftSections textarea:visible").count(), 2);
  assert.deepEqual(errors, []);
});

test("search highlights matches and Escape clears the filter before closing the mobile menu", async t => {
  const { page, errors } = await setup(t, false);
  await openFirstChapter(page);
  const search = page.locator("#projectSearchInput");
  const clear = page.locator("#clearProjectSearch");
  assert.equal(await clear.isVisible(), false);
  await search.fill("奖学");
  assert.equal(await page.locator("#projectList mark").innerText(), "奖学");
  await clear.click();
  assert.equal(await search.inputValue(), "");
  assert.equal(await search.evaluate(el => el === document.activeElement), true);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator("#mobileMenuBtn").click();
  await search.fill("无结果");
  assert.equal(await page.locator("#projectCountBadge").textContent(), "0");
  await search.press("Escape");
  assert.equal(await search.inputValue(), "");
  assert.equal(await page.locator("#mobileMenuDialog").isVisible(), true);
  assert.equal(await page.locator("#projectCountBadge").textContent(), "1");
  await search.press("Escape");
  await page.locator("#mobileMenuDialog").waitFor({ state: "hidden" });
  assert.deepEqual(errors, []);
});

test("splitters resize relative to the grab point and accept keyboard input", async t => {
  const { page, errors } = await setup(t, false);
  await page.setViewportSize({ width: 1366, height: 870 });
  const editor = await openFirstChapter(page);
  await editor.fill("保留未保存的章节");
  for (const [selector, panel, direction] of [
    ["#navResizeHandle", "#sidebar", 1], ["#workspaceResizeHandle", "#assistantColumn", -1],
  ]) {
    const handle = page.locator(selector);
    const width = async () => (await page.locator(panel).boundingBox()).width;
    const initial = await width();
    const { x, y } = await handle.boundingBox();
    await page.mouse.move(x - 3, y + 40);
    await page.mouse.down();
    await page.mouse.move(x + 21, y + 40);
    await page.mouse.up();
    assert.ok(Math.abs(await width() - initial - direction * 24) <= 1, selector);
    await handle.press("ArrowLeft");
    assert.ok(Math.abs(await width() - initial - direction * 8) <= 1, selector);
    await page.waitForFunction(([id, target]) => {
      const el = document.querySelector(id);
      return !el.classList.contains("active")
        && Number(el.getAttribute("aria-valuenow")) === Math.round(document.querySelector(target).getBoundingClientRect().width);
    }, [selector, panel]);
  }
  assert.equal(await editor.inputValue(), "保留未保存的章节");
  assert.deepEqual(errors, []);
});

test("long names and resized columns keep chapter navigation and editing in view", async t => {
  const { page, project, errors } = await setup(t, false);
  await page.emulateMedia({ reducedMotion: "reduce" });
  project.title = "校园调研" + "CampusResearch".repeat(7);
  project.discipline = "ComputerScienceAndTechnology".repeat(6);
  const editor = await openFirstChapter(page);
  const header = await page.locator(".topbar").boundingBox();
  const tabs = await page.locator("#workspaceTabs").boundingBox();
  assert.ok(tabs.y >= header.y + header.height - 1);
  assert.equal(await page.locator('[data-target="draft-panel"]').getAttribute("aria-pressed"), "true");

  const handle = await page.locator("#workspaceResizeHandle").boundingBox();
  await page.mouse.move(handle.x + 2, handle.y + 10);
  await page.mouse.down();
  await page.mouse.move(600, handle.y + 10);
  await page.mouse.up();
  for (const width of [1024, 900, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    if (width === 390) await page.locator('[data-mobile-target="draft-panel"]').click();
    await editor.waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), String(width));
    const rename = await page.locator("#renameProjectBtn").boundingBox();
    assert.ok(rename.x + rename.width <= width);
    assert.ok((await editor.boundingBox()).width > 220);
  }
  const text = "还未保存的研究方法";
  await editor.fill(text);
  const preview = page.getByRole("button", { name: "预览排版" }).first();
  await preview.click();
  assert.equal(await preview.getAttribute("aria-pressed"), "true");
  assert.ok((await page.locator(".section-preview-render").first().innerText()).includes(text));
  await page.getByRole("button", { name: "编辑", exact: true }).first().click();
  assert.equal(await editor.inputValue(), text);
  assert.deepEqual(errors, []);
});

test("tablet project search and template selection work with the keyboard", async t => {
  const { page, project, errors } = await setup(t, false);
  await page.setViewportSize({ width: 768, height: 960 });
  await openFirstChapter(page);
  const search = page.locator("#projectSearchInput");
  await search.fill("不存在的项目");
  await page.locator(".project-list-empty").waitFor();
  await search.fill(project.title);
  await page.locator("#projectList .project-item").waitFor();
  await page.locator("#homeBreadcrumbBtn").click();
  await page.locator("#welcomeSetupBtn").click();
  const generic = page.locator('input[name="hasTemplate"][value="no"]');
  await generic.focus();
  await page.keyboard.press("ArrowLeft");
  assert.ok(await page.locator('input[name="hasTemplate"][value="yes"]').isChecked());
  await page.keyboard.press("ArrowRight");
  assert.ok(await generic.isChecked());
  assert.deepEqual(errors, []);
});

test("Chinese input confirmation keeps drafts local and the chat menu returns keyboard focus", async t => {
  const { page, calls, errors } = await setup(t, false, true);
  await openFirstChapter(page);
  async function confirmComposition(input) {
    const text = "拟在校内开展访谈";
    await input.fill(text);
    await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
    assert.equal(await input.inputValue(), text);
  }
  const chat = page.locator("#chatInput");
  await confirmComposition(chat);
  const trigger = page.locator("#clearChatBtn");
  await trigger.press("ArrowDown");
  assert.equal(await trigger.getAttribute("aria-expanded"), "true");
  assert.equal(await page.evaluate(() => document.activeElement.id), "chatRunsBtn");
  await page.keyboard.press("ArrowUp");
  assert.equal(await page.evaluate(() => document.activeElement.id), "clearChatViewBtn");
  await page.keyboard.press("Escape");
  assert.equal(await trigger.getAttribute("aria-expanded"), "false");
  assert.equal(await page.evaluate(() => document.activeElement.id), "clearChatBtn");
  await trigger.click();
  await chat.focus();
  assert.equal(await page.locator("#chatActionMenu").isVisible(), false);
  await page.locator("#homeBreadcrumbBtn").click();
  await confirmComposition(page.locator("#heroProjectRequest"));
  assert.equal(calls.some(c => c.p === "/api/route" || c.p.endsWith("/chat")), false);
  assert.deepEqual(errors, []);
});

test("file drag feedback stays visible over children and resets without an upload", async t => {
  const { page, calls, errors } = await setup(t, false);
  await openFirstChapter(page);
  await page.locator('[data-target="panel-materials"]').click();
  const zone = page.locator("#dropZone");
  await zone.evaluate(el => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(["sample"], "sample.txt"));
    el.dispatchEvent(new DragEvent("dragover", { dataTransfer, bubbles: true, cancelable: true }));
    el.dispatchEvent(new DragEvent("dragleave", { relatedTarget: el.querySelector(".upload-icon") }));
  });
  assert.ok(await zone.locator(".drop-prompt").isVisible());
  await zone.dispatchEvent("dragleave");
  assert.equal(await zone.locator(".drop-prompt").isVisible(), false);
  assert.ok(await page.locator("#uploadTitle").isVisible());
  assert.equal(calls.some(c => c.p.startsWith("/uploads/") || c.p.includes("/documents/")), false);
  assert.deepEqual(errors, []);
});

test("the guide stays open on keyboard navigation and mobile settings keep actions visible", async t => {
  const { page, errors } = await setup(t, false, true);
  await openFirstChapter(page);
  await page.locator("#helpGuideBtn").click();
  await page.locator('.onboarding-step-tab[data-step="3"]').press("Enter");
  assert.ok(await page.locator('.onboarding-step-content[data-step="3"]').isVisible());
  await page.locator("#nextOnboardingBtn").press("Enter");
  assert.equal(await page.locator('[aria-current="step"]').getAttribute("data-step"), "4");
  assert.equal(await page.evaluate(() => document.activeElement.id), "finishOnboardingBtn");
  await page.keyboard.press("Enter");
  assert.equal(await page.locator("#onboardingDialog").isVisible(), false);

  await page.setViewportSize({ width: 320, height: 640 });
  await page.locator("#mobileMenuBtn").click();
  await page.locator("#modelSettingsBtn").click();
  const dialog = page.locator("#modelSettingsDialog");
  const body = dialog.locator(".model-settings-body");
  await dialog.evaluate(async el => Promise.all(el.getAnimations().map(a => a.finished)));
  assert.ok(await body.evaluate(el => el.scrollHeight > el.clientHeight && el.scrollWidth <= el.clientWidth));
  for (const position of [0, 10000]) {
    await body.evaluate((el, y) => { el.scrollTop = y; }, position);
    const save = await dialog.locator("#saveModelConfigBtn").boundingBox();
    assert.ok(save.x >= 0 && save.x + save.width <= 320 && save.y + save.height <= 640);
  }
  await page.locator("#closeModelSettingsBtn").press("Enter");
  assert.equal(await dialog.isVisible(), false);
  assert.equal(await page.locator("#mobileMenuDialog").isVisible(), false);
  assert.ok(await page.locator("#mobileMenuBtn").isVisible());
  assert.deepEqual(errors, []);
});

test("a saved DeepSeek account can ask Spring without a configured Ollama model", async t => {
  const { page, calls, errors } = await setup(t, true, true);
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  await page.locator("#materialSearch summary").click();
  assert.equal(await page.locator("#askLocalMaterialQuestion").isVisible(), false);
  await page.locator("#privateRagQuery").fill("实验用什么传感器？");
  await page.getByRole("button", { name: "用我的 DeepSeek 回答" }).click();
  await page.locator("#chatMessages").getByText("“使用光照传感器。”〔实验记录.txt · 段落 1〕").waitFor();
  assert.equal(calls.filter(c => c.p === base + "/chat").length, 1);
  assert.deepEqual(errors, []);
});

test("first save, masked edits, sync and reload use the saved account in chat, chapter and review", async t => {
  const { page, errors, project } = await setup(t, true);
  project.state.skill_id = "innovation-research";
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  const dialog = page.locator("#modelSettingsDialog");
  const open = () => page.locator("#modelSettingsBtn").dispatchEvent("click");
  async function submit(button, path) {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === "POST",
      { timeout: 8000 });
    if (await button.isVisible()) await button.click();
    else await button.dispatchEvent("click");
    return (await response).request().postDataJSON();
  }
  await open();
  await page.locator("#providerCustom").check();
  await page.locator("#customModelBase").fill(selector.base_url);
  await page.locator("#customModelName").fill(selector.model);
  await page.locator("#customModelKey").fill("fixture-new-text-key");
  await page.locator("#customImageKey").fill("fixture-new-image-key");
  const save = page.locator("#saveModelConfigBtn");
  const saved = await submit(save, "/api/user/llm-config");
  assert.equal(saved.api_key, "fixture-new-text-key");
  assert.equal(saved.image_api_key, "fixture-new-image-key");
  await dialog.waitFor({ state: "hidden" });

  async function maskedForm() {
    for (const id of ["customModelKey", "customImageKey"]) {
      assert.equal(await page.locator("#" + id).inputValue(), "");
      assert.match(await page.locator("#" + id).getAttribute("placeholder"), /已保存/);
    }
    assert.equal(await page.locator("#customModelName").inputValue(), selector.model);
  }
  await open();
  await maskedForm();
  const testConnection = page.locator("#testModelConfigBtn");
  assert.deepEqual(await submit(testConnection, "/api/model-config/test"), selector);
  await page.locator("#customModelKey").fill("fixture-test-only");
  assert.deepEqual(await submit(testConnection, "/api/model-config/test"), { ...selector, api_key: "fixture-test-only" });
  const synced = page.waitForResponse(r => new URL(r.url()).pathname === "/api/user/llm-config");
  await page.locator("#syncCloudModelConfigBtn").click();
  await synced;
  await page.waitForFunction(() => document.querySelector("#customModelKey").value === "");
  await maskedForm();
  const edit = await submit(save, "/api/user/llm-config");
  assert.ok(!("api_key" in edit) && !("image_api_key" in edit));
  await dialog.waitFor({ state: "hidden" });
  await page.reload();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  await open();
  await maskedForm();
  await page.locator("#closeModelSettingsBtn").click();
  await page.locator("#materialSearch summary").click();
  await page.getByRole("button", { name: "用我的 DeepSeek 回答" }).waitFor();
  await page.locator("#chatInput").evaluate(el => { el.value = "普通会话测试"; el.form.requestSubmit(); });
  await page.locator("#chatMessages").getByText("“使用光照传感器。”〔实验记录.txt · 段落 1〕").waitFor();
  page.on("dialog", prompt => prompt.accept());
  const chapter = await submit(page.locator("#draftSections").getByText("生成草稿", { exact: true }), base + "/material/jobs");
  assert.equal(chapter.kind, "section");
  assert.deepEqual(chapter.llm_config, selector);
  await page.locator("#draftReviewModel").evaluate(el => { el.checked = true; });
  const review = await submit(page.locator("#draftReviewBtn"), base + "/reviews");
  assert.equal(review.mode, "model");
  assert.ok(review.chapter_review && !("llm_config" in review));
  assert.equal(await page.evaluate(() => sessionStorage.getItem("innovation-proposal-agent-llm-config")), null);
  assert.deepEqual(errors, []);
});

test("worker outage with saved classic attempts never starts a legacy generation or download", async t => {
  const { page, calls, errors, project } = await setup(t, true);
  project.material.worker_ready = false;
  await page.addInitScript(({ pid, uid }) => {
    const owner = "\0user:" + uid;
    sessionStorage.setItem("stardust-word-export-v1:" + pid + owner, JSON.stringify({ kind: "classic", id: "d".repeat(32) }));
    sessionStorage.setItem("stardust-chapter:/api/projects/" + pid + "/sections/one" + owner,
      JSON.stringify({ key: "old-local", job: "j" + "e".repeat(32) }));
  }, { pid, uid });
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.locator("#materialPilot").getByText(/Worker 尚未配置/).waitFor({ state: "attached" });
  const generate = page.locator("#draftSections").getByText("生成草稿", { exact: true });
  for (const button of [page.locator("#exportBtn"), page.locator("#generateOutlineBtn"), generate]) {
    await page.locator("#toast").evaluate(el => { el.textContent = ""; });
    await button.dispatchEvent("click");
    await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("材料任务服务尚未就绪"));
  }
  assert.deepEqual(calls.filter(({ p }) => /\/generate$|\/export(?:\/|$)|\/download$|\/jobs(?:\/|$)|\/chapter-jobs\/|\/innovation\/quota$|^\/uploads\//.test(p)), []);
  assert.deepEqual(errors, []);
});

async function startJar(t, upstreamOrigin, mode = {}) {
  const { spawn } = require("node:child_process");
  const { once } = require("node:events");
  const { setTimeout: delay } = require("node:timers/promises");
  const javaBin = process.env.JAVA_BIN || (process.env.JAVA_HOME ? path.join(process.env.JAVA_HOME, "bin", "java") : "java");
  const java = spawn(javaBin, ["-jar", process.env.WORKBENCH_JAR, "--server.port=0"], {
    env: { ...mode, SUPABASE_URL: upstreamOrigin, SUPABASE_PUBLISHABLE_KEY: "sb_publishable_fixture",
      STARDUST_AI_ENGINE_URL: upstreamOrigin, STARDUST_BUSINESS_SECRET: "a".repeat(40),
      STARDUST_BUSINESS_WORKER_SECRET: "b".repeat(40), STARDUST_JAVA_SUBMISSION_SECRET: "c".repeat(40) },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const exited = once(java, "close");
  t.after(async () => { java.kill(); await exited; });
  let log = "";
  java.stdout.on("data", data => { log += data; });
  java.stderr.on("data", data => { log += data; });
  for (let i = 0; i < 150 && java.exitCode === null && !/Tomcat started on port \d+/.test(log); i++) await delay(100);
  const port = log.match(/Tomcat started on port (\d+)/)?.[1];
  assert.ok(port, log.slice(-1800));
  return "http://127.0.0.1:" + port;
}

// With WORKBENCH_JAR set, also serve the page and APIs from the actual JVM.
// Only its upstream services are simulated. The JVM receives no developer environment or credentials.
test("Spring Boot serves and authenticates the browser and streams its uploaded document", {
  skip: !process.env.WORKBENCH_JAR && "set WORKBENCH_JAR to the packaged local Spring Boot jar",
}, async t => {
  const { createServer } = require("node:http");
  const { once } = require("node:events");
  let sequence = 0, current, documentRow;
  const challengeURL = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
  const signupToken = "fixture.opaque-Turnstile_response.001";
  const signupEmail = "student@campus.edu.cn";
  const signups = [];
  const files = new Map(), grants = [], failures = [];
  const title = "本地 Spring 验收";
  const projectRow = { id: pid, owner_id: uid, title, material_revision: 0, updated_at: "2026-01-01T00:00:00Z",
    state_json: { skill_id: "national-scholarship", skill_name: "国家奖学金" } };
  const upstream = createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1"), p = url.pathname;
    const json = (value, status = 200) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(value)); };
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const bytes = Buffer.concat(chunks);
    if (p === "/auth/v1/signup") {
      const body = JSON.parse(bytes);
      signups.push({ body, method: req.method, url: req.url, cookie: req.headers.cookie });
      res.setHeader("Set-Cookie", "provider_fixture=must-stay-upstream; Path=/; HttpOnly");
      res.setHeader("Cache-Control", "public, max-age=999");
      if (body.gotrue_meta_security?.captcha_token !== signupToken) return json({ msg: "captcha verification failed" }, 400);
      return json({ ...user, email: signupEmail });
    }
    if (p === "/auth/v1/token") {
      const grant = url.searchParams.get("grant_type");
      grants.push(grant);
      const body = JSON.parse(bytes);
      if (grant === "refresh_token" && body.refresh_token !== current.refresh_token) return json({}, 401);
      current = session(++sequence);
      return json(current);
    }
    if (p === "/auth/v1/logout") { grants.push("logout"); return json({}); }
    if (p === "/auth/v1/user")
      return req.headers.authorization === "Bearer " + current?.access_token ? json(user) : json({}, 401);
    if (p === "/api/health" || p === "/internal/direct/engine-capabilities") return json({});
    if (p === "/api/models/preset") return json({ models: [] });
    if (p === "/internal/direct/document-extract-stored") return json({
      status: "ready", text: files.get("/storage/v1/object/stardust-project-files/" + JSON.parse(bytes).storage_path).toString(),
      warning: "", low_confidence_count: 0,
    });
    if (p === "/rest/v1/projects") {
      const id = url.searchParams.get("id");
      return json(!id || id === "eq." + pid || (id.startsWith("gt.") && pid > id.slice(3)) ? [projectRow] : []);
    }
    if (p === "/rest/v1/documents") {
      if (req.method === "POST") documentRow = { ...JSON.parse(bytes), review_revision: 0, confirmed: false };
      if (req.method === "PATCH") Object.assign(documentRow, JSON.parse(bytes));
      return json(documentRow && !Number(url.searchParams.get("offset")) ? [documentRow] : []);
    }
    if (p.startsWith("/storage/v1/object/stardust-project-files/")) {
      if (req.method === "POST") { files.set(p, bytes); return json({ Key: p }); }
      const data = files.get(p);
      if (!data) return json({}, 404);
      res.writeHead(200, { "Content-Type": "text/plain", "Content-Length": data.length });
      return res.end(req.method === "HEAD" ? undefined : data);
    }
    if (p.startsWith("/rest/v1/")) return json([]);
    return json({}, 404);
  });
  upstream.listen(0, "127.0.0.1");
  await once(upstream, "listening");
  t.after(() => upstream.close());
  const upstreamOrigin = "http://127.0.0.1:" + upstream.address().port;
  const site = await startJar(t, upstreamOrigin, { STARDUST_DIRECT_WORKBENCH: "true", TURNSTILE_SITE_KEY: "fixture-site-key" });
  const browser = process.env.WEBKIT_BIN
    ? await webkit.launch({ executablePath: process.env.WEBKIT_BIN })
    : await chromium.launch({ executablePath: process.env.CHROME_BIN });
  t.after(() => browser.close());
  const page = await browser.newPage({ serviceWorkers: "block" });
  page.setDefaultTimeout(12000);
  let challengeRequests = 0;
  await page.route("**/*", route => {
    if (new URL(route.request().url()).origin === site) return route.continue();
    if (route.request().url() === challengeURL && route.request().resourceType() === "script") {
      challengeRequests++;
      return route.fulfill({ contentType: "application/javascript", body: `
        window.turnstile = {
          render(selector, options) {
            const verify = document.createElement("button");
            verify.type = "button";
            verify.id = "fixtureChallenge";
            verify.dataset.sitekey = options.sitekey;
            verify.textContent = "完成测试验证";
            verify.onclick = () => options.callback(${JSON.stringify(signupToken)});
            document.querySelector(selector).append(verify);
            return "fixture-widget";
          },
          reset() {}
        };
      ` });
    }
    failures.push(route.request().url());
    return route.abort();
  });
  page.on("pageerror", e => failures.push(e.message));
  await page.addInitScript(() => localStorage.setItem("stardust_onboarding_dismissed", "1"));
  await page.goto(site + "/?source=private-fixture");
  const digest = require("node:crypto").createHash("sha256").update(await readFile(path.join(root, "server/static/app.js")))
    .digest("hex").slice(0, 16);
  assert.equal(await page.locator('script[src^="/static/app.js"]').getAttribute("src"), "/static/app.js?v=" + digest);
  assert.equal(await page.evaluate(async () => (await (await fetch("/api/config")).json()).direct_spring), true);
  assert.equal(await page.evaluate(async () => (await fetch("/api/projects")).status), 401);
  await t.test("explicit signup carries the challenge through Spring to GoTrue and isolates upstream cookies/cache", async () => {
    assert.equal(challengeRequests, 0);
    await page.context().addCookies([{ name: "workbench_fixture", value: "browser-only", url: site }]);
    await page.locator("#authModeToggle").click();
    const challenge = page.locator("#fixtureChallenge");
    await challenge.waitFor();
    assert.equal(await challenge.getAttribute("data-sitekey"), "fixture-site-key");
    assert.equal(challengeRequests, 1);
    await page.locator("#authEmail").fill(signupEmail);
    await page.locator("#authPassword").fill("fixture-only");
    await page.locator("#authSubmitBtn").click();
    assert.match(await page.locator("#authFeedback").textContent(), /请先完成人机安全验证/);
    assert.equal(signups.length, 0);
    await challenge.click();
    const [response] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === "/api/auth/proxy/signup"),
      page.locator("#authSubmitBtn").click(),
    ]);
    const request = response.request(), destination = new URL(response.url());
    assert.equal(response.status(), 200);
    assert.equal(destination.origin, site);
    assert.equal(destination.searchParams.get("redirect_to"), site);
    assert.equal(request.method(), "POST");
    const requestHeaders = await request.allHeaders();
    assert.equal(requestHeaders.origin, site);
    assert.equal(requestHeaders.referer, site + "/");
    // Playwright WebKit omits Cookie from request.allHeaders().
    if (browser.browserType() === chromium) assert.match(requestHeaders.cookie, /workbench_fixture=browser-only/);
    else assert.ok((await page.context().cookies(site)).some(c => c.name === "workbench_fixture" && c.value === "browser-only"));
    const body = request.postDataJSON();
    assert.equal(body.email, signupEmail);
    assert.equal(body.password, "fixture-only");
    assert.deepEqual(body.gotrue_meta_security, { captcha_token: signupToken });
    assert.deepEqual(signups, [{ method: "POST", url: "/auth/v1/signup" + destination.search, body, cookie: undefined }]);
    const headers = await response.allHeaders();
    assert.match(headers["cache-control"], /\bno-store\b/);
    assert.doesNotMatch(headers["cache-control"], /\bpublic\b/);
    assert.equal(headers["set-cookie"], undefined);
    assert.equal((await page.context().cookies()).some(c => c.name === "provider_fixture"), false);
    await page.waitForFunction(() => document.querySelector("#authFeedback").textContent.includes("请查收邮箱"));
    await page.locator("#authSubmitBtn").click();
    assert.match(await page.locator("#authFeedback").textContent(), /请先完成人机安全验证/);
    assert.equal(signups.length, 1);
    await page.locator("#authModeToggle").click();
  });
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.waitForFunction(expected => document.querySelector("#projectHeading")?.textContent === expected, title);
  await t.test("default and direct JARs independently enforce the old service credential and cache policies", async sub => {
    const legacy = await startJar(sub, upstreamOrigin);
    const bearer = { Authorization: "Bearer " + current.access_token };
    const service = { "X-Stardust-Business": "a".repeat(40) };
    async function check(url, status, init = {}, cache = /\bno-store\b/) {
      const response = await fetch(url, { redirect: "error", ...init });
      assert.equal(response.status, status, url);
      assert.match(response.headers.get("cache-control") || "", cache, url);
      assert.equal(response.headers.get("set-cookie"), null, url);
      return response;
    }
    for (const endpoint of ["/", "/static/app.js", "/api/config", "/api/projects"]) {
      await check(legacy + endpoint, 403, { headers: bearer });
      await check(legacy + endpoint, 404, { headers: { ...bearer, ...service } });
    }
    for (const instance of [legacy, site]) {
      await check(instance + "/health", 200);
      await check(instance + "/v1/session", 403, { method: "POST", headers: bearer });
      await check(instance + "/v1/session", 401, { method: "POST", headers: service });
      const allowed = await check(instance + "/v1/session", 200, { method: "POST", headers: { ...bearer, ...service } });
      assert.equal((await allowed.json()).id, uid);
    }
    for (const endpoint of ["/", "/static/app.js"])
      await check(site + endpoint, 200, {}, /\bno-cache\b/);
    for (const [method, endpoint] of [
      ["POST", base + "/outline/generate"], ["POST", base + "/sections/one/generate"],
      ["POST", base + "/export"], ["GET", base + "/export/status/" + jid], ["GET", base + "/download"],
      ["GET", "/uploads/health"], ["POST", "/uploads/resumable"],
    ]) await check(site + endpoint, 404, { method, headers: bearer });
    await check(site + "/api/config", 200, {}, /\bprivate, no-store\b/);
    await check(site + "/api/projects", 401, { headers: { Cookie: "workbench_fixture=browser-only" } });
    await check(site + "/api/projects", 200, { headers: bearer }, /\bprivate, no-store\b/);
  });
  assert.equal(await page.locator("#projectSkill optgroup option").count(), 35);
  await page.evaluate(() => {
    const key = "sb-127-auth-token", restored = JSON.parse(localStorage.getItem(key));
    restored.expires_at = 1;
    localStorage.setItem(key, JSON.stringify(restored));
  });
  await page.reload();
  await page.waitForFunction(expected => document.querySelector("#projectHeading")?.textContent === expected, title);
  const contents = Buffer.from("Spring fixture original");
  await page.locator("#fileInput").setInputFiles({ name: "spring.txt", mimeType: "text/plain", buffer: contents });
  await page.waitForFunction(() => document.querySelector("#uploadResult")?.textContent.startsWith("上传结果"));
  assert.equal(documentRow?.extraction_status, "ready", await page.locator("#uploadResult").textContent());
  assert.deepEqual([...files.values()], [contents]);
  await page.locator("#documentsList").getByText("预览文件").dispatchEvent("click");
  assert.ok((await page.locator("#documentPreviewBody").textContent()).includes(contents.toString()));
  const downloaded = page.waitForEvent("download");
  await page.locator("#downloadDocumentBtn").click();
  assert.deepEqual(await readFile(await (await downloaded).path()), contents);
  await page.locator("#documentPreviewDialog").evaluate(el => el.close());
  await page.locator("#signOutBtn").dispatchEvent("click");
  await page.locator("#authGate").waitFor({ state: "visible" });
  assert.deepEqual(grants, ["password", "refresh_token", "logout"]);
  assert.deepEqual(failures, []);
});
