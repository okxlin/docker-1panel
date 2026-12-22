#!/usr/bin/env python3
"""Exercise ordered V2 initialization with real SQLite and service listeners."""

import importlib.util
from contextlib import nullcontext
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


TOOL = Path(__file__).resolve().parents[1] / "V2/initialize-databases.py"
spec = importlib.util.spec_from_file_location("initialize_databases", TOOL)
init = importlib.util.module_from_spec(spec)
spec.loader.exec_module(init)

PRODUCER = r'''
import json, os, socket, sqlite3, sys, time
from pathlib import Path
name, config = sys.argv[1], json.loads(sys.argv[2])
root = Path(config["root"])
(root / (name + ".pid")).write_text(str(os.getpid()))
if "exit" in config:
    sys.exit(config["exit"])
dbdir = root / "db"
marker = root / ".1panel"
if name == "core":
    sqlite3.connect(dbdir / "agent.db").close()
else:
    if not marker.is_file() or not marker.read_bytes():
        sys.exit(41)
    with socket.create_connection(tuple(config["core_address"]), timeout=0.2):
        pass
    (root / "agent.started").write_text("core marker and listener were ready")
time.sleep(config.get("delay", 0))
with sqlite3.connect(dbdir / (name + ".db")) as db:
    if not config.get("missing_schema"):
        db.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        db.execute("CREATE TABLE migrations (id TEXT)")
        if name == "core":
            db.execute("INSERT INTO settings VALUES ('ServerPort', '10086')")
            db.execute("INSERT INTO migrations VALUES ('core-init')")
        else:
            db.execute("CREATE TABLE root_certs (name TEXT, private_key_path TEXT, public_key_path TEXT)")
            for migration in config.get("migrations", ["20250905-init-local-ssh"]):
                db.execute("INSERT INTO migrations VALUES (?)", (migration,))
            if not config.get("missing_setting"):
                db.execute("INSERT INTO settings VALUES ('LocalSSHConn', 'fixture')")
if name == "core" and not config.get("missing_marker"):
    marker.write_bytes(b"fixture marker")
(root / (name + ".prepared")).write_text("database and marker phase completed")
time.sleep(config.get("listener_delay", 0))
listener = None
if not config.get("missing_listener"):
    family = socket.AF_INET if name == "core" else socket.AF_UNIX
    listener = socket.socket(family, socket.SOCK_STREAM)
    address = tuple(config["core_address"]) if name == "core" else config["agent_address"]
    listener.bind(address)
    listener.listen(64)
    listener.settimeout(0.05)
deadline = time.monotonic() + config.get("run_for", 20)
while time.monotonic() < deadline:
    if listener is None:
        time.sleep(0.05)
    else:
        try:
            connection, unused = listener.accept()
            connection.close()
        except socket.timeout:
            pass
'''


