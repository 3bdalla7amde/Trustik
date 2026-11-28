# TikTrust backend (v0.4)

The selected language model extracts factual claims and interprets evidence. Gemini 3.1 Flash-Lite is the default. Serper Search retrieves web snippets for each claim. The deterministic policy assigns provisional assessments.

## Run

From the extracted `tiktrust-backend` folder:

```powershell
python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

To use another local port, change `--port` (for example, `--port 8001`). Enter the matching URL, such as `http://127.0.0.1:8001`, in the extension's **Backend URL** field and click **Connect local backend**. Clicking that button with a blank field uses port 8000. Saving a blank field disables backend analysis.

The default `TIKTRUST_MODE=mock` works without keys or external network. See `http://127.0.0.1:8000/docs` for request formatting and `http://127.0.0.1:8000/health` for selected mode. **Mock outcomes are synthetic and cannot establish accuracy.**

A Gemini call first falls back to a second Gemini model (`GEMINI_FALLBACK_MODEL`; when unset, `gemini-3.1-flash-lite` and `gemini-3.5-flash-lite` back each other up, and a blank value turns this off). Gemini extraction can then fall back to Mistral, Groq, and NVIDIA in that order. Evidence
checking uses Groq and NVIDIA in order. For each provider, set its `*_FALLBACK_MODEL`
and matching `*_API_KEY` in the backend `.env`. The example uses `ministral-14b-2512`,
`openai/gpt-oss-120b`, and `nvidia/nemotron-3.5-bolt-e4b`, respectively.
Missing keys skip those providers. The chain runs once per stage on a Gemini rate
limit, eligible server error, timeout, or network failure, within the analysis
deadline. Fallbacks receive the same stage input as the primary model. Provider
telemetry records which model handled each call.

For live analysis, edit the existing backend `.env` and keep your Gemini key:

```dotenv
TIKTRUST_MODE=live
# strict = source-count policy. model = Gemini's stance decides; results are marked unverified.
POLICY_MODE=strict
GEMINI_API_KEY=your_existing_gemini_key
GEMINI_CLAIMS_API_KEY=
GEMINI_CHECKING_API_KEY=
GEMINI_MODEL=gemini-3.1-flash-lite
SERPER_API_KEY=your_serper_key
```

Restart Uvicorn and check `/health` for `mode=live`, `serper_key_configured=true`, and `search_provider=serper`. These fields report configuration. A fresh analysis through the extension tests both providers. The extension can keep using `http://127.0.0.1:8000`.

To use two Gemini credentials, set `GEMINI_CLAIMS_API_KEY` for claim extraction and `GEMINI_CHECKING_API_KEY` for evidence checking in the backend `.env`. Either blank setting falls back to `GEMINI_API_KEY`. The stage keys work in both baseline and passage mode whenever that stage uses Gemini. Check `gemini_claims_key_configured` and `gemini_checking_key_configured` in `/health` for effective key availability.

Once the backend validates a video's extracted claims, the extension can start the next video's extraction while the first video's evidence search and checking continue. The extension starts videos in feed order and caps total outstanding analyses at twice the configured extraction concurrency.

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
In baseline mode, the selected model handles both extraction and interpretation for the video. Serper
handles search for both routes. The backend reports the configured routes in `/health`
and the route and models used in each live analysis response.

### Opt-in passage checker

`CHECKING_MODE=baseline` is the default. Use `CHECKING_MODE=passage` to validate an assessment for every supplied claim–passage pair through the same analysis API. The existing language routes select extraction models. The checking role inherits the extraction route unless you set `CHECKING_MODEL_PROVIDER` or `CHECKING_MODEL`. An override to a different non-Gemini provider requires an explicit model ID. `/health` reports the selected mode and routes.

The passage checker uses independent in-process rate limits and retry settings for extraction and checking. See `.env.example` for the defaults. Transient model failures can retry within the role’s time budget and upstream `Retry-After` is honored. A terminal checking failure preserves the extracted claims and retrieved sources. Retrieval-only failures retain the existing job retry. The passage checker and its model settings have separate cache entries.

