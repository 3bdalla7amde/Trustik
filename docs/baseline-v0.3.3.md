# Trustik v0.3.3 baseline

The source directory is named `TikTrust-v0.1.1`. The owner identifies the application snapshot as v0.3.3. The extension package retains its component version 0.1.3.

| Source in snapshot | Repository destination |
| --- | --- |
| `extension/` | `extension/` |
| `backend_v0.3.2/backend/` | `backend_v0.3.2/backend/` |
| `CHANGES-v0.1.1.md` | Historical change notes at the root |

The packaged release matches the selected unpacked source files byte for byte. The repository also includes the supplied v1.1 execution plan, ignore rules, and a separate scheduler measurement note. The import adds files and preserves the prior README and historical `TikTrust-v0.1/` tree. That historical tree already included an SQLite database.

## Recovery

The remote is `3bdalla7amde/Trustik`. The backup ref `backup/pre-v0.3.3-d6f9e09` points to the old main commit `d6f9e09009f2f4b89b3869461b1006ca40764c5c`. To restore the pre-import contents, branch from the current main commit and run `git revert <baseline-import-sha>`. Review the resulting diff through the normal PR process.

## Exclusions

The original local snapshot retains credentials, runtime SQLite and JSONL data, session logs, caches, the ZIP containing those materials, a sibling backend outside the release ZIP, and a standalone historical patch. The private regression-ID list stays local. It is required for independent evaluation and associated tests. An evaluator with authorized access must supply the original `backend_v0.3.2/backend/evaluation/regression_video_ids.json` locally. Research exports and media outside the snapshot were excluded.

## Checks

The unmodified canonical snapshot was checked using Node 24.19.0 and Python 3.12.10. The extension suite passed 100 tests. The backend suite passed 378, skipped 1 and failed 10 with a writable Crawl4AI cache. Eight failures concerned fast article extraction and two concerned frozen checker replay identity. These results describe the local source with its private regression fixture available. A checkout without that fixture cannot perform the independent-evaluation checks. The import preserves the existing verification behavior, including the zero-claim handling scheduled for a separate bugfix.
