import csv
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from bidmatcher.feeds import Blocked, Reader, clean, verified
from bidmatcher.models import Config
from bidmatcher.pipeline import run
from bidmatcher.scoring import Remote

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
CFG = Config.model_validate(yaml.safe_load(Path("config.yaml").read_text())).model_copy(
    update={"keywords": ["software"], "naics": ["541511"]}
)
QUOTE = "Total Small Business Set-Aside (FAR 19.5)"
GOOD = {
    "fit_score": 5,
    "recommendation": "BID",
    "reason": "Custom software is a core capability.",
    "eligibility_quote": QUOTE,
}
DAY = "2026-12-30"


def fixture(name: str) -> dict[str, Any]:
    return dict(
        json.loads((Path(__file__).parent / "fixtures" / f"{name}.json").read_text())
    )


def notice(**updates: Any) -> dict[str, Any]:
    return {
        **fixture("sam")["opportunitiesData"][0],
        "title": "Software development",
        "postedDate": "2026-12-29",
        "naicsCode": "541511",
        "responseDeadLine": "2027-01-12T15:00:00-05:00",
        "type": "Solicitation",
        "typeOfSetAsideDescription": QUOTE,
        "uiLink": "https://sam.gov/opp/demo-1/view",
        **updates,
    }


class Stub:
    def __init__(self, *answers: str):
        self.answers = answers or (json.dumps(GOOD),)
        self.calls = 0

    def complete(self, prompt: str) -> str:
        assert "https://sam.gov" not in prompt
        self.calls += 1
        return self.answers[min(self.calls, len(self.answers)) - 1]


def execute(
    root: Path,
    records: list[dict[str, Any]] | None = None,
    model: Stub | None = None,
    grants: str | None = None,
    detail: dict[str, Any] | None = None,
    cfg: Config = CFG,
) -> tuple[int, str, dict[str, int]]:
    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.sam.gov":
            assert req.url.params["postedFrom"] == "12/24/2026"
            assert records is not None
            return httpx.Response(
                200,
                json={
                    "totalRecords": len(records),
                    "offset": 0,
                    "opportunitiesData": records,
                },
            )
        if req.url.path.endswith("fetchOpportunity"):
            return httpx.Response(
                200, json={"data": {"id": 361238, "synopsis": detail}}
            )
        return httpx.Response(
            200, text=grants if grants is not None else json.dumps(fixture("grants"))
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        reader = Reader(
            client, root / "data/raw" / DAY, "test-key" if records is not None else ""
        )
        status = run(root, cfg, NOW, reader, model or Stub())
    return (
        status,
        (root / f"reports/{DAY}.md").read_text(),
        json.loads((root / f"logs/{DAY}.jsonl").read_text().splitlines()[-1]),
    )


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not json",
        "[]",
        '{"errorcode":1}',
        "{}",
        '{"data":{"hitCount":0,"startRecord":0,"oppHits":[]}}',
        '{"data":{"hitCount":1,"startRecord":0,"oppHits":[]}}',
        '{"data":{"hitCount":1,"startRecord":0,"oppHits":[{}]}}',
        "x" * 200 + "SECRETTAIL",
    ],
)
def test_blocked(tmp_path: Path, bad: str) -> None:
    status, report, counts = execute(tmp_path, grants=bad)
    assert status == 1 and "BLOCKED: grants" in report and counts["blocked"] == 1
    assert "SECRETTAIL" not in report
    assert (tmp_path / f"data/raw/{DAY}/grants-0-0.json").read_text() == bad
    assert bad[:200] in (tmp_path / f"reports/{DAY}.csv").read_text().replace('""', '"')


def test_empty_sam(tmp_path: Path) -> None:
    status, report, _ = execute(tmp_path, [])
    assert status and "BLOCKED: sam: empty feed" in report


def test_no_key(tmp_path: Path) -> None:
    status, report, counts = execute(tmp_path)
    assert not status and "SAM skipped" in report and counts["fetched"] == 1


def test_partial_failure(tmp_path: Path) -> None:
    status, report, counts = execute(tmp_path, [notice()], grants="bad")
    assert status and "BLOCKED" in report and counts["scored"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"naicsCode": "236220"},
        {"naicsCode": None},
        {"title": "Roof repair"},
        {"postedDate": "2026-12-23"},
        {"postedDate": "2027-01-01"},
        {"active": "No"},
        {"type": "Award Notice"},
        {"responseDeadLine": "2027-01-02T12:00:00Z"},
        {"responseDeadLine": "2026-12-30T11:00:00Z"},
    ],
)
def test_filters(tmp_path: Path, change: dict[str, Any]) -> None:
    model = Stub()
    status, _, counts = execute(tmp_path, [notice(**change)], model)
    assert not status and not model.calls and counts["dropped"] == 2


