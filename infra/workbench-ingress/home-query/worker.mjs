// The exact "/" Worker route does not match "/?pilot=1". Keep the address
// in the browser, but request the same public HTML without the query string.
const home = "https://agent.stardust.website/";

export function handle(request, env, originFetch = fetch) {
  const url = new URL(request.url);
  if (url.origin + url.pathname !== home || !["GET", "HEAD"].includes(request.method)) {
    return originFetch(request);
  }
  const headers = new Headers();
  for (const name of ["accept", "origin"]) {
    if (request.headers.has(name)) headers.set(name, request.headers.get(name));
  }
  return env.WORKBENCH.fetch(new Request(home, { method: request.method, headers }));
}

export default { fetch(request, env) { return handle(request, env); } };
