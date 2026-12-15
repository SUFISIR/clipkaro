// Cloudflare Pages Function: GET /s/<code> -> 302 to the stored URL.
// KV is eventually consistent: a brand-new code can take up to ~60s to
// resolve from every location (usually much faster).
function notFound() {
  return new Response(
    "<!doctype html><html lang=\"hi\"><meta charset=\"utf-8\">" +
    "<title>Link nahi mila — Kaam Ke Tools</title>" +
    "<body style=\"font-family:system-ui,sans-serif;text-align:center;padding:48px 16px\">" +
    "<h1>Ye chhota link nahi mila</h1>" +
    "<p>Link galat ho sakta hai, ya abhi-abhi bana hai toh 1 minute baad phir try karo.</p>" +
    "<p><a href=\"/\">Kaam Ke Tools par wapas</a></p>",
    {
      status: 404,
      headers: {
        "content-type": "text/html; charset=utf-8",
        "cache-control": "no-store",
        "x-content-type-options": "nosniff",
      },
    },
  );
}

export async function onRequestGet({ params, env }) {
  const code = String((params && params.code) || "");
  if (!/^[A-Za-z0-9]{6}$/.test(code) || !env || !env.SHORTLINKS) return notFound();
  let url;
  try {
    url = await env.SHORTLINKS.get(code);
  } catch {
    return new Response("Thodi der baad phir try karo.", {
      status: 503,
      headers: { "cache-control": "no-store", "retry-after": "30" },
    });
  }
  if (!url || !/^https?:\/\//i.test(url)) return notFound();
  return new Response(null, {
    status: 302,
    headers: {
      location: url,
      "cache-control": "no-store",
      "referrer-policy": "no-referrer",
      "x-content-type-options": "nosniff",
    },
  });
}

// Link-preview crawlers and uptime checks often HEAD first.
export const onRequestHead = onRequestGet;
