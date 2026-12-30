"""H5 unit checks require no running Docker daemon, local credentials or network."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import json
import socket
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from github_pilot.contract import app_jwt
from h2 import registry
from h3 import recovery
from h4.model import Style
from h5 import config, ipc, ops, reader, signer, web
from h5_release import inputs, revision, ROOT


class BoundRelease(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "control.sqlite3"
        self.p = self.root / "policy.json"
        self.raw = dict(
            instance="a" * 32,
            app_id=5001,
            slug="test-app",
            client_id="test-client",
            allowed=[1, 2],
            targets=[[1, 500, 100]],
            reserved=[9000],
            manage="admin.example.invalid",
            public="web.example.invalid",
            hooks="hooks.example.invalid",
            spki_sha256="9" * 64,
            installation_metadata_probe=True,
        )
        self.p.write_text(json.dumps(self.raw))
        self.cfg = config.read(self.p)

    def test_binding_and_permissions_are_mandatory(self):
        for change in (
            {"allowed": []},
            {"allowed": [True]},
            {"reserved": []},
            {"reserved": [2, 2]},
            {"app_id": True},
            {"public": self.cfg.hooks},
            {"manage": "host.invalid/path"},
            {"hooks": "127.0.0.1:80"},
            {"spki_sha256": "bad"},
            {"installation_metadata_probe": False},
            {"oauth": "do-not-embed"},
        ):
            with self.subTest(change=change), self.assertRaises((TypeError, ValueError)):
                self.p.write_text(json.dumps({**self.raw, **change}))
                config.read(self.p)
        self.p.write_text('{"reserved":[9000],' + json.dumps(self.raw)[1:])
        with self.assertRaises(ValueError):
            config.read(self.p)

    def test_no_adoption_of_old_registry_or_untrusted_scope(self):
        ops.initialize(self.path, self.cfg)
        config.verify(self.cfg, self.path)
        with self.assertRaises(ValueError):
            ops.initialize(self.path, self.cfg)
        for changed in (
            replace(self.cfg, instance="b" * 32),
            replace(self.cfg, allowed=frozenset({3})),
            replace(self.cfg, public="other.example.invalid"),
        ):
            with self.assertRaises(ValueError):
                config.verify(changed, self.path)
        with registry.connection(self.path, readonly=True) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM h5")
        with registry.write(self.path) as db:
            db.execute("UPDATE h3 SET frozen=1")
        with self.assertRaises(ValueError):
            config.verify(self.cfg, self.path)

    def test_old_restore_requires_current_independent_evidence_and_cannot_be_served(self):
        ops.initialize(self.path, self.cfg)
        archive, ledger, old = (self.root / n for n in ("snapshot", "current", "old"))
        backup_key, ledger_key = Fernet.generate_key(), Fernet.generate_key()
        recovery.backup(self.path, self.root / "sources", archive, backup_key)
        ops.checkpoint(self.path, self.cfg, old, ledger_key)
        with registry.write(self.path) as db:
            db.execute("INSERT INTO revoked(uid) VALUES(1)")
        dest = self.root / "isolated"

        def audit(log, key=ledger_key):
            return ops.audit(self.path, self.cfg, archive, log, dest, backup_key, key)

        with self.assertRaises(ValueError):
            audit(old)
        with self.assertRaises(FileNotFoundError):
            audit(ledger)
        ops.checkpoint(self.path, self.cfg, ledger, ledger_key)
        with self.assertRaises(InvalidToken):
            audit(ledger, Fernet.generate_key())
        with self.assertRaises(ValueError):
            audit(ledger, backup_key)
        self.assertFalse(dest.exists())
        self.assertTrue(audit(ledger)["frozen"])
        with self.assertRaises(ValueError):
            config.verify(self.cfg, dest / "control.sqlite3")
        with self.assertRaises(ValueError):
            audit(ledger)
        config.verify(self.cfg, self.path)

    def test_signer_is_bound_to_configured_key_issuer_and_fresh_request(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        private = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        with self.assertRaises(ValueError):
            signer.signer(self.cfg, private)
        cfg = replace(self.cfg, spki_sha256=sha256(pub).hexdigest())
        sign = signer.signer(cfg, private, lambda: 1800000000)

        def message(issuer, offset):
            data = []
            app_jwt(issuer, lambda m: data.append(m) or b"test", 1800000000 + offset)
            return data[0]

        self.assertEqual(len(sign(message(cfg.client_id, 0))), 257)
        for body in (
            message("other", 0),
            message(cfg.client_id, 20),
            message(cfg.client_id, -20),
            b"not a JWT",
        ):
            self.assertEqual(sign(body), ipc.UNAVAILABLE)

    def test_no_fixtures_or_keys_in_build(self):
        files = {p for p, _ in inputs()}
        self.assertTrue({"h5/web.py", "h5/admin.py", "h5/ops.py", "compose.h5.yaml"} <= files)
        self.assertRegex(revision(), "^[0-9a-f]{64}$")
        for name in (
            "h3/fixture.py",
            "h4/demo.py",
            "github_pilot/fixture.py",
            "h2/demo.py",
            "tests/h5_remote.py",
            "h4/web/notion.js",
            ".local/h4/control.sqlite3",
            "h5_preview.py",
        ):
            self.assertNotIn(name, files)
        self.assertNotIn("ports:", (ROOT / "compose.h5.yaml").read_text("utf8"))


class QueryBoundary(unittest.TestCase):
    def setUp(self):
        self.scope = config.audience("web.example.invalid", "admin.example.invalid")
        self.feed = dict(
            today="2026-12-30",
            title="",
            version=3,
            counts=[0] * 30,
            style=Style(layout="graph").model_dump(),
        )

    def test_request_is_bounded_and_contains_only_two_hosts_digest_and_public_key(self):
        key = "b" * 32
        with patch("h5.web.ipc.call", return_value=ipc.OK + json.dumps(self.feed).encode()) as call:
            self.assertEqual(web.read(key, self.scope), self.feed)
            call.assert_called_once_with(config.QUERY, self.scope + key.encode())
            for invalid in ("", "/api/widgets", key.upper(), key + "?extra", key + "/activity.json"):
                self.assertIsNone(web.read(invalid, self.scope))
                self.assertEqual(reader.answer(None, invalid.encode(), 0), ipc.MISSING)
            self.assertEqual(call.call_count, 1)
        self.assertNotEqual(self.scope, config.audience("admin.example.invalid", "web.example.invalid"))

    def test_response_errors_are_closed(self):
        forbidden = (
            {"counts": [1] * 31},
            {"today": "2026-02-30"},
            {"repo": "private"},
            {"counts": [True] * 30},
            {"style": {**self.feed["style"], "sha": "x"}},
            {"version": 0},
            {"title": "x\nleak"},
        )
        for invalid in forbidden:
            with self.assertRaises(ValueError):
                web.Feed.model_validate({**self.feed, **invalid})
        for bad in (b"!", b"+[]", b'+{"today":"one","today":"two"}'):
            with patch("h5.web.ipc.call", return_value=bad), self.assertRaises(ValueError):
                web.read("a" * 32, self.scope)
        with patch("h5.web.ipc.call", return_value=ipc.MISSING):
            self.assertIsNone(web.read("a" * 32, self.scope))

    def test_socket_bound_including_exact_size(self):
        for n in (0, 32, 33):
            source, sink = socket.socketpair()
            with source, sink:
                source.sendall(b"a" * n)
                source.shutdown(socket.SHUT_WR)
                if n == 32:
                    self.assertEqual(ipc.receive(sink, 32), b"a" * 32)
                else:
                    with self.assertRaises(OSError):
                        ipc.receive(sink, 32)