@pytest.mark.parametrize(
    "change",
    [
        {"responseDeadLine": None},
        {"responseDeadLine": "nonsense"},
        {"uiLink": None},
        {"uiLink": "https://sam.gov.evil.com/x"},
        {"responseDeadLine": "2027-01-12T11:00:00"},
    ],
)
def test_drop_and_flag(tmp_path: Path, change: dict[str, Any]) -> None:
    _, report, counts = execute(tmp_path, [notice(**change)])
    assert (
        "Dropped sam" in report and not counts["filtered"] and not counts["needs_human"]
    )


def test_missing_deadline(tmp_path: Path) -> None:
    row = notice()
    del row["responseDeadLine"]
    _, report, _ = execute(tmp_path, [row])
    assert "unverified URL or due date" in report


def test_rush_never_reopens(tmp_path: Path) -> None:
    _, _, counts = execute(
        tmp_path,
        [
            notice(responseDeadLine="2026-12-31"),
            notice(title="Software expired", responseDeadLine="2026-12-29"),
        ],
        cfg=CFG.model_copy(update={"rush_ok": True}),
    )
    assert counts["scored"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://fake.invalid"},
        {"due_date": "2028-01-01"},
        {"fit_score": 6},
        {"fit_score": -1},
        {"fit_score": True},
        {"fit_score": "5"},
        {"reason": "Sentence one. Sentence two."},
        {"recommendation": "APPLY"},
        {"eligibility_quote": "Invented eligibility"},
        {"reason": "See https://fake.invalid."},
    ],
)
def test_invalid_score(tmp_path: Path, change: dict[str, Any]) -> None:
    model = Stub(json.dumps({**GOOD, **change}))
    status, report, counts = execute(tmp_path, [notice()], model)
    assert not status and model.calls == 2 and counts["needs_human"] == 1
    assert (
        "Invalid score" in report
        and "fake.invalid" not in report
        and "Invented" not in report
    )
    assert "https://sam.gov/opp/demo-1/view" in report


def test_retry_success(tmp_path: Path) -> None:
    model = Stub("{", json.dumps(GOOD))
    _, report, counts = execute(tmp_path, [notice()], model)
    assert model.calls == 2 and counts["scored"] == 1 and QUOTE in report


def test_garbage(tmp_path: Path) -> None:
    model = Stub("garbage")
    _, report, _ = execute(tmp_path, [notice()], model)
    assert model.calls == 2 and "after two attempts" in report


def test_no_quote(tmp_path: Path) -> None:
    model = Stub()
    _, report, _ = execute(tmp_path, [notice(typeOfSetAsideDescription=None)], model)
    assert not model.calls and "No eligibility text" in report


def test_rank_and_cap(tmp_path: Path) -> None:
    records = [notice(title=f"Software {n}") for n in range(18)]
    model = Stub(
        *(
            json.dumps({**GOOD, "recommendation": v})
            for v in ["MAYBE", "SKIP", "BID", "MAYBE"]
        )
    )
    _, _, counts = execute(tmp_path, records, model)
    with (tmp_path / f"reports/{DAY}.csv").open() as f:
        rows = [r for r in csv.DictReader(f) if r["Decision"]]
    assert (
        len(rows) == 15
        and rows[0]["Decision"] == "BID"
        and rows[1]["Decision"] == "MAYBE"
    )
    assert counts["skipped"] == 1 and counts["over_cap"] == 2


def grant() -> str:
    data = fixture("grants")
    data["data"]["oppHits"][0].update(
        openDate="12/30/2026", title="SOFTWARE  development"
    )
    return json.dumps(data)


DETAIL = {
    "opportunityId": 361238,
    "applicantEligibilityDesc": QUOTE,
    "synopsisDesc": "NAICS code: 541511 https://www.grants.gov/search-results-detail/361238",
}


def test_cross_source_dedupe(tmp_path: Path) -> None:
    _, report, counts = execute(tmp_path, [notice()], grants=grant(), detail=DETAIL)
    assert counts["scored"] == 1 and "duplicate title" in report


