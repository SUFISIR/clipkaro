# ClipKaro Render + Cloudflare R2

Cloudflare Pages continues serving the static website. Render runs FastAPI, yt-dlp and FFmpeg. The shared output listing path uploads generated `out-*` files to a private R2 bucket when R2 is configured. Otherwise, the existing local file route remains available for development.

## Configure Cloudflare R2
1. Private R2 bucket `clipkaro-outputs` already created (15 Dec 2026, WNAM, Standard). Do not enable public access.
2. Create bucket-scoped API credentials with Object Read & Write.
3. Add these variables to the Render backend service:
   - `R2_ACCOUNT_ID`
   - `R2_ACCESS_KEY_ID`
   - `R2_SECRET_ACCESS_KEY`
   - `R2_BUCKET_NAME` = `clipkaro-outputs`
   - optional `R2_ENDPOINT_URL` (defaults to the account S3 endpoint)
   - optional `R2_PRESIGNED_URL_EXPIRY` (default 3600 seconds)
4. Keep credentials only in Render environment settings, never in Pages/frontend variables.

Keep the bucket private. Configure an R2 lifecycle rule for the `jobs/` prefix to expire generated files according to your retention policy. Presigned links expire; users need a new job for a fresh link.

## Admin diagnostics
Set `CLIPKARO_ADMIN_TOKEN` in Render to a long random secret. Call `GET /admin/diagnostics` with `Authorization: Bearer <token>`.

The report is a recent, process-local event snapshot, not durable historical storage.

## Hosting limits still apply
R2 protects completed output files after upload. It does not make in-progress jobs or the current in-memory job registry survive Render restarts. Job registry is persisted to `jobs.json` under the job root: completed/failed jobs survive a process restart (running jobs are marked interrupted). On Render Free the disk itself is ephemeral, so this does not survive instance replacement — R2 protects the output files, and a managed DB/queue would be needed for full durability. Render Free can still sleep and has limited processing resources. Consider a paid Render instance for production workloads.

## Shorts timing
For explicit start/end selections, the backend reads source duration before requesting the section and clamps the requested end to the source duration when metadata is available. If metadata is unavailable, the existing fallback remains.

## Verification
Run `pytest -q`. Real R2 reachability must be verified on Render after adding credentials. Do not treat a successful local/mock test as proof that the production bucket is configured.
