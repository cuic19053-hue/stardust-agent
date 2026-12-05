// Route only the public Spring workbench. Uploads and the service-to-service
// relay have their own Cloudflare routes. Legacy lease callbacks finish on Vercel.
const workbench = "https://agent.stardust.website";
const upstream = "https://moblm.com/stardust-workbench";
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
export async function serve(request, send = fetch) {
  const url = new URL(request.url);
  if (url.origin !== workbench) return failure(404);
  const path = url.pathname;
  if (path === "/api/ops/logs" || path.startsWith("/api/ops/logs/")) {
    // The existing operations console verifies its operator capability on Vercel.
    return send(request);
  }
  if (path.startsWith("/api/material/internal/")) {
    if (request.method !== "POST" || !/^\/api\/material\/internal\/(model|image|settle|business-switch)$/.test(path)) return failure(404);
    return send(request);
  }
  if (!(path === "/" || path === "/student-intake" || /^\/(?:static|api|auth\/v1|student-intake)\//.test(path))) return failure(404);
  if (!["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"].includes(request.method)) return failure(405);
  const origin = request.headers.get("Origin");
  if (origin && origin !== workbench) return failure(403);
  const headers = new Headers();
  for (const name of requestHeaders) {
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
  for (const name of ["set-cookie", "location", "refresh", "access-control-allow-origin",
       "access-control-allow-credentials"]) outgoing.delete(name);
  outgoing.set("Cache-Control", path.startsWith("/static/") ? "no-cache" : "private, no-store");
  return new Response(response.body, { status: response.status, headers: outgoing });
}
export default { fetch(request) { return serve(request); } };
