#!/usr/bin/env python3
"""Wait for V2 database migrations and listeners before preparing image data."""

from contextlib import closing
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time


class InitializationError(Exception):
    pass


CORE_QUERIES = (
    "SELECT 1 FROM settings WHERE key='ServerPort' AND value='10086'",
    "SELECT 1 FROM migrations LIMIT 1",
)
AGENT_QUERIES = (
    "SELECT name, private_key_path, public_key_path FROM root_certs LIMIT 0",
    # Older V2 releases finish migrations without newer releases' migration IDs.
    "SELECT 1 FROM migrations LIMIT 1",
    "SELECT 1 FROM settings WHERE key='LocalSSHConn'",
)


def database_ready(path, queries):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=0.2)) as database:
            for query in queries:
                rows = database.execute(query).fetchall()
                if not query.endswith("LIMIT 0") and not rows:
                    return False
    except (OSError, sqlite3.Error):
        return False
    return True


def listener_ready(address):
    family = socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX
    try:
        with socket.socket(family, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.2)
            connection.connect(address)
    except OSError:
        return False
    return True


def wait_for_service(name, process, database, queries, address, timeout, poll_interval,
                     marker=None, core=None):
    deadline = time.monotonic() + timeout
    missing = "initialization"
    while time.monotonic() < deadline:
        for label, child in ((name, process), ("core", core)):
            if child is not None and child.poll() is not None:
                raise InitializationError(label + " exited before initialization completed (status " +
                                          str(child.returncode) + ")")
        try:
            marker_ready = marker is None or (marker.is_file() and marker.stat().st_size > 0)
        except OSError:
            marker_ready = False
        if not marker_ready:
            missing = "the core marker"
        elif not database_ready(database, queries):
            missing = "database migrations and settings"
        elif not listener_ready(address):
            missing = "the service listener"
        else:
            for label, child in ((name, process), ("core", core)):
                if child is not None and child.poll() is not None:
                    raise InitializationError(label + " exited before initialization completed")
            return
        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
    raise InitializationError(name + " initialization timed out waiting for " + missing)


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    else:
        process.wait()


def initialize(core_command, agent_command, directory, marker, core_address, agent_address,
               timeout=180, poll_interval=0.1):
    if timeout <= 0 or poll_interval <= 0:
        raise InitializationError("initialization deadlines must be positive")
    children = []
    try:
        try:
            core = subprocess.Popen(core_command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise InitializationError("could not start core") from None
        children.append(core)
        # Core's public Start order reaches the TCP listener after migrations and hooks.
        # https://github.com/1Panel-dev/1Panel/blob/6a889e606473884bf3e8f9730584147d9a67efb6/core/server/server.go
        wait_for_service("core", core, directory / "core.db", CORE_QUERIES, core_address,
                         timeout, poll_interval, marker=marker)
        try:
            agent = subprocess.Popen(agent_command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise InitializationError("could not start agent") from None
        children.append(agent)
        # Agent reads Core's marker before migrations and opens its Unix listener afterwards.
        # https://github.com/1Panel-dev/1Panel/blob/6a889e606473884bf3e8f9730584147d9a67efb6/agent/server/server.go
        wait_for_service("agent", agent, directory / "agent.db", AGENT_QUERIES, agent_address,
                         timeout, poll_interval, core=core)
    finally:
        for process in reversed(children):
            stop_process(process)


def main():
    try:
        initialize(["/usr/local/bin/1panel-core"], ["/usr/local/bin/1panel-agent"],
                   Path("/opt/1panel/db"), Path("/etc/1panel/.1panel"),
                   ("127.0.0.1", 10086), "/etc/1panel/agent.sock")
    except InitializationError as error:
        print("Database initialization failed: " + str(error), file=sys.stderr)
        return 1
    print("Database migrations and service listeners are ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
