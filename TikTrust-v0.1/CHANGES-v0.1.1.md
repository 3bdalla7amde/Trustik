# TikTrust v0.1.1 - review fixes

## First pre-rendered videos skipped on refresh
Root causes (all reproduced with a failing test first, then fixed):
1. `capture/hook.js`: while the worker was slow to answer (cold start right after a refresh), the pending
   queue evicted its OLDEST batches first - the hydrated / pre-rendered first videos. It now never evicts them.
2. `capture/bridge.js`: gave up on the worker after 3 tries (~1 s) and never re-sent the session handshake,
   so the whole page was lost. It now retries with back-off for as long as the extension context lives.
3. `background.js`: during "Refresh feed" every page message was REFUSED (and then dropped by the bridge).
   They now wait for the refresh and are applied in order.
4. "Refresh feed" no longer calls `chrome.runtime.reload()` (orphaned the live tab's scripts and raced the
   new page); it clears state, then reloads the TikTok tabs against a warm worker.
5. Rendered cards: React data appears after hydration with no DOM mutation, so cards were read once and
   forgotten. They are now retried (bounded) until readable, delivered as ONE batch per scan, and a card
   whose cover cannot be matched is tagged by its scroll index when the creator agrees (banner shows on it).

## Lag / performance
- Background now pushes change events to TikTok tabs (`runtime.sendMessage` never reached content scripts);
  banner/panel polling dropped from every 2 s to a 10 s safety net.
- Banner MutationObserver does the cheap check first; feed-session writes are coalesced; rank lookups O(1).
- Refresh no longer waits minutes for in-flight analyses (8 s cap).
- Backend: shared HTTP client (keep-alive), no 20 s retry for permanent failures (missing key, 400/401/403/404/422),
  3 parallel claim lookups, interpretation gets a windowed transcript instead of the whole text per claim,
  output-token cap, bounded history table.
- Optional: popup "Parallel analyses" (default 1, unchanged behaviour).

## Bugs
- `store.js`: one failed write permanently disabled persistence (poisoned promise chain).
- `client.js`: one dropped poll aborted a healthy job; server `poll_after_ms` ignored.
- Extractor: claims whose quote differed only by whitespace/diacritics/case were discarded; truncation to
  `max_claims` happened before filtering; one over-long claim or bad query failed the whole stage.
- `.env.example` MAX_PARALLEL_LOOKUPS / unused imports; `unlimitedStorage` permission added (10 MB quota).

## Gemini prompts
Rewritten (`backend/app/providers.py`: EXTRACT_PROMPT, INTERPRET_PROMPT): explicit method, what is/is not a
claim, atomic self-contained claim text, verbatim-quote rules, query guidance (Arabic vs English sources),
importance ranking (most important first), today's date, a verdict rubric, "use only supplied snippets",
fact-check-rating comparison, scope/date checks, and rationale-before-verdict ordering.
Optional env: GEMINI_THINKING_LEVEL, GEMINI_TEMPERATURE, GEMINI_MAX_OUTPUT_TOKENS.

## Tests
JS 74 -> 84, Python 51 -> 58. Existing expectations changed only where the old behaviour was the bug
(retry on a missing key / 403).

## Follow-up (review feedback)
- Prompt: a fact-check rating of "unproven"/"unverified" was classed as contradiction (false misinformation
  warning). It now means insufficient (or mixed); only false/misleading ratings contradict.
- Cache: `PROMPT_VERSION` is now part of the result cache key, so results from older prompts are not reused.
  Bump it whenever a prompt or schema changes.
- Test: the retry-poll test waited a fixed 60 ms (a race); it now polls with a bound.
- Versions: manifest, package.json, backend app and the extension's reported version are 0.1.1.
  Contract versions (0.1.0-draft / 0.2.0-draft) are API identifiers and intentionally unchanged.
