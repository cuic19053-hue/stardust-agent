import {chOrigin, chTransport} from "../ch-ingress/edge.mjs";
const INGRESS = "https://agent.stardust.website";
const UPSTREAM = chOrigin;
const PREFIX = "/stardust-business/v1/";
const MAX_BYTES = 16 * 1024 * 1024;
const ROUTES = new Set([
  "session", "auth/exchange", "accounts/balance",
  ...["consume-trial", "refund-trial", "reserve", "settle", "refund", "switch"].map(op => "accounts/meter/" + op),
  ...["create", "list", "get", "update", "amend", "delete"].map(op => "projects/" + op),
  ...["list", "find", "get", "cancel", "submit", "result", "apply"].map(op => "tasks/" + op),
  ...["claim", "heartbeat", "checkpoint", "finish", "context", "byok", "interaction",
      "reserve", "settle", "refund", "switch"].map(op => "worker/" + op),
]);
const DIRECT_ROUTES = new Set([...ROUTES,
  ...["material-answer", "messages", "token-usage", "interaction", "receipt"].map(op => "engine/" + op),
  ...["list", "get", "submit"].map(op => "engine/reviews/" + op),
  ...["recent", "detail", "resolve", "lookup", "open", "open_v2", "begin", "record", "complete", "suspend"]
    .map(op => "engine/journal/" + op),
]);
const JSON_TYPE = /^application\/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?$/i;
const SAFE_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "private, no-store",
  "X-Content-Type-Options": "nosniff",
};

function error(status) {
  return new Response('{"detail":"Relay request failed"}', { status, headers: SAFE_HEADERS });
}

class InvalidBody extends Error {
  constructor(status) {
    super();
    this.status = status;
  }
}

// Count actual bytes, including requests without Content-Length. Send nothing
// upstream until the whole JSON object has passed validation.
async function readBody(request) {
  const size = request.headers.get("Content-Length");
  if (size !== null && !/^[0-9]+$/.test(size)) throw new InvalidBody(400);
  const declared = size === null ? null : Number(size);
  if (declared !== null && declared > MAX_BYTES) throw new InvalidBody(413);
  if (declared === 0 || !request.body) throw new InvalidBody(400);

  const reader = request.body.getReader();
  let bytes = new Uint8Array(0);
  let used = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const next = used + value.byteLength;
      if (next > MAX_BYTES) throw new InvalidBody(413);
      if (declared !== null && next > declared) throw new InvalidBody(400);
      if (next > bytes.length) {
        const capacity = Math.min(declared ?? MAX_BYTES, Math.max(next, 4096, bytes.length * 2));
        const larger = new Uint8Array(capacity);
        larger.set(bytes.subarray(0, used));
        bytes = larger;
      }
      bytes.set(value, used);
      used = next;
    }
  } catch (err) {
    void reader.cancel().catch(() => {});
    throw err;
  } finally {
    reader.releaseLock();
  }
  if (!used || (declared !== null && declared !== used)) throw new InvalidBody(400);
  const body = bytes.subarray(0, used);
  const data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body));
  if (data === null || typeof data !== "object" || Array.isArray(data)) throw new InvalidBody(400);
  return body;
}

export function relay(request, send = fetch) {
  return businessCommand(request, send, INGRESS, PREFIX, ROUTES);
}

export function directRelay(request, send = fetch) {
  return businessCommand(request, send, "https://compute.stardust.website", "/stardust-direct-service/v1/", DIRECT_ROUTES);
}

async function businessCommand(request, send, ingress, prefix, routes) {
  const url = new URL(request.url);
  const route = url.pathname.slice(prefix.length);
  // Equality also excludes userinfo, queries, fragments, and noncanonical paths.
  if (!routes.has(route) || request.url !== ingress + prefix + route) return error(404);
  if (request.method !== "POST") return error(405);
  // Current callers are backend services, including pre-login auth exchange.
  if (request.headers.has("Origin")) return error(403);
  const service = request.headers.get("X-Stardust-Business") ?? "";
  if (!/^[\x21-\x2b\x2d-\x7e]{32,1024}$/.test(service)) return error(403);
  const bearer = request.headers.get("Authorization");
  if (bearer === null ? route !== "auth/exchange" :
      !/^Bearer [A-Za-z0-9._~+/=-]{1,16377}$/i.test(bearer)) return error(401);
  if (!JSON_TYPE.test(request.headers.get("Content-Type") ?? "") ||
      request.headers.has("Content-Encoding")) return error(415);
  let body;
  try {
    body = await readBody(request);
  } catch (err) {
    return error(err instanceof InvalidBody ? err.status : 400);
  }
  const headers = new Headers({ "Content-Type": "application/json", "X-Stardust-Business": service });
  if (bearer !== null) headers.set("Authorization", bearer);
  const destination = UPSTREAM + prefix + route;
  let upstream;
  try {
    upstream = await send(destination, {
      method: "POST", headers, body, redirect: "manual", cache: "no-store",
      signal: AbortSignal.timeout(route === "engine/material-answer" ? 65_000 : 24_000),
    });
  } catch {
    return error(502);
  }
  const { status } = upstream;
  const empty = status === 204 || status === 205;
  if ((upstream.url && upstream.url !== destination) || upstream.redirected ||
      status < 200 || (status >= 300 && status < 400) ||
      (!empty && !JSON_TYPE.test(upstream.headers.get("Content-Type") ?? ""))) {
    void upstream.body?.cancel().catch(() => {});
    return error(502);
  }
  return new Response(empty ? null : upstream.body, { status, headers: SAFE_HEADERS });
}

export default { fetch(request, env) { return relay(request, chTransport(env)); } };
