import assert from "node:assert/strict";
import test from "node:test";
import { serve } from "./worker.mjs";

const origin = "https://agent.stardust.website";
test("Spring receives the authenticated request once and streams the response", async () => {
  const input = new Request(origin + "/api/projects/example/chat?stream=true", {
    method: "POST", body: '{"question":"座位数"}',
    headers: { authorization: "Bearer test-session", "content-type": "application/json",
      "x-private-rag-consent": "true", origin, cookie: "other=fixture", "x-stardust-business": "fixture" },
  });
  let calls = 0;
  const response = await serve(input, async (dest, init) => {
    calls++;
    assert.equal(dest, "https://ch-origin.stardust.website/stardust-workbench/api/projects/example/chat?stream=true");
    assert.equal(init.method, "POST");
    assert.equal(init.headers.get("authorization"), "Bearer test-session");
    assert.equal(init.headers.get("x-private-rag-consent"), "true");
    assert.equal(init.headers.has("cookie"), false);
    assert.equal(init.headers.has("x-stardust-business"), false);
    assert.equal((await new Response(init.body).json()).question, "座位数");
    return new Response("data: done\n\n", {headers: {"content-type":"text/event-stream", "set-cookie":"other=fixture"}});
  });
  assert.equal(calls, 1);
  assert.equal(response.headers.get("cache-control"), "private, no-store");
  assert.equal(response.headers.has("set-cookie"), false);
  assert.equal(await response.text(), "data: done\n\n");
});

test("Word response retains the bytes, content disposition and server status", async () => {
  const name = 'attachment; filename="report.docx"';
  const bytes = new Uint8Array([80, 75, 3, 4]);
  const reply = await serve(new Request(origin + "/api/projects/example/jobs/job/files/proposal.docx?current=true"),
    async () => new Response(bytes, { headers: {"content-disposition":name,"content-type":"application/vnd.openxmlformats-officedocument.wordprocessingml.document"} }));
  assert.equal(reply.headers.get("content-disposition"), name);
  assert.deepEqual(new Uint8Array(await reply.arrayBuffer()), bytes);
  const denied = await serve(new Request(origin + "/api/projects"), async () => new Response(null, {status:401}));
  assert.equal(denied.status, 401);
});

test("existing worker callbacks keep the original Vercel destination", async () => {
  const request = new Request(origin + "/api/material/internal/model", {method:"POST", body:"{}"});
  const result = await serve(request, async passed => {
    assert.equal(passed, request);
    return new Response(null, {status: 401});
  });
  assert.equal(result.status, 401);
});

test("only the public workbench and expected origin are forwarded", async () => {
  const unused = () => { throw new Error("unexpected upstream request"); };
  for (const path of ["/v1/session", "/internal/direct/ai", "/uploads/resumable", "/health"])
    assert.equal((await serve(new Request(origin + path), unused)).status, 404);
  assert.equal((await serve(new Request(origin + "/api/projects", {headers:{Origin:"https://example.org"}}), unused)).status,403);
  assert.equal((await serve(new Request(origin + "/api/config"), async () => Response.redirect("https://example.org"))).status,502);
});

test("existing operations console verifies its operator credential on Vercel", async () => {
  const request = new Request(origin + "/api/ops/logs/stats");
  const result = await serve(request, async passed => {
    assert.equal(passed, request);
    return new Response(null, {status: 403});
  });
  assert.equal(result.status, 403);
});

test("compute domain accepts only service operations at the pinned engine origin", async () => {
  const domain = "https://compute.stardust.website";
  const path = "/internal/direct/engine-capabilities";
  const unused = () => { throw new Error("unexpected upstream"); };
  assert.equal((await serve(new Request(domain + path), unused)).status, 403);
  assert.equal((await serve(new Request(domain + "/api/projects"), unused)).status, 404);
  const headers = {"X-Stardust-Engine": "fixture", Cookie: "private=fixture"};
  const response = await serve(new Request(domain + path, {method: "POST", headers, body: "{}"}), async (url, init) => {
    assert.equal(url, "https://stardust-agent-compute.vercel.app" + path);
    assert.equal(init.headers.get("X-Stardust-Engine"), "fixture");
    assert.equal(init.headers.has("Cookie"), false);
    assert.equal(init.redirect, "manual");
    return Response.json({preset_enabled: true});
  });
  assert.equal(response.status, 200);
  assert.equal((await response.json()).preset_enabled, true);
});

test("compute forwards only fixed Java commands with service identity", async () => {
  const prefix = "https://compute.stardust.website/stardust-direct-service/v1/";
  const options = {method: "POST", body: "{}", headers: {
    "Content-Type": "application/json", "X-Stardust-Business": "s".repeat(40), Authorization: "Bearer fixture",
  }};
  const unused = () => { throw new Error("unexpected upstream"); };
  assert.equal((await serve(new Request(prefix + "projects/unknown", options), unused)).status, 404);
  const res = await serve(new Request(prefix + "engine/journal/detail", options), async (url, init) => {
    assert.equal(url, "https://ch-origin.stardust.website/stardust-direct-service/v1/engine/journal/detail");
    assert.equal(init.headers.get("X-Stardust-Business"), "s".repeat(40));
    return Response.json({});
  });
  assert.equal(res.status, 200);
});
