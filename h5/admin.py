"""One process owns the login sessions for the management origin."""

from h2.github import App
from h2.server import create_app
from h3.management import Management
from h4.admin import Studio
from . import config
from .http import run


def build():
    cfg = config.read()
    config.verify(cfg)
    identity = App(
        cfg.app_id,
        cfg.slug,
        cfg.client_id,
        config.credential("oauth", 16).decode("ascii"),
        cfg.origin,
        cfg.allowed,
        cfg.reserved,
        targets=None if cfg.open_signup else cfg.targets,
        open_signup=cfg.open_signup, launch=cfg.launch, binding=cfg.binding,
        proxy="http://admin-relay:8080",
    )
    return create_app(
        identity, config.CONTROL, ingestion=Management(), widgets=Studio("https://" + cfg.public)
    )


if __name__ == "__main__":
    run(build())
