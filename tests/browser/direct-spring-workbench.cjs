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
const sidebarRoute = /\/api\/projects\?view=sidebar$/;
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
    if (p === "/api/projects") {
      assert.equal(url.search, "?view=sidebar");
      return json({ projects: [{ id: project.id, title: project.title, state: { skill_name: project.state.skill_name } }] });
    }
    if (p === "/api/health") return json({});
    if (p === base && url.searchParams.get("view") === "workspace") {
      const { documents, ...workspace } = project;
      return json(workspace);
    }
    if (p === base) return json(project);
    if (p === base + "/documents") return json({ documents: project.documents });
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

async function openMaterialSearch(page) {
  const search = page.locator("#materialSearch");
  if (!await search.evaluate(el => el.open)) await search.locator("summary").click();
}

test("project navigation renders the matching chat while account and material requests are slow", async t => {
  const { page, calls, errors, project } = await setup(t, true);
  project.messages = [{ role: "assistant", content: "第一个项目的历史消息" }];
  const next = { ...project, id: "c".repeat(32), title: "第二个项目",
    messages: [{ role: "assistant", content: "第二个项目的历史消息" }] };
  const account = Promise.withResolvers();
  const listing = Promise.withResolvers();
  const detail = Promise.withResolvers();
  const material = Promise.withResolvers();
  const recoveredMaterial = Promise.withResolvers();
  let detailFails = true;
  let materialRequests = 0;
  await page.route("**/api/{health,user/balance,user/llm-config}", async route => {
    await account.promise;
    await route.fallback();
  });
  await page.route(sidebarRoute, async route => {
    await listing.promise;
    await route.fulfill({ json: { projects: [project, next] } });
  });
  await page.route(`**/api/projects/${next.id}?view=workspace`, async route => {
    await detail.promise;
    await route.fulfill(detailFails ? { status: 503, json: { detail: "项目详情暂不可用" } } : { json: next });
  });
  await page.route(`**/api/projects/${next.id}/material`, async route => {
    if (++materialRequests === 1) {
      await material.promise;
      return route.fulfill({ status: 503, json: { detail: "材料任务暂不可用" } });
    }
    await recoveredMaterial.promise;
    return route.fulfill({ json: { context: { revision: 1, requirements: { priority: [] } },
      requirements: [], plans: [], jobs: [], worker_ready: true } });
  });
  try {
    await page.goto(origin);
    await page.locator("#authEmail").fill(user.email);
    await page.locator("#authPassword").fill("fixture-only");
    await page.locator("#authSubmitBtn").click();
    await page.locator("#projectListStatusText[data-state='loading']").waitFor();
    assert.equal(await page.locator("#projectList").getAttribute("aria-busy"), "true");
    assert.equal(await page.locator(".project-list-placeholder[aria-hidden='true']").count(), 3);
    listing.resolve();
    await page.locator("#chatMessages").getByText("第一个项目的历史消息").waitFor();
    assert.equal(await page.locator(".project-list-placeholder").count(), 0);
    assert.equal(await page.locator("#sendBtn").isEnabled(), true);
    assert.equal(await page.getByText(/同步模型配置|云端模型配置读取失败/).count(), 0);
    account.resolve();

    const target = page.locator(`.project-item[data-id="${next.id}"]`);
    await target.click();
    await page.locator("#projectLoadStatusText").getByText("正在打开「第二个项目」…").waitFor();
    assert.equal(await page.locator("#projectHeading").textContent(), project.title);
    assert.equal(await page.locator(".project-item.active").getAttribute("data-id"), project.id);
    assert.equal(await target.getAttribute("aria-busy"), "true");
    assert.match(await page.locator("#chatMessages").textContent(), /第一个项目的历史消息/);

    detail.resolve();
    const retry = page.getByRole("button", { name: "重试打开项目" });
    await retry.waitFor();
    assert.equal(await page.locator(".project-item.active").getAttribute("data-id"), project.id);
    assert.equal(await target.getAttribute("aria-busy"), "false");
    assert.equal(await page.locator("#sendBtn").isEnabled(), true);
    detailFails = false;
    await retry.click();
    await page.locator("#chatMessages").getByText("第二个项目的历史消息").waitFor();
    assert.equal(await page.locator("#projectHeading").textContent(), next.title);
    assert.equal(await target.getAttribute("aria-current"), "true");
    assert.equal(await page.locator("#sendBtn").isEnabled(), true);
    assert.match(await page.locator("#materialPilot [role='status'][data-state='loading']").textContent(), /正在读取材料任务/);
    material.resolve();
    await page.locator("#materialPilot").getByText(/材料链路暂不可用/).waitFor({ state: "attached" });
    assert.equal(await page.locator("#sendBtn").isEnabled(), true);
    await page.locator("#materialPilot").getByRole("button", { name: "刷新任务与关联提示" }).dispatchEvent("click");
    await page.locator("#materialPilot [data-state='loading']").waitFor({ state: "attached" });
    recoveredMaterial.resolve();
    await page.locator("#materialPilot > details > summary").waitFor({ state: "attached" });
    assert.equal(calls.filter(call => call.p === "/api/user/balance").length, 1);
    assert.deepEqual(errors, []);
  } finally {
    account.resolve();
    listing.resolve();
    detail.resolve();
    material.resolve();
    recoveredMaterial.resolve();
  }
});

