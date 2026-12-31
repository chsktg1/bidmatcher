import csv
import html
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import yaml

from .feeds import Blocked, Reader, verified
from .models import Config, Item, Score
from .scoring import Provider, Remote, assess


@dataclass(frozen=True)
class Row:
    item: Item
    result: Score | str

    def fields(self) -> list[str]:
        r = self.result
        return [
            r.recommendation if isinstance(r, Score) else "Needs human",
            str(r.fit_score) if isinstance(r, Score) else "",
            self.item.title,
            self.item.due,
            self.item.url,
            r.reason if isinstance(r, Score) else r,
            r.eligibility_quote if isinstance(r, Score) else "",
        ]


def reject(i: Item, c: Config, now: datetime) -> str:
    if not c.start(now) <= i.posted <= now.date():
        return "outside lookback"
    if not c.matches(i.title):
        return "keyword mismatch"
    if i.source == "sam" and (
        i.raw.get("active") == "No"
        or i.raw.get("type") in {"Award Notice", "Justification"}
    ):
        return "inactive or not open for bids"
    if not verified(i):
        return "unverified URL or due date"
    if not set(i.codes).intersection(c.naics):
        return "NAICS missing or not allowed"
    left = i.deadline() - now
    if left <= timedelta(0):
        return "expired"
    if not c.rush_ok and left <= timedelta(hours=72):
        return "within 72 hours"
    return ""


def md(value: str) -> str:
    return re.sub(
        r"([\\|*\x60\[\]_])",
        r"\\\1",
        html.escape(value, quote=False).replace("\n", " ").replace("\r", " "),
    )


def cell(value: str) -> str:
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def write(
    root: Path,
    now: datetime,
    counts: Counter[str],
    summary: list[str],
    blocks: list[str],
    flags: list[str],
    rows: list[Row],
    evidence: list[str],
) -> None:
    day = now.date().isoformat()
    for folder in ("reports", "logs"):
        (root / folder).mkdir(exist_ok=True)
    base = root / "reports" / day
    header = [
        "Decision",
        "Fit",
        "Title",
        "Due (source)",
        "Source",
        "Reason",
        "Eligibility quote",
    ]
    lines = [
        f"# Bidmatcher | {day}",
        "",
        "Draft only. Confirm eligibility and deadlines before deciding.",
        "",
        "## Summary",
        "",
    ]
    lines.extend("- " + md(v) for v in summary)
    lines.extend("\nBLOCKED: " + md(v) for v in blocks)
    with base.with_suffix(".csv").open("w", newline="", encoding="utf8") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["Section", *header])

        def note(section: str, s: str) -> None:
            out.writerow([section, "", "", "", "", "", cell(s), ""])

        for message in summary:
            note("Summary", message)
        for message in blocks:
            note("Status", "BLOCKED: " + message)
        for section in ("BID then MAYBE", "Needs human"):
            lines.extend(
                [
                    "",
                    "## " + section,
                    "",
                    " | ".join(header),
                    " | ".join(["---"] * len(header)),
                ]
            )
            selected = [
                r
                for r in rows
                if isinstance(r.result, str) == (section == "Needs human")
            ]
            for row in selected:
                fields = row.fields()
                out.writerow([section, *map(cell, fields)])
                formatted = list(map(md, fields))
                formatted[4] = f"[{row.item.source}](<{row.item.url}>)"
                lines.append(" | ".join(formatted).rstrip())
            if not selected:
                lines.extend(["", "None."])
        lines.extend(["", "## Compliance evidence", ""])
        for message in evidence + flags:
            lines.append("- " + md(message))
            note("Compliance evidence", message)
    base.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf8")
    event = json.dumps(
        {"event": "run", "at": now.isoformat(), **counts}, sort_keys=True
    )
    with (root / "logs" / f"{day}.jsonl").open("a", encoding="utf8") as log:
        log.write(event + "\n")
    print(event, flush=True)


