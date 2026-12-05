# Review and delivery

This branch contains the reviewed World/Journal/TV application source. It does not deploy automatically. Keep production customer data, credentials, uploaded originals and operational logs outside GitHub.

Use Python3.12/PostgreSQL; `uv sync --dev`; local `.env` from `.env.example`, with a fresh random secret and a dedicated database. `uv run alembic upgrade head`, then `uv run uvicorn app.main:app --reload`. Before `uv run pytest`, point TEST_DATABASE_URL at an isolated disposable test database. Never use production. ffmpeg and ffprobe are required for original video preparation.

Root and every worker must own an isolated checkout/runtime/database when writing concurrently. Build behavior-changing work through the actual running UI/API before accepting it. Preserve existing purchases, NFC mappings, account preferences and editorial media. Do not sweep unknown changes into commits.

## Current review
World has an empty state. Journal includes the reviewed Director Diaries packet, which can be imported with scripts/import_journal.py. TV retains the real question-tape flow with a green VCR question, compact counter and disabled teletext/index. Shared header and motion are retained across World/Journal/TV/Atlas/You, including reduced-motion and WebKit fallback. One real diary, three real question tapes/33 answers were verified in a separate isolated review environment; interview media and private database are intentionally not in this repository.

Before a production release, review migrations0016–0018, durable media transfer, backups, rollback and actual deployed service configuration. No production deployment was performed by this GitHub handoff. Homepage work is in the separate storefront repo on review/website-launch-20261205; its Oxygen workflows are restricted to main.


## Journal and optional phone review · 2026-12-05
Dedicated Journal renderer and click-to-play video, shared allowlisted embeds, preserved galleries, full-width article headings. Optional international signup phone with inline validation, pending→email-proven-account persistence and erasure cleanup; no SMS permission inferred. Migration 0019 and updated lock required before rollout.126 backend tests,77 independent Chrome/WebKit browser checks plus Claude UI checks pass; real video frames and local confirmation readback verified. Production unchanged; review branch only.


## Mobile flow review · 2026-12-05
At widths below 768px, World/Journal/TV/You share the storefront’s 72px menu–wreath–cart row. Desktop keeps its four ovals; no-JavaScript visitors retain working links. The native modal menu traps focus, closes on navigation/rotation/Back, restores focus and clears scroll locks. Cart is a canonical storefront link with no invented cross-domain count. Shared transition and TV playback code remain unchanged.

Root acceptance: 52 header checks across 320/390/430/640/767/768/844/1440 in Chrome and WebKit; 140 integrated checks across three phone widths, including actual Journal video frames, real TV clips, Skip/Back/LIVE, fullscreen rotation, bottom tabs, signup and Shop/cart return navigation; 18 Atlas touch/zoom/marker checks; authenticated You in both engines; a genuine Chromium back-forward-cache restore. 60 focused Python tests pass. Claude Code separately verified the header/menu. These are browser emulations, not a physical iPhone.

Review branches only; production, customer data, Shopify, payments and messaging unchanged. The private preview blocks writes and uses a read-only catalog/cart fixture; real checkout is outside this UI acceptance. Migration 0019 remains required for the earlier optional phone change before production rollout.


## World empty state · 2026-12-05
The World heading is centered below 768px. Its empty state shows the existing wreath in a slow CSS turn above rei TV and Atlas links; reduced motion stops the turn. Both destinations remain available without JavaScript. Journal and populated World presentation stay unchanged, as do the shared header, tabs and transitions.

Claude Code verified 47 focused browser checks. Root independently verified 78 Chrome/WebKit checks at 320/390/430/768/1440px, actual destination taps and Back, keyboard activation, reduced motion, no-JS navigation, Journal video preservation and browser-injected empty/populated negative cases. Fifteen focused Python tests pass. Production and all customer/provider data remain unchanged; review branch only. The private preview now supports its World entry directly.


## Missing-record recovery · 2026-12-05
Missing records now use the shared storefront header, a compact centered message and 48px recovery buttons. The World is always available; signed-in visitors can open Your Rei’s and signed-out visitors return to the shop. Valid NFC and colorway pages are unchanged.

Claude Code checked 112 browser cases; root independently checked 76 Chrome/WebKit cases at 320/390/1440px, including actual World/shop/You recovery and Back, keyboard, reduced motion, no-JS links and the private preview write barriers. Six focused record tests pass. A pre-existing test fixture mismatch was corrected by explicitly giving the sample bag AW26 before checking its permanent Season 1 label; privacy assertions remain intact. Production unchanged; review branch only.


## Centered Journal portrait films · 2026-12-05
Portrait Journal entries now use full-width title → centered video → centered short copy and Read link at every width. Landscape films, galleries and text-only articles retain their layouts. Only scoped CSS and its stylesheet cache key changed.

Claude Code implemented and checked the UI in an isolated worktree/runtime. An independent verifier exercised Chrome/WebKit at 320/390/1440px, actual Read/detail/Back navigation and landscape/text/gallery variants. Root confirmed exact centering, text order, no overflow and the correct player through the retained private preview on phone and desktop. Chrome video frames advance after Play; WebKit opens the embedded player but requires a second tap on YouTube Play before frames advance. That player behavior is outside this CSS change and remains a known limitation. Production unchanged; review branch only.


## Public release preparation · 2026-12-05
User authorized a public soft launch for manual review; no announcement or campaigns. Correct the application readiness revision to 0019, matching the migration head. Rehearsed 0015→0019 with synthetic records and an old-app compatibility bridge retaining schema 0019 on rollback. Root independently restored the fresh encrypted production backup into a disposable, network-isolated PostgreSQL container: all 36 table fingerprints match. Deploy through the installed two-slot health gate using pre-staged releases; the archive mode intentionally rejects dependency/schema changes. New dependencies are installed from the frozen lock in a separate venv; secrets stay on the host. Selectively transfer only the approved Director Diaries entry, three question tapes/33 answers and their verified media, with attribution to an existing verified administrator. Preserve all customer, mail, purchase, NFC and preference records.
