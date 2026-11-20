# TikTrust backend (v0.4)

The selected language model extracts factual claims and interprets evidence. Gemini 3.1 Flash-Lite is the default. Serper Search retrieves web snippets for each claim. The deterministic policy assigns provisional assessments.

## Run

From the extracted `tiktrust-backend` folder:

```powershell
python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

To use another local port, change `--port` (for example, `--port 8001`). Enter the matching URL, such as `http://127.0.0.1:8001`, in the extension's **Backend URL** field and click **Connect local backend**. Clicking that button with a blank field uses port 8000. Saving a blank field disables backend analysis.

The default `TIKTRUST_MODE=mock` works without keys or external network. See `http://127.0.0.1:8000/docs` for request formatting and `http://127.0.0.1:8000/health` for selected mode. **Mock outcomes are synthetic and cannot establish accuracy.**

For live analysis, edit the existing backend `.env` and keep your Gemini key:

```dotenv
TIKTRUST_MODE=live
GEMINI_API_KEY=your_existing_gemini_key
GEMINI_MODEL=gemini-3.1-flash-lite
SERPER_API_KEY=your_serper_key
```

Restart Uvicorn and check `/health` for `mode=live`, `gemini_key_configured=true`, `serper_key_configured=true`, and `search_provider=serper`. These fields report configuration. A fresh analysis through the extension tests both providers. The extension can keep using `http://127.0.0.1:8000`.

### Google Fact Check Tools

Enable the Fact Check Tools API in Google Cloud and set `GOOGLE_FACTCHECK_API_KEY`
in the backend `.env`. Restart the backend and check
`google_factcheck_api_enabled` on `/health`. Run
`python -m scripts.google_factcheck_smoke` to verify credentials with one public query.

Google searches published reviews in parallel with Serper. Their results go to one
interpretation call per claim. Review ratings and reviewed claim text are preserved.
Retrieved reviews can be unrelated. An empty search leaves the claim unverified.

### Arabic and English reasoning models

Set `ARABIC_MODEL_PROVIDER` and `ARABIC_MODEL` for Arabic or substantially Arabic mixed text.
Set `ENGLISH_MODEL_PROVIDER` and `ENGLISH_MODEL` for English and other text.
Each route accepts `gemini`, `groq`, or `nvidia`. Configure the corresponding
`GEMINI_API_KEY`, `GROQ_API_KEY`, or `NVIDIA_API_KEY`. A blank model ID on a Gemini
route uses `GEMINI_MODEL`. Both routes default to Gemini when the new settings are absent.

Routing uses transcript letters first. At least one third Arabic-script letters selects
Arabic. The caption language tag is used only for transcripts without letters.
The selected model handles both extraction and interpretation for the video. Serper
handles search for both routes. The backend reports the configured routes in `/health`
and the route and models used in each live analysis response.

To compare providers on fixed bilingual inputs, run `python -m scripts.compare_reasoners`.
It uses configured keys and sends synthetic cases to the selected providers. Use
`python -m scripts.compare_reasoners groq` to run only Groq, for example. The cases
isolate extraction and interpretation with fixed evidence. They do not measure Serper
latency or estimate production accuracy.

Optional `ALLOWED_ORIGINS` should include the extension origin (`chrome-extension://<extension-id>`) if needed. `GEMINI_TRUST_ENV=true` honors network proxy/certificate environment; false is a diagnostic option. Do not share API keys or expose this unauthenticated development server to the public Internet. `SERVER_BEARER_TOKEN` is not suitable for protecting a publicly distributed extension if the secret must be embedded in it.

### Example request

```json
{
  "contract_version": "0.2.0-draft",
  "request_id": "test_request_0001",
  "video_id": "7000000000000000001",
  "transcript": {
    "text": "A recent study claims that vitamin D lowers mortality by 20%.",
    "language": "en",
    "source": "native_captions",
    "completeness": "complete"
  },
  "options": {"max_claims": 5, "deadline_ms": 30000}
}
```

Each checkable claim can trigger one Serper search and, when snippets are available, one interpretation call. Both stages share the request deadline.

### Modes and fixtures

Mock scenarios via request headers: `X-Mock-Scenario: supported | contradicted | no_sources | no_claims | extraction_failure | grounding_failure`. Add `X-Mock-Delay-Ms: 250` for simulated delays. All mock source domains end with `.invalid` and every response has `mock:true`.

## Processing design

```
POST /v1/analyze (one transcript)
   ├─ strict request validation / ID echoes
   ├─ Structured model extraction (claim, exact quotation, importance, and search query)
   ├─ per-claim Serper search with bounded concurrency
   ├─ Structured model interpretation referencing retrieved source IDs
   ├─ deterministic conservative claim/video classification
   └─ JSON result with evidence, failure codes, IDs, monotonic timings
```

Code boundaries: `providers.py` contains the Gemini adapter, shared reasoning prompts and Serper adapter. `reasoning.py` provides language routing and Groq/NVIDIA transport; `service.py` orchestrates work, `policy.py` makes deterministic assessment decisions, `models.py` defines wire types, and `main.py` validates HTTP input. `factcheck.py` handles Google Claim Search.

## Critical semantics

- The temporary live policy labels `no_checkable_claims` as `trusted`. This means extraction found no claims to verify. The processing status still records that outcome, and mock runs remain `unassessed`.