test("free chat works while account model settings are still pending", async t => {
  const { page, errors } = await setup(t, true);
  const configRead = Promise.withResolvers();
  t.after(() => configRead.resolve());
  let chatWrites = 0;
  let freeChats = 3;
  await page.route("**/api/user/llm-config", async route => {
    await configRead.promise;
    return route.fallback();
  });
  await page.route("**/api/user/balance", route => route.fulfill({ json: {
    user_id: uid, credits: 0, free_chats_remaining: freeChats, transactions: [],
  } }));
  await page.route(url => url.pathname === base + "/chat", route => {
    chatWrites++;
    const body = route.request().postDataJSON();
    assert.deepEqual(body.llm_config, { provider: "platform_trial" });
    assert.ok(body.idempotency_key);
    freeChats--;
    return route.fulfill({ contentType: "text/event-stream", body: "event: done\ndata: " + JSON.stringify({
      type: "done", message: "免费体验回复", free_chat: true, free_chats_remaining: freeChats,
    }) + "\n\n" });
  });
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  await page.waitForFunction(() => document.querySelector("#freeChatCountNum")?.textContent === "3");
  await page.locator("#chatInput").fill("免费体验测试");
  await page.locator("#sendBtn").click();
  await page.locator("#chatMessages").getByText("免费体验回复", { exact: true }).waitFor();
  await page.waitForFunction(() => document.querySelector("#freeChatCountNum")?.textContent === "2");
  assert.equal(await page.getByText(/同步模型配置|云端模型配置读取失败/).count(), 0);
  assert.equal(chatWrites, 1);
  configRead.resolve();
  assert.deepEqual(errors, []);
});

test("repeated model settings errors stay in the background while free chat works", async t => {
  const { page, errors } = await setup(t, true);
  let configReads = 0;
  const retryFinished = Promise.withResolvers();
  await page.route("**/api/user/llm-config", async route => {
    configReads++;
    await route.fulfill({ status: 503, json: { detail: "暂时不可用" } });
    if (configReads === 2) retryFinished.resolve();
  });
  await page.route(url => url.pathname === base + "/chat", route => {
    assert.deepEqual(route.request().postDataJSON().llm_config, { provider: "platform_trial" });
    return route.fulfill({ contentType: "text/event-stream", body: "event: done\ndata: " + JSON.stringify({
      type: "done", message: "配置服务不可用时的免费回复", free_chat: true, free_chats_remaining: 2,
    }) + "\n\n" });
  });
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await retryFinished.promise;
  await page.locator("#chatInput").fill("请测试正常对话");
  await page.locator("#sendBtn").click();
  await page.locator("#chatMessages").getByText("配置服务不可用时的免费回复").waitFor();
  assert.equal(await page.getByText(/同步模型配置|云端模型配置读取失败|重试模型同步/).count(), 0);
  assert.equal(configReads, 2);
  assert.deepEqual(errors, []);
});

