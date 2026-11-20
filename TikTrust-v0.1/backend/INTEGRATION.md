# Claude 1 / Claude 2 integration

Claude 1 continues capturing feed items and native captions. Send one transcript at a time to `http://127.0.0.1:8000/v1/analyze` with the existing v0.1 or v0.2 request shape; prefer **v0.2**. Use `video_id` and `request_id` to reject stale/out-of-order responses. Do not insert keys or Gemini code into the extension.

Claude 2 UI: read `video_assessment` and `claims[].assessment`/`evidence[]` from v0.2. The `fact_check` object contains retrieved Google Claim Search reviews when enabled. Show each retrieved source title/link and provisional rationale with a note that source text was not independently retrieved and verified. Handle `no_checkable_claims`, `partial`, `failed`, RTL/mixed Arabic English, and late responses without painting false "trusted" labels.

Use `/health` to confirm mode and key *presence only*; it does not prove the key works. Run `python -m scripts.gemini_smoke` to verify actual live Gemini credentials. Sample request: see `README.md`. Backend implements strict CORS; set `ALLOWED_ORIGINS` for your extension's unique origin when necessary. Do not hardcode network messages or storage keys in this repo; Claude 1 owns those interfaces.

Serper retrieves web snippets. Google Fact Check Tools optionally retrieves published reviews. The selected model interprets both.
