#!/usr/bin/env python3
"""Replace a published V2 image with a compiled image using the same retained task storage."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import uuid

LABEL = "upgrade-smoke.run"
SOCKET_NAME = "snapshot-smoke-docker.sock"


class SmokeError(Exception):
    pass


def initial_password():
    # Official core/cmd/server/cmd/update.go accepts 8..30 chars with mixed character classes.
    return "Upgrade_1" + secrets.token_hex(8)


def timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("timestamp must be ISO 8601") from None
    if result.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamp must include a timezone")
    return result.astimezone(timezone.utc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-image", required=True, help="Published immutable repo@sha256 reference")
    parser.add_argument("--new-image", required=True)
    parser.add_argument("--edition", choices=("cn", "global"), required=True)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--expected-revision", required=True)
    parser.add_argument("--old-panel-config", default="/etc/1panel/supervisord.conf",
                        choices=("/etc/supervisor/conf.d/supervisord.conf", "/etc/1panel/supervisord.conf"))
    parser.add_argument("--cutoff", type=timestamp, default=datetime.now(timezone.utc) - timedelta(hours=48))
    parser.add_argument("--old-published-at", type=timestamp,
                        help="Registry publication timestamp from the separately verified immutable manifest")
    parser.add_argument("--daemon-id", help="Require this exact local development/test daemon identity")
    parser.add_argument("--artifacts-dir", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", args.old_image):
        parser.error("--old-image must be an immutable published repo@sha256 reference")
    if args.new_image.startswith("-") or any(char.isspace() for char in args.new_image):
        parser.error("--new-image must be a Docker image reference")
    if not re.fullmatch(r"[0-9a-f]{40}", args.expected_revision):
        parser.error("--expected-revision must be a complete Git commit SHA")
    if args.old_published_at and args.old_published_at >= args.cutoff:
        parser.error("old manifest publication must precede the 48-hour cutoff")
    sources = [Path(__file__).resolve(), Path(__file__).resolve().with_name("upgrade_fixture.py"),
               Path(__file__).resolve().with_name("snapshot_fixture.py")]
    run_id = uuid.uuid4().hex
    project = "1panel-upgrade-smoke-" + args.edition + "-" + run_id[:12]
    config = Path(tempfile.mkdtemp(prefix=project + "-docker-config-")).resolve()
    env = os.environ.copy()
    # The product CLI restricts usernames to letters, digits and underscores (3..30 characters).
    env.update(DOCKER_CONFIG=str(config), DOCKER_HOST="unix:///var/run/docker.sock",
               UPGRADE_USERNAME="upgrade_" + secrets.token_hex(6), UPGRADE_PASSWORD=initial_password(),
               UPGRADE_ENTRANCE="upgrade-" + secrets.token_hex(6), UPGRADE_PORT="" + str(18000 + secrets.randbelow(10000)))
    for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        env.pop(key, None)
    report = {"passed": False, "edition": args.edition, "run_id": run_id,
              "old_image": args.old_image, "new_image": args.new_image,
              "cutoff": args.cutoff.isoformat(),
              "old_published_at": args.old_published_at.isoformat() if args.old_published_at else None,
              "source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources},
              "isolation": {"network": "none", "privileged": False, "host_engine_socket": False,
                            "storage": "new labelled volumes, retained after the test",
                            "application_entrypoint": "real image entrypoint; no RESET or template bypass",
                            "docker_api": "one task-owned empty read-only fixture, same socket in both images"},
              "credentials_exported": False, "private_keys_exported": False}
    containers, retained_volumes = [], []
    started = time.monotonic()

    def docker(*arguments, timeout=30, check=True):
        result = subprocess.run(["docker", *arguments], env=env, text=True, capture_output=True, timeout=timeout)
        if check and result.returncode:
            raise SmokeError("task docker " + arguments[0] + " failed (exit " + str(result.returncode) + ")")
        return result

    def inspect(identifier):
        return json.loads(docker("inspect", identifier).stdout)[0]

    def owned_volume(suffix):
        name = project + "-" + suffix
        if docker("volume", "inspect", name, check=False).returncode == 0:
            raise SmokeError("refusing a preexisting task volume")
        docker("volume", "create", "--driver", "local", "--label", LABEL + "=" + run_id, name)
        retained_volumes.append(name)
        value = json.loads(docker("volume", "inspect", name).stdout)[0]
        if value.get("Driver") != "local" or value.get("Labels", {}).get(LABEL) != run_id or \
                not re.fullmatch(r"/[^\0]*/volumes/" + re.escape(name) + r"/_data", value.get("Mountpoint", "")):
            raise SmokeError("task volume ownership or canonical mountpoint differs")
        return value

    def remove(identifier):
        if inspect(identifier)["Config"].get("Labels", {}).get(LABEL) != run_id:
            raise SmokeError("container removal refused: ownership label differs")
        docker("rm", "--force", "--volumes", identifier)
        containers.remove(identifier)

    def probe(identifier, phase, version, panel_config):
        options = [item for key in ("UPGRADE_USERNAME", "UPGRADE_PASSWORD", "UPGRADE_ENTRANCE", "UPGRADE_PORT")
                   for item in ("--env", key)]
        result = docker("exec", *options, identifier, "/usr/bin/python3", "/tmp/upgrade_fixture.py", phase,
                        "--version", version, "--panel-config", panel_config, timeout=360, check=False)
        try:
            value = json.loads(result.stdout)
        except ValueError:
            state = inspect(identifier)["State"]
            report["failed_runtime"] = {key: state[key] for key in ("Status", "Running", "ExitCode", "OOMKilled")}
            report["failed_runtime"].update(exec_exit=result.returncode, stdout_bytes=len(result.stdout.encode()),
                                            stderr_bytes=len(result.stderr.encode()))
            raise SmokeError("upgrade probe did not emit a structured sanitized result") from None
        report[phase] = value
        if result.returncode or value.get("passed") is not True:
            raise SmokeError("real image upgrade " + phase + " probe failed")
        return value

    try:
        info = json.loads(docker("info", "--format", "{{json .}}").stdout)
        if info.get("Architecture") not in ("x86_64", "amd64") or \
                (args.daemon_id and info.get("ID") != args.daemon_id):
            raise SmokeError("upgrade test requires the named native amd64 development/test Docker daemon")
        report["daemon"] = {"id": info.get("ID"), "name": info.get("Name"), "architecture": info.get("Architecture")}
        images = {}
        for phase, reference in (("old", args.old_image), ("new", args.new_image)):
            value = json.loads(docker("image", "inspect", reference).stdout)[0]
            if value.get("Architecture") != "amd64" or value.get("Os") != "linux" or \
                    not re.fullmatch(r"sha256:[0-9a-f]{64}", value.get("Id", "")):
                raise SmokeError("both upgrade images must be immutable native linux/amd64 images")
            labels = value["Config"].get("Labels") or {}
            images[phase] = {"id": value["Id"], "created": value["Created"],
                             "version": labels.get("org.opencontainers.image.version"),
                             "revision": labels.get("org.opencontainers.image.revision")}
        report["images"] = images
        if timestamp(images["old"]["created"]) >= args.cutoff:
            raise SmokeError("old image creation is newer than the 48-hour cutoff")
        if images["new"]["revision"] != args.expected_revision or images["new"]["version"] != args.expected_version or \
                images["old"]["id"] == images["new"]["id"]:
            raise SmokeError("compiled image version/revision or distinct replacement identity differs")
        old_version = images["old"]["version"]
        if not old_version:
            raise SmokeError("old published image must expose its concrete OCI version")
        data, runtime = owned_volume("data"), owned_volume("runtime")
        report["retained_volumes"] = [{key: value[key] for key in ("Name", "Mountpoint", "Driver")}
                                      for value in (data, runtime)]
        print(json.dumps({"task": project, "image_ids": {key: value["id"] for key, value in images.items()},
                          "retained_storage": report["retained_volumes"], "isolation": report["isolation"]}), flush=True)
        # Produce the fake socket on daemon-owned storage, including when this runner is containerized.
        server = docker("create", "--name", project + "-socket", "--label", LABEL + "=" + run_id,
                        "--network", "none", "--security-opt", "no-new-privileges=true", "--pids-limit", "128",
                        "--mount", "type=volume,src=" + runtime["Name"] + ",dst=/tmp",
                        "--entrypoint", "/usr/bin/python3", images["old"]["id"],
                        "/tmp/snapshot_fixture.py", "server", "--generation", "v2").stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", server):
            raise SmokeError("Docker did not return an exact owned socket server ID")
        containers.append(server)
        for source in sources[1:]:
            docker("cp", str(source), server + ":/tmp/" + source.name)
        docker("start", server)
        for _ in range(100):
            if docker("exec", server, "/usr/bin/python3", "-c",
                      "from pathlib import Path; raise SystemExit(0 if Path('/tmp/" + SOCKET_NAME + "').is_socket() else 1)",
                      check=False).returncode == 0:
                break
            time.sleep(0.1)
        else:
            raise SmokeError("task-owned fake Docker socket did not become ready")
        socket_source = runtime["Mountpoint"] + "/" + SOCKET_NAME
        mounts = ["--mount", "type=volume,src=" + data["Name"] + ",dst=/opt",
                  "--mount", "type=volume,src=" + runtime["Name"] + ",dst=/tmp",
                  "--mount", "type=bind,src=" + socket_source + ",dst=/var/run/docker.sock"]
        before_mounts = None
        for phase in ("old", "new"):
            env.update(PORT=env["UPGRADE_PORT"], BASE_DIR="/opt", RESET="false",
                       USERNAME=env["UPGRADE_USERNAME"] if phase == "old" else "unused_replacement_user",
                       PASSWORD=env["UPGRADE_PASSWORD"] if phase == "old" else initial_password(),
                       ENTRANCE=env["UPGRADE_ENTRANCE"] if phase == "old" else "unused-replacement-entrance")
            options = [item for key in ("PORT", "BASE_DIR", "USERNAME", "PASSWORD", "ENTRANCE") for item in ("--env", key)]
            container = docker("create", "--name", project + "-" + phase, "--label", LABEL + "=" + run_id,
                               "--network", "none", "--cpus", "1", "--memory", "2g", "--pids-limit", "256",
                               "--security-opt", "no-new-privileges=true", *mounts, *options,
                               "--entrypoint", "/usr/bin/python3", images[phase]["id"],
                               "/tmp/upgrade_fixture.py", "init").stdout.strip()
            if not re.fullmatch(r"[0-9a-f]{64}", container):
                raise SmokeError("Docker did not return an exact owned panel container ID")
            containers.append(container)
            actual = inspect(container)
            signature = [{key: item.get(key) for key in ("Type", "Source", "Destination", "Name", "RW")}
                         for item in actual["Mounts"]]
            signature.sort(key=lambda item: item["Destination"])
            expected = {"/opt": ("volume", data["Name"]), "/tmp": ("volume", runtime["Name"]),
                        "/var/run/docker.sock": ("bind", socket_source)}
            if len(signature) != 3 or any(item["Destination"] not in expected or \
                    (item["Type"], item["Name"] if item["Type"] == "volume" else item["Source"]) != expected[item["Destination"]]
                    for item in signature):
                raise SmokeError("panel mounts escaped the three declared task-owned sources")
            if before_mounts is not None and signature != before_mounts:
                raise SmokeError("replacement container did not reuse the exact same mounts")
            before_mounts = signature
            if actual["Image"] != images[phase]["id"]:
                raise SmokeError("running container image identity differs from the pinned image")
            docker("start", container)
            panel_config = args.old_panel_config if phase == "old" else "/etc/1panel/supervisord.conf"
            probe(container, "seed" if phase == "old" else "verify", images[phase]["version"], panel_config)
            docker("stop", "--time", "20", container, timeout=35)
            remove(container)
        report.update(passed=True, exact_mounts_reused=True, replaced_old_container=True,
                      replacement_environment_did_not_reset_account=True)
    except Exception as error:
        report["error"] = str(error) if isinstance(error, SmokeError) else \
            "upgrade runner failed (" + type(error).__name__ + ")"
    finally:
        for identifier in list(reversed(containers)):
            try:
                remove(identifier)
            except Exception as error:
                report.update(passed=False, cleanup_error="owned container cleanup failed (" + type(error).__name__ + ")")
        report["retained_volume_names"] = retained_volumes
        report["cleanup"] = "removed only labelled task containers and their anonymous volumes; named data retained"
    report["seconds"] = round(time.monotonic() - started, 3)
    if args.artifacts_dir:
        directory = args.artifacts_dir.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("upgrade-" + args.edition + "-" + run_id + ".json")
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(json.dumps(report, indent=2) + "\n")
        report["report_path"] = str(path)
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