def test_grant_evidence(tmp_path: Path) -> None:
    _, report, counts = execute(tmp_path, grants=grant(), detail=DETAIL)
    assert counts["scored"] == 1 and "search-results-detail/361238" in report


def test_grant_id_mismatch(tmp_path: Path) -> None:
    status, report, _ = execute(
        tmp_path, grants=grant(), detail={**DETAIL, "opportunityId": 123}
    )
    assert status and "ID mismatch" in report


def test_raw_binding(tmp_path: Path) -> None:
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=fixture("sam"))
        )
    ) as client:
        item = Reader(client, tmp_path, "test-key").read("sam", CFG, NOW)[0]
        assert not verified(replace(item, due="2027-01-12"))
        item.raw["responseDeadLine"] = "2027-01-12"
        assert verified(replace(item, due="2027-01-12"))
        assert not verified(
            replace(item, due="2027-01-12", url="https://sam.gov/opp/fake/view")
        )


def test_redaction() -> None:
    raw = '{"accessKey":"","token":"abcd","url":"?api_key=test-key"}'
    result = clean(raw, "test-key")
    assert (
        json.loads(result)["accessKey"] == ""
        and "abcd" not in result
        and "test-key" not in result
    )


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_remote(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv(provider.upper() + "_API_KEY", "test-key")

    def respond(req: httpx.Request) -> httpx.Response:
        assert json.loads(req.content)["model"] == "test"
        if provider == "openai":
            assert json.loads(req.content)["response_format"]["json_schema"]["strict"]
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "ok"}}]}
            )
        assert req.headers["x-api-key"] == "test-key"
        return httpx.Response(200, json={"content": [{"text": "ok"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert Remote(client).complete("hello") == "ok"


@pytest.mark.parametrize(
    "change",
    [
        {"cap": 16},
        {"lookback_days": 0},
        {"naics": ["123"]},
        {"keywords": []},
        {"rush_ok": "yes"},
    ],
)
def test_config(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate({**CFG.model_dump(), **change})


@pytest.mark.parametrize("source", ["sam", "grants"])
def test_pagination(tmp_path: Path, source: str) -> None:
    def page(req: httpx.Request) -> httpx.Response:
        if source == "sam":
            offset = int(req.url.params["offset"])
            return httpx.Response(
                200,
                json={
                    "offset": offset,
                    "totalRecords": 2,
                    "opportunitiesData": [notice(title=f"Software {offset}")],
                },
            )
        start = json.loads(req.content)["startRecordNum"]
        envelope = fixture("grants")
        envelope["data"].update(startRecord=start, hitCount=2)
        return httpx.Response(200, json=envelope)

    with httpx.Client(transport=httpx.MockTransport(page)) as client:
        assert len(Reader(client, tmp_path, "test-key").read(source, CFG, NOW)) == 2
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_http_error_never_publishes_key(tmp_path: Path) -> None:
    def fail(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text=str(req.url))

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(Blocked, match="HTTP 429") as exc:
            Reader(client, tmp_path, "test-key").read("sam", CFG, NOW)
    assert "test-key" not in str(exc.value)
    assert "test-key" not in (tmp_path / "sam-0-0.json").read_text()


def test_csv_formula_and_markdown(tmp_path: Path) -> None:
    _, report, _ = execute(tmp_path, [notice(title="=Software | <br>")])
    assert r"\| &lt;br&gt;" in report
    assert "'=Software" in (tmp_path / f"reports/{DAY}.csv").read_text()


def test_sample_is_reproducible(tmp_path: Path) -> None:
    model = Stub(
        json.dumps(GOOD),
        json.dumps(
            {
                **GOOD,
                "recommendation": "MAYBE",
                "fit_score": 3,
                "reason": "The migration fits, but training capacity is unclear.",
            }
        ),
    )
    execute(
        tmp_path,
        [
            notice(),
            notice(
                title="Software migration and training",
                uiLink="https://sam.gov/opp/demo-2/view",
            ),
            notice(
                title="Software maintenance",
                uiLink="https://sam.gov/opp/demo-3/view",
                typeOfSetAsideDescription=None,
            ),
        ],
        model,
    )
    for ext in ["md", "csv"]:
        assert (tmp_path / f"reports/{DAY}.{ext}").read_text() == Path(
            f"examples/{DAY}.{ext}"
        ).read_text()
