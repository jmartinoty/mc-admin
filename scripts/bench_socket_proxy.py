#!/usr/bin/env python3
"""Banc d'essai du proxy Docker : la configuration des compose, face à un vrai Docker.

Lance le service `mc-socket-proxy` TEL QU'ÉCRIT dans chaque compose, puis lui
envoie les requêtes permises et interdites, et fait agir les vrais adapters.

À n'exécuter que sur un moteur Docker JETABLE. Le script refuse de démarrer si
DOCKER_HOST n'est pas un socket local donné explicitement, ou si le moteur
contient déjà le moindre conteneur : jamais la production.

    colima start --profile mcbench --activate=false
    DOCKER_HOST=unix://$HOME/.colima/mcbench/docker.sock \
        python scripts/bench_socket_proxy.py
    colima delete --profile mcbench
"""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSES = ("docker-compose.yml", "docker-compose.example.yml")
WORKERS = ("mc-doorman", "mc-backup-profile", "mc-backup-safety", "mc-restore",
           "mc-op-levels", "mc-updater", "mc-admin-updater")
TARGETS = ("minecraft", "voisin", *WORKERS)
ALPINE = "alpine:3.22"
CLIENT = "mc-bench-client"
NET = "mc-bench"
ALIVE = ["sh", "-c", "trap exit TERM; while :; do sleep 0.2; done"]


# — Côté hôte ————————————————————————————————————————————————————————————————
def docker(*args: str, check: bool = True, **kwargs) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)
    if check and done.returncode:
        sys.exit(f"docker {args[0]} : {done.stderr.strip()}")
    return done.stdout.strip()


def ensure_disposable_engine() -> None:
    if not os.environ.get("DOCKER_HOST", "").startswith("unix://"):
        sys.exit("DOCKER_HOST=unix://… requis (moteur jetable, jamais la production)")
    if docker("ps", "-aq"):
        sys.exit("ce moteur contient déjà des conteneurs : banc refusé")


def proxy_args(filename: str, gid: str) -> list[str]:
    """Arguments `docker run` équivalents au service du compose."""
    import yaml

    text = (ROOT / filename).read_text(encoding="utf-8")
    service = yaml.safe_load(text)["services"]["mc-socket-proxy"]
    resolve = lambda s: re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", s)  # noqa: E731
    args = ["--user", f"65534:{gid}"]  # le GID du socket dépend de l'hôte
    if service.get("read_only"):
        args.append("--read-only")
    for cap in service.get("cap_drop", []):
        args += ["--cap-drop", cap]
    for option in service.get("security_opt", []):
        args += ["--security-opt", option]
    for volume in service["volumes"]:
        args += ["-v", volume]
    return [*args, service["image"], *(resolve(a) for a in service["command"])]


def clean() -> None:
    names = [*TARGETS, "mc-socket-proxy"]
    docker("rm", "-f", *names, check=False)
    docker("network", "rm", NET, check=False)


def host_main() -> int:
    ensure_disposable_engine()
    gid = docker("run", "--rm", "-v", "/var/run/docker.sock:/s", ALPINE, "stat", "-c", "%g", "/s")
    docker("build", "-q", "-t", CLIENT, "-", input=(
        "FROM python:3.12-slim\nRUN pip install -q 'docker>=7.0,<8.0'\n"))
    failed = 0
    for filename in COMPOSES:
        print(f"\n=== {filename}", flush=True)
        try:
            docker("network", "create", NET)
            for name in TARGETS:
                docker("create", "--name", name, ALPINE, *ALIVE)
            docker("start", "minecraft", "voisin")
            docker("run", "-d", "--name", "mc-socket-proxy", "--network", NET,
                   *proxy_args(filename, gid))
            inside = ["run", "--rm", "--network", NET, "-e",
                      "DOCKER_HOST=tcp://mc-socket-proxy:2375", "-v", f"{ROOT}:/src:ro"]
            command = [CLIENT, "python", "/src/scripts/bench_socket_proxy.py"]
            failed += subprocess.run(
                ["docker", *inside, "--network-alias", "mc-admin", *command, "--inside"]).returncode
            failed += subprocess.run(
                ["docker", *inside, *command, "--intruder"]).returncode
            if failed:
                print(docker("logs", "--tail", "15", "mc-socket-proxy", check=False))
        finally:
            clean()
    print("\nBANC : " + ("ÉCHEC" if failed else "OK"))
    return 1 if failed else 0


# — Dans le conteneur client ————————————————————————————————————————————————
def call(method: str, path: str, body: dict | None = None) -> int:
    connection = http.client.HTTPConnection("mc-socket-proxy", 2375, timeout=20)
    payload = json.dumps(body).encode() if body is not None else None
    connection.request(method, path, payload, {"Content-Type": "application/json"})
    status = connection.getresponse().status
    connection.close()
    return status


class Report:
    def __init__(self) -> None:
        self.failed = 0
        self.passed = 0

    def check(self, label: str, ok: bool, detail: object = "") -> None:
        self.passed += ok
        self.failed += not ok
        if not ok:
            print(f"  ÉCHEC  {label} {detail}")

    def end(self, title: str) -> int:
        print(f"  {title} : {self.passed} réussis, {self.failed} échoués", flush=True)
        return 1 if self.failed else 0


