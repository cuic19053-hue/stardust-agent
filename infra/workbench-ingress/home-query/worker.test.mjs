import test from "node:test";
import assert from "node:assert/strict";
import {handle} from "./worker.mjs";

const base = "https://agent.stardust.website";
const unused = () => { throw new Error("unexpected destination"); };

test("GET and HEAD on a shared home link request only the public workbench document", async () => {
  for (const method of ["GET", "HEAD"]) {
    const request = new Request(base + "/?pilot=1&code=fixture", {
      method, headers: { cookie: "fixture", authorization: "Bearer fixture", origin: base, accept: "text/html" }
    });
    const response = await handle(request, { WORKBENCH: { fetch: req => {
      assert.equal(req.url, base + "/");
      assert.equal(req.method, method);
      assert.deepEqual(Object.fromEntries(req.headers), {accept: "text/html", origin: base});
      return new Response(null, { status: 200, headers: {"X-Stardust-Route": "primary"} });
    } } }, unused);
    assert.equal(response.headers.get("X-Stardust-Route"), "primary");
    assert.equal(request.url, base + "/?pilot=1&code=fixture");
  }
});

test("non-home routes, other origins and writes keep their original request", async () => {
  for (const url of [base + "/api/ping", base + "/uploads/resumable", base + "/types?a=1",
    base + "/static/app.js?v=a", "https://other.invalid/?pilot=1", base + "/?x=1"]) {
    const req = new Request(url, url.endsWith("?x=1") ? {method: "POST", body: "fixture"} : {});
    const reply = await handle(req, {WORKBENCH:{fetch: unused}}, input => {
      assert.equal(input, req);
      return new Response(null, {status: 405});
    });
    assert.equal(reply.status, 405);
  }
});
