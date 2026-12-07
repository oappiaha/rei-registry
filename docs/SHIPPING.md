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


## Public soft launch completed · 2026-12-05
69e53fc source plus the accepted public-detail recovery fix is deployed in `20261205-world-recovery-0019`, schema0019, web slot8022, with health-gated nginx handoff and one mail worker. Prior reviewed World/TV release `20261205-world-tv-0019` is the immediate rollback; an old-app0019 compatibility bridge is staged separately. Fresh pre-upgrade encrypted backup restored exactly36 table fingerprints in a network-isolated disposable PostgreSQL container; an encrypted offsite copy is verified. A subsequent schema0019 backup succeeds. Existing158people/186vessels/8purchases/8ownerships and NFC identity fingerprint were unchanged through selective import. Published one real Director Diaries entry and three real question tapes/33 answers, with67 SHA256-verified media files retained in the local transfer bundle. No campaigns, reminders, announcements or ads were sent or scheduled by this release.

Claude Code independently exercised real public Chrome1440/WebKit390: TV play/skip/back/LIVE, tabs/history/header links/menu, Atlas globe, optional-phone field without submitting, and admin denial. Zero World runtime errors. Root independently checked routes, actual video206 Range and live mobile recovery clicks. Public missing Journal/TV/World entries now return the existing HTML recovery page with404 and noindex, rather than raw JSON;34 focused tests plus local phone recovery-click checks pass. Journal's YouTube embed plays in Chrome; WebKit embeds load but require the external player's second tap, so physical iPhone playback remains a manual check.

Media operations: installed system ffmpeg/ffprobe and enabled one restricted `rei-world-editorial-media` service, inheriting existing protected settings and durable shared media directory. No extra mail/commerce worker, customer accounts or opt-in changes. Codec availability and idle process are verified; a fresh admin upload remains a manual acceptance item. Existing scheduled media backup handles top-level photos only and omits video directories. The67-file initial transfer bundle preserves these33films offsite; extend encrypted video backup/offsite retention and prove restore before relying on subsequent uploads as the sole copy. Do not label the old photo backup as full video coverage.

Storefront is separately deployed from `oappiaha/reibyrei` main01f96be, all31 approved bagsActive and7collections published. Both actual desktop Chrome and mobile WebKit cart→Shopify checkout entry pass with the correct$400Adwoa line, no payment submitted. Current delivery remains popup pickup-only; owner delivery choice is pending. Inventory quantities were preserved rather than replaced from an unreconciled physical worksheet; stock reconciliation remains open. Meta Pixel's prior storefront CSP omission remains an ads-readiness task. Launch campaigns and the Garden15%two-use offer remain subsequent work.


## TV first-load recovery · 2026-12-05
1adb4e3 deployed as20261205-tv-loading-0019/schema0019, activeweb8021. Previous20261205-world-recovery-0019 retained for rollback. Verified source manifest/backend/dependencies/migrations identical; only rei-tv.js and its template cache key changed. No database/media/commerce/provider configuration writes.

Reproduced player failures: a22second first response displayedNO SIGNAL after20seconds without a MediaError; an interrupted on-demand tape request stayed lost until Play. Slow requests now retain LOADING with a short weak-signal hint. Initial network/source failures receive at most two quiet reloads,1.5s/4s apart; permanent failures end honestly and Play retries immediately. Pause/Stop/tape changes cancel automatic work. Removed unbounded10second LIVE retry loop; the next broadcast programme still gets its own attempt. Codec/decode errors remain explicit. A separate whole-document error on the first click was not reproduced; no broad network-availability guarantee is claimed.

Claude verified the candidate in an isolated real-media runtime and added tests/browser/tv-loading.cjs (loopback-only, configurable Playwright). Root independently checked candidate Chrome/WebKit interrupted requests, pause, stop, tape changes, missing files,22second delay and Skip/Back/LIVE.52focused Python editorial/tapes/media tests pass on an isolated database, subsequently dropped. Actual public release checks pass: script byte hashf0e75dd5633afc338e9981c248c3ba5ba272bbbfab5e890fb179beee9e952ab5,4cold storefront→TV visits,6network-fault cases,2transport checks and a22second delayed response that stays LOADING then plays without reload. All33published videos pass Safari two-byte Range requests. Browser emulation; physical iPhone remains a manual check. Healthy one web process/mail/media worker; no customer emails or orders created by testing.

Evidence Registry.local/tv-loading-20261205/ACCEPTANCE.md. Separate reported bag front/back touch state and tape-layout flicker are unverified followups, outside this loading fix.


