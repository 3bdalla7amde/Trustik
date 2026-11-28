# API documentation used for implementation (checked 2026-11-17)

- [Gemini generateContent REST and JSON schema support](https://ai.google.dev/api/generate-content)
- [Gemini structured output](https://ai.google.dev/gemini-api/docs/structured-output)
- [Serper Search API](https://serper.dev/)

Provider account limits, pricing and model availability may change. No Gemini API key was available to perform live tests during packaging. The bundled tests use deterministic mocks only.

- [Google Fact Check Tools Claim Search](https://developers.google.com/fact-check/tools/api/reference/rest/v1alpha1/claims/search)

## Passage-mode source registry

The baseline keeps its existing source policy. Passage mode uses the code-owned registry and records the resulting provenance on each source. Set `SOURCE_REGISTRY_FILE` to a JSON file containing reviewed entries. A configured file supplies the complete allowlist and report registry. With the setting blank, the trusted hosts come from `FACTCHECK_REPUTABLE_SITES` and their conventional `www` aliases. There are no default primary-record or reviewed-report entries.

| Tier | Acceptance and use |
|---|---|
| Tier 1 | Exact HTTPS host on the allowlist. Map aliases and related hosts to the same publisher ID. A directly matching published review from the configured fact-check list retains the existing single-review gate. Ordinary web passages require the configured number of distinct reviewed reports and publishers. |
| Tier 2 | Exact registered URL for a reviewed official record or originating publication outside the allowlist. An operator establishes ownership and provenance before adding the record and saves a verification reference. A source can settle a claim alone only when the validated passage stance, verbatim excerpt, normalized proposition and time reference match its reviewed claim scope. Use a resolved year or ISO date for time-bound approvals. |
| Unverified | Context only for the policy. A display name, model statement, government-looking domain, or lookalike subdomain supplies no authentication. |

This synthetic example shows the registry shape. Use `reports` entries without `primary_kind` to record the reviewed origin of an ordinary trusted passage. Only include records and claim scopes you have checked yourself.

```json
{
  "schema_version": "1",
  "trusted_hosts": {
    "newsroom.invalid": "example-newsroom",
    "www.newsroom.invalid": "example-newsroom"
  },
  "reports": [
    {
      "url": "https://records.city.invalid/minutes/23",
      "publisher_id": "example-city-clerk",
      "originating_report_id": "council-minutes-23",
      "verification_reference": "https://directory.invalid/example-city-clerk",
      "primary_kind": "official_record",
      "primary_claims": [
        {
          "text": "The council approved twelve appointments.",
          "stance": "supports",
          "quote": "Twelve appointments were approved."
        }
      ]
    }
  ]
}
```

Independence grouping uses canonical URLs, shared reviewed report IDs, explicit syndication attributions for recognized wire services, and matching snippets. The URL normalization removes fragments and known tracking parameters and preserves the resource path and substantive query order. It compares normalized tokens for exact matches and flags excerpts with at least eight tokens each and at least 90% similarity. Matching model origin hints may merge candidates. Only reviewed provenance can establish an independent report for corroboration. Conflicting reviewed origins are flagged and withheld from that gate.

The registry represents operator-reviewed provenance and snippet matching remains provisional. A search result may omit its byline, link to a redirect, truncate relevant details, or repeat a report in a different language. The passage policy records unknown origins and may abstain when coverage is insufficient. Full-page retrieval and verification are separate work.