test("returning users read project details in parallel with the sidebar", async t => {
  const { page, errors } = await setup(t, true);
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.waitForFunction(() => document.querySelector("#projectHeading").textContent === "测试申请");
  const sidebar = Promise.withResolvers();
  let detailRequests = 0;
  await page.route(sidebarRoute, async route => {
    await sidebar.promise;
    await route.fallback();
  });
  await page.route(`**${base}?view=workspace`, route => {
    detailRequests++;
    return route.fallback();
  });
  try {
    const detail = page.waitForResponse(response => new URL(response.url()).pathname === base);
    await page.reload();
    assert.equal((await detail).status(), 200);
    assert.equal(await page.locator("#projectList").getAttribute("aria-busy"), "true");
    sidebar.resolve();
    await page.waitForFunction(() => document.querySelector("#projectHeading").textContent === "测试申请");
    assert.equal(detailRequests, 1);
    assert.deepEqual(errors, []);
  } finally {
    sidebar.resolve();
  }
});

test("a failed project list has a visible retry on a narrow workbench", async t => {
  const { page, errors } = await setup(t, true);
  await page.setViewportSize({ width: 390, height: 844 });
  let requests = 0;
  await page.route(sidebarRoute, route => ++requests <= 2
    ? route.fulfill({ status: 503, json: { detail: "项目列表暂不可用" } }) : route.fallback());
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  const retry = page.locator("#mobileRetryProjectListBtn");
  await retry.waitFor();
  assert.equal(await page.locator("#projectCountBadge").textContent(), "—");
  assert.equal(await page.locator("#mobileProjectListStatusText").textContent(), "项目列表加载失败。");
  await retry.click();
  await page.waitForFunction(() => document.querySelector("#crumbProject").textContent === "测试申请");
  assert.equal(await retry.isHidden(), true);
  assert.equal(await page.locator("#projectCountBadge").textContent(), "1");
  assert.deepEqual(errors, []);
});

test("the startup screen remains visible through a slow stylesheet and recovers from failed assets", async t => {
  const { page, errors } = await setup(t, true);
  const styles = Promise.withResolvers();
  const script = Promise.withResolvers();
  let failScript = true;
  let failStyles = false;
  await page.route("**/static/app.css*", async route => {
    await styles.promise;
    if (failStyles) await route.fulfill({ status: 503 });
    else await route.fallback();
  });
  await page.route("**/static/app.js*", async route => {
    await script.promise;
    if (failScript) await route.fulfill({ status: 503 });
    else await route.fallback();
  });
  try {
    await page.goto(origin, { waitUntil: "commit" });
    await page.getByRole("button", { name: "登录", exact: true }).waitFor();
    assert.equal(await page.locator("#startupScreen").isHidden(), true);
    assert.equal(await page.locator("#appShell").isHidden(), true);
    await page.locator("#authEmail").fill(user.email);
    await page.locator("#authPassword").fill("fixture-only");
    await page.getByRole("button", { name: "登录", exact: true }).click();
    await page.locator("#startupStatus").getByText("正在打开工作台…").waitFor();
    styles.resolve();
    script.resolve();
    await page.locator("#startupStatus").getByText(/组件加载失败/).waitFor();
    assert.equal(await page.locator("#reloadWorkbench").isVisible(), true);

    failScript = false;
    failStyles = true;
    await page.locator("#reloadWorkbench").click();
    await page.locator("#startupStatus").getByText(/样式加载失败/).waitFor();

    failStyles = false;
    await page.locator("#reloadWorkbench").click();
    await page.locator("#workspace").waitFor({ state: "visible" });
    assert.equal(await page.locator("#startupScreen").isHidden(), true);
    assert.deepEqual(errors, []);
  } finally {
    styles.resolve();
    script.resolve();
  }
});

