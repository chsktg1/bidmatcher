import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Code = Annotated[str, StringConstraints(pattern=r"^\d{6}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Config(Strict):
    company: Text
    capabilities: list[Text] = Field(min_length=1)
    naics: list[Code] = Field(min_length=1)
    keywords: list[Text] = Field(min_length=1)
    lookback_days: int = Field(ge=1, le=365)
    cap: int = Field(ge=1, le=15)
    rush_ok: bool

    def start(self, now: datetime) -> date:
        return now.date() - timedelta(days=self.lookback_days - 1)

    def matches(self, title: str) -> bool:
        return any(
            " ".join(k.casefold().split()) in " ".join(title.casefold().split())
            for k in self.keywords
        )


class Score(Strict):
    fit_score: int = Field(ge=0, le=5)
    reason: Text = Field(max_length=320)
    recommendation: Literal["BID", "MAYBE", "SKIP"]
    eligibility_quote: Text = Field(max_length=500)

    @field_validator("reason")
    @classmethod
    def one_sentence(cls, s: str) -> str:
        if re.search(r"[\r\n]|[.!?]\s|https?://|www\.", s, re.I) or s[-1] not in ".!?":
            raise ValueError("expected one sentence without links")
        return s


@dataclass(frozen=True)
class Item:
    source: str
    title: str
    posted: date
    url: str
    due: str
    codes: tuple[str, ...]
    eligibility: str
    raw: dict[str, object]
    synopsis: dict[str, object] | None = None

    @property
    def key(self) -> str:
        return " ".join(self.title.casefold().split())

    def deadline(self) -> datetime:
        if self.source == "grants":
            return datetime.strptime(self.due, "%m/%d/%Y").replace(tzinfo=UTC)
        value = datetime.fromisoformat(self.due)
        if value.tzinfo is None and len(self.due) != 10:
            raise ValueError("ambiguous timezone")
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
