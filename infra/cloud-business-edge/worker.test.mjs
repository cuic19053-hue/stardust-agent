import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import worker, { relay } from "./worker.mjs";

const entry = "https://agent.stardust.website/stardust-business/v1/";
const origin = "https://ch-origin.stardust.website/stardust-business/v1/";
const service = "synthetic-service-credential-for-tests";
const token = "Bearer synthetic-token";
const base = { "content-type": "application/json", "x-stardust-business": service, authorization: token };
const max = 16 * 1024 * 1024;

function request(route = "session", headers = base, body = "{}", method = "POST") {
  return new Request(route.includes("://") ? route : entry + route, {
    method, headers, ...(body !== null && {body, duplex: "half"}),
  });
}
function reply(status = 200, text = "{}") {
  return new Response(text, {status, headers: {"content-type": "application/json"}});
}
async function reject(req, status) {
  let count = 0;
  const resp = await relay(req, async () => { count++; return reply(); });
  assert.equal(resp.status, status);
  assert.equal(count, 0);
  assert.equal(resp.headers.get("cache-control"), "private, no-store");
}
const noAuth = { "content-type": "application/json", "x-stardust-business": service };

test("Worker entry point preserves the Spring 402 from a single origin request", async t => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, origin + "tasks/submit");
    assert.equal(init.headers.get("authorization"), token);
    return reply(402, '{"detail":"积分不足"}');
  });
  const response = await worker.fetch(request("tasks/submit"), {CH_GATEWAY_KEY:"e".repeat(64)}, {});
  assert.equal(response.status, 402);
  assert.deepEqual(await response.json(), { detail: "积分不足" });
  assert.equal(upstream.mock.callCount(), 1);
});

test("33 current Spring POST routes retain the exact path", async () => {
  const paths = ["session", "auth/exchange", "accounts/balance",
    ..."consume-trial refund-trial reserve settle refund switch".split(" ").map(k => "accounts/meter/"+k),
    ..."create list get update amend delete".split(" ").map(k => "projects/"+k),
    ..."list find get cancel submit result apply".split(" ").map(k => "tasks/"+k),
    ..."claim heartbeat checkpoint finish context byok interaction reserve settle refund switch".split(" ").map(k => "worker/"+k)];
  assert.equal(paths.length, 33);
  for (const route of paths) {
    let count = 0;
    const res = await relay(request(route), async (url, init) => {
      count++;
      assert.equal(url, origin+route);
      assert.equal(init.method,"POST");
      assert.equal(init.redirect,"manual");
      assert.equal(init.cache,"no-store");
      assert.ok(init.signal instanceof AbortSignal);
      return reply();
    });
    assert.equal(count, 1);
    assert.equal(res.status, 200);
  }
});

test("receives only canonical HTTPS routes and exact POST", async () => {
  for (const route of ["session?","session?target=example.test","session#target","%73ession",
      "tasks//submit","worker/claim/","health","tasks/new","actuator/env","projects/get;v=1",
      "http://agent.stardust.website/stardust-business/v1/session",entry.replace("agent.", "other.")+"session",
      entry.replace("website/", "website:444/")+"session","https://ch-origin.stardust.website/stardust-business/v1/session",
      "https://agent.stardust.website/uploads/session","https://agent.stardust.website/api/material/internal/business-switch"]) {
    await reject(request(route),404);
  }
  for (const method of ["GET","HEAD","OPTIONS","PUT","DELETE","PATCH"]) {
    await reject(request("session",base,null,method),405);
  }
});

test("requires caller's service header, scoped bearer and server-side request", async () => {
  for (const serviceValue of ["", "short", service+", "+service]) {
    await reject(request("session",{...base,"x-stardust-business":serviceValue}),403);
  }
  for (const route of ["session","accounts/balance","tasks/get","worker/claim"]) {
    await reject(request(route,noAuth),401);
  }
  for (const bad of ["Basic test", "Bearer one two","Bearer one,Bearer two","Bearer "+ "x".repeat(16378)]) {
    await reject(request("auth/exchange",{...base,authorization:bad}),401);
  }
  for (const from of ["https://agent.stardust.website","https://example.test","null"]) {
    await reject(request("session",{...base,origin:from}),403);
  }
  for (const bearer of [null, token]) {
    const res = await relay(request("auth/exchange",bearer ? base : noAuth),async (_,init) => {
      assert.equal(init.headers.get("authorization"),bearer);
      return reply();
    });
    assert.equal(res.status,200);
  }
});

