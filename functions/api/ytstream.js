// Cloudflare Pages Function: POST /api/ytstream {url} with Range header.
// Proxies one signed googlevideo stream URL (obtained by the backend from a
// public Invidious instance) with Range support. Render/WARP egress IPs are
// bot-walled by googlevideo (403); Cloudflare edge egress is a different
// network, so the backend downloads DASH segments through here.
// SSRF surface is constrained: https only, host must end .googlevideo.com,
// no credentials, no non-standard port. Signed URLs expire on their own.
export async function onRequestPost({ request }) {
  let body;
  try { body = await request.json(); } catch { return json({ error: "bad json" }, 400); }
  let target;
  try { target = new URL(String(body.url || "")); } catch { return json({ error: "bad url" }, 400); }
  if (target.protocol !== "https:" || !target.hostname.endsWith(".googlevideo.com")
      || target.username || target.password || (target.port && target.port !== "443")) {
    return json({ error: "host not allowed" }, 400);
  }
  const range = request.headers.get("range");
  const upstream = await fetch(target.toString(), {
    headers: {
      "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      ...(range ? { range } : {}),
    },
    redirect: "follow",
  });
  const headers = new Headers();
  for (const h of ["content-type", "content-length", "content-range", "accept-ranges"]) {
    const v = upstream.headers.get(h);
    if (v) headers.set(h, v);
  }
  headers.set("cache-control", "no-store");
  return new Response(upstream.body, { status: upstream.status, headers });
}

function json(obj, status) {
  return new Response(JSON.stringify(obj), {
    status, headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}
