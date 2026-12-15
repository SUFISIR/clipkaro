# Permanent short links (Cloudflare KV)

Short links used to live in SQLite on the free Render servers: a restart
erased them, and each of the 4 servers had its own database. They now live in
Workers KV on the Cloudflare account that already hosts clipkaro.pages.dev —
no new account, no cost on the free plan (100,000 reads/day, 1,000
writes/day, 1 GB). New links look like `clipkaro.pages.dev/s/xxxxxx` and are
permanent.

## How it is wired

- `functions/api/shorten.js` — `POST /api/shorten` `{url}` -> `{code, url}`.
  Validation mirrors `api/main.py` (http/https only, no credential URLs, no
  private/local/reserved addresses, no non-web ports, no
  .exe/.apk/.scr/.bat/.msi). Same URL returns the same code (dedupe index
  `u:<sha256>` -> code, so a new link costs 2 KV writes, repeats cost 0).
- `functions/s/[code].js` — `GET`/`HEAD /s/<code>` -> 302, friendly 404.
- `site/index.html` `shortenUrl()` tries same-origin `/api/shorten` first.
  A 400 is shown to the user (no fallback). Storage/network failure
  (503/5xx/timeout — e.g. KV not bound yet, or the daily write quota is
  exhausted) falls back to the old Render `/shorten` flow, so the tool
  never dead-ends.
- `functions/` sits at the **repo root**, not in `site/`: the Pages project
  has root directory = repo root and build output = `site`, and Pages
  discovers `functions/` relative to the root directory.

Old Render short links are not migrated; they keep working only until that
server restarts. New links are permanent.

## One-time setup (before/at deploy)

Nothing in the repo can create the namespace or the binding — that is
account state. Either route works:

Dashboard: Workers & Pages -> KV -> Create namespace `clipkaro-shortlinks`;
then Pages project `clipkaro` -> Settings -> Functions -> KV namespace
bindings -> add `SHORTLINKS` = `clipkaro-shortlinks` for **Production**
(and Preview if preview deployments are ever enabled — currently off).
Redeploy Pages so the binding attaches.

API (what Muse's Cloudflare connector can do after user approval):
`POST /accounts/{id}/storage/kv/namespaces` `{"title":"clipkaro-shortlinks"}`,
then `PATCH /accounts/{id}/pages/projects/clipkaro` setting
`deployment_configs.production.kv_namespaces.SHORTLINKS.namespace_id`
(and `.preview.` likewise), then trigger a production deployment.

Do **not** commit a `wrangler.toml` with a placeholder namespace id: for
Git-connected Pages projects the file in the root directory overrides
dashboard settings and a wrong id breaks deploys. If one is added later it
must carry the real id plus `pages_build_output_dir = "site"`.

Recommended abuse guard: a WAF rate-limiting rule on
`POST /api/shorten` (free plan includes one rule), e.g. 20 requests/minute
per IP. Without it a bot can burn the 1,000 writes/day quota (existing
links keep working; creation falls back to Render until 00:00 UTC).

## Caveats

- KV is eventually consistent: a brand-new link can take up to ~60 seconds
  to open from every location (usually much faster). The 404 page says so.
- Free cap = 1,000 writes/day = ~500 brand-new links/day with the dedupe
  index (repeats are free). Beyond that, creation falls back to Render
  until 00:00 UTC; existing links keep working (100,000 reads/day).
- Edge validation cannot resolve DNS, so a public hostname pointing at a
  private address is not detectable here. Acceptable for a redirect store
  (no server-side fetch), unlike the Render SSRF guard.
- Collision check is get-then-put (KV has no compare-and-swap); with
  62^6 codes a concurrent overwrite is negligible.

## Local test

```
node tests/test_shortlinks.mjs
npx wrangler pages dev site --kv SHORTLINKS   # local KV, functions from repo root
```
