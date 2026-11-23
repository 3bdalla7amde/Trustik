# Task 8 — Baseline comparison

**Scope.** The top-level backend ran with its native v0.2 wire contract. The redesigned backend ran with `CHECKING_MODE=passage` and its native v0.3 contract. Both received the same video ID, transcript, caption completeness, description, claim limit, and deadline. The common input omits upload dates because v0.2 cannot carry them. Replays use in-memory databases and zero retry backoff. The Task 3 adapter normalizes verdicts, badge eligibility, and errors. The runner checks ordered URLs, titles, hosts, and excerpts for every claim text that reached both checkers. Each backend uses its own native prompts and evidence fields.

## Offline replay of the historical trial

The saved v0.2 trial contains 68 records. Twelve had no transcript, and three had an archived `invalid_request` before extraction. The remaining 53 include two explicit no-claim outputs and four recorded interpretation failures. Their caption tags were `ara-SA` (52) and `eng-US` (one). The replay supplies archived claim candidates and evidence, maps recorded stances into the current protocol, and injects the recorded 429 or 503 where applicable. Archived data does not contain Task 1 assertion labels, model-selected quotations, or reviewed Web report origins. The adapter maps `not_assessed` to ambiguous, otherwise supplies an asserted candidate, and uses the frozen excerpt as the quote. These are replay inputs. No labels or verified origin records were created for historical clips.

| Observation | Original baseline | Redesigned passage checker |
|---|---:|---:|
| Accepted claim candidates | 125 | 122 |
| Completed / partial / no checkable claims | 47 / 4 / 2 | 47 / 4 / 2 |
| API verdicts: trusted / misinformation / needs double check / unassessed | 15 / 4 / 30 / 4 | 0 / 0 / 47 / 6 |
| Decisive badges: trusted / misinformation | 13 / 4 | 0 / 0 |
| Abstention among usable responses | 36/53 (67.9%) | 53/53 (100%) |
| Extraction / checking call attempts | 57 / 139 | 53 / 55 |
| Serper / Google Fact Check call attempts | 139 / 139 | 122 / 122 |
| Total scripted model request payload | 1,447,046 bytes | 1,714,345 bytes |
| Local `/v1/analyze` median / p95 | 11.5 / 28.7 ms | 16.7 / 36.2 ms |

The replay confirmed 122 common claim–source arrays. The redesigned checker rejected three candidates whose quotes each occurred twice in the transcript. A longer quote could disambiguate them. This can reduce claim coverage when extraction returns a short repeated phrase. The original returned `trusted` for the two no-claim rows at the API layer. The Task 3 badge metric excludes those processing outcomes.

The baseline returned source citations without reliability tiers. The redesign classified 547 of 548 returned items as unverified and one as Tier 1, with 544 unknown and four shared-unverified independence states. The historical snapshot could not establish qualifying independent support or contradiction under the current policy. The four injected provider failures remained partial on both paths. The baseline retried four entire jobs, while the redesign retried checking within the checking role. The selected responses reported 14 versus eight failed interpretation attempts. Correctly versioned replay requests produced no contract errors.

## Controlled behavior with identical snippets

Eight synthetic cases produced eight shared claim–source arrays. Both issued Trusted for the independently supported case and Misinformation detected for the directly contradicted case. The registry entries here are part of the fixtures. Across all eight cases, the baseline issued six decisive badges and the redesign issued two. Abstention was 2/8 versus 6/8.

| Fixture | Original baseline | Redesigned passage checker |
|---|---|---|
| Speaker rejects a quoted false statement | Misinformation | No badge. Extraction identifies the quote as unendorsed. |
| Two websites reprint the same report | Trusted | No badge. The two copies share one origin. |
| Scripted old interpretation leaves out an opposing passage | Trusted | No badge. With the opposing passage assessed, the result is mixed. |
| Scripted passage reply invents a decisive quotation | Trusted | Partial with `gemini_invalid_passage_quote`. A malformed assessment can withhold a badge for the entire video. |
| Persistent checking HTTP 503 | Partial | Partial. The checking role retries without rerunning extraction. |

Local request median / p95 across these eight cases was 6.6 / 13.1 ms for the original and 10.9 / 17.7 ms for the redesign. The historical and synthetic runs used intercepted provider calls. Timing covers in-process HTTP handling and fixture transport, and token or billing data is unavailable.

## Crawl4AI augmentation with frozen HTML

One synthetic budget case used the same transcript, candidate URLs, registry, and scripted assessment rule in both passage-mode runs. The snippet run had two background passages and abstained in 10.4 ms. The Crawl4AI run replaced the snippets with excerpts from two frozen pages. Both supplied the required quotations, and the checker issued Trusted in 456.2 ms. The page run read 900 HTML body bytes in two intercepted requests. Each run made one extraction call and one checking call. Model request JSON grew from 18,431 to 19,775 bytes. These are warm-parser, local times. This experiment changes the evidence text and is separate from the matched comparison.

## Live Gemini with frozen retrieval

Both checkers used Gemini 3.1 Flash-Lite on three synthetic English transcripts, twice. Search and published reviews remained frozen. The repeated successful run matched two claim–source arrays. Both extracted two claims, and both returned no claims for the opinion clip. The original issued two misinformation badges. The redesign issued no badge in all three cases. The reconstruction used the same frozen source pool when either checker queried, including on the first run when extraction outcomes differed.

| Run | Original median / max | Redesigned median / max | Model call attempts | Provider-reported tokens |
|---|---:|---:|---:|---:|
| First | 7.55 / 23.48 s | 3.78 / 18.02 s | 6 / 4 | 4,628 / 5,325 |
| Repeat | 3.33 / 3.78 s | 5.01 / 6.83 s | 5 / 5 | 4,626 / 9,083 |

The first run's redesigned extraction timed out on the quoted statement. The original made one extra extraction attempt and returned usable results for all three. On the repeat, both extracted the same proposition from the quote and the redesign withheld the badge. On the standalone budget claim the redesign extracted `Monday`, recorded `unknown_claim_period` for both sources, and abstained. This is a potential coverage regression for weekday-only references in undated transcripts. The timing samples are too small and variable for a speed conclusion, and recorded token totals may omit attempts that failed before usage was returned. No live search or live page retrieval was used in these probes.

## Reproduce

Run from `TikTrust-v0.1.1/backend`. The Crawl4AI command uses the existing optional dependencies. The live command uses the configured Gemini key and sends only three short synthetic transcripts and their frozen evidence. It performs no live Serper, Google Fact Check, or page retrieval.

```powershell
python -B -m evaluation.replay
python -B -m evaluation.replay --with-crawl
python -B -m evaluation.replay --live-gemini
```

Independent accuracy remains unmeasurable. No frozen human annotations exist. The [Task 3 annotation and scoring workflow](README.md) remains the path to estimate claim precision and recall, evidence stance accuracy, and badge precision.

The target backend passed 242 tests with Crawl4AI installed and 241 with one optional test skipped without it. An initial cold Crawl4AI fixture run exceeded its deadline. The isolated retry and the full rerun passed. The unchanged top-level backend passed 60 tests.