test("only the three intended headers and original UTF-8 JSON reach the fixed origin", async () => {
  const bytes = '{ "probe" : "合成", "url": "https://example.test/", "n":9007199254740993 }';
  const extra = {"cookie":"synthetic-cookie", "host":"example.test", "forwarded":"host=example.test",
    "x-forwarded-for":"192.0.2.1", "apikey":"fixture","x-user-id":"fixture","x-target-url":"https://example.test/",
    "cf-access-client-secret":"fixture","x-original-url":"/elsewhere","connection":"close"};
  const res = await relay(request("tasks/submit",{...base,...extra, "content-type":'application/json; charset="UTF-8"'},bytes), async (url,init) => {
    assert.equal(url,origin+"tasks/submit");
    assert.deepEqual(Object.fromEntries(init.headers),base);
    assert.deepEqual(Buffer.from(init.body),Buffer.from(bytes));
    return reply();
  });
  assert.equal(res.status,200);
});

test("bounds actual bytes with or without declared length, including chunked overflow", async () => {
  for (const size of [-1, "2, 2", "NaN", "1.0", " 2,3"]) {
    await reject(request("session",{...base,"content-length":String(size)}),400);
  }
  for (const size of [0,1,3]) await reject(request("session",{...base,"content-length":String(size)}),400);
  await reject(request("session",{...base,"content-length":String(max+1)}),413);
  let cancelled = false;
  let reads = 0;
  const chunks = new ReadableStream({pull(c) { c.enqueue(new Uint8Array(reads++ ? 1 : max)); },cancel() {cancelled=true;}});
  await reject(request("tasks/submit",base,chunks),413);
  assert.ok(cancelled);
  for (const size of [7*1024*1024, max]) {
    const input = '{"a":"'+'a'.repeat(size-8)+'"}';
    const headers = size === max ? base : {...base,"content-length":String(size)};
    const res = await relay(request("tasks/submit",headers,input),async (_,init)=>{
      assert.equal(init.body.byteLength,size);
      return reply();
    });
    assert.equal(res.status,200);
  }
});

test("rejects unsupported encodings, media types, invalid UTF-8 or non-object JSON",async () => {
  for (const type of ["", "text/plain", "application/jsonp", "application/json; charset=latin-1"]) {
    await reject(request("session",{...base,"content-type":type}),415);
  }
  await reject(request("session",{...base,"content-encoding":"gzip"}),415);
  for (const body of [null, "", " ", "null","[]","true","1","{bad}",new Uint8Array([123,255,125])]) {
    await reject(request("session",base,body),400);
  }
});

test("preserves Spring JSON and status while dropping cookies, CORS, cache and auth headers",async () => {
  for (const status of [200,201,400,401,402,403,404,409,413,422,429,500,503]) {
    const raw = '{"detail":"合成原因"}';
    const res = await relay(request("tasks/submit"), async () => new Response(raw,{status,headers:{
      "content-type":"application/json;charset=UTF-8","set-cookie":"sid=fixture","www-authenticate":"Basic",
      "server":"fixture","cache-control":"public","access-control-allow-origin":"*","location":"https://example.test/",
      "refresh":"0;url=https://example.test","x-stardust-business":"fixture"}}));
    assert.equal(res.status,status);
    assert.equal(await res.text(),raw);
    assert.deepEqual(Object.fromEntries(res.headers),{"cache-control":"private, no-store",
      "content-type":"application/json; charset=utf-8","x-content-type-options":"nosniff"});
  }
  for (const status of [204,205]) {
    const res = await relay(request(),async()=>new Response(null,{status}));
    assert.equal(res.status,status);
    assert.equal(res.body,null);
  }
});

test("never retries, follows redirects or reflects connection diagnostics",async () => {
  for (const status of [300,301,302,303,304,307,308]) {
    let count=0;
    const resp = await relay(request(), async (_,init)=>{
      count++;
      assert.equal(init.redirect,"manual");
      return new Response(null,{status,headers:{location:origin+"session"}});
    });
    assert.equal(resp.status,502);
    assert.equal(count,1);
    assert.equal(resp.headers.get("location"),null);
  }
  const redirected = reply();
  Object.defineProperty(redirected,"url",{value:"https://example.test/private"});
  for (const send of [async()=>redirected,async()=>new Response("private html",{status:402}),
      async()=>{throw new Error("private network diagnostics");}]) {
    const resp=await relay(request(),send);
    assert.equal(resp.status,502);
    assert.deepEqual(await resp.json(),{detail:"Relay request failed"});
  }
});

test("separate named script, single scoped route and telemetry disabled",async()=>{
  const config = JSON.parse(await readFile(new URL("./wrangler.json",import.meta.url)));
  assert.equal(config.name,"stardust-business-relay");
  assert.equal(config.workers_dev,false);
  assert.equal(config.preview_urls,false);
  assert.deepEqual(config.routes,[{pattern:entry+"*",zone_name:"stardust.website"}]);
  assert.equal(config.observability.logs.invocation_logs,false);
  assert.equal(config.observability.logs.enabled,false);
  assert.equal(config.observability.traces.enabled,false);
  assert.equal(config.observability.enabled,false);
  assert.equal(config.vars,undefined);
});
