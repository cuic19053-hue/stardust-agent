const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

class Node {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.value = "";
    this.textContent = "";
    this.classList = { add() {}, remove() {} };
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  set innerHTML(_) { throw new Error("Untrusted notice and model text must remain plain text"); }
}
const descendants = node => [node, ...node.children.flatMap(descendants)];
const contents = node => descendants(node).map(e => e.textContent).join(" ");

const quote = "<script>window.bad = true</script>每项资助上限8000元";
const patch = { id: "p1", section: "abstract", before: "9200元", after: "8000元", quote: "申请9200元", reason: "同步申请经费" };
function harness({ respond, flushEdits = async () => {} } = {}) {
  const elements = new Map();
  const get = id => {
    for (const e of elements.values()) {
      const dynamic = descendants(e).find(node => node.id === id);
      if (dynamic) return dynamic;
    }
    if (id === "amendmentApply") return null;
    if (!elements.has(id)) elements.set(id, new Node());
    return elements.get(id);
  };
  const win = {};
  vm.runInNewContext(readFileSync(path.join(__dirname, "../../server/static/amendment-agents.js"), "utf8"),
    { window: win, document: { getElementById: get, createElement: tag => new Node(tag) } });
  const project = { id: "one", material_revision: 4, outline: [{ id: "abstract", title: "摘要" }],
    documents: [{ id: "old", original_name: "原通知", kind: "official", confirmed: true, confirmation_origin: "user", extraction_status: "ready", extracted_text: "旧通知" },
      { id: "new", original_name: "新通知", kind: "official", confirmed: true, confirmation_origin: "user", extraction_status: "ready", extracted_text: "新通知" },
      ...["source", "photo", "template"].map(kind => ({ id: kind, kind, confirmed: true,
        confirmation_origin: "user", extraction_status: "ready", extracted_text: "项目已核对的材料" })),
      { id: "automatic", kind: "official", confirmed: true, confirmation_origin: "system", extraction_status: "ready", extracted_text: "自动确认" },
      { id: "failed", kind: "official", confirmed: true, confirmation_origin: "user", extraction_status: "error", extracted_text: "识别有误" },
      { id: "pending", kind: "source", confirmed: false, extracted_text: "待核对" }] };
  const state = { project, llmConfig: { provider: "openai_compatible", api_key: "credential-in-memory",
    model: "example-model", image_api_key: "unrelated-image-credential" } };
  const calls = [];
  let reloads = 0;
  const info = { mode: "rules", revision: 4, snapshot: "d".repeat(64), trace: [],
    notice: { current: { quote, source_name: "新通知", source_ref: "第 3 页" } },
    verification: { status: "issues", findings: [{ quote: "旧金额", reason: "不符", section: "abstract" }] },
    interview: { status: "needs_confirmation", question: "如何调整支出？" }, patches: [] };
  const host = { state, flushEdits, captureView: () => {
    const id = state.project?.id;
    return { active: () => state.project?.id === id };
  }, api: async (url, options) => {
    const body = JSON.parse(options.body);
    calls.push({ url, body });
    if (respond) return respond(url, body, info);
    if (url.endsWith("/apply")) return { applied: body.selected_ids, verification: { status: "passed" } };
    return { ...info, mode: body.mode, ...(body.adjustment ? { interview: { status: "ready" }, patches: [
      patch, { ...patch, id: "p2", before: "3000元", after: "1800元" }] } : {}) };
  }, refreshAfterApply: async () => { reloads++; }, refreshBalance() {}, focusMaterials() {} };
  const panels = win.AmendmentAgents;
  panels.mount(host);
  function choose() {
    get("amendmentPrevious").value = "old";
    get("amendmentCurrent").value = "new";
    get("amendmentCurrent").onchange();
  }
  function confirm() {
    get("amendmentItem").value = "差旅费";
    get("amendmentOldAmount").value = "3000";
    get("amendmentNewAmount").value = "1800";
    return get("amendmentInterview").onsubmit({ preventDefault() {} });
  }
  return { get, choose, confirm, state, calls, panel: panels, host, reloads: () => reloads };
}

