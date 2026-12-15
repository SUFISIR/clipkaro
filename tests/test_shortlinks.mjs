// Permanent short links (Pages Functions + Workers KV) — run: node tests/test_shortlinks.mjs
import assert from "node:assert/strict";
import { onRequestPost, validateUrl } from "../functions/api/shorten.js";
import { onRequestGet, onRequestHead } from "../functions/s/[code].js";

function fakeKv() {
  const store = new Map();
  return {
    store,
    get: async (k) => store.get(k) ?? null,
    put: async (k, v) => { store.set(k, v); },
  };
}
const post = (env, url, headers = {}) => onRequestPost({
  request: new Request("https://clipkaro.pages.dev/api/shorten", {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify({ url }),
  }),
  env,
});

// --- validation: mirrors api/main.py guard_url() + shorten() ---
for (const bad of [
  "javascript:alert(1)", "ftp://example.com/x", "notaurl", "",
  "https://user:pass@example.com/", "https://example.com:8443/x",
  "http://127.0.0.1/x", "http://10.0.0.5/x", "http://192.168.1.1/x",
  "http://172.16.0.9/x", "http://169.254.1.1/x", "http://100.64.0.1/x",
  "http://0.0.0.0/x", "http://[::1]/x", "http://[fe80::1]/x",
  "http://[fd00::1]/x", "http://[::ffff:127.0.0.1]/x",
  "http://localhost/x", "http://localhost./x", "http://printer.local/x",
  "http://nas.lan/x", "http://intranet/x",
  "https://example.com/setup.exe", "https://example.com/setup.exe?dl=1",
  "https://example.com/app.apk#x", "https://example.com/run.BAT",
  "https://example.com/" + "a".repeat(2100),
]) {
  assert.equal(validateUrl(bad), null, "should reject: " + bad.slice(0, 60));
}
for (const good of [
  "https://example.com/very/long?x=1", "http://example.com:80/x",
  "https://sub.example.co.in/path", "https://8.8.8.8/x",
  "https://example.com/file.exe.html", "https://example.com/?f=setup.exe",
]) {
  assert.ok(validateUrl(good), "should accept: " + good);
}

// --- create + redirect round-trip, dedupe ---
const env = { SHORTLINKS: fakeKv() };
const res = await post(env, "https://example.com/very/long?x=1");
assert.equal(res.status, 200);
const { code } = await res.json();
assert.match(code, /^[A-Za-z0-9]{6}$/);

const again = await (await post(env, "https://example.com/very/long?x=1")).json();
assert.equal(again.code, code, "same URL must return the same code");
assert.equal(env.SHORTLINKS.store.size, 2, "one code key + one dedupe key, no extra writes");

const go = await onRequestGet({ params: { code }, env });
assert.equal(go.status, 302);
assert.equal(go.headers.get("location"), "https://example.com/very/long?x=1");
assert.equal(go.headers.get("cache-control"), "no-store");

const head = await onRequestHead({ params: { code }, env });
assert.equal(head.status, 302);

const missing = await onRequestGet({ params: { code: "zzzzzz" }, env });
assert.equal(missing.status, 404);
assert.match(missing.headers.get("content-type"), /text\/html/);
assert.equal((await onRequestGet({ params: { code: "../etc" }, env })).status, 404);

// --- failure modes the frontend relies on ---
assert.equal((await post({}, "https://example.com/")).status, 503, "no binding -> 503 (fallback)");
assert.equal((await post(env, "https://example.com/setup.exe")).status, 400, "invalid -> 400 (no fallback)");
assert.equal(
  (await post(env, "https://example.com/", { origin: "https://evil.example" })).status,
  403, "cross-site browser post rejected");
assert.equal(
  (await post(env, "https://example.com/ok", { origin: "https://clipkaro.pages.dev" })).status,
  200, "same-origin post accepted");

const quotaEnv = { SHORTLINKS: {
  get: async () => null,
  put: async () => { throw new Error("KV put() limit exceeded for the day"); },
} };
assert.equal((await post(quotaEnv, "https://example.com/new")).status, 503,
  "KV quota failure -> 503 (frontend falls back to Render)");

const brokenKv = { SHORTLINKS: { get: async () => { throw new Error("boom"); } } };
assert.equal((await onRequestGet({ params: { code }, env: brokenKv })).status, 503);

console.log("ALL PASS — shortlinks: validation, round-trip, dedupe, 400/403/404/503 paths");
