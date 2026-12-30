"""The offline pilot accepts only an in-memory transport."""
import time

import httpx

from .contract import (
    ORIGIN, READ, VERSION, Contract, Denied, ReleasePending, Target, app_jwt,
    require, same_id,
)


class GitHub(Contract):
    def __init__(self, target, transport, sign_rs256, *, history=False, clock=time.time,
                 sleep=time.sleep):
        require(type(transport) is httpx.MockTransport)
        self._configure(target, transport, sign_rs256, history=history, clock=clock, sleep=sleep)
