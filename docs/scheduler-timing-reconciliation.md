# Historical analysis queue wait

Both v0.2 measurements use the elapsed milliseconds between the extension's `transcript_ready` and `analyze_sent` marks for a single video. The exports have zero video IDs in common. They describe different feed samples, and the original calculations also used different eligibility and percentile rules.

| Saved export under `.files/Video_assesser/` | Records | Calculation | Eligible | Median (ms) | p95 (ms) |
|---|---:|---|---:|---:|---:|
| `v0.2_trial1.json` | 210 | Original audit, both marks numeric, arithmetic median | 174 | 91,285.4 | — |
| `v0.2_trial1.json` | 210 | Extension debug report | 171 | 88,826.1 | 303,197.5 |
| `New folder/v0.2_trial.json` | 68 | Extension debug report | 53 | 134,585.3 | 288,920.5 |

Replaying both exports through `TikTrust-v0.1.1/extension/debug/stats.js` reproduced the historical median, p95, and count printed in the v0.2 section of `New folder/measurements.txt`. Use `measure(records).groups['Live backend'].timings['Analysis queue wait']`. This selects live responses, excludes videos with an extension timing attempt whose extractor ID begins with an underscore, and keeps finite, nonnegative differences. The percentile selects the sorted observation at one-based rank `ceil(p × n)`, with p expressed as a fraction. The original audit averaged the two middle values for its even sample.

These are historical queue delays among videos that reached request dispatch. Records missing the endpoint cannot contribute a measured delay. Neither export measures time until the viewer reaches the video. Scheduler calibration requires a representative run on the target version with recorded arrivals, queue state, skips and eligibility counts.

**Source fingerprints (SHA-256)**

- `v0.2_trial1.json` — `99509b1cb365cf40d31aa9722e48fedd9fb167d0de0683e612d47c40ad2a0ee9`
- `New folder/v0.2_trial.json` — `5cf790f037e1e31580ce3156a646fb5f11871f864c6b892717a1f1466bf87f5e`
