# Claude 1 / Claude 2 integration

Claude 1 continues capturing feed items and native captions. Send one transcript at a time to `http://127.0.0.1:8000/v1/analyze` using `0.3.0-draft`. This wire version accepts the optional `context.published_at_unix` field. The backend also accepts the historical undated request formats. Verify the response wire version, `video_id`, and `request_id` before attaching a result.

The UI reads `video_assessment` and `claims[].assessment`/`evidence[]`. The v0.3 response adds the validated extraction record, centrality conflict diagnostics, and error categories. The `fact_check` object contains retrieved Google Claim Search reviews when enabled. Show each retrieved source title/link and provisional rationale with a note that source text was not independently retrieved and verified. Handle `no_checkable_claims`, `partial`, `failed`, RTL/mixed Arabic English, and late responses without painting false "trusted" labels.

Use `/health` to confirm mode and key *presence only*; it does not prove the key works. Run `python -m scripts.gemini_smoke` to verify actual live Gemini credentials. Sample request: see `README.md`. Backend implements strict CORS; set `ALLOWED_ORIGINS` for your extension's unique origin when necessary. Do not hardcode network messages or storage keys in this repo; Claude 1 owns those interfaces.

Serper retrieves web snippets. Google Fact Check Tools optionally retrieves published reviews. The selected model interprets both.
