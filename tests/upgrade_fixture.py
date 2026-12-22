#!/usr/bin/env python3
"""Probe real V2 entrypoint initialization and persisted state across image replacement."""

import argparse
import base64
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

import snapshot_fixture as panel

STATE = Path("/tmp/upgrade-state.json")
CORE_KEYS = ("UserName", "Password", "SecurityEntrance", "ServerPort", "SystemPort",
             "EncryptKey", "PASSWORD_PRIVATE_KEY", "PASSWORD_PUBLIC_KEY", "PanelName", "SessionTimeout")
AGENT_KEYS = ("BaseDir", "NodePort", "LocalSSHConn", "EncryptKey")
CANARIES = {"upgrade-canary.txt": "task-owned image upgrade bytes\n",
            "backup/upgrade-canary.txt": "task-owned retained backup bytes\n",
            "tools/supervisord/supervisor.d/upgrade-canary.ini":
            "[program:upgrade-canary]\ncommand=/usr/bin/sleep 600\nuser=root\n"
            "directory=/tmp\nnumprocs=1\nautostart=false\nautorestart=false\n"}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def initialize():
    # The runner binds a task-owned fake socket at the product's default DockerSockPath.
    if not Path("/var/run/docker.sock").is_socket() or not Path(panel.SOCKET).is_socket():
        raise panel.SmokeError("task-owned Docker fixture socket is missing")
    # The entrypoint's interactive initialization can echo its password. Keep it out of Docker logs.
    descriptor = os.open(os.devnull, os.O_WRONLY)
    os.dup2(descriptor, 1)
    os.dup2(descriptor, 2)
    os.close(descriptor)
    os.execv("/usr/local/bin/entrypoint.sh", ["/usr/local/bin/entrypoint.sh"])


def request(opener, port, method, path, body=None, headers=None):
    options = {"Content-Type": "application/json", "1Panel-NodeID": "1"}
    entrance = os.environ.get("UPGRADE_ENTRANCE")
    if entrance:
        options["EntranceCode"] = base64.b64encode(entrance.encode()).decode()
    # Pinned v2.6.1 frontend/api/index.ts sends the in-memory pcsrftoken on unsafe methods.
    if method not in ("GET", "HEAD", "OPTIONS", "TRACE"):
        for handler in opener.handlers:
            if isinstance(handler, urllib.request.HTTPCookieProcessor):
                token = next((cookie.value for cookie in handler.cookiejar if cookie.name == "pcsrftoken"), None)
                if token:
                    options["X-CSRF-Token"] = token
    options.update(headers or {})
    request = urllib.request.Request("http://127.0.0.1:" + port + "/api/v2" + path,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers=options, method=method)
    try:
        with opener.open(request, timeout=20) as response:
            status, raw = response.status, response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(4 * 1024 * 1024)
    try:
        value = json.loads(raw)
    except ValueError:
        raise panel.SmokeError(method + " " + path + " returned non-JSON data") from None
    if status != 200 or value.get("code") != 200:
        code = value.get("code") if type(value.get("code")) is int else None
        csrf_invalid = "csrf token invalid" in str(value.get("message", "")).lower()
        raise panel.SmokeError(method + " " + path + " did not return HTTP/API 200 (http=" + str(status) +
                               ", api=" + str(code) + ", csrf_token_invalid=" + str(csrf_invalid) + ")")
    return value.get("data")


def encrypted_password(password):
    # Match frontend utils/auth.ts: RSA PKCS#1 v1.5 wrapping an ASCII AES-256 key, then CBC/PKCS7.
    public = panel.read_setting(panel.database("v2"), "PASSWORD_PUBLIC_KEY")
    if not public or "PUBLIC KEY" not in public:
        raise panel.SmokeError("panel login RSA public key is missing")
    key, iv = secrets.token_hex(16).encode(), secrets.token_bytes(16)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, public.encode())
        os.close(write_fd)
        write_fd = None
        wrapped = subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey",
                                  "/proc/self/fd/" + str(read_fd)], input=key, capture_output=True,
                                 pass_fds=(read_fd,), timeout=10)
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
    cipher = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-K", key.hex(), "-iv", iv.hex()],
                            input=password.encode(), capture_output=True, timeout=10)
    if wrapped.returncode or cipher.returncode:
        raise panel.SmokeError("in-memory login encryption failed")
    return ":".join(base64.b64encode(item).decode() for item in (wrapped.stdout, iv, cipher.stdout))


def login(port):
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    entrance = os.environ["UPGRADE_ENTRANCE"]
    request(opener, port, "GET", "/core/auth/setting")
    user = request(opener, port, "POST", "/core/auth/login",
                   {"name": os.environ["UPGRADE_USERNAME"],
                    "password": encrypted_password(os.environ["UPGRADE_PASSWORD"]),
                    "language": "en", "captcha": "", "captchaID": ""},
                   {"EntranceCode": base64.b64encode(entrance.encode()).decode()})
    if not user or user.get("name") != os.environ["UPGRADE_USERNAME"] or not list(cookies):
        raise panel.SmokeError("retained credentials did not establish a login session")
    # An authenticated endpoint proves the cookie is usable, beyond a successful login response.
    current = request(opener, port, "GET", "/core/auth/current")
    if not current or current.get("name") != os.environ["UPGRADE_USERNAME"]:
        raise panel.SmokeError("authenticated current account differs")
    return opener


