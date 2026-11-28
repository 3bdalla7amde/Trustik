# Independent evaluation pilot

Start with [annotation_template.json](annotation_template.json). The template contains placeholders and the repository has no independent ground-truth labels. The two saved 68-video trials contain checker outputs and transcripts, so their IDs are reserved for regression work. Keep completed annotations and run files apart from training material and development fixtures.

## Prepare and freeze human labels

1. Select fresh videos before inspecting checker outputs. Record how you sampled them in `sampling_notes` and how each transcript was obtained in `provenance`. Include Egyptian Arabic, English, and mixed-language cases where relevant. Save the exact input transcript and its original caption language tag. Use the separate, manually identified `language_group` for reporting by language.
2. Fill in the annotator ID, a timezone-aware annotation timestamp, and whether the annotator had already seen checker outputs. A pseudonym is sufficient. Describe the main message and review the whole available transcript. Set `claims_reviewed` only after reviewing it. An empty claims array then records a deliberate no-claim judgment.
3. For each factual proposition, record the shortest exact transcript quote that identifies it, the factual or attribution claim, who said it when known, and whether the speaker asserted, quoted, rejected, hypothesized, or ambiguously attributed it. Record centrality and its reason. Preserve time references such as “last year” and note unresolved dates or incomplete caption context. Use a half-open UTF-16 span for repeated quotes. An exact, unique quote can omit the span.
4. Judge each proposition using independently found evidence. Record source URLs, excerpts and access dates. Use `supported`, `contradicted`, `mixed`, `inconclusive`, `not_assessed`, or `unknown`. A decisive claim label requires an excerpt supporting that direction. Record uncertainty separately from the claim and source text.
5. Choose the expected video verdict. Use `trusted` when the complete transcript’s endorsed central claims are adequately supported, `misinformation` when direct evidence contradicts an endorsed central factual claim, `unverified` for unresolved material evidence, and `unassessed` for cases without an assessable factual message. Use `unknown` when you cannot assign a defensible human verdict. Set `frozen_at` after review and before checker runs. Save the frozen file unchanged.

A claim row uses fields like these. The null values are placeholders to fill manually.

```json
{
  "claim_id": "c1",
  "text": null,
  "source_quote": null,
  "speaker_id": null,
  "assertion_status": null,
  "centrality": null,
  "expected_evidence_stance": null,
  "evidence_sources": []
}
```

Run from `TikTrust-v0.1.1/backend`. The schema command prints standard JSON Schema. The validator additionally checks exact anchors, dates, evidence references, and eligibility for an independent run.

```powershell
python -m evaluation schema
python -m evaluation validate pilot-annotations.json
```

## Collect a paired comparison

Run the top-level baseline and the checker under `TikTrust-v0.1.1/backend` on separate ports. Use fresh analysis databases for the study. The capture command checks each endpoint’s reported wire version and submits the same video ID, transcript, description, claim limit, and deadline to both. Wire versions differ so each checker can return its native response fields. Publication dates are excluded from both requests because the top-level baseline’s wire contract does not accept that field. The command sends only the checking inputs. It stores the dataset hash, per-video input hashes, timestamps, and normalized predictions. In live mode the selected backend uses its configured providers.

```powershell
python -m evaluation capture pilot-annotations.json --checker baseline --endpoint http://127.0.0.1:8000 --out baseline-predictions.json
python -m evaluation capture pilot-annotations.json --checker redesigned --endpoint http://127.0.0.1:8001 --out redesigned-predictions.json
python -m evaluation align-template pilot-annotations.json baseline-predictions.json --out baseline-matches.json
python -m evaluation align-template pilot-annotations.json redesigned-predictions.json --out redesigned-matches.json
```

Review both alignment templates after capture. For each video, pair a predicted claim with a gold claim when they express the same factual proposition, including material qualifiers such as time, entity, and quantity. Wording and language may differ. Each claim can match once. For duplicate predictions choose one match and leave the others unmatched. A combined prediction can match at most one gold proposition. Compare speaker assertion and centrality separately from proposition equivalence. Populate `reviewer_id` and `reviewed_at`, and set each video’s `reviewed` flag after reviewing it. This includes videos with zero matches. Keep the original gold labels frozen during alignment.

```powershell
python -m evaluation score pilot-annotations.json --run baseline-predictions.json baseline-matches.json --run redesigned-predictions.json redesigned-matches.json --out pilot-report.json
```

## Read the results

| Metric | Denominator and interpretation |
|---|---|
| Claim precision and recall | One-to-one human matches over all predictions or all gold claims, respectively. A failed video with missing claims contributes misses to recall. |
| Central-claim recall | Matched gold central claims over all gold central claims. The separate `central_claim_recall_as_central` metric also requires the checker to label the match central. |
| Speaker assertion accuracy | Matched claims with a predicted assertion status. The older backend may have no assertion statuses. |
| Evidence stance accuracy | Matched claims with a known gold stance. A missing checker stance counts as incorrect. The confusion table records the observed categories. |
| Badge precision | Correct decisive badges over the decisive badges predicted on videos with a known human verdict. Results include overall and per-badge precision. The capture adapter derives eligibility from each shipped banner’s rules using the backend result. Browser visibility is outside this measurement. |
| Abstention rate | Usable responses with no decisive badge over all usable responses. The unnecessary abstention rate uses the usable responses whose gold verdict calls for a badge. A separate all-video rate includes failed requests. |
| Error categories | Counts of affected videos and events for HTTP and pipeline failures in the selected response. Decision errors include missing and extra claims, wrong stances, and missed or wrong badges. |

Rates include their numerator and denominator. An undefined rate has a null value. Reports include overall and per-language results on the same cohort. Scoring rejects mock responses, regression cohorts, mismatched inputs or alignment files, and cached results that cannot be dated to after the annotation freeze. Matching is human-reviewed to avoid penalizing equivalent paraphrases across languages. Live comparisons measure each checker’s combined extraction, retrieval, interpretation, and policy. A stance difference can come from retrieval as well as interpretation.
