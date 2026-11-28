# Trustik v0.6 (2026-11-28)

Built from the newest working copy, which was `Trustik-v0.4/` (uncommitted, 27 Nov 11:35).
`Trustik-v0.5/` had an older backend: it lacked the Serper key fallback and the Khabeer provider.
Both folders had the same extension. Neither old folder was changed.

## Why badges were not appearing

1. **Serper keys 1 and 2 are out of credits.** On 28 Nov, `/account` reported balances of -7 and -8; key 3 had 798.
   Extension sessions on 25–26 Nov ran before the key fallback existed, so every web search failed with
   `serper_http_400` ("Not enough credits"). With no evidence, the result was "unverified" and no badge.
   The current code skips a spent key and uses key 3. Top up keys 1 and 2 or remove them.
2. **The extension hid warning badges on partial analyses.** The backend policy issues Misinformation or
   Misleading for `completed` and `partial` runs. Strict badge mode dropped every `partial` run (52 of 281 stored
   extension analyses, 23–26 Nov). Fixed: a backend warning now shows on partial runs. Trusted still needs `completed`.
3. **A stale visual flag could hide Trusted.** `visual_coverage.material_missing` was set once and never cleared.
   Fixed: the current analysis's `extraction.visual_context` decides; the old flag is only a fallback.
4. **Card ownership could fail.** The feed hook tags the list-item container, but `owner()` stopped at the nearest
   `<article>`. When the article sat inside the tagged container, the video ID came from link or cover guessing.
   Fixed: the nearest tagged ancestor is checked first.

5. **Main cause on the page: TikTok changed its feed layout.** Checked live in Chrome on 28 Nov. The For You feed now
   shows ONE shared caption overlay (`data-e2e="anchoring-chrome-host"`) above the active card. Captions are no
   longer inside each `article`. `owner()` looked for the caption's enclosing card, found none, and returned no
   video ID, so no badge could mount on any video. Fixed: a caption in the shared overlay belongs to the playing
   video (from its `xgwrapper-…-<id>` player). The active card's cover text must also appear in the caption, so a
   stale caption mid-swipe never gets a badge. The banner now also re-checks on every video `play` event, because a
   swipe changes the caption text in place without adding a new caption element.
   Live result on 3 videos: the owner matched the playing video and its caption every time, and the badge spot is
   the caption container (`DivMediaCardDescriptionContainer`). Not yet seen: a badge drawn with the extension loaded.

6. **Safeguard: a fresh install starts with no backend URL.** The new extension ID means empty storage, and an
   empty `backendUrl` silently disables analysis. On its first start, v0.6 now sets an empty URL to
   `http://127.0.0.1:8000`, once; a URL the user clears later stays cleared. Verified by running the real
   `background.js` in Node as a fresh install with a real TikTok item: `/v1/analyze` was sent and a result came back.
   Correction: this was **not** the live cause. I first read "0 analysis requests" from `data/backend.jsonl`, but
   that log had stopped recording; the database shows 61 extension analyses from 00:58 UTC, 11 of them Trusted.
7. **Live cause on video pages: cards had no usable video ID.** On 28 Nov each card (`article#one-column-item-N`)
   held its own caption but had no `/video/` link and no hook tag, so `owner()` returned nothing, even though the
   side panel already showed "Evidence supports the main transcript claims". Fixed: a card is owned by the video in
   its single player (`xgwrapper-0-<id>`), if the card's cover text appears in its caption. Live check on
   `7691348194915077384` (Trusted): both captions on the page resolved to their correct video IDs.

## First videos missing from the extension

8. **The first 3 For You videos were never captured.** Live on 28 Nov, TikTok no longer sends
   `webapp.recommend`. The first videos are embedded in the page as `webapp.updated-items` (3 items, matching cards
   0–2 in order), and the first `/api/recommend/item_list/` response starts at video 4. The extension read only the
   old key, so videos 1–3 never reached it, and the card-reading fallback also failed on the new layout. Fixed: on
   For You routes, `initialForYouItems()` falls back to `webapp.updated-items`. Live check: all 3 embedded videos
   parsed in feed order (positions 0–2) with their caption tracks.

