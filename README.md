# Rei Registry / The World

Review source for Registry, Atlas, World, Journal and Rei TV. This repository contains no customer records, credentials, private local databases, original videos or private operating notes. app/data/cities.sqlite is the public GeoNames place index with attribution alongside it.

## Local setup
Use Python3.12 and PostgreSQL. Install with `uv sync --dev`, copy `.env.example` to `.env` and set a fresh local secret and disposable database. Run `uv run alembic upgrade head` and `uv run uvicorn app.main:app --reload`. Set TEST_DATABASE_URL to a separate disposable test database before pytest; never use production. Uploaded media requires ffmpeg/ffprobe. Original interview media is deliberately outside GitHub.

## Journal
Verified admins can add/edit stories in Content. Check **Journal only** to keep an entry out of The World, and optionally use the YouTube/Vimeo link field. Publishing remains explicit. Existing Director Diaries packet: `content/journal/director-diaries.json`, from the published Shopify article and existing YouTube video. Dry-run with `uv run python -m scripts.import_journal content/journal/director-diaries.json`; add `--apply --publish` only for the intended database. Replays preserve owner edits.

## Review state
The World is intentionally empty. Ten fake preview film/room/sighting records were removed from the isolated review database; three actual Garden tapes and33 answers are retained separately. TV index is disabled via tv_index=false in the template; tapes/playback/fullscreen remain available. World/Journal/TV/Atlas/You share motion and reduced-motion behavior. This branch is source review, not production deployment. Migrations0016–0018 require the separately reviewed media/backup/release plan before production.

Storefront/homepage work: https://github.com/oappiaha/reibyrei/tree/review/website-launch-20261205 .