Passage mode also applies the source policy. With no custom registry, it derives the exact trusted-host allowlist from the configured fact-check sites. Web excerpts need reviewed origin records before they can contribute independent corroboration. See [source registry setup and rules](SOURCES.md#passage-mode-source-registry).

Run the offline comparison from this directory with `python -m pytest -q tests/test_passage_checker.py`. Both paths receive the same frozen passages through intercepted provider calls. In one synthetic case, the baseline accepts a review containing two supporting passages that omits an opposing one. The passage checker requires a review of all three passages. With the opposition included, the unchanged policy records mixed evidence and abstains. Other tests cover quotations, truncated captions, malformed quotes, and independent provider failures. These fixtures verify behavior under controlled inputs. Accuracy remains unmeasured.

### Optional static page retrieval

Install the optional dependencies in the backend Python environment, then set `TIKTRUST_MODE=live`, `CHECKING_MODE=passage`, and `CRAWL_ENABLED=true`. Restart the backend and check `crawl_enabled` in `/health`. Install only the Python packages for this path. Crawl4AI processes HTML locally through its async HTTP strategy, which requires no browser binaries. [AsyncWebCrawler API](https://docs.crawl4ai.com/api/async-webcrawler/), [Crawl4AI HTTP strategy](https://docs.crawl4ai.com/blog/releases/0.5.0/)

```powershell
python -m pip install -r requirements-crawl.txt
python -m scripts.benchmark_crawl --runs 20
```

Serper discovers results. The backend ranks eligible pages using matching terms, phrases, numbers, and record cues. Ties can use publisher registry priority when source verification is enabled. The Python default is three URLs per claim and four concurrent reads. The example environment sets two URLs per claim. `CRAWL_STAGE_BUDGET_SECONDS=10` gives all claims one shared retrieval deadline after discovery, capped at ten seconds and the remaining analysis time. Lower overrides are supported. `CRAWL_TIMEOUT_SECONDS` (4 in the example environment) independently limits each page attempt, leaving stage time for the fallbacks. The default redirect limit is three. Oversized HTML is processed from its first 512 KiB and marked with `document_retrieval.body_truncated`. Successful canonical URLs are cached for five minutes, and concurrent requests for the same URL share a download.

Social platform results and snippets are excluded in both checking modes, including posts by official accounts. Redirects to listed social domains are stopped before DNS or HTTP to that destination. The published Google Fact Check review path remains available, and publisher webpages remain eligible. Search discovery counts still include excluded social hits. Challenge pages and paywalls are skipped, and JavaScript-only pages, PDFs, compressed responses, and undecodable character sets have distinct retrieval reasons.

Selection reasons take precedence in this order: social domain, invalid HTTPS target, insufficient term match, canonical duplicate, rank or per-claim limit. Ranked candidates can also be skipped when enough relevant passages are ready, capacity is exhausted, or the retrieval budget expires. Rotating event logs link search rows and logical attempts to physical transfers, with timing for semaphore wait, DNS, response headers, body read, and extraction. The logs record the normalized host and a URL fingerprint to correlate discoveries without exposing private paths or query strings.

Use `python -m scripts.benchmark_crawl --compare-budgets --runs 10` for the frozen three- versus five-second comparison. `--compare-delayed --runs 2` adds a controlled 3.5-second response delay to the Arabic fixture. The frozen comparison runs the full analysis pipeline with scripted providers and mock HTTP. Use `--compare-public --runs 2` for the bounded IANA and RFC Editor crawl-only comparison. Parsers are primed on frozen HTML before timing begins. Cold runs start with an empty page cache. The two warm conditions begin with identical cache entries within each pair.

Retrieval accepts static public HTTPS HTML. Each redirect is validated. The connection uses a validated public IP while TLS verifies the original hostname. It sends no provider credentials and does not use environment proxies, execute scripts, or load page resources. The backend records explicit statuses for blocked or inaccessible content, timeouts, unsupported responses, network errors, and unreadable HTML. The static path cannot access pages that require logins, JavaScript or rendered content and does not request `robots.txt`. [HTTPCore TLS hostname override](https://github.com/encode/httpcore/blob/master/docs/extensions.md#sni_hostname)

With crawling active, each web source has one ID and a `search_snippet`. Successful retrieval adds `retrieved_page_content`, a bounded contiguous excerpt with nearby context and publication metadata when available. A snippet remains available when its page is skipped or fails. The backend validates decisive quotations against the page excerpt. It tries a literal match first, then applies Arabic and whitespace normalization. Punctuation and word order are preserved. The checker evaluates the two fields under the same source ID. The source registry records the tier and final URL, and independence checks include the original snippets and retrieved passages.

The checker receives recognizable Arabic and English publication and review dates as `YYYY-MM-DD`. Page publication dates come from explicit publication markers, such as article metadata, a published `time` element, or article JSON-LD. Ambiguous dates stay unknown. A dated claim still needs an event date or reporting period grounded in the supplied excerpt. The checker quotes the date as written in that excerpt, including its original digits.

The benchmark uses the same six fixed HTML/snippet pairs with synthetic responses, no live requests, and no cached pages. It reports local replay latency, HTTP request count, HTML body bytes, extracted characters, retrieval statuses, and quote matches. It does not estimate production latency, model token costs, or accuracy. Candidate ranking can miss sources with different wording or languages, and the excerpt can omit relevant text elsewhere on a page.

To compare providers on fixed bilingual inputs, run `python -m scripts.compare_reasoners`.
It uses configured keys and sends synthetic cases to the selected providers. Use
`python -m scripts.compare_reasoners groq` to run only Groq, for example. The cases
isolate extraction and interpretation with fixed evidence. They do not measure Serper
latency or estimate production accuracy.

Optional `ALLOWED_ORIGINS` should include the extension origin (`chrome-extension://<extension-id>`) if needed. `GEMINI_TRUST_ENV=true` honors network proxy/certificate environment; false is a diagnostic option. Do not share API keys or expose this unauthenticated development server to the public Internet. `SERVER_BEARER_TOKEN` is not suitable for protecting a publicly distributed extension if the secret must be embedded in it.

### Example request

```json
{
  "contract_version": "0.3.0-draft",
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

Failed and partial analyses automatically retry once after 10 seconds. Each attempt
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
after 10 seconds. A response reporting a backend retry prevents another client retry.
