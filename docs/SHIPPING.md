# Review and delivery

This branch contains the reviewed World/Journal/TV application source. It does not deploy automatically. Keep production customer data, credentials, uploaded originals and operational logs outside GitHub.

Use Python3.12/PostgreSQL; `uv sync --dev`; local `.env` from `.env.example`, with a fresh random secret and a dedicated database. `uv run alembic upgrade head`, then `uv run uvicorn app.main:app --reload`. Before `uv run pytest`, point TEST_DATABASE_URL at an isolated disposable test database. Never use production. ffmpeg and ffprobe are required for original video preparation.

Root and every worker must own an isolated checkout/runtime/database when writing concurrently. Build behavior-changing work through the actual running UI/API before accepting it. Preserve existing purchases, NFC mappings, account preferences and editorial media. Do not sweep unknown changes into commits.

## Current review
World has an empty state. Journal includes the reviewed Director Diaries packet, which can be imported with scripts/import_journal.py. TV retains the real question-tape flow with a green VCR question, compact counter and disabled teletext/index. Shared header and motion are retained across World/Journal/TV/Atlas/You, including reduced-motion and WebKit fallback. One real diary, three real question tapes/33 answers were verified in a separate isolated review environment; interview media and private database are intentionally not in this repository.

Before a production release, review migrations0016–0018, durable media transfer, backups, rollback and actual deployed service configuration. No production deployment was performed by this GitHub handoff. Homepage work is in the separate storefront repo on review/website-launch-20261205; its Oxygen workflows are restricted to main.


## Journal and optional phone review · 2026-12-05
Dedicated Journal renderer and click-to-play video, shared allowlisted embeds, preserved galleries, full-width article headings. Optional international signup phone with inline validation, pending→email-proven-account persistence and erasure cleanup; no SMS permission inferred. Migration0019 and updated lock required before rollout.126 backend tests,77 independent Chrome/WebKit browser checks plus Claude UI checks pass; real video frames and local confirmation readback verified. Production unchanged; review branch only.