- `fact_check.state = not_attempted` means **the separate Google Fact Check Tools API was not used**. On v0.2, search evidence is in `claims[].evidence`, with `provider=serper_search`, and claim-level verdict in `claims[].assessment`. Claude 2 UI must display these fields, *not mistake `not_attempted` for no Gemini analysis*.
- Retrieved URLs and snippets come from Serper. The reasoning model cites supplied IDs. Only cited sources can count toward policy, and each source is marked `source_verified=false`.
- The deterministic gate requires one relevant review on the reputable-domain list or two independent Serper sources, plus a matching model interpretation. `trusted` additionally requires adequate material-claim coverage and complete transcript. These are **provisional research thresholds**, not measured accuracy calibration.
- `misinformation` can be returned provisionally for a central, contradicted claim; never infer deceptive intent (`disinformation`) from falsity alone.
- Factual scientific/medical claims are in scope; prompt suggests checking appropriate primary research, WHO, CDC, NIH and Cochrane. These are *preferences, not an independent source whitelist or fact-validation algorithm*.
- Subjective/normative religious claims and religion-specific verification are out of scope for now; political facts can be checked as factual propositions rather than personal perspectives.
- Keep `video_id` as a string. Transcript `source_quote` must exist in original text before a claim is retained; span is encoded in JavaScript UTF-16 code units, and missing source quotes are rejected.
- A `completed` result means no required pipeline stage failed; **it does not mean the video is true**. A `failed` claim extraction remains an error, not `no_checkable_claims`.

## Tests

```powershell
python -m pytest -q
```

All tests use local mocks / HTTP `MockTransport`. The tests validate both 0.1 and 0.2 response shapes, provider-specific request bodies, credential separation, citation IDs, bad JSON, HTTP/key/connect errors, mock behavior, IDs and timings. They do not establish live provider availability, output quality, or research accuracy.

## Historical context

The clean ZIP excludes earlier archived experiments and inactive Google-only code. The repository-scoped `AGENTS.md` retains historical background, overridden by the v0.4 header at the top.

## v0.1 release additions

The persistent SQLite database defaults to `data/analyses.sqlite3`. It stores the full
analysis result, video ID, processing status and UTC timestamp for each attempt and
final outcome. Successful results are cached across restarts. Cache identity includes
the video, transcript, context, max claims, configured models and policy, which prevents
stale results after input or configuration changes. Error and partial results remain
in history and can be retried. Concurrent requests in one backend process share work.

Failed and partial analyses automatically retry once after 20 seconds. Each attempt
has its own request deadline. If retry fails, the best available partial response is
preserved and telemetry includes both attempts. The default request deadline is 45
seconds. Configure storage and delay through the new entries in `.env.example`.

The extension requests asynchronous execution using `X-TikTrust-Async: 1`.
`POST /v1/analyze` returns 202 with a job ID, request ID and video ID. Poll
`GET /v1/jobs/{job_id}` until a final contract response is available. Every poll
remains short. Existing synchronous callers can omit the header. Polling handles
expire after 10 minutes and are held in memory. Completed analyses remain in SQLite
after a server restart. Keep this prototype on one backend worker process.

A directly relevant Google review from a domain in `FACTCHECK_REPUTABLE_SITES`
can establish a supported or contradicted claim. Serper uses two distinct organizational
domains and asks the model to exclude syndicated duplicates. Organizational independence
remains model-assisted. Mixed evidence blocks decisive support. Review ratings are
preserved verbatim. The default reputable-domain list is an editable project policy.

In the extension, the Videos view shows cache/retry feedback and expandable sources.
Measurements shows cache hits/misses, lookup latency, retry counts, provider response
latency and success counts, and reported tokens/credits. Unsupported usage fields read
"Not reported". Counts cover retained videos, not an account-wide billing statement.
Cached historical provider latency and usage are excluded from fresh-call statistics.

Each page refresh starts new per-tab feed membership while saved records remain available
for deduplication and backend cache reuse. Startup batches wait for the bridge handshake.
The hydration observer checks explicit feed membership for 15 seconds. Banners poll
current records every two seconds while visible, in addition to change notifications.

### Verify the new measurements

1. Restart the backend and reload the unpacked extension, then refresh TikTok.
2. Analyze a captioned video and open Measurements for provider calls, tokens and lookup time.
3. Refresh TikTok and analyze the same transcript again. Confirm a cache hit and no new provider usage.
4. Test retries offline with `TIKTRUST_MODE=mock` and header
   `X-Mock-Scenario: extraction_failure`. Submit asynchronously and poll the job.
   Confirm two attempts and a 20-second retry wait in `telemetry`.
5. Export JSON to inspect the per-attempt stages, sanitized HTTP measurements and cache data.

Backend tests use temporary or in-memory SQLite databases, mocked APIs and virtual retry
waiting. Run `python -m pytest -q` here and `npm test` in the extension folder.

## Interface and feed recovery correction

The extension uses a compact automatic-width table with black/white surfaces and
TikTok pink/cyan accents. The banner is a sibling of the complete caption panel
inside the video DOM. It moves with TikTok's layout.

Signed-in pages without initial feed hydration can recover the item attached to
a rendered feed card through bounded React props inspection. Recovery validates
the card's creator/cover before accepting an item and preserves DOM feed indices.
A bridge delivery retries transient worker-start failures.

Backend polling reports analyzing, retry_wait, or retrying. The extension exposes
that state in the banner and debugger. Client connection failures retry once
after 20 seconds. A response reporting a backend retry prevents another client retry.
