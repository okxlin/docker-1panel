#!/usr/bin/env python3
"""Observe initialization failures without exporting service output or secrets."""

import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading


CAPTURE_LIMIT = 1024 * 1024
LOG_LIMIT = 16
KNOWN_PANICS = (
    "runtime error: invalid memory address or nil pointer dereference",
    "runtime error: integer divide by zero",
    "runtime error: index out of range",
    "runtime error: slice bounds out of range",
)
FUNCTION = re.compile(
    r"((?:github\.com/1Panel-dev/1Panel/|github\.com/gin-gonic/gin/|gorm\.io/|"
    r"runtime\.|net\.|net/http\.|database/sql\.|main\.)"
    r"[A-Za-z0-9_./@+-]*(?:\(\*?[A-Za-z0-9_]+\))?(?:\.[A-Za-z0-9_]+)*)\(")
SOURCE = re.compile(
    r"(?:^|\s)/[^\s]*/([A-Za-z_][A-Za-z0-9_.-]{0,100}\.go):(\d+)"
    r"(?:\s+(?:\+0x[0-9a-fA-F]+|(?:fp|sp|pc)=0x[0-9a-fA-F]+))*\s*$")


def safe_summary(raw):
    """Return only static panic kinds, reviewed function names and source locations."""
    text = raw.decode(errors="replace")
    lower = text.lower()
    result = {"panic_types": [], "go_stack": [], "safe_error_categories": {
        "address_in_use": "address already in use" in lower,
        "database_busy": any(value in lower for value in
                             ("database is locked", "database is busy", "sqlite_busy")),
        "configuration_parse": any(value in lower for value in
                                   ("failed to parse config", "cannot parse configuration",
                                    "yaml: unmarshal errors")),
        "permission_denied": "permission denied" in lower,
        "connection_refused": "connection refused" in lower,
        "missing_core_marker": "stat /etc/1panel/.1panel: no such file or directory" in text,
    }}
    active = False
    for row in text.splitlines():
        panic = re.search(r"(?<![A-Za-z0-9_])(panic|fatal error):\s*(.*)", row)
        if panic:
            active = True
            message = panic[2]
            known = next((kind for kind in KNOWN_PANICS
                          if message == kind or message.startswith(kind + " [")), None)
            kind = known or ("panic message suppressed" if panic[1] == "panic"
                             else "fatal error message suppressed")
            if kind not in result["panic_types"] and len(result["panic_types"]) < 8:
                result["panic_types"].append(kind)
        elif active and len(result["go_stack"]) < 40:
            match = FUNCTION.search(row)
            if match and len(match[1]) <= 240:
                result["go_stack"].append({"function": match[1]})
            else:
                match = SOURCE.search(row)
                if match:
                    result["go_stack"].append({"source": match[1], "line": int(match[2])})
    return result


def channel_capture(stream, limit=CAPTURE_LIMIT):
    state = {"buffer": bytearray(), "observed_byte_count": 0, "eof": False,
             "read_error": False, "truncated": False}

    def drain():
        try:
            with stream:
                while True:
                    block = os.read(stream.fileno(), 4096)
                    if not block:
                        state["eof"] = True
                        return
                    state["observed_byte_count"] += len(block)
                    state["buffer"].extend(block)
                    if len(state["buffer"]) > limit:
                        del state["buffer"][:-limit]
                        state["truncated"] = True
        except OSError:
            state["read_error"] = True

    state["thread"] = threading.Thread(target=drain, daemon=True)
    state["thread"].start()
    return state


def channel_summary(state):
    result = safe_summary(bytes(state["buffer"]))
    finished = not state["thread"].is_alive()
    result.update({"observed_byte_count": state["observed_byte_count"],
                   "captured_byte_count": len(state["buffer"]), "eof": state["eof"],
                   "reader_thread_finished": finished,
                   "capture_complete": state["eof"] and finished and not state["read_error"]
                   and not state["truncated"],
                   "truncated": state["truncated"], "read_error": state["read_error"]})
    return result


def application_log_summaries(directory=Path("/opt/1panel/log"), limit=LOG_LIMIT,
                              byte_limit=CAPTURE_LIMIT):
    result = {"files_examined": 0, "files_read": 0, "skipped": 0,
              "file_limit_reached": False, "logs": [], "raw_persisted": False}
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            result["directory_unavailable"] = True
            return result
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".log"):
                    continue
                if result["files_examined"] == limit:
                    result["file_limit_reached"] = True
                    break
                result["files_examined"] += 1
                descriptor = None
                try:
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > byte_limit:
                        result["skipped"] += 1
                        continue
                    descriptor = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
                    info = os.fstat(descriptor)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > byte_limit:
                        result["skipped"] += 1
                        continue
                    raw = bytearray()
                    while len(raw) < byte_limit:
                        block = os.read(descriptor, min(4096, byte_limit - len(raw)))
                        if not block:
                            break
                        raw.extend(block)
                    grew = os.fstat(descriptor).st_size > byte_limit
                    result["logs"].append({"file_index": result["files_examined"],
                                           "captured_byte_count": len(raw),
                                           "capture_complete": not grew,
                                           **safe_summary(bytes(raw))})
                    result["files_read"] += 1
                except OSError:
                    result["skipped"] += 1
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
    except OSError:
        result["directory_unavailable"] = True
    return result


def diagnostic_summary(state):
    channels = {name: channel_summary(value) for name, value in state["channels"].items()}
    result = {"process": state["name"] if state["name"] in {"1panel-core", "1panel-agent"}
              else "suppressed", "exit_code": state["process"].returncode,
              "capture_truncated": any(value["truncated"] for value in channels.values()),
              "raw_persisted": False, "channels": channels,
              "observation_complete": all(value["capture_complete"] for value in channels.values()),
              "panic_types": [], "go_stack": []}
    for value in channels.values():
        result["panic_types"].extend(kind for kind in value["panic_types"]
                                     if kind not in result["panic_types"])
        result["go_stack"].extend(value["go_stack"])
    result["go_stack"] = result["go_stack"][:40]
    return result


def main():
    # The original initializer is loaded only inside the container entry point.
    spec = importlib.util.spec_from_file_location("initialize_databases", "/app/initialize-databases.py")
    initializer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(initializer)
    original_popen = subprocess.Popen
    captures = []

    def diagnostic_popen(command, *args, **kwargs):
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
        process = original_popen(command, *args, **kwargs)
        captures.append({"process": process, "name": Path(command[0]).name,
                         "channels": {"stdout": channel_capture(process.stdout),
                                      "stderr": channel_capture(process.stderr)}})
        return process

    initializer.subprocess.Popen = diagnostic_popen
    status = 1
    try:
        status = initializer.main()
    finally:
        for state in captures:
            for value in state["channels"].values():
                value["thread"].join(timeout=2)
            print("INITIALIZATION_DIAGNOSTIC " + json.dumps(diagnostic_summary(state)), flush=True)
        if status != 0:
            print("INITIALIZATION_APPLICATION_LOG_DIAGNOSTIC " +
                  json.dumps(application_log_summaries()), flush=True)
        initializer.subprocess.Popen = original_popen
    return status


if __name__ == "__main__":
    raise SystemExit(main())
