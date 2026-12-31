"""Read-only government adapters. Never follow URLs supplied by a notice."""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

import httpx

from .models import Config, Item

# https://grants.gov/api/common/search2 (startRecordNum counts records)
# https://www.grants.gov/api/common/fetchopportunity (join by opportunityId)
GRANTS = "https://api.grants.gov/v1/api/"
# https://open.gsa.gov/api/get-opportunities-public-api/ (v2 examples use
# responseDeadLine and typeOfSetAsideDescription; offset is a page index).
SAM = "https://api.sam.gov/opportunities/v2/search"


class Blocked(Exception):
    pass


def clean(text: str, key: str) -> str:
    if key:
        for variant in (key, quote(key, safe=""), quote_plus(key)):
            text = text.replace(variant, "[redacted]")
    return re.sub(
        r'(?i)((?:token|api_key|accessKey)"?\s*[:=]\s*"?)[^"\s&,}]+',
        r"\1[redacted]",
        text,
    )


def string(value: object) -> str:
    return value if isinstance(value, str) else ""


def grant_evidence(syn: dict[str, object]) -> tuple[str, tuple[str, ...], str]:
    # No NAICS or canonical UI link in search2. Only literal evidence counts.
    desc = string(syn.get("synopsisDesc"))
    eligibility = string(syn.get("applicantEligibilityDesc"))
    body = desc + " " + eligibility
    link = re.search(r"https://[\w.-]+\.gov/[^\s<>\"']+", body, re.I)
    codes = re.findall(r"\bNAICS(?:\s+code)?[\s:#-]+(\d{6})\b", body, re.I)
    return (link[0].rstrip(".,);") if link else "", tuple(codes), eligibility)


def verified(i: Item) -> bool:
    try:
        parts = urlsplit(i.url)
        i.deadline()
    except (ValueError, OverflowError):
        return False
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+\.gov/[^\s<>\\()\"'|]+", i.url):
        return False
    if i.source == "sam":
        return (
            parts.hostname in {"sam.gov", "www.sam.gov", "beta.sam.gov"}
            and i.url == i.raw.get("uiLink")
            and i.due == i.raw.get("responseDeadLine")
        )
    syn = i.synopsis or {}
    return (
        str(syn.get("opportunityId")) == str(i.raw.get("id"))
        and i.due == i.raw.get("closeDate")
        and i.url == grant_evidence(syn)[0]
    )


class Reader:
    def __init__(self, client: httpx.Client, folder: Path, key: str):
        self.client = client
        self.folder = folder
        self.key = key
        self.payload = ""

    def request(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        self.payload = ""
        try:
            if name.startswith("sam"):
                response = self.client.get(SAM, params={**params, "api_key": self.key})
            else:
                endpoint = (
                    "fetchOpportunity" if name.startswith("detail") else "search2"
                )
                response = self.client.post(GRANTS + endpoint, json=params)
        except httpx.HTTPError as e:
            raise Blocked(type(e).__name__) from None
        self.payload = clean(response.text, self.key)
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / f"{name}.json").write_text(self.payload, encoding="utf8")
        if not response.is_success:
            raise Blocked(f"HTTP {response.status_code}")
        data = json.loads(self.payload)
        if not isinstance(data, dict) or data.get("errorcode", 0) != 0:
            raise Blocked("invalid envelope or API error")
        return data

    def read(self, source: str, cfg: Config, now: datetime) -> list[Item]:
        try:
            return self._read(source, cfg, now)
        except (
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
            Blocked,
        ) as exc:
            reason = (
                str(exc)
                if isinstance(exc, Blocked)
                else "malformed JSON or feed fields"
            )
            raise Blocked(
                f"{source}: {reason} | payload: {self.payload[:200]}"
            ) from None

    def _read(self, source: str, cfg: Config, now: datetime) -> list[Item]:
        sam = source == "sam"
        items: list[Item] = []
        details: dict[str, dict[str, object]] = {}
        for index, term in enumerate(cfg.naics if sam else cfg.keywords):
            count = 0
            total = None
            for page in range(100):
                name = f"{source}-{index}-{page}"
                if sam:
                    data = self.request(
                        name,
                        {
                            "postedFrom": cfg.start(now).strftime("%m/%d/%Y"),
                            "postedTo": now.strftime("%m/%d/%Y"),
                            "ncode": term,
                            "limit": 1000,
                            "offset": page,
                        },
                    )
                    hits, size = data["opportunitiesData"], data["totalRecords"]
                    cursor = data["offset"]
                else:
                    data = self.request(
                        name,
                        {
                            "keyword": term,
                            "oppStatuses": "posted",
                            "rows": 100,
                            "startRecordNum": count,
                        },
                    )["data"]
                    if data.get("errorMsgs"):
                        raise Blocked("search error")
                    hits, size = data["oppHits"], data["hitCount"]
                    cursor = data["startRecord"]
                if (
                    not isinstance(hits, list)
                    or type(size) is not int
                    or size < count + len(hits)
                    or cursor != (page if sam else count)
                    or (total is not None and size != total)
                    or (not hits and size)
                ):
                    raise Blocked("invalid or incomplete page")
                total = size
                page_payload = self.payload
                for row in hits:
                    self.payload = page_payload
                    title = string(row["title"])
                    if not title.strip():
                        raise Blocked("missing title")
                    if sam:
                        posted = datetime.fromisoformat(row["postedDate"]).date()
                        items.append(
                            Item(
                                source,
                                title,
                                posted,
                                string(row.get("uiLink")),
                                string(row.get("responseDeadLine")),
                                (string(row.get("naicsCode")),),
                                string(
                                    row.get("typeOfSetAsideDescription")
                                    or row.get("setAside")
                                ),
                                row,
                            )
                        )
                    else:
                        posted = datetime.strptime(row["openDate"], "%m/%d/%Y").date()
                        gid = str(row["id"])
                        if not gid.isdecimal():
                            raise Blocked("invalid grant ID")
                        syn = None
                        if cfg.start(now) <= posted <= now.date() and cfg.matches(
                            title
                        ):
                            if gid not in details:
                                detail = self.request(
                                    f"detail-{int(gid)}", {"opportunityId": int(gid)}
                                )["data"]
                                syn = detail["synopsis"]
                                if (
                                    not isinstance(syn, dict)
                                    or str(syn["opportunityId"]) != gid
                                    or str(detail["id"]) != gid
                                ):
                                    raise Blocked("grant detail ID mismatch")
                                details[gid] = syn
                            syn = details[gid]
                        url, codes, eligibility = grant_evidence(syn or {})
                        items.append(
                            Item(
                                source,
                                title,
                                posted,
                                url,
                                string(row.get("closeDate")),
                                codes,
                                eligibility,
                                row,
                                syn,
                            )
                        )
                count += len(hits)
                if count == size:
                    break
            else:
                raise Blocked("pagination safety limit")
        if not items:
            raise Blocked("empty feed")
        return items
