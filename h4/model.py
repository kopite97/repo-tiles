"""Whitelist both incoming private settings and outgoing public fields."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False
    )


class Style(Strict):
    layout: Literal["both", "graph", "heatmap"] = "both"
    theme: Literal["auto", "light", "dark"] = "auto"
    color: Literal["purple", "blue", "mint", "orange"] = "purple"
    transparent: bool = False
    days: Literal[7, 14, 30] = 14
    weeks: Literal[0, 13, 26, 52] = 0
    limit: Literal[30, 91, 182, 365] = 365
    personal: bool = True

    @model_validator(mode="after")
    def periods(self):
        if self.layout == "graph" and "limit" not in self.model_fields_set:
            self.limit = 30
        if self.layout != "graph" and self.limit < {0: 91, 13: 91, 26: 182, 52: 365}[self.weeks]:
            raise ValueError("히트맵 기간이 공개 한도를 초과했습니다.")
        return self


class Draft(Strict):
    name: str = Field(min_length=1, max_length=48, pattern=r"^[^\x00-\x1f\x7f]+$")
    title: str = Field(default="", max_length=48, pattern=r"^[^\x00-\x1f\x7f]*$")
    style: Style


class RequestID(Strict):
    request_id: str = Field(pattern="^[0-9a-f]{32}$")


class New(RequestID):
    draft: Draft | None = None


class Edit(RequestID):
    version: int = Field(ge=1, lt=2**63)
    draft: Draft


class DefaultChange(RequestID):
    version: int = Field(ge=1, lt=2**63)
    style: Style


class Operation(RequestID):
    version: int = Field(ge=1, lt=2**63)
    revision: int | None = Field(default=None, ge=1, lt=2**63)
    confirmed_limit: Literal[30, 91, 182, 365] | None = None


def payload(draft, stats, revision):
    # H3 stores oldest first. The charts index 0 as the reference date.
    return {
        "today": stats["today"],
        "counts": stats["counts"][-draft.style.limit :][::-1],
        "title": draft.title,
        "style": draft.style.model_dump(),
        "version": revision,
    }