test("the login form waits for connection and works while engine capabilities are still loading", async t => {
  const { page, errors } = await setup(t, true);
  const authConfig = Promise.withResolvers();
  const capabilities = Promise.withResolvers();
  await page.route(/\/api\/config(\?.*)?$/, async route => {
    if (new URL(route.request().url()).searchParams.get("scope") === "auth") {
      await authConfig.promise;
      return route.fulfill({ json: { auth_only: true, direct_spring: true, cloud_mode: true,
        supabase_url: "https://fixture.supabase.invalid", supabase_publishable_key: "sb_publishable_fixture" } });
    }
    await capabilities.promise;
    return route.fulfill({ json: { preset_enabled: true } });
  });
  try {
    await page.goto(origin, { waitUntil: "domcontentloaded" });
    await page.locator("#startupStatus").waitFor();
    assert.equal(await page.locator("#authForm").isHidden(), true);
    assert.equal(await page.locator("#reloadWorkbench").isHidden(), true);
    authConfig.resolve();
    await page.locator("#authEmail").fill(user.email);
    await page.locator("#authPassword").fill("fixture-only");
    await page.getByRole("button", { name: "登录", exact: true }).click();
    await page.waitForFunction(() => document.querySelector("#projectHeading").textContent === "测试申请");
    assert.equal(await page.locator("#presetGuide").evaluate(el => el.hidden), true);
    capabilities.resolve();
    await page.waitForFunction(() => !document.querySelector("#presetGuide").hidden);
    assert.deepEqual(errors, []);
  } finally {
    authConfig.resolve();
    capabilities.resolve();
  }
});

test("an unavailable startup connection keeps the mobile sign-in form hidden and offers reload", async t => {
  const { page, errors } = await setup(t, true);
  await page.setViewportSize({ width: 390, height: 844 });
  let first = true;
  await page.route(/\/api\/config(\?.*)?$/, route => {
    if (!first) return route.fallback();
    first = false;
    return route.fulfill({ status: 503, json: { detail: "连接暂不可用" } });
  });
  await page.goto(origin);
  await page.locator("#startupStatus").getByText(/暂时无法连接/).waitFor();
  assert.equal(await page.locator("#authForm").isHidden(), true);
  await page.getByRole("link", { name: "重新加载工作台" }).click();
  await page.getByRole("button", { name: "登录", exact: true }).waitFor();
  assert.equal(await page.locator("#startupScreen").isHidden(), true);
  assert.deepEqual(errors, []);
});

async function openMaterialSearch(page) {
  const search = page.locator("#materialSearch");
  if (!await search.evaluate(el => el.open)) await search.locator("summary").click();
}

