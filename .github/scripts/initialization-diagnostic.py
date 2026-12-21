#!/usr/bin/env python3
"""Capture only reviewed panic types and argument-free Go stack locations."""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import threading


spec = importlib.util.spec_from_file_location("initialize_databases", "/app/initialize-databases.py")
initializer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(initializer)
ORIGINAL_POPEN = subprocess.Popen
CAPTURE_LIMIT = 1024 * 1024
captures = []


def diagnostic_popen(command, *args, **kwargs):
    kwargs["stdout"] = subprocess.DEVNULL
    kwargs["stderr"] = subprocess.PIPE
    process = ORIGINAL_POPEN(command, *args, **kwargs)
    captured = bytearray()
    state = {"process": process, "name": Path(command[0]).name, "bytes": captured,
             "truncated": False}

    def drain():
        with process.stderr as stream:
            for block in iter(lambda: stream.read(4096), b""):
                remaining = max(0, CAPTURE_LIMIT - len(captured))
                captured.extend(block[:remaining])
                if len(block) > remaining:
                    state["truncated"] = True

    state["thread"] = threading.Thread(target=drain, daemon=True)
    state["thread"].start()
    captures.append(state)
    return process


def summary(state):
    rows = state["bytes"].decode(errors="replace").splitlines()
    known_panics = {
        "runtime error: invalid memory address or nil pointer dereference",
        "runtime error: integer divide by zero",
        "runtime error: index out of range",
        "runtime error: slice bounds out of range",
    }
    result = {"process": state["name"] if state["name"] in {"1panel-core", "1panel-agent"}
              else "suppressed", "exit_code": state["process"].returncode,
              "capture_truncated": state["truncated"], "raw_persisted": False,
              "panic_types": [], "go_stack": []}
    function = re.compile(r"^([A-Za-z0-9_./@+-]+(?:\.\(\*?[A-Za-z0-9_]+\))?(?:\.[A-Za-z0-9_]+)*)\(")
    source = re.compile(r"([A-Za-z0-9_.-]+\.go):(\d+)")
    active = False
    for row in rows:
        if row.startswith("panic: "):
            message = row.removeprefix("panic: ")
            result["panic_types"].append(message if message in known_panics
                                         else "panic message suppressed")
            active = True
        elif row.startswith("fatal error: "):
            result["panic_types"].append("fatal error message suppressed")
            active = True
        elif active and len(result["go_stack"]) < 40:
            match = function.match(row)
            if match and len(match[1]) <= 240:
                result["go_stack"].append({"function": match[1]})
            else:
                match = source.search(row)
                if match:
                    result["go_stack"].append({"source": match[1], "line": int(match[2])})
    return result


initializer.subprocess.Popen = diagnostic_popen
status = 1
try:
    status = initializer.main()
finally:
    for state in captures:
        state["thread"].join(timeout=2)
        print("INITIALIZATION_DIAGNOSTIC " + json.dumps(summary(state)), flush=True)
raise SystemExit(status)
