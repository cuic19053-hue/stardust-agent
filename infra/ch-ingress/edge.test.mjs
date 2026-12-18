import test from "node:test";
import assert from "node:assert/strict";
import {chOrigin, chTransport} from "./edge.mjs";
import workbench from "../workbench-ingress/worker.mjs";
import relay from "../cloud-business-edge/worker.mjs";
const base = "https://agent.stardust.website";
const key = "1".repeat(64);
const env = {CH_GATEWAY_KEY:key};
const isolated = {...env, STARDUST_CH_ONLY:"1"};
const path = "/stardust-workbench/api/projects";
const headers = {authorization:"Bearer example","x-stardust-edge":"untrusted"};

test("the production entry point supplies the deployment secret only to CH", async t => {
  const calls = t.mock.method(globalThis, "fetch", async () => new Response("ok", {headers:{"X-Stardust-Edge":key}}));
  const response = await workbench.fetch(new Request(base+"/api/projects", {headers}),env);
  assert.equal(response.status,200);
  assert.equal(response.headers.has("x-stardust-edge"),false);
  assert.equal(calls.mock.callCount(),1);
  const [url,options] = calls.mock.calls[0].arguments;
  assert.equal(url,chOrigin+path);
  assert.equal(options.headers.get("x-stardust-edge"),key);
  assert.equal(options.headers.get("authorization"),"Bearer example");
  assert.equal(options.redirect,"manual");
});

test("sensitive writes, including callbacks, never retry", async t => {
  const calls = t.mock.method(globalThis,"fetch",async () => { throw new Error("timeout"); });
  for (const [worker,url] of [[workbench,base+"/api/projects"],[relay,base+"/stardust-business/v1/session"],
    [workbench,"https://compute.stardust.website/stardust-direct-service/v1/worker/finish"]]) {
    const res = await worker.fetch(new Request(url,{method:"POST",headers:{...headers,
      "content-type":"application/json","x-stardust-business":"s".repeat(40)},body:"{}"}),env);
    assert.equal(res.status,502);
  }
  assert.equal(calls.mock.callCount(),3);
  for (const call of calls.mock.calls) {
    assert.equal(new URL(call.arguments[0]).origin,chOrigin);
    assert.equal(call.arguments[1].headers.get("x-stardust-edge"),key);
  }
});

test("only safe reads fail over without origin credential", async()=>{
  for(const status of [0,401,403,429,502,530]){
    const calls=[];
    const transport=chTransport(env,async (url,init)=>{
      calls.push([url,init]);
      if (status===0 && calls.length===1) throw new Error("unavailable");
      return new Response(null,{status:calls.length===1 ? status : 200});
    });
    await transport(chOrigin+path+"?k=v",{method:"GET",headers});
    const retry=[0,502,530].includes(status);
    assert.equal(calls.length,retry?2:1);
    if(retry){
      assert.equal(calls[1][0],"https://moblm.com"+path+"?k=v");
      assert.equal(calls[1][1].headers.has("x-stardust-edge"),false);
    }
  }
});

test("no CH key passed through to engines or callbacks",async()=>{
  const seen=[];
  const send=chTransport(env, async (...args)=>seen.push(args));
  await send("https://stardust-agent-compute.vercel.app/internal/direct/ai",{headers:new Headers()});
  await send(new Request(base+"/api/ops/logs"));
  assert.equal(seen.length,2);
  assert.ok(!seen[0][1].headers.has("x-stardust-edge")&&!seen[1][0].headers.has("x-stardust-edge"));
  await assert.rejects(()=>chTransport({},async()=>{})(chOrigin+path,{method:"GET"}));
  await assert.rejects(()=>send(chOrigin+"/private",{method:"GET"}));
});

test("after drain, CH-only ingress disables external engine and legacy worker routes", async t => {
  const network = t.mock.method(globalThis, "fetch", async () => new Response(null));
  for (const url of [
    "https://compute.stardust.website/internal/direct/ai/health",
    "https://compute.stardust.website/stardust-direct-service/v1/worker/finish",
    ...["model", "image", "settle", "business-switch"].map(op => base + "/api/material/internal/" + op),
  ]) {
    const result = await workbench.fetch(new Request(url, {method:"POST",headers}), isolated);
    assert.equal(result.status, 404);
  }
  assert.equal(network.mock.callCount(), 0);
  const send = chTransport(isolated);
  await assert.rejects(send(new Request(base+"/api/ops/logs")));
  await assert.rejects(send("https://stardust-agent-compute.vercel.app/internal/direct/ai/health"));
  assert.equal(network.mock.callCount(), 0);
});

test("CH-only operations use the dedicated CH location once with no read failover", async t => {
  const network = t.mock.method(globalThis, "fetch", async () => new Response(null, {status:503}));
  const auth = "Bearer " + "s".repeat(48);
  for (const [method,path] of [["GET","/events?limit=10"],["POST","/ingest"]]) {
    const response = await workbench.fetch(new Request(base+"/api/ops/logs"+path, {method,
      headers: {authorization:auth, cookie:"private=fixture","x-admin-token":"blocked",
                "x-stardust-business":"blocked","x-stardust-edge":"untrusted"},
      body:method==="POST"?"{}":undefined}), isolated);
    assert.equal(response.status, 503);
    const [dest, init] = network.mock.calls.at(-1).arguments;
    assert.equal(dest,chOrigin+"/stardust-workbench/api/ops/logs"+path);
    assert.equal(init.headers.get("x-stardust-edge"), key);
    assert.equal(init.headers.get("authorization"), auth);
    for (const name of ["cookie","x-admin-token","x-stardust-business"]) assert.ok(!init.headers.has(name));
    assert.equal(init.redirect, "manual");
  }
  assert.equal(network.mock.callCount(),2);
  for (const [opts,status] of [[{},403],[{method:"DELETE"},405],
    [{headers:{authorization:auth,origin:"https://other.invalid"}},403]]) {
    assert.equal((await workbench.fetch(new Request(base+"/api/ops/logs",opts),isolated)).status,status);
  }
  assert.equal(network.mock.callCount(),2);
});

test("CH-only application reads and streams never leave CH on outage", async t => {
  const network = t.mock.method(globalThis, "fetch", async () => {throw new Error("unavailable");});
  for (const [method, path] of [["GET","/api/projects"],["POST","/api/projects/1/chat"]]) {
    const response = await workbench.fetch(new Request(base+path,{method,headers}),isolated);
    assert.equal(response.status,502);
  }
  assert.equal(network.mock.callCount(),2);
  for (const call of network.mock.calls) assert.equal(new URL(call.arguments[0]).origin,chOrigin);
});
