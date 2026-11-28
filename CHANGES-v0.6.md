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

Verified: 1,500 stored backend results, replayed through the badge logic, show a badge exactly when the backend
sent one (232 Trusted, 18 Misinformation, 0 lost). A live run against the v0.6 backend returned real badges.
**Not verified:** the live TikTok DOM. TikTok does not render in Claude's built-in browser.

## Other changes

- The manifest has a fixed `key`, so the extension ID is always `gakjpikepfhnphmmolmnhnfafoahimkl`, from any folder.
  `TIKTRUST_EXTENSION_ORIGIN` in the backend `.env` is set to match, so **Backend settings** works without editing.
- Extension version: 0.6.0.
- Three new extension tests cover the fixes above.

## Tests (28 Nov)

- Backend: 694 passed (`.venv\Scripts\python.exe -m pytest -q`), with no backend code changes.
- Extension: 145 passed (`node --test test/*.test.js`), 142 old and 3 new.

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