def row_state(path, keys):
    result = {}
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10) as database:
        for key in keys:
            rows = database.execute("SELECT id,created_at,value FROM settings WHERE key=?", (key,)).fetchall()
            if len(rows) != 1:
                raise panel.SmokeError("retained setting is missing or duplicated: " + key)
            result[key] = {"id": rows[0][0], "created_at": rows[0][1],
                           "value_sha256": sha(str(rows[0][2]).encode())}
    return result


def file_state(path):
    if not path.is_file() or path.is_symlink():
        raise panel.SmokeError("retained file is missing or not regular: " + path.name)
    return {"sha256": sha(path.read_bytes()), "mode": oct(stat.S_IMODE(path.stat().st_mode))}


def persisted_state():
    data = panel.DATA.resolve()
    if data != panel.DATA or data.is_symlink():
        raise panel.SmokeError("default application storage is outside the task /opt mount")
    root = data / "ssh"
    if not Path("/root/.ssh").is_symlink() or Path("/root/.ssh").resolve() != root or \
            stat.S_IMODE(root.stat().st_mode) != 0o700:
        raise panel.SmokeError("default SSH directory is not private persistent application storage")
    with sqlite3.connect(panel.database("v2", agent=True).as_uri() + "?mode=ro", uri=True) as database:
        certs = database.execute("SELECT id,name,encryption_mode,private_key_path,public_key_path "
                                 "FROM root_certs ORDER BY id").fetchall()
        backups = database.execute("SELECT id,name,type,backup_path,vars,created_at FROM backup_accounts "
                                   "ORDER BY id").fetchall()
    if not certs or not backups:
        raise panel.SmokeError("initialized SSH identity or backup account is missing")
    keys = []
    for identifier, name, algorithm, private_path, public_path in certs:
        private, public = Path(private_path), Path(public_path)
        if private.resolve().parent != root or public.resolve().parent != root:
            raise panel.SmokeError("SSH key metadata escaped persistent application storage")
        private_state, public_state = file_state(private), file_state(public)
        if private_state["mode"] != "0o600":
            raise panel.SmokeError("retained SSH private key has unsafe permissions")
        fingerprint = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", str(public)],
                                     capture_output=True, text=True, timeout=10)
        derived = subprocess.run(["ssh-keygen", "-y", "-f", str(private)], capture_output=True, timeout=10)
        if fingerprint.returncode or derived.returncode or \
                derived.stdout.split()[:2] != public.read_bytes().split()[:2]:
            raise panel.SmokeError("retained SSH pair or public fingerprint is invalid")
        keys.append({"id": identifier, "name": name, "algorithm": algorithm,
                     "private": private_state, "public": public_state,
                     "public_fingerprint": fingerprint.stdout.split()[1]})
    if not any(key["name"] == "id_ed25519_1panel" and key["algorithm"] == "ed25519" for key in keys):
        raise panel.SmokeError("default ed25519 identity is missing")
    authorized = file_state(root / "authorized_keys")
    if authorized["mode"] != "0o600":
        raise panel.SmokeError("retained authorized keys have unsafe permissions")
    secret = file_state(data / "tmp/.secret")
    secret["bytes"] = (data / "tmp/.secret").stat().st_size
    if secret["mode"] != "0o600" or not secret["bytes"]:
        raise panel.SmokeError("startup secret file must be nonempty and private")
    return {"core_settings": row_state(panel.database("v2"), CORE_KEYS),
            "agent_settings": row_state(panel.database("v2", agent=True), AGENT_KEYS),
            "backup_accounts": [{"id": row[0], "row_sha256": sha(json.dumps(row).encode())} for row in backups],
            "ssh_keys": keys, "ssh_directory_mode": "0o700", "authorized_keys": authorized,
            "files": {name: file_state(data / name) for name in CANARIES},
            "initialized_flag": file_state(data / ".docker_initialized"),
            "secret_file": secret}


