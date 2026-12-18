// Only a pinned CH origin receives the per-deployment secret. Service calls
// and any potentially mutating operation have exactly one upstream attempt.
export const chOrigin = "https://ch-origin.stardust.website";
const workbench = chOrigin + "/stardust-workbench/";
const unavailable = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530]);

export function chTransport(env, network = fetch) {
  return async (destination, init) => {
    // Vercel callbacks (Request objects) and the private inference endpoint
    // must never acquire an origin credential.
    if (typeof destination !== "string" || !destination.startsWith(chOrigin + "/")) {
      if (env?.STARDUST_CH_ONLY === "1") throw new Error("CH-only destination required");
      return network(destination, init);
    }
    const url = new URL(destination);
    if (url.origin !== chOrigin || !/^\/(stardust-workbench\/|stardust-(?:direct-service|business)\/v1\/)/.test(url.pathname))
      throw new Error("unrecognized destination");
    const key = env?.CH_GATEWAY_KEY;
    if (typeof key !== "string" || !/^[0-9a-f]{64}$/.test(key))
      throw new Error("missing gateway binding");
    const safe = env.STARDUST_CH_ONLY !== "1" && destination.startsWith(workbench) &&
      ["GET", "HEAD"].includes(init.method) && !init.body;
    const headers = new Headers(init.headers);
    headers.set("X-Stardust-Edge", key);
    let result;
    try {
      result = await network(destination, {...init, headers, redirect:"manual"});
    } catch (error) {
      if (!safe) throw error;
    }
    if (result && (!safe || !unavailable.has(result.status))) return result;
    // Emergency read-only fallback through the existing failover gateway.
    // Reconstruct headers from the original, allowlisted request.
    void result?.body?.cancel().catch(() => {});
    const backupHeaders = new Headers(init.headers);
    backupHeaders.delete("X-Stardust-Edge");
    return network("https://moblm.com" + url.pathname + url.search,
      {...init, headers:backupHeaders, redirect:"manual"});
  };
}
