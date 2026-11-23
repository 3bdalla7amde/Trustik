# TikTrust — Codex Master Execution Plan

**Version:** 1.1 | **Updated:** 2026-11-23 | **Owner / final approver:** repository owner (human)

> **START HERE — Instructions to the Codex supervisor:** Treat this file as the implementation mission for the existing TikTrust/Trustik repository. Execute it, do not merely summarize it. **FIRST perform the one-time, user-authorized v0.3.3 baseline synchronization described in §0A.** Verify the `Trustik` GitHub repository, inspect the local `trustik_v0.1.1` source folder, preserve the old remote state, run safety checks, then update `main` once with this baseline if safe and allowed by branch protections. Only after this baseline update succeeds may you create feature/test branches from the new `origin/main`. The owner also **approves implementing** the narrow `no_checkable_claims` bugfix (§0B), but **has not approved merging that bugfix or any feature/integration branch into `main`**. Establish shared contracts and durable checkpoints, delegate independent work, review patches, and prepare tested PRs. Never force-push or bypass branch protections. If capabilities/permissions are missing, record the blocker and complete safe local preparation. Do not invent tests, commits, pushes, or agents.

---

## 0. Mission, scope and non-negotiable invariants

Upgrade the existing **TikTrust** TikTok fact-checking system, *without rewriting its working verification engine*, to a **hybrid Chrome extension + local Python backend** with:

1. Progressive content extraction: **existing native captions first; only if absent/unusable, attempt local audio ASR; if speech is unavailable or produces insufficient usable text, attempt local OCR**. For TikTok photo carousels, use original slides and ordered OCR where obtainable, without pretending there is an audio track.
2. Optional visual enrichment **after** initial Gemini claim extraction returns an explicit, structured `needs_visual_context` signal. On-demand keyframes/OCR must not obstruct the next video or the primary pipeline. Consider optional cheap visual probing only as separately measured future enhancement; avoid blanket OCR of all videos.
3. **Two-level, adaptive lookahead** across TikTok's prefetched feed: a wider lightweight extraction window and a smaller quota-controlled Gemini processing window. Window lengths are measured/adaptive, not hard-coded as universally optimal 3–5 videos. Do not assume DOM preloads mean the user will watch those videos.
4. A combined, uncertainty-aware prediction of user arrival time vs. job completion, informed by video duration, actual scroll/dwell behavior, historical latency, current workers/queues, and request budget. Historical data must be evaluated, not blindly trusted.
5. **Skip semantics:** if a video is passed, cancel/not-start queued and cancelable local work, drop optional follow-ups, and mark it skipped for scheduling. **Do not interrupt an in-flight paid Gemini/API interpretation solely due to a skip**; allow that request to finish, persist exactly its returned data and timing, but do not launch any subsequent stage for the skipped video. No stale badge or cross-video result. If the same video is revisited, retrieve compatible cached artifacts and consider fresh scheduling under a new generation/visit token.
6. Multiple videos may be in distinct pipeline stages simultaneously: while Video N runs local OCR or an API request, Video N+1 can enter extraction. Prevent head-of-line blocking, uncontrolled concurrency, quota exhaustion, and race conditions.
7. Preserve existing UI policy: **only `Trusted` when sufficiently supported and `Misinformation detected` when strong evidence contradicts material claims**. Any inconclusive, error, unassessed, incomplete, no-claim or insufficient-modalities outcome displays **no badge**. Internally preserve all detailed statuses and provenance. Do not claim a video as wholly verified if material visual context may be missing.
8. Keep existing Gemini verification prompts, evidence-search policy, fact-check engine, API credentials, experimental results, and research datasets stable unless a targeted compatibility change is necessary and justified. Do not silently change verdict logic while implementing scheduling.
9. The solution must be **free/local-first** for media extraction and efficient with Gemini/API credits; do not add unapproved paid ASR/OCR services or heavyweight dependencies without benchmarks.
10. **Safe release:** tests, integration replay, resource budgets, security review, explicit human approval for changes to architecture/contracts beyond bounded compatibility fixes and for merging to `main`.

**Definition of failure:** A demo that appears functional but misses videos, deadlocks, leaks secrets, labels the wrong video, wastes requests uncontrollably, corrupts the baseline, or cannot resume after a usage limit is NOT done.

### Existing context (observations, not assumptions about the current checkout)

- TikTrust already has an extension, backend, native-caption extraction, Gemini claim extraction, search/evidence assessment, and trial JSON / performance reports. **Discover the actual code and tests; never assume file paths, classes or API schemas**.
- Previously shared v0.2 trial report (19 Nov 2026) reported median / p95: native transcript about **443 / 975 ms**; Gemini claim extraction **2868 / 8400 ms**; overall backend **8665 / 14230 ms**; analysis queue wait **134585 / 288921 ms**. These numbers are historical, environment-dependent and NOT defaults. The unusually long queue delay deserves investigation before any scheduler tuning.
- Earlier experiments contained failed caption extraction on some videos. Historical JSON exports may include per-stage `duration_ms` and `stage_id`, as well as timestamps, metadata, captions and artifacts. Find and inspect actual files and record data provenance.
- The user has mentioned **roughly 15 JSON trial files**, but their exact contents/availability have NOT been established in this repository. Do not claim to analyze 15 files unless they are present; request missing artifacts through a clearly recorded blocker, and use available data provisionally.
- Accuracy requires independently annotated claims. System latency alone does not establish Arabic ASR quality, OCR accuracy, or misinformation detection accuracy.

---

## 0A. OWNER-APPROVED ONE-TIME GITHUB BASELINE SYNC — DO THIS BEFORE BRANCHING

**Explicit authorization granted in this conversation (23 Nov 2026):** The owner authorizes the Codex supervisor to take the **existing local folder named `trustik_v0.1.1`** and publish its actual current application snapshot to the **existing GitHub repository named `Trustik`**, updating **`main` once** as the new development baseline. This is a **narrow exception** to the normal no-push/no-merge-to-main policy. It does NOT authorize future merges of bugfixes, feature branches, integration branches, contract redesigns, or releases to `main`; those still require an explicit human approval. Never force-push or bypass protections.