def inside_main() -> int:
    sys.path.insert(0, "/src/app")
    import docker as sdk

    report = Report()
    client = sdk.from_env()
    neighbour = client.containers.get("voisin").id
    minecraft = client.containers.get("minecraft").id
    bad = {"Image": ALPINE, "Cmd": ["true"], "HostConfig": {"Binds": ["/etc:/hote:ro"]}}
    v = "/v1.44"
    refused = [
        ("POST", f"{v}/containers/create", bad),
        ("POST", "/containers/create?name=mc-restore", bad),
        ("POST", f"{v}/containers/create?x=/containers/minecraft/start", bad),
        ("POST", f"{v}/containers%2fcreate", bad),
        ("POST", f"{v}//containers/create", bad),
        ("POST", f"{v}/containers/minecraft/start/../../create", bad),
        ("POST", f"{v}/containers/create/start", None),
        ("POST", f"{v}/containers/minecraft/exec", {"Cmd": ["id"]}),
        ("POST", f"{v}/exec/abc/start", {}),
        ("POST", f"{v}/containers/minecraft/update", {"CpuShares": 512}),
        ("POST", f"{v}/containers/minecraft/kill", None),
        ("POST", f"{v}/containers/minecraft/rename?name=x", None),
        ("POST", f"{v}/containers/minecraft/attach?stream=1", None),
        ("POST", f"{v}/containers/prune", None),
        ("POST", f"{v}/images/create?fromImage=alpine", None),
        ("POST", f"{v}/volumes/create", {}),
        ("POST", f"{v}/build", None),
        ("DELETE", f"{v}/containers/minecraft?force=1", None),
        ("PUT", f"{v}/containers/minecraft/archive?path=/", None),
        ("GET", f"{v}/containers/minecraft/archive?path=/etc/hostname", None),
        ("GET", f"{v}/containers/minecraft/logs?stdout=1", None),
        ("GET", f"{v}/events?until=1", None),
        ("GET", f"{v}/images/json", None),
        ("GET", f"{v}/info", None),
        *[("POST", f"{v}/containers/{target}/{action}", None)
          for target in ("voisin", neighbour, minecraft, "minecraft2", "xminecraft")
          for action in ("start", "stop", "restart")],
        *[("POST", f"{v}/containers/{name}/restart", None) for name in WORKERS],
        *[("POST", f"{v}/containers/{name}/stop", None)
          for name in WORKERS if name != "mc-doorman"],
    ]
    for method, path, body in refused:
        status = call(method, path, body)
        report.check(f"{method} {path}", status in (403, 405), f"-> {status}, refus attendu")

    from adapters.app_update import DockerAppUpdater
    from adapters.backup import DockerBackupTrigger
    from adapters.docker_proxy import DockerProxyContainer, DockerServerDiscovery
    from adapters.doorman import DockerDoorman
    from adapters.op_levels import DockerOpLevelsApply
    from adapters.restore import DockerRestoreTrigger
    from adapters.updater import MinecraftUpdater
    from domain.errors import ServerUnavailable

    def running(name: str) -> bool:
        return client.containers.get(name).status == "running"

    def step(label: str, action, name: str, expected: bool) -> None:
        try:
            action()
            report.check(label, running(name) is expected, "état inattendu")
        except Exception as exc:  # noqa: BLE001 — le banc rapporte tout
            report.check(label, False, f"-> {exc}")

    game = DockerProxyContainer("minecraft")
    before = game.status().started_at
    step("restart minecraft", game.restart, "minecraft", True)
    report.check("restart effectif", game.status().started_at != before)
    step("stop minecraft", lambda: game.stop(timeout=2), "minecraft", False)
    step("start minecraft", game.start, "minecraft", True)
    listed = {c.name for c in DockerServerDiscovery().list_all()}
    report.check("liste des conteneurs", set(TARGETS) <= listed, listed)

    with tempfile.TemporaryDirectory() as tmp:
        doorman = DockerDoorman("mc-doorman", f"{tmp}/doorman.json")
        step("portier engagé", lambda: doorman.engage("m", "k"), "mc-doorman", True)
        step("portier relevé", doorman.release, "mc-doorman", False)
        restore = DockerRestoreTrigger("mc-restore", f"{tmp}/cible")
        step("mc-restore", lambda: restore.restore("a/b.tar.gz"), "mc-restore", True)
    step("mc-backup-profile", DockerBackupTrigger("mc-backup-profile").trigger,
         "mc-backup-profile", True)
    step("mc-backup-safety", DockerBackupTrigger("mc-backup-safety").trigger,
         "mc-backup-safety", True)
    step("mc-op-levels", DockerOpLevelsApply("mc-op-levels").apply, "mc-op-levels", True)
    step("mc-updater", MinecraftUpdater("", "mc-updater").apply, "mc-updater", True)
    step("mc-admin-updater", DockerAppUpdater("mc-admin-updater").start,
         "mc-admin-updater", True)

    try:
        DockerProxyContainer("voisin").restart()
        report.check("refus expliqué", False, "aucun refus")
    except ServerUnavailable as exc:
        report.check("refus expliqué", "mc-socket-proxy" in str(exc), exc)
    report.check("voisin intact", running("voisin"))
    return report.end("mc-admin")


def intruder_main() -> int:
    """Autre conteneur du même réseau : même la lecture lui est refusée."""
    report = Report()
    for path in ("/version", "/v1.44/containers/json"):
        report.check(f"intrus GET {path}", call("GET", path) == 403)
    return report.end("intrus")


if __name__ == "__main__":
    modes = {"--inside": inside_main, "--intruder": intruder_main}
    sys.exit(modes.get(sys.argv[1] if len(sys.argv) > 1 else "", host_main)())
