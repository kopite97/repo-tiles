"""Validated, minimal fields shared by the offline and production collectors."""
from dataclasses import dataclass
from datetime import UTC, datetime
import re


class SourceError(Exception):
    """Messages are safe for the local admin UI. Never include response bodies."""

    def __init__(self, message, *, retry_after=0, reset_at=0):
        super().__init__(message)
        self.retry_after = retry_after
        self.reset_at = reset_at


@dataclass(frozen=True)
class Commit:
    sha: str
    author_id: int | None
    authored_utc: str
    tree: str
    parents: tuple[str, ...]
    bot: bool


def sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise SourceError("올바르지 않은 커밋 또는 트리 ID입니다.")
    return value


def parse_commit(obj):
    metadata = obj["commit"]
    dt = datetime.fromisoformat(metadata["author"]["date"])
    if dt.tzinfo is None:
        raise SourceError("작성 시각에 시간대 정보가 없습니다.")
    author = obj.get("author") or {}
    uid = author.get("id")
    if uid is not None and (type(uid) is not int or uid <= 0):
        raise SourceError("작성자 ID가 올바르지 않습니다.")
    parents = tuple(sha(p["sha"]) for p in obj["parents"])
    if obj["sha"] in parents or len(set(parents)) != len(parents):
        raise SourceError("부모 관계가 올바르지 않습니다.")
    return Commit(sha(obj["sha"]), uid, dt.astimezone(UTC).isoformat(),
                  sha(metadata["tree"]["sha"]), parents, author.get("type") == "Bot")
