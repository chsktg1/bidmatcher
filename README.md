# bidmatcher

A narrow AI clerk that reads public bid data overnight and hands a human a checked shortlist by morning.

[Sample digest](examples/2026-12-30.md) · [CSV](examples/2026-12-30.csv) · [CI](https://github.com/chsktg1/bidmatcher/actions/workflows/ci.yml) · [MIT](LICENSE)

**Draft only.** No submission, email, outreach, attachment downloads or agent tools. A BID means “review this first,” not “you are eligible.” The samples use synthetic IT notices, placeholder links and deterministic scores, not real solicitations.

## Quickstart

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```sh
git clone https://github.com/chsktg1/bidmatcher.git
cd bidmatcher
uv sync --locked
uv run pytest -q              # offline, no credentials
uv run python -m bidmatcher   # live public search
```

With no keys the public grant search still runs. Expect a sparse or empty digest under the strict IT rules. For contract coverage, request a [SAM public API key](https://open.gsa.gov/api/get-opportunities-public-api/) and supply it as SAM_API_KEY. To enable scoring, set LLM_PROVIDER to openai or anthropic, LLM_MODEL to a model ID available to your account, and the corresponding OPENAI_API_KEY or ANTHROPIC_API_KEY. Use your shell's secret manager, not config.yaml. No dotenv file is loaded.

```sh
# Example for an account with a compatible Chat Completions model
export LLM_PROVIDER=openai
export LLM_MODEL=gpt-4o-mini
uv run --locked python -m bidmatcher
```

[OpenAI](https://platform.openai.com/docs/api-reference/chat/create) requires a model supporting strict JSON schema. [Anthropic](https://platform.claude.com/docs/en/api/messages/create) receives the same schema in the prompt. Both use local Pydantic validation. Model requests may cost money: the cap limits display, not calls. Only the company description, capabilities, title, NAICS and eligibility text go into the scoring prompt, not raw payloads, source credentials or contact fields.

## Architecture

```mermaid
flowchart TD
    G[Grants.gov search2 + detail] --> R[Redact secrets and archive JSON]
    S[SAM.gov v2 if configured] --> R
    R --> V{Feed valid and nonempty?}
    V -->|no| B[BLOCKED + payload preview]
    V -->|yes| F[Window, title, NAICS, deadline, dedupe]
    F --> P[Read-only provider]
    P --> J{Schema and literal quote}
    J -->|invalid once| P
    J -->|invalid twice| H[Needs human]
    J -->|valid| A[Rank BID before MAYBE]
    A --> C[Check raw URL, due date and invariants]
    H --> C
    C --> D[Markdown, CSV and JSONL]
    B --> D
```

- [Grants.gov search2](https://grants.gov/api/common/search2) is queried per keyword with posted status. Its documented hits have openDate and closeDate but no notice URL or NAICS. For recent matching titles, [fetchOpportunity](https://www.grants.gov/api/common/fetchopportunity) supplies a synopsis joined by ID. Only a literal HTTPS .gov link and an explicitly labeled NAICS code in synopsis or eligibility text can qualify. This may be a supporting agency link, not a landing page. A grant ID is never turned into a URL. Most grants will not qualify.
- [SAM Get Opportunities v2](https://open.gsa.gov/api/get-opportunities-public-api/) is queried by NAICS and date range, with local title matching. The adapter follows the v2 example spelling responseDeadLine, uiLink and typeOfSetAsideDescription. A set-aside is evidence, not the complete solicitation. Verify the full notice manually.
- The source boundary is all searches for one agency feed. Zero hits for one term is normal; zero across the entire enabled source blocks it. Pagination uses record offsets for Grants and page indices for SAM, with a 100-page guard per query. No partial pages from a blocked source are ranked.
- Dates use UTC calendar days including today. Date-only deadlines mean midnight UTC, deliberately conservative. Ambiguous timestamps without offsets are rejected. Within 72 hours includes exactly 72; rush mode never reopens an expired listing. Duplicate titles ignore case and repeated whitespace; the first eligible record wins, SAM first.
- Scores are integers 0–5. SKIP is counted but omitted. BID precedes MAYBE, then higher fit and earlier deadline. Needs human is separate and uncapped. The model cannot write source fields. It sees metadata, not full procurement documents.

## Configuration

Edit [config.yaml](config.yaml). Quote six-digit codes. Keywords are case-insensitive title substrings; any one matching phrase and any one allowed NAICS code suffice.

```yaml
company: Small US managed IT services and custom software development firm.
capabilities:
  - Cloud migrations and managed infrastructure
  - Web applications and API integration
  - Service desk and endpoint support
naics: ["541511", "541512", "541519"]
keywords: ["managed services", "software development", "IT support", "software"]
lookback_days: 7
cap: 15
rush_ok: false
```

## Outputs and failure modes

| Condition | What happens |
| --- | --- |
| Missing SAM key | SAM skipped visibly, not a failed feed |
| Empty source, invalid JSON, wrong fields, inconsistent pages, HTTP error or timeout | BLOCKED, reason and first 200 characters after redaction when available; other source may still render; exit 1 |
| Valid data but no matching records | Empty shortlist, rejection counts, exit 0 |
| URL or due date missing, malformed or changed | Drop and flag in evidence, never substitute a model value |
| Missing eligibility or unavailable provider | Needs human with original source and deadline |
| Invalid JSON, extra URL, bad score, multi-sentence reason or ungrounded quote | Retry once, then Needs human |
| Final output invariant fails | Suppress opportunity rows, BLOCKED and exit 1 |
| Invalid configuration or local I/O error | JSON diagnostic, exit 2; reports may be unavailable |

- **data/raw/YYYY-MM-DD/**: local response snapshots with credential redaction. Malformed bodies are retained as text. Reruns can overwrite matching page files; keep these private.
- **reports/YYYY-MM-DD.md and .csv**: same-day reruns replace drafts. CSV has a Section column; filter on Decision for opportunity rows. Compliance evidence tests the displayed rows, not the truth of model judgments. When there are zero rows the row checks are vacuous.
- **logs/YYYY-MM-DD.jsonl**: append-only run summaries mirrored to stdout. Fetched counts hits before deduplication on validated feeds; filtered counts survivors; scored counts validated scores including SKIP; dropped includes filter rejects, SKIP and overflow. Blocked counts failures, not individual malformed notices.

## Daily operation

[Daily digest](.github/workflows/daily.yml) runs at 09:17 UTC on main or manually from Actions. Set repository **Actions secrets** for the keys and **Actions variables** for LLM_PROVIDER and LLM_MODEL. Allow the workflow to write contents and push to main. The final step commits only dated reports and logs, even after a blocked run; a failed generation step still fails the job. Runner raw files are ephemeral.

**Public repository warning:** reports, rejection titles, error previews and model reasons become public. Keep credentials and confidential capabilities out of the repository. Use a private fork for sensitive profiles and review the scheduled workflow before enabling provider keys.

## Docker and development

```sh
docker build -t bidmatcher .
mkdir -p data reports logs
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/data:/app/data" -v "$PWD/reports:/app/reports" -v "$PWD/logs:/app/logs" \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -e SAM_API_KEY -e LLM_PROVIDER -e LLM_MODEL -e OPENAI_API_KEY -e ANTHROPIC_API_KEY bidmatcher

uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest -q
```

Python 3.12, direct pins plus uv.lock. CI checks formatting, lint, strict typing, socket-disabled tests and the image build on pushes and pull requests. See [fixture provenance](tests/fixtures/README.md) for the recorded data and synthetic variants.
