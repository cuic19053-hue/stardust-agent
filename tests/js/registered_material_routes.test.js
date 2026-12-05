const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const root = resolve(__dirname, "../..");
const source = readFileSync(resolve(root, "server/static/app.js"), "utf8");
const skills = JSON.parse(readFileSync(resolve(root, "index.json"), "utf8")).skills
  .map(skill => ({ id: skill.name }));

function body(start, end) {
  const first = source.indexOf(start);
  const last = source.indexOf(end, first);
  assert.ok(first >= 0 && last > first);
  return source.slice(first, last);
}

function workbench() {
  const state = { skills, project: { id: "p", state: {} } };
  const pilot = { usesWorker: async () => Boolean(state.project.material?.enabled) };
  const context = vm.createContext({ state, window: { MaterialPilot: pilot } });
  vm.runInContext([
    body("  function projectSkillId(", "  function configureSkillWorkspace("),
    body("  function hasPendingMaterialJob(", "  function syncOutlineGenerateLabel("),
    body("  function usesJavaChapters(", "  let chapterQuotaRequest"),
  ].join("\n"), context);
  return { state, pilot, ui: context };
}

test("registered ordinary chapters use the ready material worker across the catalogue", async () => {
  const { state, ui } = workbench();
  state.localJavaChapters = false;
  state.project.material = { enabled: true };
  assert.equal(skills.length, 35);
  for (const skill of skills) {
    state.project.state.skill_id = skill.id;
    assert.equal(ui.usesJavaChapters(), false);
    assert.equal(await ui.shouldUseMaterialJob("p", "section", "one"), true);
    assert.equal(await ui.shouldUseMaterialJob("p", "outline"), true);
  }
});

test("local Java chapter scope and existing material receipts survive the catalogue rollout", async () => {
  const { state, pilot, ui } = workbench();
  state.localJavaChapters = true;
  assert.equal(ui.usesJavaChapters(), true); // The old project has no skill_id.
  for (const skill of skills) {
    state.project.state.skill_id = skill.id;
    assert.equal(ui.usesJavaChapters(), skill.id === "innovation-research");
    assert.equal(await ui.shouldUseMaterialJob("p", "section", "one"), false);
  }
  for (const skillId of [null, "", "unknown", 3]) {
    state.project.state.skill_id = skillId;
    assert.equal(ui.usesJavaChapters(), false);
    await assert.rejects(ui.shouldUseMaterialJob("p", "section", "one"), /注册的申报赛道/);
  }
  pilot.pendingJob = () => ({ jobId: "accepted" });
  assert.equal(await ui.shouldUseMaterialJob("p", "section", "one"), true);
});

test("direct Spring tracks keep new tasks on the durable route when the worker is offline", async () => {
  const { state, ui } = workbench();
  state.authConfig = { direct_spring: true };
  for (const skill of skills) {
    state.project.state.skill_id = skill.id;
    state.project.material = { enabled: true };
    assert.equal(await ui.shouldUseMaterialJob("p", "section", "one"), true);
    state.project.material.enabled = false;
    await assert.rejects(ui.shouldUseMaterialJob("p", "outline"), /任务服务尚未就绪/);
  }
});
