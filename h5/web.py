"""A public process with a bounded aggregate-only query channel."""

from datetime import date
import json
import os
from pydantic import Field, model_validator

from h4.model import Draft, Strict, Style
from h4.public import KEY, create_public
from . import ipc
from .config import QUERY, audience, host, require, unique
from .http import run


class Feed(Strict):
    today: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    counts: list[int] = Field(min_length=30, max_length=365)
    title: str
    version: int = Field(ge=1)
    style: Style

    @model_validator(mode="after")
    def validate_response(self):
        date.fromisoformat(self.today)
        Draft(name="public", title=self.title, style=self.style)
        require(len(self.counts) == self.style.limit and all(0 <= n < 2**53 for n in self.counts))
        return self


def read(key, scope, path=QUERY):
    if not KEY.fullmatch(key):
        return None
    reply = ipc.call(path, scope + key.encode())
    if reply == ipc.MISSING:
        return None
    require(reply.startswith(ipc.OK))
    return Feed.model_validate(json.loads(reply[1:], object_pairs_hook=unique)).model_dump()


def main():
    public = host(os.environ["PUBLIC_HOST"])
    manage = host(os.environ["MANAGE_HOST"])
    scope = audience(public, manage)
    require(ipc.call(QUERY, scope + ipc.PING, 1) == ipc.OK)
    run(
        create_public(
            lambda key: read(key, scope), "https://" + public, "https://" + manage, allow_embedding=True
        )
    )


if __name__ == "__main__":
    main()
