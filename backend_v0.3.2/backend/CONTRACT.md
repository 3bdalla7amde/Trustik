# TikTrust wire contract (0.3.0-draft)

Send one transcript per `POST /v1/analyze` with `contract_version: "0.3.0-draft"`. This is the wire version for `context.published_at_unix`. The backend also accepts the shared undated `0.1.0-draft` and `0.2.0-draft` request formats. Remove the date to send an undated legacy request, or switch a dated caller to `0.3.0-draft`. The final response uses the request's version and echoes its `video_id` and `request_id`. The JSON Schemas in `schemas/` have explicit roots and are generated from the Pydantic models.

**Processing statuses:** `completed`, `no_checkable_claims`, `partial`, `failed` describe technical execution, NOT truth.

**v0.2 claim fields:** `claim_id`, `text`, `span` (optional), `source_quote`, `importance`, `domain`, `asserted_evidence`, `fact_check`, `evidence[]`, `assessment`. All evidence comes through `evidence[]` and records a provider such as `serper_search` or `google_factcheck`, URL, title, citation support mapping, attempts and `source_verified=false`.

**Extraction in v0.3.** `extraction.schema_version` is `"1"`, independent of the HTTP wire version. The backend validates the provider draft before search, assigns claim IDs, and anchors claims to the exact submitted transcript. Each claim carries an exact `source_quote`, half-open UTF-16 `span`, assertion status, importance and its reason, a descriptive claim type, and a time reference or explicit null. The extraction also records the central message, video ID, and input completeness. Candidate text or anchors that cannot be used have indexed rejection diagnostics. Evidence checking cannot promote quoted, rejected, hypothetical, or ambiguous content into an assertion. A different proposed central claim set appears in `centrality_conflict`. Extraction centrality remains authoritative and a conflict leaves coverage incomplete.

## Video metadata and time

