"""Contrats de sécurité statiques des fichiers Docker Compose."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class BlueMapComposeSecurityTests(unittest.TestCase):
    def test_bluemap_is_internal_and_reproducible(self) -> None:
        for filename in ("docker-compose.yml", "docker-compose.example.yml"):
            with self.subTest(filename=filename):
                compose = yaml.safe_load((ROOT / filename).read_text())
                services = compose["services"]
                bluemap = services["bluemap"]

                self.assertNotIn("ports", bluemap)
                self.assertEqual(bluemap["restart"], "unless-stopped")
                self.assertIn("@sha256:", bluemap["image"])
                self.assertIn("mc_map_internal", bluemap["networks"])
                self.assertIn("mc_map_internal", services["mc-admin"]["networks"])
                self.assertNotIn("internal", compose["networks"]["mc_map_internal"])
                self.assertTrue(
                    any(str(volume).endswith(":/app/world:ro")
                        for volume in bluemap["volumes"])
                )


class SocketProxyComposeTests(unittest.TestCase):
    """Le filtre du proxy, relu depuis les compose. Contre un vrai Docker :
    scripts/bench_socket_proxy.py."""

    FILES = ("docker-compose.yml", "docker-compose.example.yml")

    def _service(self, filename):
        compose = yaml.safe_load((ROOT / filename).read_text(encoding="utf-8"))
        return compose["services"]["mc-socket-proxy"]

    def _allowed(self, service, method, path):
        prefix = f"-allow{method}="
        rules = [re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", arg.removeprefix(prefix))
                 for arg in service["command"] if arg.startswith(prefix)]
        # Le proxy ancre lui-même : « ^ » + règle + « $ ».
        return any(re.search(f"^{rule}$", path) for rule in rules)

    def test_proxy_durci_et_non_expose(self):
        for filename in self.FILES:
            with self.subTest(filename=filename):
                service = self._service(filename)
                self.assertIn("@sha256:", service["image"])
                self.assertNotIn("ports", service)
                self.assertTrue(service["user"].startswith("65534:"))
                self.assertTrue(service["read_only"])
                self.assertEqual(service["cap_drop"], ["ALL"])
                self.assertEqual(service["networks"], ["mc_admin_internal"])
                self.assertIn("-allowfrom=mc-admin", service["command"])
                methods = {arg.split("=")[0] for arg in service["command"]
                           if re.match(r"-allow[A-Z]", arg)}
                self.assertEqual(methods, {"-allowGET", "-allowPOST"})

    def test_actions_necessaires_acceptees(self):
        starts = ["minecraft", "mc-doorman", "mc-backup-profile", "mc-backup-safety",
                  "mc-restore", "mc-op-levels", "mc-updater", "mc-admin-updater"]
        wanted = [("GET", "/version"), ("GET", "/v1.54/containers/json"),
                  ("GET", "/v1.54/containers/minecraft/json"),
                  ("GET", f"/v1.54/containers/{'a1' * 32}/json"),
                  ("POST", "/v1.54/containers/minecraft/stop"),
                  ("POST", "/v1.54/containers/minecraft/restart"),
                  ("POST", "/v1.54/containers/mc-doorman/stop"),
                  *[("POST", f"/v1.54/containers/{name}/start") for name in starts]]
        for filename in self.FILES:
            service = self._service(filename)
            for method, path in wanted:
                with self.subTest(filename=filename, path=path):
                    self.assertTrue(self._allowed(service, method, path))

    def test_tout_le_reste_refuse(self):
        root = "/v1.54/containers"
        unwanted = [("POST", f"{root}/create"), ("POST", "/containers/create"),
                    ("POST", f"{root}/create/start"),
                    ("POST", f"{root}/minecraft/exec"), ("POST", f"{root}/minecraft/update"),
                    ("POST", f"{root}/minecraft/kill"), ("DELETE", f"{root}/minecraft"),
                    ("POST", f"{root}/voisin/start"), ("POST", f"{root}/xminecraft/stop"),
                    ("POST", f"{root}/minecraft2/restart"),
                    ("POST", f"{root}/{'a1' * 32}/start"),
                    ("POST", f"{root}/mc-restore/stop"),
                    ("GET", f"{root}/minecraft/logs"), ("GET", f"{root}/minecraft/archive"),
                    ("GET", "/v1.54/images/json"), ("GET", "/v1.54/events")]
        for filename in self.FILES:
            service = self._service(filename)
            for method, path in unwanted:
                with self.subTest(filename=filename, method=method, path=path):
                    self.assertFalse(self._allowed(service, method, path))


if __name__ == "__main__":
    unittest.main()
