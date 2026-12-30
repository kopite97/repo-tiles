"""Dedicated H receiver. No management cookie, OAuth credential or signing key."""

from h3.hooks import Receiver
from . import config
from .http import run


def build():
    cfg = config.read()
    config.verify(cfg)
    config.require(cfg.launch.receive if cfg.open_signup else cfg.collection_enabled)
    return Receiver(config.CONTROL, cfg.app_id, config.credential("webhook"), cfg.hooks, policy=cfg)


if __name__ == "__main__":
    run(build(), hooks=True)
