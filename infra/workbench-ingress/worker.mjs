import {chOrigin, chTransport} from "../ch-ingress/edge.mjs";
import {directRelay} from "../cloud-business-edge/worker.mjs";
// Route only the public Spring workbench. Uploads and the service-to-service
// relay have their own Cloudflare routes. Legacy lease callbacks finish on Vercel.
const workbench = "https://agent.stardust.website";
const upstream = chOrigin + "/stardust-workbench";
const requestHeaders = [
  "accept", "authorization", "content-type", "range", "if-none-match", "if-modified-since",
  "x-upsert", "x-expected-leader-photo", "x-private-rag-project", "x-private-rag-consent",
  "x-admin-token", "x-review-ops-token", "x-review-timestamp", "x-review-signature",
  "x-billing-probe-token", "x-billing-scheduler-mode", "x-billing-scheduler-timestamp",
  "x-billing-scheduler-signature", "x-sub2-payment-signature",
];
function failure(status) {
  return new Response(null, { status, headers: { "Cache-Control": "no-store" } });
}
async function privateEngine(request, url, send) {
  if (request.headers.has("origin") || !["GET", "POST"].includes(request.method)) return failure(403);
  const job = /^\/api\/material\/internal\/(model|image|settle)$/.test(url.pathname);
  const internal = /^\/internal\/direct\/[a-z0-9-]+(?:\/[a-z0-9_-]+)*$/.test(url.pathname);
  if (!job && !internal) return failure(404);
  if (job ? request.method !== "POST" || !request.headers.has("authorization")
          : !request.headers.has("x-stardust-engine")) return failure(403);
  const headers = new Headers();
  for (const name of [...requestHeaders, "x-stardust-engine", "x-stardust-local-material-qa"]) {
    if (request.headers.has(name)) headers.set(name, request.headers.get(name));
  }
  try {
    const result = await send("https://stardust-agent-compute.vercel.app" + url.pathname + url.search, {
      method: request.method, headers, body: request.body, redirect: "manual", cache: "no-store",
    });
    if (result.status >= 300 && result.status < 400) return failure(502);
    const outgoing = new Headers({"Cache-Control": "private, no-store"});
    if (result.headers.has("content-type")) outgoing.set("content-type", result.headers.get("content-type"));
    return new Response(result.body, {status: result.status, headers: outgoing});
  } catch { return failure(502); }
}
export async function serve(request, send = fetch, chOnly = false) {
  const url = new URL(request.url);
  if (url.origin === "https://compute.stardust.website") {
    if (chOnly) return failure(404);
    if (url.pathname.startsWith("/stardust-direct-service/v1/")) return directRelay(request, send);
    return privateEngine(request, url, send);
  }
  if (url.origin !== workbench) return failure(404);
  const path = url.pathname;
  const ops = path === "/api/ops/logs" || path.startsWith("/api/ops/logs/");
  if (ops) {
    if (!chOnly) return send(request);
    if (!["GET", "POST"].includes(request.method)) return failure(405);
    if (!/^Bearer [^\s]{32,256}$/i.test(request.headers.get("authorization") || "")) return failure(403);
  }
  if (path.startsWith("/api/material/internal/")) {
    if (chOnly) return failure(404);
    if (request.method !== "POST" || !/^\/api\/material\/internal\/(model|image|settle|business-switch)$/.test(path)) return failure(404);
    return send(request);
  }
  if (!(path === "/" || path === "/student-intake" || /^\/(?:static|api|auth\/v1|student-intake)\//.test(path))) return failure(404);
  if (!["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"].includes(request.method)) return failure(405);
  const origin = request.headers.get("Origin");
  if (origin && origin !== workbench) return failure(403);
  const headers = new Headers();
  for (const name of ops ? ["accept", "authorization", "content-type"] : requestHeaders) {
    if (request.headers.has(name)) headers.set(name, request.headers.get(name));
  }
  let response;
  try {
    response = await send(upstream + path + url.search, {
      method: request.method, headers, body: request.body, redirect: "manual", cache: "no-store",
    });
  } catch { return failure(502); }
  if (response.status >= 300 && response.status < 400 && response.status !== 304) return failure(502);
  const outgoing = new Headers(response.headers);
  for (const name of ["x-stardust-edge", "set-cookie", "location", "refresh", "access-control-allow-origin",
       "access-control-allow-credentials"]) outgoing.delete(name);
  outgoing.set("Cache-Control", path.startsWith("/static/") ? "no-cache" : "private, no-store");
  return new Response(response.body, { status: response.status, headers: outgoing });
}
export default {
  fetch(request, env) {
    return serve(request, chTransport(env), env?.STARDUST_CH_ONLY === "1");
  },
};
