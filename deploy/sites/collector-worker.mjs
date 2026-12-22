// A separate, cookie-free Worker. Never import the Studio proxy or its credentials.
const route = /^\/api\/v3\/collector\/[a-f0-9-]{36}\/(pair|heartbeat|preview|upload|apply)$/;
const fail = status => new Response(null, {status, headers: {"cache-control":"no-store"}});
const encoder = new TextEncoder();

async function verifyGateway(base, key, send) {
  const url = new URL(base);
  if (url.origin !== base || url.protocol !== "https:") throw Error("Invalid upstream");
  const nonce = crypto.randomUUID();
  const result = await send(base + "/collector-proof/" + nonce, {
    redirect: "error", signal: AbortSignal.timeout(4500), headers: {"cache-control":"no-store"},
  });
  const proof = result.headers.get("x-vks-proof");
  if (result.status !== 204 || !/^[a-f0-9]{64}$/.test(proof || "")) throw Error("No gateway proof");
  const signature = Uint8Array.from(proof.match(/../g), byte => parseInt(byte, 16));
  if (!await crypto.subtle.verify("HMAC", key, signature, encoder.encode(url.host + "/" + nonce))) {
    throw Error("Untrusted gateway");
  }
  return base;
}

export async function collect(request, env, send = fetch) {
  const url = new URL(request.url);
  const action = route.exec(url.pathname)?.[1];
  if (request.method !== "POST" || !action || url.search) return fail(404);
  const auth = request.headers.get("authorization") || "";
  const format = action === "pair" ? /^Bearer vks_pair_[a-f0-9]{48}$/ : /^Bearer vks_device_[a-f0-9]{64}$/;
  if (request.headers.has("origin")) return fail(403);
  // A persistent httpx client returns Cloudflare's bot-management cookie.
  // Never pass it upstream or allow browser session cookies.
  if ((request.headers.get("cookie") || "").split(";").some(c => c.trim() && !c.trim().startsWith("__cf_bm="))) return fail(400);
  if (!format.test(auth)) return fail(401);
  const size = Number(request.headers.get("content-length"));
  const limit = {pair:2048, heartbeat:1024, upload:128*1024*1024}[action] ?? 12*1024*1024;
  if (!Number.isSafeInteger(size) || size <= 0 || size > limit) return fail(413);
  if (!/^[a-f0-9]{64}$/.test(env.RELAY_KEY || "")) return fail(503);
  try {
    const key = await crypto.subtle.importKey("raw", encoder.encode(env.RELAY_KEY),
      {name:"HMAC", hash:"SHA-256"}, false, ["verify"]);
    // Race only the probes. A lost reply must never replay a write on the other tunnel.
    const base = await Promise.any([env.PRIMARY, env.STANDBY].filter(Boolean)
      .map(host => verifyGateway(host, key, send)));
    const headers = new Headers({authorization:auth});
    for (const name of ["content-type","x-vks-lease","x-vks-digest","idempotency-key"]) {
      if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    }
    const response = await send(base + url.pathname, {
      method:"POST", headers, redirect:"error", body:request.body, duplex:"half",
    });
    if (!response.headers.get("content-type")?.startsWith("application/json")) return fail(502);
    return new Response(response.body, {status:response.status,
      headers:{"content-type":"application/json","cache-control":"no-store","x-content-type-options":"nosniff"}});
  } catch { return fail(503); }
}
export default {fetch(request, env) { return collect(request, env); }};