test("select confirmed notices, ask for an adjustment, save only checked patches using the preview revision", async () => {
  const h = harness();
  assert.deepEqual(h.get("amendmentPrevious").children.map(n => n.value), ["", "old", "new"]);
  assert.equal(h.get("amendmentPreview").disabled, true);
  h.choose();
  await h.get("amendmentPreview").onclick();
  assert.equal(h.calls[0].body.mode, "rules");
  assert.ok(!("llm_config" in h.calls[0].body));
  assert.equal(h.get("amendmentInterview").hidden, false);
  assert.ok(contents(h.get("amendmentResults")).includes(quote));
  await h.confirm();
  assert.equal(h.calls[1].body.adjustment.confirmed, true);
  const checks = descendants(h.get("amendmentResults")).filter(n => n.type === "checkbox");
  const save = h.get("amendmentApply");
  assert.equal(checks.length, 2);
  assert.equal(save.disabled, true);
  checks[1].checked = true;
  checks[1].onchange();
  await save.onclick();
  assert.deepEqual(h.calls[2].body.selected_ids, ["p2"]);
  assert.deepEqual(h.calls[2].body.offered_ids, ["p1", "p2"]);
  assert.equal(h.calls[2].body.revision, 4);
  assert.equal(h.calls[2].body.snapshot, "d".repeat(64));
  assert.ok(!("llm_config" in h.calls[2].body));
  assert.equal(h.reloads(), 1);
});

test("model requires explicit opt-in, only text model settings are sent and document changes reset preview", async () => {
  const h = harness();
  h.choose();
  h.get("amendmentModel").checked = true;
  h.get("amendmentModel").onchange();
  assert.match(h.get("amendmentModelHint").textContent, /首轮最多调用 8 次.*合计最多 12 次/);
  await h.get("amendmentPreview").onclick();
  assert.equal(h.calls[0].body.mode, "agents");
  assert.equal(h.calls[0].body.llm_config.model, "example-model");
  assert.ok(!("image_api_key" in h.calls[0].body.llm_config));
  h.get("amendmentPrevious").value = "new";
  h.get("amendmentPrevious").onchange();
  assert.equal(h.get("amendmentResults").children.length, 0);
  assert.equal(h.get("amendmentPreview").disabled, true);
});

test("a failed editor flush avoids any preview request; a switched project's late reply is discarded", async () => {
  const bad = harness({ flushEdits: async () => { throw Error("草稿已经变化"); } });
  bad.choose();
  await bad.get("amendmentPreview").onclick();
  assert.equal(bad.calls.length, 0);
  assert.match(bad.get("amendmentStatus").textContent, /已经变化/);
  let finish;
  const h = harness({ respond: (_, __, report) => new Promise(resolve => { finish = () => resolve(report); }) });
  h.choose();
  const request = h.get("amendmentPreview").onclick();
  await new Promise(setImmediate);
  h.state.project = { id: "other", state: { skill_id: "national-scholarship" } };
  h.panel.mount(h.host);
  finish();
  await request;
  assert.equal(h.get("amendmentResults").children.length, 0);
  assert.equal(h.get("amendmentModel").checked, false);
});

test("409 invalidates old selected changes and requires a new preview", async () => {
  const h = harness({ respond: (url, body, report) => {
    if (url.endsWith("/apply")) throw Object.assign(new Error("冲突"), { status: 409 });
    return { ...report, patches: [patch] };
  } });
  h.choose();
  await h.get("amendmentPreview").onclick();
  const box = descendants(h.get("amendmentResults")).find(n => n.type === "checkbox");
  box.checked = true; box.onchange();
  const save = h.get("amendmentApply");
  await save.onclick();
  assert.match(h.get("amendmentStatus").textContent, /重新预览/);
  assert.equal(save.disabled, true);
  await save.onclick();
  assert.equal(h.calls.length, 2);
});


test("the latest saved receipt uses literal quotes, follows same-project refresh, and clears on switch", () => {
  const h = harness();
  const data = { base_revision: 4, sources: [{ name: "修订", quote, source_ref: "第 2 页" }],
    saved_at: 1790000000, changes: [{ section: "abstract", before: "9200", after: "8000" }] };
  h.state.project.state = { notice_amendments: [{ ...data, base_revision: 1 }, data] };
  h.panel.mount(h.host);
  const receipt = h.get("amendmentReceipt");
  assert.match(contents(receipt), /草稿版本 4/);
  assert.doesNotMatch(contents(receipt), /草稿版本 1/);
  assert.ok(contents(receipt).includes(quote));
  assert.match(contents(receipt), /摘要 · 9200 → 8000/);
  h.state.project = { id: "other", state: { skill_id: "national-scholarship" } };
  h.panel.mount(h.host);
  assert.equal(receipt.children.length, 0);
});