def run(
    root: Path, cfg: Config, now: datetime, reader: Reader, provider: Provider
) -> int:
    counts = Counter(
        dict.fromkeys(
            [
                "fetched",
                "filtered",
                "scored",
                "dropped",
                "blocked",
                "needs_human",
                "skipped",
                "over_cap",
            ],
            0,
        )
    )
    blocks: list[str] = []
    flags: list[str] = []
    reasons: Counter[str] = Counter()
    unique: dict[str, Item] = {}
    sources = ["sam", "grants"] if reader.key else ["grants"]
    for source in sources:
        try:
            items = reader.read(source, cfg, now)
        except Blocked as exc:
            blocks.append(str(exc))
            continue
        counts["fetched"] += len(items)
        for item in items:
            why = reject(item, cfg, now)
            if not why and item.key in unique:
                why = "duplicate title"
            if why:
                reasons[why] += 1
                if why == "unverified URL or due date":
                    flags.append(f"Dropped {source}: {item.title} ({why})")
                continue
            unique[item.key] = item
    counts["filtered"] = len(unique)
    ranked: list[Row] = []
    human: list[Row] = []
    for item in unique.values():
        result = assess(provider, cfg, item)
        if not verified(item):
            reasons["failed final provenance"] += 1
            flags.append(
                f"Dropped {item.source}: {item.title} (failed final provenance)"
            )
        elif isinstance(result, str):
            human.append(Row(item, result))
        else:
            counts["scored"] += 1
            if result.recommendation == "SKIP":
                counts["skipped"] += 1
            else:
                ranked.append(Row(item, result))
    ranked.sort(
        key=lambda r: (r.result.recommendation, -r.result.fit_score, r.item.deadline())
        if isinstance(r.result, Score)
        else ("", 0, now)
    )
    rows = ranked[: cfg.cap] + human
    counts.update(
        needs_human=len(human),
        blocked=len(blocks),
        over_cap=max(0, len(ranked) - cfg.cap),
    )
    counts["dropped"] = sum(reasons.values()) + counts["skipped"] + counts["over_cap"]
    checks = {
        "Enabled feeds valid and nonempty": not blocks,
        f"Posted {cfg.start(now)} through {now.date()}": all(
            cfg.start(now) <= r.item.posted <= now.date() for r in rows
        ),
        "Keyword match": all(cfg.matches(r.item.title) for r in rows),
        "Allowlisted NAICS": all(
            set(r.item.codes).intersection(cfg.naics) for r in rows
        ),
        f"Open deadline; rush_ok={cfg.rush_ok}": all(
            r.item.deadline() > now + timedelta(hours=0 if cfg.rush_ok else 72)
            for r in rows
        ),
        "Distinct titles": len({r.item.key for r in rows}) == len(rows),
        "Source URL and deadline bound to same raw record": all(
            verified(r.item) for r in rows
        ),
        "Validated scores and literal quotes": all(
            isinstance(r.result, Score)
            and r.result.eligibility_quote in r.item.eligibility
            for r in ranked
        ),
        f"BID before MAYBE, cap {cfg.cap}": len(rows) - len(human) <= cfg.cap
        and [r.fields()[0] for r in ranked] == sorted(r.fields()[0] for r in ranked),
    }
    evidence = [
        ("PASS" if ok else "FAIL") + ": " + label for label, ok in checks.items()
    ]
    if not all(list(checks.values())[1:]):
        rows = []
        blocks.append("output invariant failed; rows withheld")
        counts["blocked"] = len(blocks)
    evidence.extend(f"Rejected: {k}: {v}" for k, v in sorted(reasons.items()))
    summary = [
        f"Fetched {counts['fetched']}; passed filters {counts['filtered']}; scored {counts['scored']}.",
        f"Shortlisted {len(rows) - sum(isinstance(r.result, str) for r in rows)}; Needs human {len(human)}.",
        f"Dropped {counts['dropped']} (including SKIP {counts['skipped']}, over cap {counts['over_cap']}).",
        f"Blocked {len(blocks)}. SAM "
        + ("enabled." if reader.key else "skipped (no key)."),
    ]
    write(root, now, counts, summary, blocks, flags, rows, evidence)
    return 1 if blocks else 0


def main() -> int:
    now = datetime.now(UTC)
    root = Path.cwd()
    try:
        cfg = Config.model_validate(yaml.safe_load((root / "config.yaml").read_text()))
        with httpx.Client(
            timeout=30, transport=httpx.HTTPTransport(retries=2)
        ) as client:
            reader = Reader(
                client,
                root / "data/raw" / now.date().isoformat(),
                os.getenv("SAM_API_KEY", "").strip(),
            )
            return run(root, cfg, now, reader, Remote(client))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"event": "BLOCKED", "reason": type(exc).__name__}))
        return 2
