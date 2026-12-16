import test from "node:test";
import assert from "node:assert/strict";
import {chOrigin, chTransport} from "./edge.mjs";
import workbench from "../workbench-ingress/worker.mjs";
import relay from "../cloud-business-edge/worker.mjs";
const base = "https://agent.stardust.website";
const key = "1".repeat(64);
const env = {CH_GATEWAY_KEY:key};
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