for (const direct of [true, false]) {
  test(direct ? "direct Spring browser contract with SDK storage and a Word job" : "legacy cloud SDK session contract", async t => {
    const { page, calls, errors, getDoc } = await setup(t, direct);
    await page.goto(origin);
    await page.locator("#authEmail").fill(user.email);
    await page.locator("#authPassword").fill("fixture-only");
    await page.locator("#authSubmitBtn").click();
    await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
    await page.waitForFunction(() => document.querySelectorAll("#projectSkill optgroup option").length === 35);
    // Recover an expired persisted session with the bundled SDK on a full page reload.
    await page.evaluate(key => {
      const restored = JSON.parse(localStorage.getItem(key));
      restored.expires_at = Math.floor(Date.now() / 1000) - 10;
      localStorage.setItem(key, JSON.stringify(restored));
    }, sessionKey);
    await page.reload();
    await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
    assert.ok(calls.some(c => c.query === "?grant_type=refresh_token"));
    await openMaterialSearch(page);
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

test("a saved DeepSeek account can ask Spring without a configured Ollama model", async t => {
  const { page, calls, errors } = await setup(t, true, true);
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.locator("#authSubmitBtn").click();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  await openMaterialSearch(page);
  assert.equal(await page.locator("#askLocalMaterialQuestion").isVisible(), false);
  await page.locator("#privateRagQuery").fill("实验用什么传感器？");
  await page.getByRole("button", { name: "用我的 DeepSeek 回答" }).click();
  await page.locator("#chatMessages").getByText("“使用光照传感器。”〔实验记录.txt · 段落 1〕").waitFor();
  assert.equal(calls.filter(c => c.p === base + "/chat").length, 1);
  assert.deepEqual(errors, []);
});

test("first save, masked edits and background restore use the saved account in chat, chapter and review", async t => {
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
    await page.waitForFunction(() => document.querySelector("#customModelKey").placeholder.includes("已保存"));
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
  await page.locator("#closeModelSettingsBtn").click();
  await open();
  await maskedForm();
  const edit = await submit(save, "/api/user/llm-config");
  assert.ok(!("api_key" in edit) && !("image_api_key" in edit));
  await dialog.waitFor({ state: "hidden" });
  await page.reload();
  await page.waitForFunction(() => document.querySelector("#projectHeading")?.textContent === "测试申请");
  await open();
  await maskedForm();
  await page.locator("#closeModelSettingsBtn").click();
  await openMaterialSearch(page);
  await page.getByRole("button", { name: "用我的 DeepSeek 回答" }).waitFor({ state: "attached" });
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

async function logIntoFixture(page) {
  await page.goto(origin);
  await page.locator("#authEmail").fill(user.email);
  await page.locator("#authPassword").fill("fixture-only");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.locator("#workspace").waitFor({ state: "visible" });
}

test("the title and chat remain usable while project documents fail and retry", async t => {
  const { page, project } = await setup(t, true);
  project.messages = [{ role: "assistant", content: "项目聊天已就绪" }];
  const held = Promise.withResolvers();
  let reads = 0;
  await page.route(`**${base}/documents`, async route => {
    if (++reads === 1) {
      await held.promise;
      return route.fulfill({ status: 503, json: { detail: "fixture" } });
    }
    return route.fulfill({ json: { documents: [{ id: "d".repeat(32), kind: "source", original_name: "已经恢复.txt",
      extracted_text: "材料正文", extraction_status: "ready", review_revision: 0 }] } });
  });
  try {
    await logIntoFixture(page);
    await page.locator("#chatMessages").getByText("项目聊天已就绪").waitFor();
    assert.equal(await page.locator("#projectHeading").textContent(), project.title);
    await page.locator('.workspace-tab-btn[data-target="panel-materials"]').click();
    await page.locator("#documentsStatus[data-state=loading]").waitFor();
    held.resolve();
    await page.locator("#documentsStatus[data-state=error]").waitFor();
    assert.equal(await page.locator("#projectHeading").textContent(), project.title);
    await page.getByRole("button", { name: "重试读取材料" }).click();
    await page.locator("#documentsList").getByText("已经恢复.txt").waitFor();
    assert.equal(await page.locator("#retryDocumentsBtn").isHidden(), true);
  } finally { held.resolve(); }
});

test("PDF previews show extracted text immediately and offer a retry for the original", async t => {
  const { page, project } = await setup(t, true);
  const documentId = "d".repeat(32);
  project.documents = [{ id: documentId, original_name: "申报材料样例.pdf", kind: "source", confirmed: false,
    extracted_text: "测试识别文字已经存在", extraction_status: "needs_review", review_revision: 0 }];
  const held = Promise.withResolvers();
  let calls = 0;
  await page.route(`**/api/documents/${documentId}/file`, async route => {
    calls++;
    await held.promise;
    await route.fulfill({ status: 503, json: { detail: "测试：原文件不可用" } });
  });
  try {
    await logIntoFixture(page);
    await page.locator('.workspace-tab-btn[data-target="panel-materials"]').click();
    await page.locator("#documentsList").getByText("预览文件").click();
    const body = page.locator("#documentPreviewBody");
    await body.getByText("测试识别文字已经存在").waitFor();
    assert.equal(calls, 0);
    await body.getByRole("button", { name: "查看 PDF 原件" }).click();
    await body.getByText("正在加载原文件预览…", { exact: true }).waitFor();
    assert.equal(await body.getAttribute("aria-busy"), "true");
    held.resolve();
    const retry = body.getByRole("button", { name: "重试原文件预览" });
    await retry.waitFor();
    assert.equal(calls, 1);
    await retry.click();
    await retry.waitFor();
    assert.equal(calls, 2);
  } finally {
    held.resolve();
  }
});

test("mobile chat shows persistent feedback beside an ongoing upload", async t => {
  const {page} = await setup(t,true);
  await page.setViewportSize({width:390,height:844});
  const held=Promise.withResolvers();
  const started=Promise.withResolvers();
  await page.route("**/api/storage/proxy/object/stardust-project-files/**",async route=>{
    started.resolve();
    await held.promise;
    await route.fulfill({status:503,json:{message:"测试：连接中断"}});
  });
  try {
    await logIntoFixture(page);
    await page.locator("#chatFileInput").setInputFiles({name:"慢网上传样例.txt",mimeType:"text/plain",buffer:Buffer.from("fixture upload")});
    await started.promise;
    await page.locator("#toast").waitFor({state:"hidden",timeout:10000});
    assert.equal(await page.locator("#chatAttachBtn").isDisabled(),true);
    assert.equal(await page.locator("#uploadResult").isVisible(),false);
    const status=page.locator("#chatUploadStatus");
    await status.getByText(/正在上传原文件/).waitFor();
    assert.equal(await status.getAttribute("data-state"),"loading");
    held.resolve();
    await page.locator("#chatUploadStatus[data-state='error']").waitFor();
  } finally {held.resolve();}
});

test("mobile upload registers the second file while first recognition waits, then retries recognition only", async t => {
  const { page, project } = await setup(t, true);
  await page.setViewportSize({ width: 390, height: 844 });
  const held = Promise.withResolvers();
  const registered = [];
  const recognized = [];
  await page.route("**/api/storage/proxy/object/stardust-project-files/**", route =>
    route.fulfill({ json: { Key: "fixture" } }));
  await page.route(`**${base}/documents/from-storage`, route => {
    const input = route.request().postDataJSON();
    const doc = { id: input.document_id, original_name: input.original_name, kind: "source", extraction_status: "pending" };
    registered.push(doc);
    return route.fulfill({ json: { documents: [{ document: doc }] } });
  });
  await page.route(/\/api\/documents\/[^/]+\/process$/, async route => {
    const id = new URL(route.request().url()).pathname.split("/")[3];
    const doc = registered.find(item => item.id === id);
    recognized.push(id);
    if (recognized.length === 1) {
      await held.promise;
      return route.fulfill({ status: 503, json: { detail: "fixture" } });
    }
    doc.extraction_status = "ready";
    project.documents = [...registered];
    return route.fulfill({ json: { documents: [{ document: doc }] } });
  });
  try {
    await logIntoFixture(page);
    await page.locator('[data-mobile-target=panel-materials]').click();
    await page.locator("#fileInput").setInputFiles(["慢识别.txt", "后续文件.txt"].map(name =>
      ({ name, mimeType: "text/plain", buffer: Buffer.from(name) })));
    await page.locator("#uploadResult").getByText("后续文件.txt — 已保存，等待识别。").waitFor();
    assert.equal(registered.length, 2);
    assert.equal(recognized.length, 1);
    held.resolve();
    await page.locator("#uploadResult").getByText("慢识别.txt — 已保存，识别进度待确认。").waitFor();
    await page.locator("#uploadResult").getByRole("button", { name: "重试文字识别" }).click();
    await page.locator("#uploadResult").getByText("慢识别.txt — 上传成功").waitFor();
    assert.deepEqual(recognized, [registered[0].id, registered[1].id, registered[0].id]);
    assert.equal(registered.length, 2);
  } finally { held.resolve(); }
});

test("Word downloads after completion even when the tasks panel cannot refresh", async t => {
  const {page,calls} = await setup(t,true);
  const preflight=Promise.withResolvers();
  const checked=Promise.withResolvers();
  let completed=false, blockedRefresh=0;
  await page.route("**"+base+"/chat-drafts",async route=>{
    checked.resolve();
    await preflight.promise;
    await route.fulfill({json:{items:[]}});
  });
  await page.route("**"+base+"/material/jobs/"+jid,async route=>{
    completed=true;
    await route.fallback();
  });
  await page.route("**"+base+"/material",route=>{
    if (!completed) return route.fallback();
    blockedRefresh++;
    return route.fulfill({status:503,json:{detail:"测试：任务列表暂时不可用"}});
  });
  try {
    await logIntoFixture(page);
    await page.locator('.workspace-tab-btn[data-target="finish-panel"]').click();
    const button=page.locator("#exportBtn");
    await button.click();
    await checked.promise;
    assert.match(await button.textContent(),/核对已保存的草稿/);
    assert.equal(calls.filter(call=>call.p===base+"/material/jobs").length,0);
    const download=page.waitForEvent("download");
    const refresh=page.waitForResponse(response=>new URL(response.url()).pathname===base+"/material" && response.status()===503);
    preflight.resolve();
    assert.match((await download).suggestedFilename(),/\.docx$/);
    assert.equal(completed,true);
    await refresh;
    assert.equal(blockedRefresh,1);
    assert.equal(calls.filter(call=>call.p.endsWith("/files/proposal.docx")).length,1);
  } finally {preflight.resolve();}
});

test("switching projects discards a late completeness report", async t => {
  const {page,project}=await setup(t,true);
  const next={...project,id:"e".repeat(32),title:"验收项目 B"};
  const started=Promise.withResolvers(), held=Promise.withResolvers();
  await page.route(sidebarRoute,route=>route.fulfill({json:{projects:[project,next]}}));
  await page.route("**/api/projects/"+next.id+"?view=workspace",route=>route.fulfill({json:next}));
  await page.route("**/api/projects/"+next.id+"/material",route=>route.fulfill({json:{
    context:{revision:1,requirements:{priority:[]}},requirements:[],plans:[],jobs:[],worker_ready:true}}));
  await page.route("**"+base+"/validate",async route=>{
    started.resolve();
    await held.promise;
    await route.fulfill({json:{passed:false,missing_facts:[{label:"这是 A 项目的缺项"}]}});
  });
  try {
    await logIntoFixture(page);
    await page.locator('.workspace-tab-btn[data-target="finish-panel"]').click();
    await page.locator("#validateBtn").click();
    await started.promise;
    await page.locator('.project-item[data-id="'+next.id+'"]').click();
    await page.waitForFunction(()=>document.querySelector("#projectHeading").textContent==="验收项目 B");
    const previous=page.waitForResponse(response=>new URL(response.url()).pathname===base+"/validate");
    held.resolve();
    await (await previous).finished();
    await page.locator('.workspace-tab-btn[data-target="finish-panel"]').click();
    assert.equal(await page.locator("#validationResult").isVisible(),false);
    assert.equal(await page.locator("#validateBtn").isEnabled(),true);
  } finally {held.resolve();}
});

test("draft review polling recovers after a transient failure without submitting again", async t => {
  const { page, project, calls } = await setup(t, true);
  project.state.skill_id="innovation-research";
  let reads=0;
  await page.route("**"+base+"/reviews",route=>{
    reads++;
    if (reads===1) return route.fulfill({json:{current_fingerprint:"1234567890",items:[{
      id:"f".repeat(32),status:"pending",notice:"模拟评审任务排队中",fingerprint:"1234567890"
    }]}});
    if (reads===2) return route.fulfill({status:503,json:{detail:"测试：短暂断网"}});
    return route.fulfill({json:{current_fingerprint:"1234567890",items:[{
      id:"f".repeat(32),status:"completed",fingerprint:"1234567890"
    }]}});
  });
  await logIntoFixture(page);
  await page.locator('.workspace-tab-btn[data-target="finish-panel"]').click();
  await page.locator("#draftReviewPanel").waitFor();
  await page.getByRole("button",{name:"重试读取检查状态"}).waitFor();
  await page.locator("#draftReviewResults").getByText(/检查完成/).waitFor();
  assert.equal(await page.locator("#retryDraftReviewStatus").isHidden(),true);
  assert.equal(reads,3);
  assert.equal(calls.some(call => call.p === `${base}/reviews` && call.method === "POST"), false);
});

test("chat keeps reporting elapsed time after a server status arrives", async t => {
  const {page}=await setup(t,true);
  await page.addInitScript(({base})=>{
    const original=window.fetch;
    window.fetch=(input,init)=>{
      if(!String(input).startsWith(base+"/chat?")) return original(input,init);
      return Promise.resolve(new Response(new ReadableStream({start(controller){
        const bytes=new TextEncoder();
        controller.enqueue(bytes.encode('event: status\ndata: {"message":"正在检索材料依据…"}\n\n'));
        setTimeout(()=>{
          controller.enqueue(bytes.encode('event: done\ndata: {"message":"合成测试回复"}\n\n'));
          controller.close();
        },2500);
      }}),{headers:{"content-type":"text/event-stream"}}));
    };
  },{base});
  await logIntoFixture(page);
  await page.locator("#chatInput").fill("合成诊断输入");
  await page.locator("#sendBtn:enabled").click();
  await page.locator(".thinking-bubble").getByText(/正在检索材料依据.*已等待 [1-9][0-9]* 秒/).waitFor();
  assert.equal(await page.locator("#sendBtn").isDisabled(),true);
  await page.getByText("合成测试回复",{exact:true}).waitFor();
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
    state_json: { skill_id: "national-scholarship", skill_name: "国家奖学金", skill_category: "奖学金" },
    sections_json: { intro: "工作台正文" } };
  const legacyProject = { id: "c".repeat(32), owner_id: uid, title: "历史项目",
    updated_at: "2025-12-31T00:00:00Z",
    state_json: JSON.stringify({ skill_name: "大创", other_data: "详情专用" }) };
  const projectReads = [];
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
      const id = url.searchParams.get("id"), select = url.searchParams.get("select");
      projectReads.push(Object.fromEntries(url.searchParams));
      assert.equal(url.searchParams.get("owner_id"), "eq." + uid);
      const matching = [projectRow, legacyProject].filter(row => !id || id === "eq." + row.id
        || (id.startsWith("gt.") && row.id > id.slice(3)));
      if (select === "*") return json(matching);
      if (url.searchParams.get("state_json") === "not.cs.{}") {
        assert.equal(select, "id,owner_id,state_json");
        return json(matching.filter(row => typeof row.state_json === "string").map(({ id, owner_id, state_json }) =>
          ({ id, owner_id, state_json })));
      }
      assert.equal(select, "id,title,owner_id,updated_at,state_json->skill_name,state_json->skill_category");
      // Emulate an upstream cap smaller than the requested page size.
      return json(matching.slice(0, 1).map(({ id, title, owner_id, updated_at, state_json }) =>
        ({ id, title, owner_id, updated_at, skill_name: state_json?.skill_name ?? null,
          skill_category: state_json?.skill_category ?? null })));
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
  assert.equal(await page.locator("#workbenchApp").getAttribute("data-src"), "/static/app.js?v=" + digest);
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
    const list = await check(site + "/api/projects", 200, { headers: bearer }, /\bprivate, no-store\b/);
    assert.deepEqual((await list.json()).projects[0].sections, { intro: "工作台正文" });
    await check(site + "/api/projects?view=sidebar", 401);
    const core = await check(site + base + "?view=workspace", 200, { headers: bearer }, /\bprivate, no-store\b/);
    assert.ok(!Object.hasOwn(await core.json(), "documents"));
    await check(site + base + "/documents", 401);
    const documents = await check(site + base + "/documents", 200, { headers: bearer }, /\bprivate, no-store\b/);
    assert.deepEqual((await documents.json()).documents, []);
    projectReads.length = 0;
    const sidebar = await check(site + "/api/projects?view=sidebar", 200, { headers: bearer }, /\bprivate, no-store\b/);
    assert.deepEqual((await sidebar.json()).projects, [
      { id: pid, title, state: { skill_name: "国家奖学金", skill_category: "奖学金" } },
      { id: legacyProject.id, title: legacyProject.title, state: { skill_name: "大创" } },
    ]);
    assert.ok(projectReads.every(read => read.select !== "*"));
    assert.ok(projectReads.some(read => read.id === "gt." + pid));
  });
  await page.waitForFunction(() => document.querySelectorAll("#projectSkill optgroup option").length === 35);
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
