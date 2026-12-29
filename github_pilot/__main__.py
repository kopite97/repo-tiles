"""Run the offline GitHub App check. No config, credentials, or network switches."""
import argparse
import json

import httpx

from tiles import hooks
from tiles.source import SourceError
from .fixture import Fixture, TARGET, fake_sign
from .pilot import Pilot
from .api import Denied
from .verify import check


def run(mode):
    if mode not in ("connect", "collect", "drill"):
        raise ValueError("모의 검증만 지원합니다.")
    fixture = Fixture()
    with Pilot(TARGET, lambda: httpx.MockTransport(fixture), fake_sign,
               clock=lambda: fixture.now, webhook_key=fixture.webhook_key) as pilot:
        result = dict(mode="offline", connection=pilot.connect())
        check(result["connection"]["released"] and not fixture.tokens)
        check(not any(path.endswith(("/branches", "/commits")) for _, path, _ in fixture.events))
        if mode != "connect":
            result["collection"] = pilot.collect()
            check((result["collection"]["unique"], result["collection"]["team"]) == (108, 104))
            result["repeat_added"] = pilot.collect()["added"]
            check(result["repeat_added"] == 0)
        if mode == "drill":
            raw = fixture.push()
            signed = hooks.signature(raw, fixture.webhook_key)
            pilot.deliver(raw, signed, "sample")
            result["duplicate"] = pilot.deliver(raw, signed, "sample")["result"]
            pilot.work_once()
            result["incremental"] = pilot.summary()
            check(result["duplicate"] == "duplicate" and result["incremental"]["unique"] == 109)
            fixture.push()
            fixture.now += 901
            pilot.work_once()
            result["reconciled"] = pilot.summary()
            check(result["reconciled"]["unique"] == 110)
            raw = json.dumps({"installation": {"id": TARGET.installation_id},
                              "action": "suspend"}).encode()
            pilot.deliver(raw, hooks.signature(raw, fixture.webhook_key), "stop", "installation")
            try:
                pilot.summary()
            except Denied:
                result["revoked"] = True
            else:
                raise SourceError("철회 후 조회 차단 실패")
        result["open_tokens"] = len(fixture.tokens)
        check(not fixture.tokens)
    return result


def main():
    parser = argparse.ArgumentParser(description="RepoTiles · 오프라인 GitHub App 모의 검증")
    parser.add_argument("mode", choices=("connect", "collect", "drill"), default="connect", nargs="?")
    try:
        print(json.dumps(run(parser.parse_args().mode), indent=2))
    except SourceError as error:
        parser.exit(1, str(error)+"\n")


if __name__ == "__main__":
    main()