Verified: 1,500 stored backend results, replayed through the badge logic, show a badge exactly when the backend
sent one (232 Trusted, 18 Misinformation, 0 lost). A live run against the v0.6 backend returned real badges.
Live in Chrome after a clean reinstall: the owner reported badges working; I did not screenshot it.

## Retries and error handling (owner decisions, 28 Nov)

9. **Insufficient evidence: search again, then re-check.** The existing "second look" is now on
   (`SECOND_LOOK_ENABLED=true` in `.env`; it was built but off and untested). An unsettled main claim gets one more
   search and exactly one more check. Changes:
   - It also fires when the checker took a side but fewer independent sources back it than the policy needs (2).
     Before, it fired only when the checker said "insufficient". Live, that was the common case: #027, #046, #047.
   - When the checker gives no follow-up query and every earlier wording was already searched, it searches the
     claim plus "official publication" (Arabic: "المصدر الرسمي") instead of giving up.
   - New search results trigger the re-check even when their pages block downloads. Before, only newly opened
     pages did.
   - **Bug fixed:** the second look crashed an analysis (`StopIteration`) when its search returned a URL that ranking
     had already dropped. Found live on #074; a regression test fails without the fix.
10. **A main claim the checker adds also decides the badge.** When the checker names a main claim that extraction
    rated secondary, that claim joins the badge set: if contradicted it gives Misinformation, and Trusted needs it
    supported. Extracted main claims beyond `MAIN_CLAIM_CAP=2` keep the cap's rule. Five older tests encoded the old
    rule ("extracted claims decide") and were updated to the new one.
11. **Failed videos retry automatically.** A failure the backend marks retryable (Gemini busy or timed out, backend
    restarting, rate limit) is retried after 15 s, then after 45 s, then stops. A worker restart resumes the
    schedule. Non-retryable failures (e.g. transcript too long) are not retried.
12. **Clear error reasons.** A failed video now shows a grey note under its caption, e.g. "Not checked: The AI model
    (Gemini) was busy or unavailable. Retrying automatically." Grey, so it never looks like a verdict. The side panel
    gives the same reason plus the retry status. A partial analysis names the failed steps (e.g. "web search,
    evidence check"). The pipeline dashboard does not count the grey note as a badge.

Live check (v0.6 backend on port 8001, 8 test-set videos that had no verdict in run 22): the second look ran on 6
(#039, #046, #047, #074, #078, #079). #039 went from "partly verified" to Trusted after its second look; #016 came back
Trusted without needing one. With this few videos, run-to-run variance cannot be ruled out. Not a measured improvement.

## Other changes

- The manifest has a fixed `key`, so the extension ID is always `gakjpikepfhnphmmolmnhnfafoahimkl`, from any folder.
  `TIKTRUST_EXTENSION_ORIGIN` in the backend `.env` is set to match, so **Backend settings** works without editing.
- Extension version: 0.6.0.
- Ten new extension tests and five new backend tests cover the changes above.

## Tests (28 Nov, latest)

- Backend: 699 passed (`.venv\Scripts\python.exe -m pytest -q`). One timing test in `test_crawl.py` failed once while a
  live backend was running alongside and passed when rerun alone (a known flake).
- Extension: 152 passed (`node --test test/*.test.js`).

## Live check (28 Nov, v0.6 backend, 3 test-set videos)

| Video | Run 22 badge | v0.6 badge |
|---|---|---|
| #003 | Trusted | Trusted (11 s) |
| #007 | Trusted | none: no checkable claims (1.7 s) |
| #031 | Misinformation | Trusted (26 s) |

Claim extraction varies between runs, so the same video can get a different badge on another run.
This is an observation, not a measured rate.

## Open

- Evidence-only badge rate is low. In the latest stored eval runs, about 12% of results got Trusted and under 1%
  got Misinformation. The rest had no badge, mostly "unverified" or "no checkable claims". This comes from the
  policy and the evidence, not a display bug. Loosening it would change the decided policy.
- `GEMINI_FALLBACK_API_KEY` returns 401 (service account deleted). The app does not use it.