test("an interviewer follow-up reopens clarification; a notice agent refusal keeps writing and saving blocked", async () => {
  let stoppedRole = "interview";
  const h = harness({ respond: (_, __, info) => ({
    ...info, mode: "agents", status: "needs_confirmation",
    interview: { status: "needs_confirmation", allow_followup: true, question: "可以削减哪个科目？" },
    patches: [patch], trace: [{ role: stoppedRole, status: "needs_review" }, { role: "writer", status: "skipped" }],
  }) });
  h.choose();
  h.get("amendmentModel").checked = true;
  await h.get("amendmentPreview").onclick();
  assert.equal(h.get("amendmentInterview").hidden, false);
  assert.match(h.get("amendmentQuestion").textContent, /削减哪个科目/);
  assert.equal(h.get("amendmentApply"), null);
  assert.equal(h.calls.length, 1);
  stoppedRole = "notice";
  await h.get("amendmentPreview").onclick();
  assert.equal(h.get("amendmentInterview").hidden, true);
  assert.equal(h.get("amendmentApply"), null);
});

test("unresolved findings stay visible and only the IDs selected by the verifier are labelled", async () => {
  const h = harness({ respond: (_, __, info) => ({
    ...info, mode: "agents", status: "ready_with_findings", patches: [patch],
    interview: { status: "ready" },
    proposed_verification: { status: "issues", model_flagged_ids: ["funding"], findings: [
      { id: "funding", section: "abstract", quote: "金额旧", reason: "请核对申请额" },
      { id: "other", section: "abstract", quote: "检查项 B", reason: "另一条规则发现" },
    ] },
  }) });
  h.choose();
  h.get("amendmentModel").checked = true;
  await h.get("amendmentPreview").onclick();
  const rows = descendants(h.get("amendmentResults")).filter(node => node.tag === "article");
  assert.match(contents(rows.find(row => contents(row).includes("请核对申请额"))), /核查 Agent 标记为尚未解决/);
  assert.doesNotMatch(contents(rows.find(row => contents(row).includes("另一条规则发现"))), /核查 Agent 标记为尚未解决/);
  assert.match(h.get("amendmentStatus").textContent, /仍有待核对/);
  assert.equal(h.get("amendmentApply").disabled, true);
});

test("late response during interrupted navigation unlocks controls and discards the old response", async () => {
  let finish;
  const h = harness({ respond: (_, __, report) => new Promise(resolve => { finish = () => resolve(report); }) });
  h.choose();
  const previousProject = h.state.project;
  const running = h.get("amendmentPreview").onclick();
  await new Promise(setImmediate);
  h.state.project = { id: "temporary" };
  finish();
  await running;
  h.state.project = previousProject;
  h.panel.mount(h.host);
  assert.equal(h.get("amendmentPreview").disabled, false);
  assert.equal(h.get("amendmentResults").children.length, 0);
});

test("a successful save followed by a failed project refresh still reports the saved change", async () => {
  const h = harness();
  h.host.refreshAfterApply = async () => { throw Error("refresh failed"); };
  h.choose();
  await h.get("amendmentPreview").onclick();
  await h.confirm();
  const box = descendants(h.get("amendmentResults")).find(n => n.type === "checkbox");
  box.checked = true; box.onchange();
  await h.get("amendmentApply").onclick();
  assert.match(h.get("amendmentStatus").textContent, /已保存 1 处修改.*刷新草稿失败/);
  assert.equal(h.get("amendmentApply"), null);
});

test("trace distinguishes the feedback round and counts actual calls, allowing only an accepted final verification", async () => {
  let accepted = true;
  const h = harness({ respond: (_, __, info) => ({
    ...info, mode: "agents", model: "test", status: accepted ? "ready" : "needs_review",
    interview: { status: "ready" }, patches: [patch],
    trace: [
      { role: "notice", status: "completed", model_calls: 2 },
      { role: "interview", status: "completed", model_calls: 2 },
      { role: "writer", round: 1, status: "completed", model_calls: 2 },
      { role: "verifier", round: 1, status: "needs_review", revision_requested: true, reason: "摘要仍使用旧金额", model_calls: 2 },
      { role: "writer", round: 2, status: "completed", model_calls: 2 },
      { role: "verifier", round: 2, status: accepted ? "completed" : "needs_review", model_calls: accepted ? 2 : 1 },
    ],
  }) });
  h.choose();
  h.get("amendmentModel").checked = true;
  await h.get("amendmentPreview").onclick();
  const report = h.get("amendmentResults");
  assert.match(contents(report), /实际调用 12 次/);
  assert.match(contents(report), /独立核查 · 第1轮 · 要求返修/);
  assert.match(contents(report), /章节改写 · 复核反馈后的第2轮 · 已完成/);
  assert.match(contents(report), /独立核查 · 复核反馈后的第2轮 · 已完成/);
  assert.ok(h.get("amendmentApply"));
  accepted = false;
  await h.get("amendmentPreview").onclick();
  assert.match(contents(report), /实际调用 11 次/);
  assert.match(contents(report), /复核反馈后的第2轮 · 待核对/);
  assert.equal(h.get("amendmentApply"), null);
});