**Source-of-truth and version naming:**
- Local source folder is literally named `trustik_v0.1.1`, but the owner says the **real software version is `Trustik v0.3.3`**. The names are historical and must **not** be used to infer the application version.
- Inside that folder the owner explicitly identifies **`extension`**, **`backend_v0.3.2`**, and existing **saved file(s)/artifacts**. Discover the real contents and layout; do not assume the save-file name, backend module names, or where the folder resides on disk.
- Preserve `backend_v0.3.2` as its existing directory name during baseline import unless a verified migration requires renaming; record that the overall release snapshot is v0.3.3. Do not silently rename paths, reformat, refactor, delete experimental results, or edit runtime behavior during baseline synchronization.
- Import the **contents of the source folder into the correct repository root**, respecting the repo's intended structure; do **not** accidentally nest everything inside an extra `trustik_v0.1.1/` directory or copy an embedded `.git/`. Include relevant save files if safe and intended for version control; preserve any excluded private/oversized files locally and document why they were not published.

**Mandatory ordered preflight and migration:**
1. Locate `trustik_v0.1.1` and read/list `extension`, `backend_v0.3.2`, and the saved files. If missing or ambiguous, stop **the remote update only**, report exact missing path and continue non-destructive local tasks; never invent the folder contents.
2. Inspect local Git state and authenticate GitHub. Resolve the real remote for the user's existing **`Trustik`** repository through `gh repo view`, `git remote -v`, or an authenticated connector. Verify the account/owner and repo ID with the user-supplied current repo settings; do **not** guess a GitHub URL, create a replacement repository, or change repository visibility.
3. Fetch the existing `origin/main`. Record its commit SHA and compare the remote tree against the actual local source tree. **Preserve the old remote baseline before any update** with a verified backup branch or tag and, if authorized by GitHub permissions, push that backup ref. Also retain a local backup even if remote backup push fails; do not proceed with `main` update until a viable recovery point is proven.
4. Perform a **security and data audit** of staged content: search for `.env`, API keys, tokens, cookies, credentials, auth headers, downloaded private media, personal/sensitive data and huge/binary datasets. Respect `.gitignore`, redact or exclude sensitive items, and document omissions. Never commit secrets or accidentally expose research data; if a necessary file's publication permission is unclear, do not upload that file.
5. Sync on a clean, isolated staging branch/worktree starting from the fetched `origin/main` (e.g., `chore/v0.3.3-baseline-sync`), copying over the actual current application files while preserving Git history. Compare staged additions/modifications/deletions. **Do not use `git push --force`, `git reset --hard` on unbacked work, `git clean -fdx` on the source, or overwrite remote-only work without reconciliation.** If remote-only files conflict or deletions cannot be proved safe, stop the risky portion and report it rather than destructively guessing.
6. Record baseline environment/configuration and run available pre-existing backend/extension checks. Document failures as pre-existing; don't silently modify source code just to get a green baseline. Add a concise `docs/baseline-v0.3.3.md` (source/target mapping, old `main` SHA, backup ref, staged diff, tests, exclusions, saved files, version/rename caveats, rollback instructions). Ensure the master plan is available at repository root as `TIKTRUST_CODEX_MASTER_PLAN.md`.
7. Commit the baseline import on its staging branch. If `origin/main` has not moved and protections permit, **the owner already authorizes promoting this precise reviewed v0.3.3 baseline commit onto `main` once**, by safe fast-forward/pull request as required by the repository. If branch rules require a human approval or check that cannot be satisfied, respect them and leave a ready PR instead. **No force, no bypass, no surprise rewrite.**
8. Fetch and verify new `origin/main` SHA and that the expected extension, backend, and safe saved files are present. Create a durable checkpoint at `.agents/checkpoints/baseline-sync.yaml` (or a documented equivalent) recording source location, exact SHA, backup ref, push result, test outcome and follow-up. Report which files were excluded and why.
9. **Only now** create `fix/no-checkable-claims`, `chore/agent-foundation`, and the other agent branches/worktrees **from the verified new v0.3.3 `origin/main`** (or from a common foundation commit descended from it). Never branch new feature work from the old remote snapshot.
10. If the update cannot safely complete (auth, source not found, conflicting histories, policy, permissions, branch protection, quota, network), stop *before* modifying `main`, checkpoint a local staging result, and give the precise blocker and restart command. The existing old `main` must remain intact.

**Authorization boundary reminder:** `main` upload here means **a one-time baseline synchronization only**. It is *not* approval to merge the corrective bugfix or the multimodal release. Owner approval for any subsequent `main` change is still mandatory.

## 0B. OWNER-APPROVED `no_checkable_claims` CORRECTION — FEATURE BRANCH ONLY

The owner has **explicitly approved implementation and testing** of a narrow correctness fix discovered in a **read-only Codex audit**. This authorization covers editing code, adding tests, committing and pushing the **fix branch**, but **not merging it into `main`**.

**Reported observation (must verify against source and trials; do not claim tests have already run):** The current backend reportedly returns `trusted` when a non-mock analysis produces zero checkable claims; the extension then displays a misleading green **“No checkable claims found”** banner. In the reported saved v0.2 trial, **55 of 104 `trusted` records contained zero checkable claims**. The audit cited a local `backend/app/policy.py` line 53, `extension/reliability-banner/placement.js` line 102 and `.files/Video_assesser/v0.2_trial1.json`; paths/line numbers are audit observations, **not verified paths in the imported v0.3.3 tree**.

**Required narrow behavior:**
1. For fresh non-mock analyses with zero extracted checkable claims, keep processing status `no_checkable_claims` and set video assessment to `unassessed` (using exact schema names actually found), not `trusted`.
2. At presentation time, **suppress the badge for processing status `no_checkable_claims` even if an older persisted response still carries `trusted`**. Do not rewrite or purge historical research exports.
3. Preserve the two approved public badges only: `Trusted` for materially supported claims; `Misinformation detected` for strongly contradicted material claims; all other outcomes have no badge. Avoid changing the claim-extraction/evidence logic beyond this targeted compatibility correction.
4. Test **new responses**, **saved/legacy responses** containing `no_checkable_claims + trusted`, and **genuinely supported claims** that should remain `Trusted`. Add unit and extension/render integration regressions, assert no unexpected status changes, run existing suites, and record actual test output.
5. Implement in `fix/no-checkable-claims` **created after §0A baseline sync**, assign one code owner, obtain independent review, open PR, and report tests and changed files. Do **not** merge into `main` without the user's later explicit approval. Integration can consume the tested fix branch only via the isolated integration candidate and must not silently promote it.

