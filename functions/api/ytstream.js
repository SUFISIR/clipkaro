// Cloudflare Pages Function: GET /api/ytstream?id=<11-char yt id>&itag=<n>
// Proxies a single YouTube adaptive stream (via a public Invidious instance's
// format list) with Range support. Render/WARP egress IPs are bot-walled by
// googlevideo (403); Cloudflare edge egress is a different network, so the
// backend downloads DASH segments through here. Only fixed instance + strict
// id/itag validation — no arbitrary URL fetch (no SSRF surface).
const INSTANCE = "https://yt.chocolatemoo53.com";

export async function onRequestGet({ request }) {
  const u = new URL(request.url);
  const id = u.searchParams.get("id") || "";
  const itag = u.searchParams.get("itag") || "";
  if (!/^[A-Za-z0-9_-]{11}$/.test(id) || !/^\d{1,4}$/.test(itag)) {
    return new Response(JSON.stringify({ error: "bad id/itag" }), { status: 400 });
  }
  const api = await fetch(`${INSTANCE}/api/v1/videos/${id}?fields=adaptiveFormats`, {
    headers: { "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", "accept": "application/json" },
  });
  if (!api.ok) return new Response(JSON.stringify({ error: "instance " + api.status }), { status: 502 });
  const info = await api.json();
  const fmt = (info.adaptiveFormats || []).find((f) => String(f.itag) === itag && f.url);
  if (!fmt) return new Response(JSON.stringify({ error: "itag not found" }), { status: 404 });
  const host = new URL(fmt.url).hostname;
  if (!host.endsWith(".googlevideo.com")) {
    return new Response(JSON.stringify({ error: "unexpected host" }), { status: 502 });
  }
  const range = request.headers.get("range");
  const upstream = await fetch(fmt.url, {
    headers: {
      "user-agent": "Mozilla/5.0",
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