def probe(args):
    result = {"passed": False, "phase": args.phase, "credentials_exported": False,
              "private_keys_exported": False, "api_checks": []}
    try:
        panel.PANEL_CONFIGS["v2"] = args.panel_config
        port = os.environ["UPGRADE_PORT"]
        anonymous = urllib.request.build_opener()

        def ready():
            # /core/auth/setting is public; /health/check requires the real login session below.
            request(anonymous, port, "GET", "/core/auth/setting")
            return (panel.DATA / ".docker_initialized").is_file() and \
                len(panel.services("v2")) == 2 and Path("/etc/1panel/agent.sock").is_socket()

        panel.wait_for(ready, 180, "actual entrypoint, API and both panel services did not become ready")
        opener = login(port)
        request(opener, port, "GET", "/health/check")
        result["retained_credentials_login"] = True
        result["api_checks"].extend(["health/check", "core/auth/login", "core/auth/current"])
        if args.phase == "seed":
            request(opener, port, "POST", "/core/settings/update", {"key": "PanelName", "value": "upgrade-canary"})
            for name, content in CANARIES.items():
                path = panel.DATA / name
                path.parent.mkdir(parents=True, exist_ok=True)
                # Pinned v2.6.1 CreateFile creates an empty file; SaveContent writes its bytes.
                request(opener, port, "POST", "/files", {"path": str(path), "isDir": False, "mode": 0o600})
                request(opener, port, "POST", "/files/save", {"path": str(path), "content": content})
            result["api_checks"].extend(["core/settings/update", "files/create", "files/save"])
        for name, content in CANARIES.items():
            if (panel.DATA / name).read_bytes() != content.encode():
                raise panel.SmokeError("retained canary bytes differ")
            request(opener, port, "POST", "/files/content", {"path": str(panel.DATA / name)})
        backups = request(opener, port, "POST", "/backups/search", {"page": 1, "pageSize": 100, "type": "LOCAL"})
        if not (backups or {}).get("items"):
            raise panel.SmokeError("retained local backup account is not available through the real API")
        processes = request(opener, port, "GET", "/hosts/tool/supervisor/process") or []
        if not any(item.get("name") == "upgrade-canary" and item.get("command") == "/usr/bin/sleep 600"
                   for item in processes):
            raise panel.SmokeError("business Supervisor canary is not available through the real API")
        result["api_checks"].extend(["files/content", "backups/search", "hosts/tool/supervisor/process"])
        state = persisted_state()
        if args.phase == "seed":
            with STATE.open("x", encoding="utf-8") as output:
                output.write(json.dumps(state) + "\n")
        else:
            before = json.loads(STATE.read_text(encoding="utf-8"))
            # A same-image recreation control observed .secret rotation with unchanged durable encryption keys.
            # Keep its regular/nonempty/0600 checks above and report rotation, rather than requiring byte equality.
            result["startup_secret"] = {"regular_nonempty_private": True,
                                        "rotated": before["secret_file"]["sha256"] != state["secret_file"]["sha256"],
                                        "before": before["secret_file"], "after": state["secret_file"]}
            result["retained_state_checks"] = {key: value == state.get(key) for key, value in before.items()
                                               if key != "secret_file"}
            if not all(result["retained_state_checks"].values()):
                raise panel.SmokeError("retained database identities, settings, keys or data files changed")
            request(opener, port, "POST", "/hosts/ssh/cert",
                    {"name": "upgrade-created-ed25519", "mode": "generate", "encryptionMode": "ed25519",
                     "passPhrase": "", "description": "task-owned post-upgrade SSH generation"})
            generated = next((key for key in persisted_state()["ssh_keys"] if key["name"] == "upgrade-created-ed25519"), None)
            if not generated or generated["algorithm"] != "ed25519":
                raise panel.SmokeError("post-upgrade SSH generation did not persist a valid ed25519 pair")
            result["post_upgrade_ssh_generation"] = generated
            result["api_checks"].append("hosts/ssh/cert")
        result["retained_state"] = state
        version = panel.read_setting(panel.database("v2"), "SystemVersion")
        agent_version = panel.read_setting(panel.database("v2", agent=True), "SystemVersion")
        if version != args.version or agent_version != args.version:
            raise panel.SmokeError("running image did not synchronize its expected version to both databases")
        control = Path("/usr/local/bin/1pctl").read_text()
        if not re.search(r"^ORIGINAL_VERSION=" + re.escape(args.version) + r"$", control, re.M):
            raise panel.SmokeError("installed control version differs from expected image version")
        running = panel.services("v2")
        binaries = {}
        for name, pid in running.items():
            installed = Path("/usr/local/bin") / name
            installed_sha = panel.file_digest(installed)
            if installed_sha != panel.file_digest(Path("/proc") / pid / "exe"):
                raise panel.SmokeError("Supervisor does not execute the installed image binary")
            binaries[name] = installed_sha
        result.update(version=version, running_binary_sha256=binaries, panel_config=args.panel_config,
                      actual_entrypoint_initialized=True, passed=True)
    except Exception as error:
        result["error"] = str(error) if isinstance(error, panel.SmokeError) else \
            "upgrade fixture failed (" + type(error).__name__ + ")"
    print(json.dumps(result), flush=True)
    return 0 if result["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("init", "seed", "verify"))
    parser.add_argument("--panel-config", default="/etc/1panel/supervisord.conf",
                        choices=("/etc/supervisor/conf.d/supervisord.conf", "/etc/1panel/supervisord.conf"))
    parser.add_argument("--version")
    args = parser.parse_args()
    if args.phase == "init":
        initialize()
        return 0
    if not args.version:
        parser.error("--version is required for probes")
    return probe(args)


if __name__ == "__main__":
    raise SystemExit(main())
