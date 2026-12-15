// Cloudflare Pages Function: POST /api/shorten  {url} -> {code, url}
// Storage: Workers KV namespace bound as SHORTLINKS (see SHORTLINKS.md).
// Permanent replacement for the Render/SQLite shortener: links survive
// restarts and live on clipkaro.pages.dev/s/<code> instead of a Render host.
// Validation mirrors api/main.py guard_url()/shorten() as closely as an edge
// function can: it cannot resolve DNS, so a public hostname that resolves to
// a private address is not detectable here. That is acceptable for a redirect
// store (the visitor's browser follows the link, no server-side fetch / SSRF),
// but literal private/reserved IPs, local names, non-web ports, credential
// URLs and program-file links are all rejected, same as the backend.
const ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

function isPublicIpv4(parts) {
  const [a, b] = parts;
  if (a === 0 || a === 10 || a === 127) return false; // unspecified/this-net, private, loopback
  if (a === 100 && b >= 64 && b <= 127) return false; // CGNAT 100.64/10
  if (a === 169 && b === 254) return false; // link-local
  if (a === 172 && b >= 16 && b <= 31) return false; // private 172.16/12
  if (a === 192 && (b === 0 || b === 168)) return false; // 192.0.0/24 special, private
  if (a === 192 && b === 0 && parts[2] === 2) return false; // TEST-NET-1 (covered above too)
  if (a === 198 && (b === 18 || b === 19 || b === 51)) return false; // benchmarking, TEST-NET-2
  if (a === 203 && b === 0 && parts[2] === 113) return false; // TEST-NET-3
  if (a >= 224) return false; // multicast + reserved + broadcast
  return true;
}

function isPublicHost(hostname) {
  let h = String(hostname || "").toLowerCase();
  if (h.endsWith(".")) h = h.slice(0, -1);
  if (!h) return false;
  if (h === "localhost" || /\.(localhost|local|internal|home|lan)$/.test(h)) return false;
  if (h.startsWith("[") && h.endsWith("]")) {
    // IPv6 literal (URL keeps the brackets). Reject non-global forms; the
    // IPv4-mapped form is rejected wholesale rather than decoded.
    const ip = h.slice(1, -1);
    if (ip === "::" || ip === "::1" || ip.startsWith("::ffff:")) return false;
    if (/^fe[89ab]/.test(ip)) return false; // fe80::/10 link-local
    if (/^f[cd]/.test(ip)) return false; // fc00::/7 unique-local
    if (ip.startsWith("ff")) return false; // multicast
    if (ip.startsWith("2001:db8")) return false; // documentation
    return ip.includes(":");
  }
  const v4 = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const parts = v4.slice(1).map(Number);
    return parts.every((n) => n <= 255) && isPublicIpv4(parts);
  }
  // Public DNS names need a dot; a bare label is an intranet-style name.
  return h.includes(".");
}

export function validateUrl(raw) {
  const url = String(raw || "").trim();
  if (!url || url.length > 2048) return null;
  let u;
  try { u = new URL(url); } catch { return null; }
  if (u.protocol !== "http:" && u.protocol !== "https:") return null;
  if (u.username || u.password) return null;
  if (u.port && u.port !== "80" && u.port !== "443") return null;
  if (!isPublicHost(u.hostname)) return null;
  let path = u.pathname;
  try { path = decodeURIComponent(path); } catch { /* keep raw path */ }
  if (/\.(exe|apk|scr|bat|msi)$/i.test(path)) return null;
  return url;
}

function makeCode() {
  // Rejection sampling avoids modulo bias over the 62-char alphabet.
  const out = [];
  while (out.length < 6) {
    const bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    for (const b of bytes) {
      if (b < 248 && out.length < 6) out.push(ALPHABET[b % ALPHABET.length]);
    }
  }
  return out.join("");
}

async function dedupeKey(url) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(url));
  return "u:" + [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function onRequestPost({ request, env }) {
  if (!env || !env.SHORTLINKS) {
    // Frontend treats 503 as "fall back to the Render shortener".
    return json({ detail: "Short link storage abhi setup nahi hai." }, 503);
  }
  // Browser cross-site posts are abuse, not a use case; non-browser clients
  // send no Origin and are left to the WAF rate-limit rule (SHORTLINKS.md).
  const origin = request.headers.get("origin");
  if (origin && origin !== new URL(request.url).origin) {
    return json({ detail: "Galat request." }, 403);
  }
  if (Number(request.headers.get("content-length") || 0) > 8192) {
    return json({ detail: "Request bahut badi hai." }, 413);
  }
  let body;
  try { body = await request.json(); } catch { return json({ detail: "Galat request." }, 400); }
  const url = validateUrl(body && body.url);
  if (!url) return json({ detail: "Sahi link daalo (http/https se shuru)." }, 400);

  try {
    // Same URL -> same code, like the Render backend. Costs one extra KV
    // write per new link (2 total), but repeat submissions are read-only
    // and cannot burn the 1,000 writes/day free quota.
    const key = await dedupeKey(url);
    const existing = await env.SHORTLINKS.get(key);
    if (existing && /^[A-Za-z0-9]{6}$/.test(existing)) return json({ code: existing, url });

    for (let i = 0; i < 20; i++) {
      const code = makeCode();
      if (await env.SHORTLINKS.get(code)) continue; // collision, try another
      await env.SHORTLINKS.put(code, url);
      try { await env.SHORTLINKS.put(key, code); } catch { /* link works without dedupe */ }
      return json({ code, url });
    }
    return json({ detail: "Chhota link nahi ban paya, dobara try karo." }, 500);
  } catch {
    // KV quota exhausted / transient failure: 503 so the frontend falls
    // back to Render instead of showing the user a dead end.
    return json({ detail: "Short link storage abhi busy hai." }, 503);
  }
}