Extension records and JSON exports include `metadata.published_at` in UTC Unix seconds and `metadata.view_count` with its observation timestamp `metadata.stats_captured_at` in UTC Unix milliseconds. Missing or invalid values are null. The extension derives the post time from `createTime` or `create_time` and retains the legacy `create_time` export field with its `0` sentinel. It reads counters only from the video item and keeps the latest observed count and timestamp together. Neither counter nor timestamp is transmitted to the checker. The checker and export adapter continue to use the existing `context.published_at_unix` for publication time and accept historical records with only `create_time`. The [public TikTok Video Object](https://developers.tiktok.com/docs/en/tiktok-api-v2-video-object) documents post time and total views. Web feed counter aliases are provisional, since the saved exports contain post times but no raw view counters.

`transcript.completeness` is `complete` when the whole native caption response is read and its cues parse without detected gaps in structure. A partial HTTP response or a transcript cut to the request limit is `truncated`. Salvaged text with missing or malformed cue structure is `unknown`. Capture failures without usable text leave `transcript` null. A complete caption file can still omit words spoken in the recording.

For an extracted, endorsed claim with a time reference, the checker asks for an exact event-date phrase from each relevant excerpt. It resolves absolute days, months and years plus selected English and Egyptian Arabic relative references. A relative claim uses the UTC upload day as a reference when available. The recording day stays unknown. Ambiguous relative references and date ranges outside the supported formats remain unresolved. Event periods that are disjoint, absent, or too broad for the claim cannot contribute direct evidence. Later publications may qualify when the excerpt directly addresses the original event period.

An optional v0.3 `claims[].evidence[].temporal_assessment` records the compared claim and event periods, exact event reference when validated, video publication time, separate source publication and review days, and evidence retrieval time. Missing fields in this object are explicit nulls. A Serper or Crawl4AI publication date and Google review date are metadata. Only the excerpt's event date is compared with the claim period. The model still assesses which event the quoted date refers to. Undated claims follow the existing source rules, and older wire versions omit the new diagnostics.

## Processing and diagnostics

**Compatibility note:** `fact_check` records Google Claim Search results. `not_attempted` means the lookup was disabled or skipped. Reviews are retrieved candidates. Consult the evidence relevance field for the model's interpretation. UI should use `pipeline_stages` and `claims[].evidence`. The v0.1 response strips newly added fields; use v0.2 to display Gemini results.

**Assessment labels:** `trusted`, `unverified`, `misinformation`, `disinformation`, `unassessed` are user-facing *qualified* assessments; no numeric truth probability. `disinformation` is never auto-generated because this MVP cannot establish deceptive intent. `mock=true` always yields `unassessed`.

**Debugging:** Every valid response includes `video_id`, `request_id`, `server_timings.total_ms`. v0.2 also includes `analysis_id` and per-stage `pipeline_stages[].attempt_id`/`duration_ms`. Provider failures use safe codes like `gemini_key_missing`, `gemini_http_429`, `gemini_connect`, `gemini_tls`, `gemini_timeout`, `gemini_invalid_json`; Search failures include `serper_key_missing`, `serper_http_429`, and `serper_timeout`. Raw secrets and upstream bodies are never returned. Server durations are monotonic and are never subtracted from client wall clocks.

v0.3 errors include a category in `error.category` or `pipeline_stages[].error_category`. Categories distinguish validation, transport, rate limits, provider failures, retrieval, interpretation, and generic HTTP or internal failures. Safe validation diagnostics include field paths and error types. Individual stage codes identify the provider and failure, such as `serper_http_429` in a retrieval stage. A provider rate limit is distinct from the API's own HTTP 429. Invalid extraction output stops the pipeline before search.

`claims[].interpretation_rationale` preserves the model's notes for inspection. `claims[].assessment.rationale` explains the code's decision based on the structured assessment.

## Verdict policy

`claims[].evidence[].role` records the model's source-level classification as `support`, `contradict`, `background`, `irrelevant`, or `uncertain`. The claim policy requires a direct match and enough evidence in the same direction. The default is one review from `FACTCHECK_REPUTABLE_SITES` or two snippets with distinct organizational domains, reported origin groups, and excerpt text. Reported groups are available as `model_origin_group`. Configure a stricter web threshold with `MIN_INDEPENDENT_WEB_SOURCES`. Changing the threshold or policy version invalidates the backend result cache.

Each claim's `policy_trace` records endorsement, factual type, direct match, qualifying evidence IDs, thresholds, and stance consistency. The model reports the stance expressed by its rationale as a separate structured value. A disagreement is recorded and raw model prose remains diagnostic. The badge explanation and cited reasons come from the structured policy.

The optional `claims[].assessment.policy_trace.policy_mode` identifies the claim policy. Older traces without it use `strict`. With `model`, the claim rule version is `v0.11-model-stance-policy`. An endorsed mixed stance yields `mixed`. Direct support or contradiction requires at least one matching citation. Demoted sources and snippet-only sources require a matching quotation in the retrieved passage or, when no page was retrieved, in the search snippet. Source tiers and counts remain diagnostic. The assessment’s evidence IDs identify the citations, and the video limitations flag the model reading as unverified.

`video_assessment.policy_trace` records the conditions for both badges. **Misinformation detected** requires one directly contradicted, endorsed central factual claim or factual attribution. The warning can survive an unrelated partial failure. **Trusted** requires a completed analysis of a complete transcript, coverage of the main message, and direct support for every extracted central claim. The extension requires the trace to display either badge, including for saved results.

The v0.3 response can also return `misleading` when every qualifying central contradiction is directly tied to evidence of misleading context. It returns `trusted_with_minor_misinformation` when the central claims qualify for trust and evidence contradicts one endorsed secondary factual claim or attribution. Multiple such secondary contradictions give `partly_verified`. Older wire versions use `misinformation` and `partly_verified` for the two new labels, respectively.

In passage mode, each supplied claim–passage pair must have a structured assessment. The v0.3 response exposes it as `claims[].evidence[].passage_assessment` with `stance`, `quote`, `scope`, `qualifications`, and `limitations`. Its stances are `supports`, `contradicts`, `background`, `irrelevant`, and `uncertain`. With page retrieval disabled, a decisive assessment requires a verbatim quote from that pair’s supplied passage.

Passage-mode model attempts record the provider, model and attempt number in `pipeline_stages`. Gemini interpretation failures with `gemini_invalid_interpretation` also record the failed `validation_check` and allow one new checking call within the stage budget. A successful retry reuses the extraction and retrieved evidence. HTTP measurements in `telemetry.calls` also identify the model role. An incomplete or malformed passage response produces a partial analysis with the validated extraction and retrieved sources. The existing Task 2 policy evaluates the validated roles.

Passage-mode evidence also includes `retrieved_at` and `source_provenance`. Provenance records the stable source ID, canonical URL, established publisher, tier and acceptance rules, and report grouping with its basis. The existing `date` retains the provider’s publication or review date when available. The registry can supply a separately labeled publication date. The claim policy trace identifies the source policy version, qualifying primary records, and evidence IDs used for independent corroboration. The model’s original direction remains in `role` and `passage_assessment` when the policy treats the source as context. Older wire formats omit these provenance additions.

v0.3 web evidence preserves `search_snippet` and the exact `search_query`. With crawl enabled, `document_retrieval` adds the status, failure code, and measurements. A successful result includes the final URL, document ID, retrieval time, cache state, contiguous passage, and an explicit null publication date when unknown. `quote_or_summary` retains its legacy search excerpt. `evidence_basis` identifies the primary supplied excerpt for a checked item or a quotation located only in its snippet. `passage_assessment.quote_found_in_page` and `quote_normalization` record page verification separately from interpreted stance. In crawl mode a web result can contribute a direct role only after quotation verification against the page. Older wire formats omit the retrieval additions.

**Field meaning:** `server_timings.grounded_search_ms` sums Serper search attempt durations across claims. `evidence_interpretation_ms` sums Gemini interpretation attempt durations across claims. Attempts for different claims can overlap, so use `total_ms` for elapsed request time. `fact_check_ms` sums Google Fact Check lookup durations when configured.

`server_timings.document_retrieval_ms` measures the shared webpage phase. `server_timings.evidence_retrieval` counts normalized Serper results per claim, snippet rows supplied to the checker, fresh page attempts, successful result rows, failure codes, and candidates skipped before starting because the retrieval budget expired. A page stopped after starting counts as a timeout. A weaker candidate skipped after enough passages are available has `error_code: "sufficient_page_candidates"`. Success counts include cached or coalesced results. `http_requests` and `bytes_received` measure fresh work, including redirect hops, and `total_ms` remains the analysis duration.

**Open issues:** test actual Gemini model access and Serper retrieval and source-link behavior with a live account; evaluate prompts on labeled Egyptian Arabic examples; revise thresholds with independent reference labels; verify extension/UI consumes the current v0.2 response and not only `fact_check`. No live evaluation is claimed by this package.

## v0.1 release telemetry

The v0.2 response now includes `telemetry` with `cache`, `retry_count`,
`retry_wait_ms`, `attempts`, `calls` and `response_ms`.
Cached results echo the current request ID and preserve the saved analysis ID.
`server_timings` describes the selected analysis attempt. Use telemetry for total
retry-inclusive response latency and per-attempt diagnostics. v0.1 serialization
omits telemetry. The async submission and polling envelopes are transport messages,
separate from the final AnalyzeResponse.
An in-progress job reports `progress.claims_extracted: true` once it has validated
at least one claim and can proceed to evidence retrieval and checking.