**Separate performance question:** The read-only audit reported median `transcript_ready → analyze_sent` of **91.3 s over 174/210 records**, versus **134.6 s** cited in a different historical v0.2 measurements report. These samples and timing boundaries must be reconciled before any scheduler tuning. Don't treat either figure as validated for the current v0.3.3 baseline.

---

## 1. Required first actions — start immediately in this order

**Supervisor owns this initialization.** **Mandatory prerequisite: execute and verify §0A first.** This numbered checklist begins after the one-time baseline has been safely updated to v0.3.3 on `origin/main` (or is explicitly blocked; in that case, do not start GitHub feature branches from the stale `main`). Complete §0B in a separate bugfix branch and keep it under review, without allowing it to change the imported baseline.

1. `pwd`, `git status --short --branch`, `git remote -v`, `git branch -a`, `git log -5 --oneline`, list repo. Identify executable targets, extension manifest, Python packages, test frameworks, runtime model/API constraints, CI, docs, and existing workflow. Read existing `AGENTS.md` files without replacing them blindly.
2. Check GitHub remote ownership and repo accessibility; verify configured `origin` is the repo the owner intends. If no remote or no authentication: **do not invent a URL**; do all local setup and provide one precise command or request needed to connect it. Do not create a public repository or change visibility without permission.
3. Before changing working code, establish a known-good baseline: record commit SHA, installed dependencies, runnable tests, existing success/failure counts, current API exposure (never print secrets), architecture, and operational shortcomings. If a test fails at baseline, tag it `pre_existing` with evidence.
4. Look for JSON trial data and current measurement output. Determine what measures Gemini provider latency, claim-extraction stage duration, queue wait, discovery-to-result, and video length or scrolling events. Build a data dictionary; avoid conflating metrics.
5. Inventory discoverable agent skills and developer tools (repo-local `.agents/skills`, `.codex/skills`, installed/global skills, test/security/documentation skills, official docs tools, GitHub CLI). **Use any available relevant skills where beneficial** after reading their actual instructions. Record skill name, purpose and actions. Skills do not override this mission's security rules, repository boundaries, or approval gates; do not install unknown/untrusted skills or execute unknown scripts without inspection.
6. Create shared planning files in an isolated bootstrap branch (e.g. `chore/agent-foundation`): `AGENTS.md` if absent (otherwise extend minimally), `docs/architecture.md`, `docs/contracts/`, `docs/acceptance.md`, `docs/decision-log.md`, `docs/benchmark-method.md`, `docs/rollout.md`, `.agents/` plans and checkpoints. Preserve existing docs and source of truth.
7. **Write actual machine-readable contracts and contract tests BEFORE agent feature work.** Produce a compact contract review summary for owner. Routine implementation can continue within agreed contracts; disruptive architectural or behavioral contract changes must pause for owner approval.
8. Run contract validation; commit the foundation branch, push when remote/auth are verified, and create a PR (if GitHub CLI/connector can do it). Do not merge into protected `main` without approval. For parallel agents, foundation contracts must be accessible identically (work from a common approved foundation commit or a dedicated shared integration base; don't independently modify contracts).
9. Create per-agent worktrees/branches on the same foundation base, assign file/module ownership, and start bounded parallel implementation. See §2. If no autonomous multi-agent tooling is actually available, produce the ready-to-paste agent prompts and setup worktrees for manually launched Codex Desktop chats; **do not pretend separate chats were launched**.
10. Follow the milestone/review/integration/recovery protocol until acceptance criteria pass. Avoid stopping after scaffolding unless permissions, missing source, usage limit or actual failures prevent further work.

### Ready-to-use kickoff message (Codex Desktop / CLI)

> Read `TIKTRUST_CODEX_MASTER_PLAN.md` **version 1.1** in full. You are the **supervisor**. **Begin with §0A:** locate the real local `trustik_v0.1.1` folder, verify the existing GitHub `Trustik` repository, back up old `main`, safely sync the folder contents as the **v0.3.3 baseline to `main` once** under my explicit authorization, and verify the resulting SHA. Only then branch from updated `origin/main`. **§0B is approved for implementation on a separate fix branch, not for merge to `main`.** Continue §1 and the full multi-agent plan: contracts, isolated worktrees, tests, checkpoint recovery, review, and integration PR. Use relevant available skills. Never force-push or bypass protections. Every later `main` merge still needs my explicit approval. If a stage is blocked, preserve the existing repo and record the exact blocker rather than guessing.

---

## 2. Roles, worktree ownership and communication

**Concurrency is an optimization, not a requirement.** Aim for up to four feature/test workstreams after contracts stabilize, reducing simultaneous active agents if quota, resource use or conflicts become significant. The supervisor may supervise without continually performing expensive coding turns.

| Role | Branch suggestion | Owns | Must not change without escalation |
|---|---|---|---|
| Supervisor | `chore/agent-foundation` | Repo audit, contracts, decisions, dependency order, review routing, checkpoint index, owner communications | Silent interface redesign, `main` merge, secrets |
| A — Extraction | `feat/multimedia-extraction` | Extension media detection/acquisition and local Python ASR/OCR interfaces, source provenance, photo slides | Scheduler policy, verdict logic |
| B — Scheduler | `feat/adaptive-scheduler` | Two-level queues, predictive admission, priority, cancellation, replayable scheduler state | Gemini prompt semantics, extraction internals |
| C — Visual enrichment | `feat/conditional-visuals` | Gemini pass-1 structured signal, optional OCR/keyframes, evidence augmentation, artifact reuse | Trust policy, core evidence judgments without approval |
| D — Testing/data | `test/multimodal-evaluation` | Fixtures, synthetic sessions, CI, instrumentation, statistics, baselines and independent QA | Silently rewriting behavior to make tests pass |
| Integration agent | `integration/multimodal-upgrade` | Contract checks, merged branch composition, conflict fixing, end-to-end validation, release candidate | Direct production/main merge |

**One file has one write owner during parallel implementation.** For cross-cutting edits: open an interface-change issue/decision request; supervisor assigns a single owner. Agent D writes tests to separate test files where possible. Integrator handles integration-only conflicts, not wholesale rewrites. No simultaneous writes to shared mutable files/checkpoints; assign index ownership to supervisor.

**Communication artifacts:**
- `.agents/assignments/<role>.md`: objectives, allowed directories, dependencies, done criteria.
- `.agents/checkpoints/<role>.yaml`: durable task state; updated after every tested milestone and before stopping.
- `.agents/reports/<role>-review.md`: design review, open issues, exact reproductions, patch status.
- `.agents/integration.md`: combined-tree status, SHA map, conflicts, passing CI, blockers, release readiness.
- `docs/decision-log.md`: decision, alternatives, rationale, owner/approval status, measured evidence.

Each agent starts by reading `AGENTS.md`, the actual foundation contracts, its assignment, baseline metrics, and its own checkpoint; then compares state with `git status` and the recorded commit.

**Supervisor autonomy (chosen policy B):** may assign work, prioritize, request patches, run tests, adjust implementation internals and move changes between *non-main* branches. **One-time explicit exception:** the owner authorizes a **safe v0.3.3 source-baseline update to `main` only**, following §0A. **Separate approval:** the narrow §0B correctness fix may be implemented and pushed as a branch only. All later changes to `main`, breaking shared public contracts, major architecture or verification/trust semantics beyond §0B, paid/cloud services, privacy policy, or substantial dataset deletions require further owner approval.

**Independent review:** each feature PR should be reviewed by a non-author agent (prefer D or integration). Review checks correctness, race behavior, browser limitations, measurement methodology, security, and tests. Review is not a substitute for human approval of the final merge.

---

## 3. Shared data contracts to implement and validate

Don't fabricate an entirely new schema until current TikTrust contracts have been located and reviewed. Prefer an **additive, versioned compatibility layer**. Document any conversion with migration tests and stable video identity.

### Minimum video/job identity

Every event should contain (or be derivable from validated existing keys):

```json
{
  "schema_version": "1.x",
  "session_id": "opaque-session-id",
  "video_id": "opaque-video-id",
  "visit_generation": 1,
  "feed_position": 12,
  "video_type": "video",
  "video_duration_ms": null,
  "discovered_at_ms": 0,
  "active": false
}
```

`video_duration_ms` is nullable/unknown, never guessed as zero. Feed position can change; identity must not depend only on DOM index. `visit_generation` prevents late results applying to a newly visited or different video. Do not use identifiable user information in logs.

### Artifact contract (example; adapt to actual repo)

```json
{
  "video_id": "...",
  "artifact_type": "native_captions",
  "status": "ok",
  "source": "tiktok_native_captions",
  "created_at_ms": 0,
  "source_timestamps_ms": [],
  "language": "ar",
  "content_ref": "local-private-store-key",
  "extractor_version": "1",
  "quality_flags": [],
  "error_code": null
}
```

Artifact types at minimum: `native_captions`, `asr_transcript`, `ocr_slides`, `ocr_frames`, `keyframes`, `metadata`. Artifact status: `pending|running|ok|unavailable|failed|cancelled|skipped`. Record source URI/permission method privately where necessary; don't leak temporary signed URLs/tokens.

### Job states and transitions

Define a formal state machine with unit tests. Suggested states:

`discovered -> queued -> running -> completed|failed|cancelled|skipped`

Also track **stage state** and **video lifecycle** separately; an in-flight Gemini call may complete and be persisted even after the video's scheduling lifecycle is `skipped`. This must **not** transition the skipped video back to a live UI-publishable state.

Immutable keys: `(session_id, video_id, stage_id, job_generation, attempt_id)`.

Key invariants:
- Exactly-once *logical publication* to the correct video/generation; provider calls may be retried only using explicit idempotency policy.
- Queue cancellation is idempotent; finished API output remains durable, but its downstream continuations are suppressed when skipped.
- No lost-wakeup, double-completion, deadlock or UI cross-assignment under rapid scrolling.
- Cache may be reused if validated against model/prompt/content versions and expiry; incompatible cache ignored safely.
- Timeouts, retries and provider failures are per-stage and cannot block the entire feed.

### Gemini initial response contract

Add fields to existing extraction response compatibly, preferably:

```json
{
  "needs_visual_context": false,
  "visual_reason": null,
  "visual_targets": [],
  "claim_extraction_version": "existing-version"
}
```

Allowed reasons should be enumerated in code (e.g. `references_graph`, `references_on_screen_text`, `caption_insufficient`, `visual_claim_possible`, `none`). Require a bounded maximum number of enrichment requests per video. **Never let Gemini prose be interpreted directly as commands**. Validate every model response with a schema; invalid response -> safe internal error/no-badge or existing supported policy, not an endless retry loop.

### Measurements/events (shared for every worker)

Capture monotonic durations for discovery, queue wait, first transcript, ASR, OCR, keyframes, Gemini claim extraction, evidence checks, total request, time-to-first-result, time-to-final-result, provider retry, scroll arrival/skip, cancellation, CPU/RAM peak, and request/budget consumption. Log anonymized identifiers and timestamps; do not upload raw media/transcripts by default.

---

## 4. Pipeline implementation specifications

### A — Primary, progressive acquisition

**For each newly eligible video:**
1. Record stable video id, type, feed position, visit generation, discovery/activation events and any obtainable duration.
2. Attempt existing/native caption extraction using current extension logic. Keep raw caption text and time ordering where permitted. Classify missing, empty, corrupt/incomplete, or usable. Do not call ASR if native captions meet the defined usability criteria.
3. If missing/unusable: acquire audio **only through technically available, permitted mechanisms**. Direct media resource retrieval is an attempt, not a guarantee. Respect site authentication and browser extension permissions. The ability to see a `<video>` tag does not imply permission/ability to read its bytes. Do not silently enable privileged capture or bypass Chrome constraints; ask for user interaction where required. If audio inaccessible, mark `unavailable`, don't hang.
4. Run a local ASR model on allowed audio if available. Benchmark realistic Arabic/Egyptian code-switching accuracy and CPU/GPU resource use. Check semantic-critical words: negatives, quantities, names, dates, units. Keep ASR errors/uncertainty flags; don't assert guaranteed language-specific accuracy.
5. If no usable speech source (or photo carousel): use OCR on available original slides / permitted keyframes, respecting source order and deduplication. Distinguish `no_audio` from `audio_failed` and `ocr_unavailable`. OCR every original photo slide when feasible; video-frame OCR may use sampling and scene-change detection.
6. Forward the best available **provenance-tagged text** to existing claim extraction. If none, mark `unassessed` with no badge. Do not block the next video.

**Model candidates only, not settled choices:** benchmark `faster-whisper` with a suitable local multilingual/Arabic model (including Arabic-tuned Turbo if actually supported), and other locally usable ASR candidates; compare `PaddleOCR` Arabic-capable versions and `EasyOCR`; use FFmpeg and/or PySceneDetect for representative frames when appropriate. Verify installed resources and model licenses. Run genuine test clips before deciding default. Ensure all optional dependencies can be disabled without breaking native captions.

**Fallback matrix:**

| Failure | Required behavior |
|---|---|
| Native captions absent | Try audio acquisition/ASR |
| Captions low quality | Trigger measured, configurable ASR fallback; keep provenance |
| Direct video/audio URL unavailable | Try only allowed browser-assisted retrieval/capture; if permission unavailable, degrade gracefully |
| Audio unavailable or ASR fails | Attempt OCR if image/frame access exists; else no-badge/unassessed |
| Photo post | OCR original ordered slides; report skipped/unavailable slides |
| GPU/WebGPU absent | Tested CPU-optimized model or disable expensive fallback with telemetry |
| OCR engine unavailable | Keep earlier transcript outcome; no cascading crash |
| Video disappears before processing | Cancel pending local jobs; in-flight external API completes into storage but no new stages |
| TikTok DOM/API changes | Fail safe with feature toggle, preserve native/manual existing workflow, emit diagnostic |

### B — Two-level adaptive scheduler

**Must never conflate:** video prefetch availability, predicted viewing arrival, predicted model completion, and actual user watch.

Maintain separate bounded queues / priorities:
- **Q1 Lightweight extraction**: discovery, metadata, captions, permitted low-cost local probes. Wider adaptive lookahead.
- **Q2 Gemini claim extraction / verification**: paid/quota-limited network calls. Smaller adaptive admission window. Reserve capacity for the active video.
- **Q3 Optional enrichment**: OCR/keyframes and visual follow-up. Lowest priority unless active video's decision is specifically blocked and budget permits. Q3 must not monopolize Q1/Q2 workers.

No global blocking await between videos. Use worker pools/semaphores, per-stage timeouts, explicit cancellation tokens/generations, bounded job/event queues and backpressure. Prefer a unified scheduler/service rather than multiple ad hoc timers in content scripts.

#### Prediction model

For candidate video `i`:
- `arrival_i`: estimate from current scroll behavior, recent dwell-time distribution, video durations (as upper-bound/context, not equal to watch time), distance in feed, and confidence/uncertainty bands.
- `completion_i`: estimate from current queue wait, workload, cache hit likelihood, native/ASR availability, recent provider latency distribution, retries, concurrency and rate limits; calculate median and conservative tail.
- `utility_i`: value of earlier result * probability of actually reaching the video * chance of completing before arrival, adjusted for cost/quotas and fairness to active video.
- Only admit Gemini work when benefit exceeds a **measured** threshold and current capacity/budget permits. Do not mistake initial estimates for guaranteed outcomes.

**Cold start:** use historical baseline from valid trial data + conservative initial policies; rapidly update with session observations, but smooth abrupt changes to avoid oscillation. If too few samples or telemetry stale/unavailable, fail to conservative bounded scheduling (not unrestricted calls). Historical provider p95 is not a fixed performance SLA.

**Adaptive behavior:**
- Slow/consistent scrolling -> cautiously expand cheap lookahead and, if supported by evidence, paid lookahead.
- Rapid skipping -> shrink paid lookahead, favor active video; cancellation clears obsolete queued jobs.
- Pause on current video -> prioritize it and likely immediate successors, without assuming the pause will continue.
- New video added to feed -> allow it to enter Q1 even if older video's OCR/Gemini is running.
- Quota pressure or rate-limit errors -> stop speculative Gemini admissions; process active video when feasible, backoff as provider permits.
- Low confidence or unknown durations -> explicit fallback policy (e.g. safe Q1 first, no arbitrary mass API fanout).

**Fairness and starvation safeguards:** active-video priority, max queue wait for eligible jobs, bounded speculative requests, no starvation of newer arrivals, generation-safe priority updates, tests for rapid alternating scroll directions. The scheduler must not cancel already-running provider interpretation on skip; it should suppress downstream actions after completion.

**Shadow mode:** same video events and measurements, no control over provider scheduling, no duplicate paid Gemini calls. Compare hypothetical decisions against baseline arrival observations; label metrics as counterfactual estimates unless backed by actual runs. Enable scheduler control only behind a flag and pass explicit gates.

### C — Gemini-triggered visual enrichment

First-pass Gemini claim extraction on the progressive text signals whether visually available text, diagrams or data might be material. When `needs_visual_context=true`, enqueue appropriate OCR/keyframe work in Q3 with requested target hints. Examples: "as shown in this graph", "look at the statistics", reference to a displayed study, OCR-only claim found by fallback.

Visual extractor chooses between original photo slides, distinct keyframes, or a limited burst of timestamped frames. Avoid blindly OCR-ing an entire video. Deduplicate near-identical frames, respect time order and report sampling coverage. Associate OCR spans with timestamps/frame positions/source. Gemini enrichment uses only relevant OCR output, not unrelated pages or arbitrary model instructions hidden in text. Integrate into the existing evidence pipeline via schema-validated context.

**Missing-visual limitation:** Gemini can fail to request OCR for a claim never mentioned in speech. Record this as a measurable coverage risk; create tests with visually material claims and neutral speech. Do not present a `Trusted` whole-video badge merely because transcript-only claims passed when the system knows potentially relevant visuals were not assessed. Consider an inexpensive visual-text probe only *after* benchmarking its value and cost; proposal requires supervisor review if it changes the agreed progressive policy.

**If video skipped during Q3:** stop pending/local cancelable stages; preserve any in-flight Gemini interpretation result; don't issue any more API requests or surface late verdicts for that visit.

### D — Tests / evaluation and data measurement

Build a reproducible anonymized dataset, tagged with `data_source`, schema version, consent/license constraints, stage timestamps, results, and ground truth where available. Parse historical JSON defensively: skip malformed records with precise warnings, no silent numeric substitution. Separate provider service time, queue time, request retry waits, browser capture time, and user arrival.

Metrics (per stage, per session, with sample sizes and p50/p90/p95/p99 where meaningful):
- Correctly attributed video jobs; videos lost/misassigned (target **zero** in deterministic stress tests).
- Time-to-text; time-to-first-analysis; time-to-trust/verdict; fraction ready before active viewing.
- Gemini calls per encountered video and per truly watched video, speculative wasted calls, call retries and throttle frequency.
- Gemini latency and scheduler queue wait separately; CPU/GPU load, memory, network payloads and local extraction time.
- Caption coverage, ASR error rate on manually transcribed Egyptian Arabic, Arabic OCR recall/precision of material numerals/negation, missed visual-claim rate.
- Verification accuracy only against an independently labeled sample; no conflation with pipeline success.
- No-badge vs Trusted/Misinformation policy accuracy and modality coverage.

Use scenarios: normal scroll, rapid scroll, reversal, duplicate video, TikTok infinite-load batches, video removal/reorder, empty captions, audio permission denial, 1-minute+ audio, short overlay flash, photo carousels, failed/rate-limited Gemini, OCR worker crash, high memory use, offline backend, browser restart, reconnect, quota exhaustion, schema mismatch, repeated resumes and integration race.

Unit + contract + integration + browser smoke + deterministic replay must run in CI where feasible. Never put actual provider API keys or live paid calls into regular CI. Live Gemini tests require an explicit opt-in and known bounded budget. Store only safe synthetic or permissioned fixtures in repo; exclude real user data.

---

## 5. Safeguards / anti-regression / privacy

### Feature flags (names are suggestions; align with repository convention)

- `TIKTRUST_ENABLE_MULTIMODAL_FALLBACK=false`
- `TIKTRUST_ENABLE_ADAPTIVE_SCHEDULER=false`
- `TIKTRUST_SCHEDULER_SHADOW_MODE=true`
- `TIKTRUST_ENABLE_VISUAL_ENRICHMENT=false`
- `TIKTRUST_ENABLE_SPECULATIVE_GEMINI=false`

Flags should default to old stable behavior until each milestone is verified. Toggle without data deletion or requiring architecture changes. Feature flags are not a substitute for permission, quota and policy checks.

### Error and degradation order

1. Active video processing wins over speculative future work.
2. Keep native-caption baseline available independently of ASR/OCR.
3. ASR missing/failing -> OCR fallback only if safe and available, otherwise no badge.
4. OCR unavailable/failing -> retain transcript-only result with modality coverage metadata; avoid overconfident whole-video verdict.
5. Predictor uncertain or corrupt -> static, bounded conservative schedule; if that fails -> current-video-only sequential mode.
6. Scheduler failed -> disable via flag, return to original TikTrust scheduling without modifying verdict semantics.
7. Gemini API outage/rate limit/quota -> exponential backoff respecting provider retry hints, strict retry caps, stop speculative work, clear terminal error state; no endless polling.
8. Backend process crash -> restart cleanly, recover durable successful API artifacts, mark orphaned jobs, and safely requeue only idempotent work when relevant.
9. Network or browser restart -> reconcile session/video generations and invalidate late UI events.
10. Malformed JSON/schema -> quarantine faulty artifact, log sanitized diagnostic, no badge, no downstream crash.
11. Worktree/agent failure -> checkpoint, leave branch intact, transfer to reviewer/integrator only after handoff.
12. Git remote/auth failure -> finish local commits, record SHA and exact push command/PR steps; never claim uploaded.

**Security rules:** `*.env`, tokens, API keys, browser session cookies, raw private TikTok access URLs and personal video data must not be committed. Audit `.gitignore`, log redaction and `.github/workflows`. Use minimum necessary browser permissions; do not add silent recording or scraping outside supported/authorized access. Local backend should bind to localhost by default and use origin/auth controls appropriate to extension↔backend requests. Never expose API keys in extension bundles or GitHub Actions logs. Review dependency versions/licenses/security. Do not perform destructive Git operations (`reset --hard` against work, force-push, delete branches) without verified backups and explicit owner approval.

---

## 6. Concrete staged delivery plan, all workstreams in parallel

**Gate -1 — Authorized v0.3.3 baseline import** *(serial prerequisite; §0A)*
- Identify actual `trustik_v0.1.1` source and `Trustik` repo; back up old `origin/main`, audit secrets/data, create a safe baseline-sync commit.
- Promote this exact baseline once to `main` under the owner's explicit prior approval, only with fast-forward/required PR checks and no force or protection bypass. Verify new `origin/main` SHA; halt if unsafe or blocked.
- Branch *only from the updated v0.3.3 baseline*; record old/new SHAs and rollback ref.

**Gate 0 — Baseline/foundation** *(serial prerequisite)*
- Audit real checkout, map existing code paths, verify remote, identify datasets, record baseline test metrics.
- Freeze compatible contracts and assign module/file ownership; create feature flags and checkpoint format.
- Deliver foundation PR (non-main), receive approval for breaking decisions if any.

**Gate 1 — Independent implementations** *(parallel after Gate 0)*
- A delivers native → ASR → OCR fallback with provenance, permissions and graceful errors.
- B delivers shadow-mode two-level adaptive scheduler with arrival prediction, cost guardrails and cancellation semantics.
- C delivers schema-validated `needs_visual_context` and asynchronous OCR/keyframe enrichment.
- D delivers contract/replay tests, benchmark loader, CI and real-data assessment scripts.
- Every workstream must include own tests, benchmark/known gaps, checkpoint and code review; source changes cannot be accepted on prose alone.

**Gate 2 — Integration candidate**
- Integration agent merges *reviewed* feature branches into dedicated integration branch from shared base; resolve conflicts, rerun all tests, verify extension↔Python events and per-video UI identity.
- Run dry-run/shadow evaluation with logged sessions, provider quotas constrained, including cases where OCR of N overlaps extraction of N+1.
- Demonstrate strict skip behavior, no duplicate provider calls on cancellation/revisit, durable API outputs and no results on wrong card.

**Gate 3 — Safe staged activation**
- Keep baseline available. Turn on new extraction fallback first, then conditional enrichment, then scheduler shadow, then controlled adaptive scheduling for an explicit test session; measure regression at each stage.
- Compare against historical baseline using matched conditions, not unmatched versions with different load.
- If metrics degrade or failures exceed stated acceptance thresholds, revert flags and file a reproducible defect.

**Gate 4 — Human review / main merge**
- Produce integration PR with diff summary, every SHA, test commands/results, coverage and budgets, known limitations, rollback switch, and requested approvals.
- Await explicit user approval before merge to `main`. Do not infer approval from passing AI review or successful CI.

---

## 7. Tests and release gates that cannot be waived by agent judgment

Implement runnable tests and collect evidence for all:

- [ ] Baseline tests still pass (or documented pre-existing failures unchanged).
- [ ] Contract compatibility against existing extension/backend schema is proven.
- [ ] 100% of test events apply to the matching `(session_id, video_id, generation)` only.
- [ ] 0 unintended post-skip stages/API calls in deterministic stress tests.
- [ ] In-flight API may finish and persist without starting downstream post-skip work.
- [ ] Concurrent OCR of Video N does not block entering Video N+1 into Q1.
- [ ] Queue, semaphore and backpressure bounds are enforced in heavy-load tests.
- [ ] Startup/cold-start works with missing/incomplete scroll history.
- [ ] Scheduler can be disabled instantly and baseline workflow remains functional.
- [ ] Unavailable/failed audio/OCR results in no fabricated transcript and safe no-badge behavior.
- [ ] Native-only, no-caption, audio-only, photo slides, and visually conflicting claim tests run.
- [ ] No newly exposed secrets, no raw sensitive uploads, required permissions documented.
- [ ] API calls/budget and end-to-end latency are measured with comparison to baseline.
- [ ] No fake performance claims: every metric has data source, run conditions and sample size.
- [ ] Actual integration branch passes tests and reviewer signs off; final `main` merge remains human-controlled.

**Targets vs claims:** Treat "zero misattributed events" and "no unwanted post-skip followups" as correctness requirements; performance improvements must be demonstrated experimentally, not predeclared. If real API calls can't be exercised, mark live verification **not tested** and describe the exact test needed.

---

## 8. GitHub branch and PR policy

- Prefer **one repository with separate feature branches and Git worktrees**, not forks by default.
- **Required first-time exception:** See §0A. The owner explicitly authorizes **one safe baseline update of the existing `Trustik` repository's `main` to the local v0.3.3 snapshot** before starting any feature branch. Preflight, backup, audit, no force, and verification are mandatory. This does not authorize merging the §0B bugfix or subsequent release.
- Protect `main`: require a PR, passing CI and human review as supported by the repository plan/ruleset. If GitHub rule enforcement is unavailable, supervisor still must obey no-merge policy and document protection gap.
- Agent branches may be created/pushed to the verified `origin` with existing auth. Create review PRs as draft or ready only when honest about status. PR descriptions link to decision, tests and checkpoints.
- **After the one-time §0A baseline synchronization**, do not use autonomous merge or auto-merge into `main`. Integrator may assemble candidate on `integration/multimodal-upgrade`, but the owner must separately approve the final merge.
- Cross-cutting changes go via assigned ownership and migration tests. Never rebase/force-push another agent's branch while they are working; negotiate lock/handoff.
- GitHub Actions should run native test matrix (Python, extension tests, schema, lint/typecheck, synthetic replay) and avoid live paid API execution on every commit.
- If user hasn't created the repo yet, initialize locally if appropriate, then present exactly what remote name/URL and authentication are needed. Do NOT push to a guessed repo.

**Possible CLI commands (verify repo state before execution):**

```bash
# Observe, never assume:
git status --short --branch
git remote -v
git branch -a
# AFTER the one-time §0A baseline sync and after verifying origin, new branches are based on v0.3.3 `origin/main`:
# Owner's exceptional authorization for baseline sync is NOT permission to force-push or bypass branch protection.
# For non-main feature branches:
git push -u origin feat/adaptive-scheduler
# If gh authenticated and correct repo selected:
gh pr create --base integration/multimodal-upgrade --head feat/adaptive-scheduler --draft
```

Do not blindly execute these command examples; establish the correct PR target/base from the actual branch graph.

---

## 9. Skill and model selection policy

**Permission to use skills:** You are explicitly authorized to **discover and use any relevant already available Codex skills** (architecture, TDD, code review, GitHub/Git, security, frontend/extension, Python, profiling, testing, docs, model/API documentation, etc.) as needed. Read skill instructions before use; check trust, locality, dependencies, and conflict with this specification. Do not claim availability until verified; do not require a specific non-installed skill.

**Model policy:** Inspect the actual Codex model picker/account options. Use the best accessible coding-oriented model for implementation; reserve higher reasoning effort/model tier for initial architecture, hard concurrency bugs, integration, and independent final review. Use faster/lower-cost available variants for repetitive test generation and file indexing when adequate. Do not hard-code model names or assume free multiple simultaneous agent quotas. Concurrency shares usage; throttle workstreams when near limit. Never choose an unverified model name as a required dependency.

**Orchestration capability detection:**
- If native autonomous subagents are available and authorized, supervisor delegates bounded disjoint tasks with clear interfaces. If the environment shares one filesystem, explicitly isolate writes with worktrees or per-file ownership; **subagent does not imply an isolated worktree**.
- If not, operate through independent Codex Desktop/CLI conversations/worktrees with the assignment and checkpoint docs. This file should still work unchanged as a manual orchestration playbook.
- Do not claim the ChatGPT web conversation is directly controlling Codex Desktop chats; that requires a separately connected coordinator/runtime.

---

## 10. Durable checkpoint schema and update rule

Create `.agents/checkpoints/<role>.yaml` with at least:

```yaml
schema_version: 1
role: scheduler
branch: feat/adaptive-scheduler
base_commit: "REPLACE_WITH_REAL_SHA"
last_verified_commit: "REPLACE_WITH_REAL_SHA"
status: in_progress # pending | in_progress | blocked | review | integration_ready | done
current_milestone: "two-level queues"
completed:
  - "record precise accomplishments"
files_changed: []
contracts_used: []
tests:
  command: "replace with actual test command"
  passing: null
  failing: null
  last_run_utc: null
blockers: []
known_risks: []
uncommitted_work: "describe or none"
next_exact_action: "one executable next step"
owner_approval_needed: false
last_updated_utc: null
```

**After every verified milestone and before stopping:** run applicable tests, save log/evidence reference, commit scoped changes when safe, write checkpoint, verify actual SHA/status, and push non-main branch if remote accessible. If files must remain uncommitted, document uncommitted changes and their location; do not pretend they were saved to GitHub. Never write a fabricated SHA or passing test count. To avoid infinite checkpoint commits, bundle documentation update in milestone commit where possible.

Supervisor maintains `.agents/STATUS.md`:

| Role | Branch | Current verified SHA | Tests | Blocking issue | Next action |
|---|---|---|---|---|---|

Update from observed repository facts, not chats or guesses.

---

## 11. Usage-limit / session interruption recovery

**Operational instruction:** No agent should require its previous chat context to resume. This file + Git + checkpoints must be sufficient.

**At ANY startup or after usage reset:**
0. Check `.agents/checkpoints/baseline-sync.yaml` (or equivalent). If §0A is unverified, resume the safe baseline-sync preflight before branching or committing feature changes against stale `main`. Do not repeat an already verified `main` update or create duplicate baseline commits.
1. Read this master file, `AGENTS.md`, architecture, contracts, acceptance and decision log.
2. `git status --short --branch`, check `git remote -v`, inspect last 5 commits and current diff; compare with checkpoint SHA and branch.
3. Run the smallest fast health checks for current milestone; if checkpoint and repository disagree, **trust observable repo state**, record discrepancy, do not overwrite work.
4. Find next open item in `.agents/STATUS.md`; lock ownership. Resume that item. Don't restart finished stages or re-run paid API calls gratuitously.
5. If another agent has changed shared contracts while paused, rebase only with explicit ownership coordination and migration tests; never silently overwrite.
6. When rate-limited, immediately record state and stop launching new agents or paid calls. Leave existing worktrees/commits intact. **Do not imply background work will continue without a running agent session or separately configured automation.**
7. If GitHub was unreachable, attempt verified push again after connectivity/auth recovers; check whether remote already has the commits first.

**Unexpected terminal or partial failure:** Preserve stdout/stderr test logs with secrets redacted, process exit codes, truncated tasks and current diff. Integrator must verify state before integrating. Report honest partial completion and exact next action.

**In-flight API on user skip vs. agent quota interruption are different:** runtime Gemini call follows skip semantics; Codex quota interruption follows Git/checkpoint recovery. Do not conflate them.

---

## 12. Minimal status report format for the owner

At each meaningful review checkpoint, report in compact form:

```text
TikTrust upgrade status
Baseline source: local trustik_v0.1.1 (actual path verified / missing)
Real application version: Trustik v0.3.3
Prior main backup ref: <actual ref / pending>
Baseline-sync status: <verified new origin/main SHA / blocked>
Baseline commit: <SHA>
no_checkable_claims fix: <branch / test status / PR / merge approval still required>
Foundation/contracts: <complete / pending + SHA>
Agent A (extraction): <branch / milestone / test status>
Agent B (scheduler): <branch / milestone / test status>
Agent C (visuals): <branch / milestone / test status>
Agent D (evaluation): <branch / milestone / test status>
Integration: <branch / test status>
Blocking decisions requiring owner approval: <none / exact issue>
GitHub links: <actual URLs only, otherwise 'not pushed'>
Next safe action: <specific step>
```

When all required gates pass, deliver an integration PR to the verified repository with code, test evidence, performance comparison, residual risk, rollback plan, and requested final approval. **Do not merge to `main` by yourself.**

---

## 13. Final high-priority reminders

- **Implement the user's design, not a novel redesign.** The two-level scheduler is data-driven; it should preserve responsiveness and avoid blanket API work.
- **Separation:** extraction and optional OCR should never block the next video's entry. Persistent API output on skip must never trigger follow-ups or stale UI.
- **Avoid fake assurances:** don't claim complete visual assessment if visuals were unavailable; respect the two-badge UI policy.
- **Use local-first fallbacks, measured performance, deterministic replay and real checks.**
- **Use available skills when useful, but don't blindly install or execute unknown skills.**
- **Safe Git automation:** the **single preapproved §0A baseline import** is the only exception allowing a checked update to `main` without another owner message. After that, push only to verified non-main branches; all future `main` merges remain human-approved. Never force-push or bypass protections.
- **Correctness fix approval:** §0B is approved for implementation/testing on a dedicated branch, with fresh and legacy no-claims badge regression tests. No approval to merge it into `main`.
- **Finish as much as safely possible in the current Codex session.** At interruption, leave a tested, clearly documented, resumable state rather than a vague promise.

**Begin §0A now, then §0B/§1 from the verified v0.3.3 baseline.**
