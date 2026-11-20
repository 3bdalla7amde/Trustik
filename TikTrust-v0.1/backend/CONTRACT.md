# TikTrust wire contract (v0.4 backend; 0.2.0-draft wire)

**Existing request interface unchanged:** POST `/v1/analyze`; `contract_version` may be `0.1.0-draft` or `0.2.0-draft`. One transcript per request. `video_id` / `request_id` must echo unchanged. Both JSON Schemas in `schemas/` are explicit roots and generated from the current Pydantic models.

**Processing statuses:** `completed`, `no_checkable_claims`, `partial`, `failed` describe technical execution, NOT truth.

**v0.2 claim fields:** `claim_id`, `text`, `span` (optional), `source_quote`, `importance`, `domain`, `asserted_evidence`, `fact_check`, `evidence[]`, `assessment`. All evidence comes through `evidence[]` and records a provider such as `serper_search` or `google_factcheck`, URL, title, citation support mapping, attempts and `source_verified=false`.

**Compatibility note:** `fact_check` records Google Claim Search results. `not_attempted` means the lookup was disabled or skipped. Reviews are retrieved candidates. Consult the evidence relevance field for the model's interpretation. UI should use `pipeline_stages` and `claims[].evidence`. The v0.1 response strips newly added fields; use v0.2 to display Gemini results.

**Assessment labels:** `trusted`, `needs_double_check`, `misinformation`, `disinformation`, `unassessed` are user-facing *qualified* assessments; no numeric truth probability. `disinformation` is never auto-generated because this MVP cannot establish deceptive intent. `mock=true` always yields `unassessed`.

**Debugging:** Every valid response includes `video_id`, `request_id`, `server_timings.total_ms`. v0.2 also includes `analysis_id` and per-stage `pipeline_stages[].attempt_id`/`duration_ms`. Provider failures use safe codes like `gemini_key_missing`, `gemini_http_429`, `gemini_connect`, `gemini_tls`, `gemini_timeout`, `gemini_invalid_json`; Search failures include `serper_key_missing`, `serper_http_429`, and `serper_timeout`. Raw secrets and upstream bodies are never returned. Server durations are monotonic and are never subtracted from client wall clocks.

**Field meaning:** `server_timings.grounded_search_ms` sums Serper search attempt durations across claims. `evidence_interpretation_ms` sums Gemini interpretation attempt durations across claims. Attempts for different claims can overlap, so use `total_ms` for elapsed request time. `fact_check_ms` sums Google Fact Check lookup durations when configured.

**Open issues:** test actual Gemini model access and Serper retrieval and source-link behavior with a live account; evaluate prompts on labeled Egyptian Arabic examples; revise thresholds with independent reference labels; verify extension/UI consumes the current v0.2 response and not only `fact_check`. No live evaluation is claimed by this package.

## v0.1 release telemetry

The v0.2 response now includes `telemetry` with `cache`, `retry_count`,
`retry_wait_ms`, `attempts`, `calls` and `response_ms`.
Cached results echo the current request ID and preserve the saved analysis ID.
`server_timings` describes the selected analysis attempt. Use telemetry for total
retry-inclusive response latency and per-attempt diagnostics. v0.1 serialization
omits telemetry. The async submission and polling envelopes are transport messages,
separate from the final AnalyzeResponse.