class InitializationContracts(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="1panel-database-init-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.db = self.root / "db"
        self.db.mkdir()
        self.producer = self.root / "producer.py"
        self.producer.write_text(PRODUCER, encoding="utf-8", newline="\n")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as temporary:
            temporary.bind(("127.0.0.1", 0))
            self.core_address = temporary.getsockname()
        self.agent_address = str(self.root / "agent.sock")
        self.config = {"root": str(self.root), "core_address": self.core_address,
                       "agent_address": self.agent_address}

    def command(self, name, **values):
        return [sys.executable, str(self.producer), name, json.dumps(self.config | values)]

    def initialize(self, core=None, agent=None, **values):
        original_wait = init.wait_for_service

        def wait_prepared(name, process, *arguments, **options):
            deadline = time.monotonic() + 5
            while not (self.root / (name + ".prepared")).is_file():
                status = process.poll()
                if status is not None:
                    raise AssertionError(name + " fixture exited before preparation (status " + str(status) + ")")
                if time.monotonic() >= deadline:
                    raise AssertionError(name + " fixture preparation timed out")
                time.sleep(0.01)
            return original_wait(name, process, *arguments, **options)

        context = (patch.object(init, "wait_for_service", new=wait_prepared)
                   if values.get("prepared_sync") else nullcontext())
        with context:
            return init.initialize(core or self.command("core"), agent or self.command("agent"),
                                   self.db, self.root / ".1panel", self.core_address,
                                   self.agent_address, timeout=values.get("timeout", 1.5),
                                   poll_interval=0.01)

    def assert_children_stopped(self, expected=("core", "agent")):
        for name in expected:
            pid = int((self.root / (name + ".pid")).read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_delayed_migrations_and_listener_complete_before_agent_starts(self):
        started = time.monotonic()
        self.initialize(self.command("core", delay=0.15, listener_delay=0.15),
                        self.command("agent", delay=0.15, listener_delay=0.15))
        self.assertGreaterEqual(time.monotonic() - started, 0.6)
        self.assertTrue((self.root / "agent.started").is_file())
        self.assertTrue(init.database_ready(self.db / "agent.db", init.AGENT_QUERIES))
        self.assert_children_stopped()

    def test_older_agent_schema_with_migrations_and_listener_is_ready(self):
        # v2.0.10 records AddTable before opening its Unix listener, without InitLocalSSHConn.
        # https://github.com/1Panel-dev/1Panel/blob/v2.0.10/agent/init/migration/migrations/init.go
        self.initialize(agent=self.command("agent", migrations=["20250805-add-table"]))
        with sqlite3.connect(self.db / "agent.db") as database:
            self.assertEqual(database.execute("SELECT id FROM migrations").fetchall(),
                             [("20250805-add-table",)])
        self.assertTrue(init.database_ready(self.db / "agent.db", init.AGENT_QUERIES))
        self.assertTrue(Path(self.agent_address).is_socket())
        self.assert_children_stopped()

    def test_readiness_never_creates_missing_database(self):
        missing = self.db / "missing.db"
        self.assertFalse(init.database_ready(missing, init.CORE_QUERIES))
        self.assertFalse(missing.exists())

    def test_empty_database_is_not_migration_success(self):
        empty = self.db / "empty.db"
        sqlite3.connect(empty).close()
        self.assertFalse(init.database_ready(empty, init.AGENT_QUERIES))

    def test_agent_ssh_cleanup_columns_are_required(self):
        database = self.db / "agent.db"
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE root_certs (name TEXT)")
            db.execute("CREATE TABLE migrations (id TEXT)")
            db.execute("CREATE TABLE settings (key TEXT, value TEXT)")
            db.execute("INSERT INTO migrations VALUES ('20250905-init-local-ssh')")
            db.execute("INSERT INTO settings VALUES ('LocalSSHConn', 'fixture')")
        self.assertFalse(init.database_ready(database, init.AGENT_QUERIES))

    def test_core_port_must_match_the_installed_configuration(self):
        database = self.db / "core.db"
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE migrations (id TEXT)")
            db.execute("INSERT INTO migrations VALUES ('core-init')")
            db.execute("CREATE TABLE settings (key TEXT, value TEXT)")
            db.execute("INSERT INTO settings VALUES ('ServerPort', '9999')")
        self.assertFalse(init.database_ready(database, init.CORE_QUERIES))

    def test_core_marker_is_required_and_agent_is_not_started(self):
        with self.assertRaisesRegex(init.InitializationError, "core initialization timed out.*marker"):
            self.initialize(self.command("core", missing_marker=True), timeout=0.3, prepared_sync=True)
        self.assertFalse((self.root / "agent.pid").exists())
        self.assert_children_stopped(("core",))

    def test_core_schema_is_required(self):
        with self.assertRaisesRegex(init.InitializationError, "core initialization timed out.*migrations"):
            self.initialize(self.command("core", missing_schema=True), timeout=0.3, prepared_sync=True)
        self.assertFalse((self.root / "agent.pid").exists())
        self.assert_children_stopped(("core",))

    def test_core_listener_is_required(self):
        with self.assertRaisesRegex(init.InitializationError, "core initialization timed out.*listener"):
            self.initialize(self.command("core", missing_listener=True), timeout=0.3, prepared_sync=True)
        self.assertFalse((self.root / "agent.pid").exists())
        self.assert_children_stopped(("core",))

    def test_prepared_sync_separates_producer_startup_from_target_timeout(self):
        with self.assertRaisesRegex(init.InitializationError, "core initialization timed out.*listener"):
            self.initialize(self.command("core", delay=0.4, missing_listener=True),
                            timeout=0.3, prepared_sync=True)
        self.assertFalse((self.root / "agent.pid").exists())
        self.assert_children_stopped(("core",))

    def test_agent_schema_and_migration_are_required(self):
        cases = {"missing_schema": {"missing_schema": True},
                 "missing_migration": {"migrations": []},
                 "missing_setting": {"missing_setting": True}}
        for value, config in cases.items():
            with self.subTest(value=value):
                # Each subcase uses a fresh producer/database/Unix-socket boundary.
                case = InitializationContracts()
                case.setUp()
                try:
                    with self.assertRaisesRegex(init.InitializationError, "agent initialization timed out.*migrations"):
                        case.initialize(agent=case.command("agent", **config),
                                        timeout=0.3, prepared_sync=True)
                    if value == "missing_migration":
                        with sqlite3.connect(case.db / "agent.db") as database:
                            self.assertEqual(database.execute("SELECT id FROM migrations").fetchall(), [])
                        self.assertTrue(Path(case.agent_address).is_socket())
                    case.assert_children_stopped()
                finally:
                    case.doCleanups()

    def test_agent_socket_file_without_listener_is_not_ready(self):
        Path(self.agent_address).touch()
        with self.assertRaisesRegex(init.InitializationError, "agent initialization timed out.*listener"):
            self.initialize(agent=self.command("agent", missing_listener=True),
                            timeout=0.3, prepared_sync=True)
        self.assert_children_stopped()

    def test_successful_exit_before_readiness_is_rejected(self):
        with self.assertRaisesRegex(init.InitializationError, "core exited.*status 0"):
            self.initialize(self.command("core", exit=0))
        self.assertFalse((self.root / "agent.pid").exists())
        self.assert_children_stopped(("core",))

    def test_failed_agent_exit_is_rejected_and_core_is_stopped(self):
        with self.assertRaisesRegex(init.InitializationError, "agent exited.*status 7"):
            self.initialize(agent=self.command("agent", exit=7))
        self.assert_children_stopped()

    def test_core_exit_while_agent_initializes_is_rejected(self):
        with self.assertRaisesRegex(init.InitializationError, "core exited"):
            self.initialize(self.command("core", run_for=0.15),
                            self.command("agent", delay=0.5))
        self.assert_children_stopped()

    def test_unstarted_agent_command_is_rejected_and_core_is_stopped(self):
        with self.assertRaisesRegex(init.InitializationError, "could not start agent"):
            self.initialize(agent=[str(self.root / "no-agent")])
        self.assert_children_stopped(("core",))

    def test_initialization_deadline_is_bounded(self):
        started = time.monotonic()
        with self.assertRaisesRegex(init.InitializationError, "core initialization timed out"):
            self.initialize(self.command("core", delay=2), timeout=0.2)
        self.assertLess(time.monotonic() - started, 1)
        self.assert_children_stopped(("core",))


if __name__ == "__main__":
    unittest.main()
