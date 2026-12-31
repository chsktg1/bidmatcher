# Fixture provenance

- grants.json: recorded from POST https://api.grants.gov/v1/api/search2 with {"oppNum":"26-503","rows":1,"oppStatuses":"posted"}. Removed token, facets and request echo; preserved the hit and pagination fields.
- sam.json: excerpt of [GSA's recorded v2 example 1](https://open.gsa.gov/api/get-opportunities-public-api/), restricted to consumed fields, with pagination normalized to one record. No contact or award details.
- The test suite derives synthetic IT variants, deadlines, detail responses and model completions from these envelopes. No paid provider or authenticated SAM response is represented as a live test.