## TV first-visit guide · 2026-12-05
c0c8375 deployed as20261205-tv-guide-0019/schema0019 on8022; previousTV-loading release retained. New standalone guide script, TVstylesheet and TVtemplate only; source/manifest verify backend/dependencies/migrations unchanged, and rei-tv.js is byte-identical to the accepted loading-recovery release. Three Garden-style native-dialog steps spotlight sound, a real question tape (Skip/Back move between people's answers), and LIVE. Dismissal is remembered once per browser; “how it works” replays it. It preserves playback/selection/sound/history and handles keyboard, reduced motion, blocked storage, empty content, back/forward, menu/fullscreen and an early-dismissal timer race.

Claude Code verified14Chromium and14WebKit cases. Root independently verified12Chrome/WebKit contexts across390/1440 and320→844x390rotation, plus2delayed-video/deep-link/sound-fallback flows.52focused Python tests pass. The final checked-in WebKit browser suite passes14/14 with strict console checks; it skips Playwright screenshot injection because that produces inline-style CSP warnings in WebKit. Separate telemetry proved no app violations before screenshots; CSP is unchanged. PublicChrome1440 andWebKit390 pass actual3-step walkthrough, finalcopy, tape→Skip→Back→LIVE playback, replay and reload persistence; public JS/CSS hashes match accepted source.

One healthy web/mail/mediaworker, no restarts. Owned local runtime, disposable databases, media clone, worktree and temporary branch removed; evidence retained at Registry.local/tv-guide-20261205/ACCEPTANCE.md. No customer/provider/mail/commerce mutations. Browser emulation; physical iPhone remains manual. Earlier bag front/back touch state and tape-layout flicker reports remain separate followups.


## Mobile cassette hover correction · 2026-12-05
b820acf deployed as20261205-tv-touch-0019/schema0019 on8021; previousTV-guide release retained. Only TVstylesheet and its cache key changed at runtime. Decorative tape hover transforms now require both hover capability and a fine pointer. Chrome390 touch reproduced a persistent compatibility:hover state with3px lift; the candidate leaves the tape at rest even while that hover state persists. WebKit emulation did not reproduce a painted flicker; no physicaliPhone claim. Bottomnav remained anchored in tested flows; no speculative nav/player rewrite.

Six isolated Chrome/WebKit320/390touch and1440mouse cases pass: actual tap, playback, Skip/Back/LIVE, horizontal scroll, Atlas→Back, unchanged desktop lift/mouseleave and zero browser errors.52focused Python tests pass. Four public Chrome/WebKit390/1440 contexts pass the same central flows; normalized public CSS/JS hashes match accepted source. Player loading-recovery and tutorial scripts are byte-identical to previous release. Source manifest confirms backend/schema/dependencies unchanged; healthy one web/mail/media worker. No customer/commerce/messaging mutations. Evidence Registry.local/mobile-visual-20261205/flicker.


## TV doorway copy · 2026-12-05
Deployed a405b0e as `20261205-world-tv-copy-0019`, schema0019, web8022. The World doorway now says “rei TV”; removed the broadcast/channel-count caption and its unused count formatter. Tune in and the live status remain. Only world.js and its template cache key changed in the verified runtime manifest. Chrome1440 and WebKit390 render the candidate and live copy correctly and follow Tune in into the working TV player without page errors. Syntax/bundle checks pass; no new tests for this copy edit. Backend, playback, schema, dependencies and data unchanged. Evidence: Registry `.local/tv-copy-20261205/`.

## Signup country-code selector · 2026-12-06
Deployed backend fe20b67 and UI bf0de3f as `20261206-phone-country-0019`, schema0019, web8021 through the two-slot health gate; previous `20261205-world-tv-copy-0019` retained. Signup now offers a native country-code selector (US +1 by default, 245 regions) beside the optional national-number field. Server normalization uses the existing phonenumbers dependency. Full international pastes and legacy explicit-prefix submissions remain supported. Invalid submissions preserve name, email, number, country and unchecked marketing choice. Removed the obsolete country-code typing hint; no new captions or scripts.

Claude Code implemented the three scoped UI files and passed 179 Chrome/176 WebKit assertions at 320/390/1440px. Root independently exercised six local browser contexts, two actual national-number browser submissions with pending E164 readback, and actual HTTP signup→email-proof→stored phone in isolated databases. No profile exists before email proof. All81 phone/identity/privacy tests and Ruff checks pass. Public six-context Chrome/WebKit smoke verifies country selection, optional input, invalid-number preservation and no overflow; public CSS bytes match accepted source. WebKit's native-select CSP diagnostic also reproduces on a CSS-free fixture; CSP remains unchanged. Browser emulation, not a physical iPhone.

Verified260-file release changes only six runtime files; no schema/dependency, existing profile, consent, Shopify or media changes. One healthy web/mail/media worker, zero restarts; readiness0019/live. Test mail stayed local; public tests submitted only malformed numbers rejected before email/account work. Evidence: Registry `.local/phone-country-20261206/`.
