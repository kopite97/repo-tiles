"""No real accounts, network or servers. Exercise the same approval checks as the images."""
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from github_pilot.fixture import fake_sign
from h2 import registry, server
from h2.github import GitHub, Installation, Problem
from h3 import control, demo, fixture, hooks
from h3.worker import Worker
from h5 import config, ops, reader, relay, worker


class Pilot(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.path = self.root / "control.sqlite3"
        self.now = 1800000000
        self.clock = lambda: self.now
        self.sim = fixture.Simulator(self.clock)
        self.policy = config.Settings(
            "a"*32, 5001, self.sim.config.slug, self.sim.config.client_id,
            frozenset([1101, 1102]), frozenset([9000]), "admin.example.invalid",
            "view.example.invalid", "hooks.example.invalid", "b"*64, True,
            ((2201, 5201, 101), (2201, 5201, 102), (1101, 0, 103))
        )
        ops.initialize(self.path, self.policy)
        registry.account(self.path, self.now, 1101, "hana")
        registry.account(self.path, self.now, 1102, "jun")
        override = patch.object(config, "CONTROL", self.path)
        override.start()
        self.addCleanup(override.stop)
        self.receiver = hooks.Receiver(self.path, 5001, b"z"*32, self.policy.hooks,
                                       clock=self.clock, policy=self.policy)

    def connect(self, rid):
        owner = self.sim.owners[rid]
        inst = self.sim.installs[owner]
        account = inst["account"]
        it = Installation(inst["id"], owner, account["login"], account["type"])
        repo = GitHub(self.sim.config)._repo(self.sim.repo(1101, owner, rid), it)
        registry.register(self.path, self.now, 1101, repo, server.Defaults().model_dump_json())

    def start(self):
        connector = worker.RemoteConnector(
            self.policy, clock=self.clock, transport=lambda: httpx.MockTransport(self.sim.remote)
        )
        connector.sign = fake_sign
        return Worker(self.path, self.root / "sources", connector, clock=self.clock, pages=20)

    def scalar(self, sql):
        with registry.connection(self.path, readonly=True) as db:
            return db.execute(sql).fetchone()[0]

    def test_empty_pilot_and_offline_nomination(self):
        path = self.root / "empty.sqlite3"
        empty = replace(self.policy, targets=(), spki_sha256=None, installation_metadata_probe=False)
        ops.initialize(path, empty)
        config.verify(empty, path)
        self.assertFalse(empty.permits(1101, 4101, 103))
        with self.assertRaises(ValueError):
            ops.bind_installation(path, empty, 1101, 4101)
        with self.assertRaises(ValueError):
            ops.nominate(path, empty, replace(self.policy, targets=((1101, 4101, 103),)))
        proposed = replace(self.policy, targets=((1101, 0, 103),))
        with self.assertRaises(ValueError):
            ops.nominate(path, empty, replace(proposed, allowed=frozenset({1101})))
        ops.nominate(path, empty, proposed)
        with self.assertRaises(ValueError):
            config.verify(empty, path)
        config.verify(proposed, path)
        self.assertFalse(proposed.permits(1101, 4101, 103))

    def test_bad_targets(self):
        for targets in [(), ((1, 2, 9000),), ((1, True, 3),), ((1, 2, 3), (1, 2, 3)),
                        ((1, 2, 3), (2, 2, 4)), ((1, 2, 3), (1, 3, 4))]:
            with self.assertRaises(ValueError):
                replace(self.policy, targets=targets)

    def test_pending_scope_requires_single_offline_binding(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.connect(103)
        with self.assertRaises(ValueError):
            ops.bind_installation(self.path, self.policy, 1101, 5201)
        active = ops.bind_installation(self.path, self.policy, 1101, 4101)
        with self.assertRaises(ValueError):
            config.verify(self.policy, self.path)
        config.verify(active, self.path)
        with self.assertRaises(ValueError):
            ops.bind_installation(self.path, active, 1101, 4201)
        self.connect(103)
        self.assertEqual(self.scalar("SELECT count(*) FROM audit WHERE action='bind_installation'"), 1)

    def test_candidates(self):
        async def scenario():
            gh = GitHub(replace(self.sim.config, targets=self.policy.targets),
                        transport=httpx.MockTransport(self.sim))
            self.sim.tokens["mock"] = 1101
            installs = await gh.installations("mock")
            self.assertEqual(set(installs), {5201})
            self.assertEqual(set(await gh.installations("mock", pending=True)), {4101})
            self.assertEqual(set(await gh.repositories("mock", installs[5201])), {101, 102})
            self.sim.repos[2201][999] = "extra"
            with self.assertRaises(Problem):
                await gh.repositories("mock", installs[5201])
        asyncio.run(scenario())

    def test_startup_and_two_polls_lost_last_admin(self):
        self.connect(101)
        calls = []
        def track(req, response):
            if req.url.path.endswith("/permission"):
                calls.append(req.url.path)
            return response
        self.sim.filter = track
        w = self.start()
        for _ in range(3):
            self.assertTrue(w.step())
            self.assertEqual(self.scalar("SELECT checked FROM sources"), self.now)
            self.now += 900
        self.assertEqual(len(calls), 3)
        self.sim.revoked.add((1101, 101))
        self.assertTrue(w.step())
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "held")
        self.assertEqual(self.scalar("SELECT role FROM memberships"), "suspended")
        self.assertFalse(self.sim.bearers)
        self.sim.revoked.clear()
        self.assertFalse(self.start().step())

    def test_nonlast_admin_only_loses_their_own_role(self):
        self.connect(102)
        with registry.write(self.path) as db:
            db.execute("INSERT INTO memberships(repo,uid,role) VALUES(102,1102,'admin')")
        self.sim.revoked.add((1101, 102))
        self.start().step()
        self.assertEqual(self.scalar("SELECT uid FROM memberships WHERE role='admin'"), 1102)
        self.assertEqual(self.scalar("SELECT checked FROM sources"), self.now)

    def test_recycled_login_and_unavailable_api_close_read(self):
        self.connect(101)
        w = self.start()
        w.step()
        self.now += 900
        for code in (200, 503):
            def spoof(req, response):
                if req.url.path.endswith("/permission"):
                    return httpx.Response(code, json={"permission":"admin", "user":{"id":1102}})
                return response
            self.sim.filter = spoof
            w.step()
            with registry.connection(self.path) as db:
                self.assertEqual(control.snapshot(db, 101, self.now)["state"], "retry")
            self.now += 10
        self.assertFalse(self.sim.bearers)

    def test_unknown_install_and_extra_selected_repo(self):
        self.connect(101)
        demo.signed(self.receiver, "push", self.sim.push(103))
        self.assertEqual(self.scalar("SELECT count(*) FROM work"), 0)
        self.sim.repos[2201][999] = "extra"
        self.start().step()
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "held")
        self.assertFalse(self.sim.history_reads)
        self.assertFalse(any("repository_ids" in grant for _, grant in self.sim.grants))

    def test_selection_expansion_event_blocks_installation(self):
        self.connect(101)
        event = self.sim.selection(102, False)
        event["repositories_added"] = [{"id":999}]
        demo.signed(self.receiver, "installation_repositories", event)
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "held")

    def test_admin_proof_deadline_is_independent_of_worker_heartbeat(self):
        self.connect(101)
        self.start().step()
        row = dict(repo=101, generation=1)
        with registry.write(self.path) as db:
            self.assertTrue(reader.fresh_admin(db, row, self.now + 899))
            self.assertFalse(reader.fresh_admin(db, row, self.now + 900))
            self.assertFalse(reader.fresh_admin(db, row, self.now - 1))
            self.assertFalse(reader.fresh_admin(db, dict(repo=101, generation=2), self.now))
            db.execute("UPDATE accounts SET login='renamed' WHERE uid=1101")
            self.assertFalse(reader.fresh_admin(db, row, self.now))

    def test_public_grant_is_exact_and_expires(self):
        key = b"a"*32
        digest = sha256(key).hexdigest()
        file = self.root / (digest+".json")
        row = dict(repo=101, owner=2201, installation=5201, id="widget", revision=2, generation=3)
        data = dict(instance=self.policy.instance, repo=101, widget="widget", key_hash=digest,
                    revision=2, generation=3, limit=30, start=self.now, end=self.now+1800)
        def allowed(now):
            return reader.permitted(self.root, self.policy, key, row, 30, now)
        self.assertFalse(allowed(self.now))
        for change in (dict(limit=365), dict(end=self.now+1801), dict(key_hash=""), dict(repo=102),
                       dict(widget="x"), dict(generation=4), dict(revision=3), dict(start=True)):
            file.write_text(json.dumps(data | change))
            self.assertFalse(allowed(self.now))
        file.write_text(json.dumps(data))
        self.assertFalse(allowed(self.now-1))
        self.assertTrue(allowed(self.now))
        self.assertTrue(allowed(self.now+1799))
        self.assertFalse(allowed(self.now+1800))

    def test_egress(self):
        def dest(target, role="worker"):
            return relay.destination(f"CONNECT {target} HTTP/1.1\r\n".encode(), role)
        self.assertEqual(dest("github.com:443", "admin"), "github.com")
        self.assertEqual(dest("api.github.com:443"), "api.github.com")
        for target in ("github.com:443", "api.github.com:80", "localhost:443", "example.org:443"):
            self.assertIsNone(dest(target))
