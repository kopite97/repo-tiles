"""Only the synthetic loopback demo can be started here."""

import uvicorn

from .demo import create_demo

if __name__ == "__main__":
    uvicorn.run(
        create_demo(), host="127.0.0.1", port=8774, proxy_headers=False, ws="none", access_log=False
    )
