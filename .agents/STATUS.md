# Gate 0 branch index

The baseline SHA below is the last common verified checkpoint. Read each branch for subsequent work.

| Role | Branch | Verified baseline | Gate 0 evidence | Next action |
|---|---|---|---|---|
| bugfix | `fix/no-checkable-claims` | `f8aef914df55` | Assigned | Replay fresh, historical and supported cases. Open a separate PR. |
| extraction | `feat/multimedia-extraction` | `f8aef914df55` | Assigned | Prove caption success skips local work, plus fallback and carousel behavior. |
| scheduler | `feat/adaptive-scheduler` | `f8aef914df55` | Assigned | Replay skip, revisit, quota and paid-in-flight outcomes. |
| visuals | `feat/conditional-visuals` | `f8aef914df55` | Assigned | Validate bounded targets and stale/invalid responses. |
| evaluation | `test/multimodal-evaluation` | `f8aef914df55` | Assigned | Publish sample counts and units, test fixture isolation and compare baseline. |
| integration | `integration/multimodal-upgrade` | `f8aef914df55` | Assigned | Merge reviewed commits on candidate branch and replay disabled/enabled scenarios. |
| foundation | `chore/agent-foundation` | `f8aef914df55` | 15 focused tests passed | Run contract and extension suites; publish non-main branch for review. |
