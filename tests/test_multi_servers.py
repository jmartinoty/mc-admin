"""Multi-serveurs (lot 1) : deux serveurs pilotés sans se mélanger.

Les services supplémentaires sont les VRAIS (config.build_extra_service), sur
des dossiers temporaires ; seuls Docker et RCON sont remplacés.
"""
from __future__ import annotations

import dataclasses
import os
import re
import socketserver
import stat
import struct
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from adapters.rcon import decode_packet, encode_packet
from adapters.server_secrets import FileRconSecret
from adapters.servers_store import JsonServers
from api.app import build_managed_server
from api.server_scope import is_global_path, prefix_url
from config import Settings, build_extra_service, extra_server_settings
from domain.errors import InvalidGameValue
from domain.model import Player, ServerEntry
from server_registry import ManagedServer, ServerRegistry
from tests.fakes import FakeContainer, FakeGame
from tests.test_api import ApiTestBase

MAIN = ServerEntry(id="principal", name="Serveur principal", container="minecraft",
                   rcon_host="minecraft")
EXTRA = ServerEntry(id="creatif", name="Créatif", container="mc-creatif",
                    rcon_host="mc-creatif", world_dir="monde")

# Une adresse interne posée dans une page : attribut HTML ou fetch() en ligne.
LINK_RE = re.compile(
    r'(?:\b(?:href|action|src|formaction|data-[a-z-]*url)=|fetch\()"(/[^"]*)"')


class TestSettingsIsolation(unittest.TestCase):
    def setUp(self):
        self.settings = Settings.from_env({
            "RCON_PASSWORD": "secret-du-principal", "SESSION_SECRET": "s",
            "MINECRAFT_CONTAINER": "minecraft", "MC_BACKUP_CONTAINER": "b",
            "MC_PROFILE_BACKUP_CONTAINER": "mc-backup-profile",
            "MC_RESTORE_CONTAINER": "mc-restore", "MC_DOORMAN_CONTAINER": "mc-doorman",
            "MC_OP_LEVELS_CONTAINER": "mc-op-levels", "MC_MODS_DIR": "/mc-mods",
            "MC_STATS_DIR": "/mc-stats", "MC_USERCACHE_FILE": "/usercache.json",
            "MC_SPARK_DIR": "/spark", "SERVERS_ROOT": "/friends",
        })

    def test_no_state_file_or_tool_is_shared(self):
        """Tout champ désignant un fichier, un dossier ou un conteneur diffère,
        sauf la liste fermée de ce qui est commun à l'application. Un réglage
        ajouté plus tard à Settings tombe donc dans ce test."""
        shared = {"rbac_config", "servers_file", "notification_config_file",
                  "users_file", "custom_roles_file", "sessions_file", "totp_file", "api_tokens_file",
                  "display_names_file", "password_store_file", "app_update_file",
                  "app_update_snooze_file", "watched_containers_file"}
        own = extra_server_settings(self.settings, EXTRA)
        for field in dataclasses.fields(Settings):
            if not field.name.endswith(("_file", "_dir", "_db", "_log", "_container", "_config")):
                continue
            if field.name in shared:
                continue
            main_value = getattr(self.settings, field.name)
            own_value = getattr(own, field.name)
            with self.subTest(field.name):
                self.assertTrue(own_value == "" or own_value != main_value,
                                f"{field.name} partagé : {own_value!r}")

    def test_main_rcon_password_is_never_reused(self):
        own = extra_server_settings(self.settings, EXTRA)
        self.assertEqual(own.rcon_password, "")
        self.assertEqual(own.session_secret, "")

    def test_game_files_come_from_the_server_folder(self):
        own = extra_server_settings(self.settings, EXTRA)
        self.assertEqual(own.mc_log_file, "/friends/creatif/logs/latest.log")
        self.assertEqual(own.stats_dir, "/friends/creatif/monde/players/stats")


class TestRconSecret(unittest.TestCase):
    def test_file_is_private_and_reread(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret = FileRconSecret(f"{tmp}/creatif")
            self.assertEqual(secret.get(), "")
            secret.set("un")
            secret.set("deux")
            self.assertEqual(secret.get(), "deux")
            path = Path(tmp, "creatif", "rcon-password")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual([p.name for p in path.parent.iterdir()], ["rcon-password"])


class TestRegistry(unittest.TestCase):
    def _task(self, log, name, fail=False):
        task = mock.Mock()
        task.start.side_effect = (RuntimeError("non") if fail
                                  else lambda: log.append(f"start:{name}"))
        task.stop.side_effect = lambda: log.append(f"stop:{name}")
        return task

    def test_hot_registration_and_stop(self):
        log = []
        registry = ServerRegistry("principal", "main", builder=lambda e: ManagedServer(
            e, f"service-{e.id}", [("t", self._task(log, e.id))]))
        self.assertTrue(registry.register(EXTRA))
        self.assertEqual(log, [])
        registry.start()
        self.assertTrue(registry.register(dataclasses.replace(EXTRA, id="autre")))
        self.assertEqual(log, ["start:creatif", "start:autre"])
        self.assertEqual(registry.service("autre"), "service-autre")
        self.assertEqual(registry.service("principal"), "main")
        self.assertIsNone(registry.service("absent"))
        registry.stop()
        self.assertEqual(log[2:], ["stop:autre", "stop:creatif"])

    def test_broken_server_never_blocks_the_others(self):
        log = []

        def build(entry):
            if entry.id == "casse":
                raise OSError("dossier illisible")
            return ManagedServer(entry, entry.id, [
                ("a", self._task(log, "a", fail=True)), ("b", self._task(log, "b"))])

        registry = ServerRegistry("principal", "main", builder=build)
        with self.assertLogs("mc_admin", "ERROR"):
            self.assertFalse(registry.register(dataclasses.replace(EXTRA, id="casse")))
            self.assertFalse(registry.register(dataclasses.replace(EXTRA, id="../evasion")))
            self.assertTrue(registry.register(EXTRA))
            registry.start()
        self.assertEqual(registry.extra_ids(), ["creatif"])
        self.assertEqual(log, ["start:b"])


class TestPrefixUrl(unittest.TestCase):
    def test_only_server_pages_are_prefixed(self):
        for url, expected in (
            ("/", "/s/x/"), ("/players", "/s/x/players"), ("/?a=1", "/s/x/?a=1"),
            ("/login", "/login"), ("/compte#appareils", "/compte#appareils"),
            ("/actions/users/add", "/actions/users/add"), ("/s/y/players", "/s/y/players"),
            ("//evil.tld", "//evil.tld"), ("https://evil.tld/a", "https://evil.tld/a"),
            ("http://moi/players", "/s/x/players"), ("/loginx", "/s/x/loginx"),
        ):
            with self.subTest(url):
                self.assertEqual(prefix_url("/s/x", url, "moi"), expected)
        self.assertEqual(prefix_url("", "/players"), "/players")


class MultiServerBase(ApiTestBase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        servers_file = str(self.tmp / "servers.json")
        store = JsonServers(servers_file)
        store.add(MAIN)
        store.add(EXTRA)
        # Le service principal des tests lit la même liste que l'application.
        self.service._servers = store
        self.settings = dataclasses.replace(
            self.app.state.settings, servers_file=servers_file,
            servers_root=str(self.tmp / "friends"),
            prometheus_url="",
            notification_config_file=str(self.tmp / "notifications.json"))
        self.app.state.settings = self.settings
        self.extra_games, self.extra_containers = {}, {}
        self.registry = ServerRegistry("principal", self.service, builder=self._build)
        self.app.state.registry = self.registry
        for route in self.app.routes:  # l'API est une sous-application
            if getattr(route, "path", "") == "/api/v1":
                route.app.state.registry = self.registry
        self.assertTrue(self.registry.register(EXTRA))
        self.extra = self.registry.service("creatif")

    def _build(self, entry):
        service = build_extra_service(self.settings, entry)
        service._game = self.extra_games[entry.id] = FakeGame(
            players=[Player("zoe")], whitelist=["zoe"])
        service._container = self.extra_containers[entry.id] = FakeContainer(
            running=True, name=entry.container)
        return ManagedServer(entry, service)

    def csrf(self):
        return self.page_csrf()


class TestTwoServers(MultiServerBase):
    PAGES = ("/", "/players", "/players/zoe", "/players/zoe/panel", "/whitelist", "/op",
             "/bans", "/game", "/mods", "/backups", "/audit", "/console", "/performance",
             "/map", "/fragment/status", "/fragments/vitals", "/activity-status")

    def test_every_page_renders_and_every_link_stays_on_the_server(self):
        self.login("jeremy", "owner-pw")
        for page in self.PAGES:
            with self.subTest(page):
                res = self.client.get("/s/creatif" + page)
                self.assertEqual(res.status_code, 200)
                for link in LINK_RE.findall(res.text):
                    if link == "/":  # sélecteur : retour au serveur principal
                        continue
                    self.assertTrue(link.startswith("/s/creatif/") or is_global_path(link),
                                    f"{page} sort du serveur : {link}")

    def test_only_the_switcher_leads_back_to_the_main_server(self):
        self.login("jeremy", "owner-pw")
        page = self.client.get("/s/creatif/").text
        self.assertEqual(page.count('href="/"'), 1)
        self.assertIn('data-base="/s/creatif"', page)

    def test_main_server_pages_are_unchanged(self):
        self.login("jeremy", "owner-pw")
        for page in self.PAGES[:2] + ("/backups",):
            text = self.client.get(page).text
            links = [u for u in LINK_RE.findall(text) if u.startswith("/s/")]
            self.assertLessEqual(set(links), {"/s/creatif/"}, page)  # sélecteur

    def test_actions_reach_only_the_addressed_server(self):
        self.login("jeremy", "owner-pw")
        token = self.csrf()
        for path, data in (
            ("/actions/whitelist/add", {"player": "Nouveau"}),
            ("/actions/kick", {"player": "zoe", "reason": "x"}),
            ("/actions/rcon", {"command": "say bonjour"}),
            ("/actions/game/difficulty", {"level": "hard"}),
        ):
            res = self.client.post("/s/creatif" + path, data={**data, "csrf_token": token})
            with self.subTest(path):
                self.assertEqual(res.status_code, 303)
                self.assertTrue(res.headers["location"].startswith("/s/creatif/"))
        game = self.extra_games["creatif"]
        self.assertTrue(game.whitelist_calls and game.kick_calls and game.raw_calls)
        self.assertEqual(self.game.whitelist_calls, [])
        self.assertEqual(self.game.kick_calls, [])
        self.assertEqual(self.game.raw_calls, [])
        self.assertEqual(self.game.game_calls, [])

        self.client.post("/s/creatif/actions/stop", data={"csrf_token": token})
        self.assertTrue(self.game.stopped == 0 and self.game.saved == 0)

    def test_files_and_history_are_separate(self):
        now = datetime.now(timezone.utc)
        self.extra._player_history.record_join("Zoe", now)
        self.login("jeremy", "owner-pw")
        self.client.post("/s/creatif/actions/whitelist/add",
                         data={"player": "Nouveau", "csrf_token": self.csrf()})
        self.assertIn("Nouveau", self.client.get("/s/creatif/audit").text)
        self.assertNotIn("Nouveau", self.client.get("/audit").text)
        self.assertIn("Zoe", self.client.get("/s/creatif/players").text)
        self.assertNotIn("Zoe", self.client.get("/players").text)
        state = self.tmp / "servers" / "creatif"
        self.assertTrue((state / "players.db").exists())
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)

    def test_main_tools_are_refused_on_the_extra_server(self):
        self.login("jeremy", "owner-pw")
        token = self.csrf()
        for path, data in (
            ("/actions/update", {}),
            ("/actions/maintenance", {"delay_minutes": "0"}),
            ("/actions/restore", {"filename": "manual/a.tar.gz"}),
        ):
            with self.subTest(path):
                res = self.client.post("/s/creatif" + path, data={**data, "csrf_token": token})
                self.assertLess(res.status_code, 500)
        self.assertEqual(self.restore.calls if hasattr(self.restore, "calls") else [], [])
        self.assertEqual(self.backup.triggers, 0)

    def test_missing_tools_are_not_offered(self):
        self.login("jeremy", "owner-pw")
        page = self.client.get("/s/creatif/backups").text
        self.assertIn("pas encore disponibles pour ce serveur", page)
        self.assertNotIn('id="profileAdd"', page)
        self.assertNotIn("/actions/maintenance", self.client.get("/s/creatif/").text)

    def test_other_accounts_get_404_and_no_hint(self):
        for user, password in (("paul", "admin-pw"), ("sam", "friend-pw")):
            self.client.cookies.clear()
            self.login(user, password)
            self.assertEqual(self.client.get("/s/creatif/").status_code, 404)
            self.assertEqual(self.client.get("/s/creatif/players").status_code, 404)
            res = self.client.post("/s/creatif/actions/stop", data={"csrf_token": self.csrf()})
            self.assertEqual(res.status_code, 404)
            self.assertNotIn("creatif", self.client.get("/").text)
        self.assertEqual(self.extra_games["creatif"].stopped, 0)

    def test_unknown_server_and_anonymous(self):
        self.assertEqual(self.client.get("/s/creatif/").headers["location"], "/login")
        self.assertEqual(self.client.get("/s/absent/").headers["location"], "/login")
        self.login("jeremy", "owner-pw")
        self.assertEqual(self.client.get("/s/absent/").status_code, 404)

    def test_redirects_never_leave_the_site(self):
        self.login("jeremy", "owner-pw")
        for path, expected in (
            ("/s/principal/players?q=1", "/players?q=1"),
            ("/s/creatif/compte", "/compte"),
            ("/s/principal//evil.tld", "/evil.tld"),
            ("/s/principal/%5Cevil.tld", "/%5Cevil.tld"),
        ):
            with self.subTest(path):
                res = self.client.get("http://testserver" + path)
                self.assertEqual(res.status_code, 307)
                self.assertEqual(res.headers["location"], expected)
        self.assertEqual(self.client.get("/s/creatif/players/").headers["location"],
                         "/s/creatif/players")

    def test_map_url_is_per_server(self):
        self.login("jeremy", "owner-pw")
        self.client.post("/s/creatif/actions/map", data={
            "server_id": "creatif", "map_url": "http://mc-creatif:8100", "csrf_token": self.csrf()})
        self.assertIn('/s/creatif/map/embed/', self.client.get("/s/creatif/map").text)
        self.client.get("/s/creatif/map/embed/index.html")
        self.assertEqual(self.map_requests[-1][:2], ("http://mc-creatif:8100", "index.html"))
        self.assertEqual(self.client.get("/map/embed/").status_code, 404)


class TestManageServers(MultiServerBase):
    def test_add_takes_effect_without_restart(self):
        self.login("jeremy", "owner-pw")
        res = self.client.post("/actions/servers/add", data={
            "name": "Aventure", "container": "mc-aventure", "rcon_host": "mc-aventure",
            "rcon_password": "tres-secret", "csrf_token": self.csrf()})
        self.assertEqual(res.status_code, 303)
        self.assertEqual(self.client.get("/s/aventure/").status_code, 200)
        self.assertEqual(
            (self.tmp / "servers/aventure/rcon-password").read_text(), "tres-secret")
        self.assertNotIn("tres-secret", (self.tmp / "servers.json").read_text())
        self.assertNotIn("tres-secret", self.client.get("/servers").text)
        self.assertNotIn("tres-secret", self.client.get("/audit").text)

    def test_same_container_is_refused(self):
        with self.assertRaises(InvalidGameValue):
            self.service.add_server(self.app.state.users["jeremy"], "Double", "minecraft",
                                    "minecraft", 25575)

    def test_rcon_password_change(self):
        self.login("jeremy", "owner-pw")
        url = "/actions/servers/creatif/rcon-password"
        self.client.post(url, data={"rcon_password": "nouveau", "csrf_token": self.csrf()})
        path = self.tmp / "servers/creatif/rcon-password"
        self.assertEqual(path.read_text(), "nouveau")
        self.client.post(url, data={"rcon_password": "a\nb", "csrf_token": self.csrf()})
        self.assertEqual(path.read_text(), "nouveau")
        self.client.post("/actions/servers/principal/rcon-password",
                         data={"rcon_password": "x", "csrf_token": self.csrf()})
        self.assertFalse((self.tmp / "servers/principal").exists())
        self.client.cookies.clear()
        self.login("paul", "admin-pw")
        res = self.client.post(url, data={"rcon_password": "pirate", "csrf_token": self.csrf()})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(path.read_text(), "nouveau")

    def test_checks_on_demand(self):
        self.login("jeremy", "owner-pw")
        self.assertNotIn("mc-creatif » en cours", self.client.get("/servers").text)
        page = self.client.get("/servers?check=creatif").text
        self.assertIn("mc-creatif » en cours", page)


class TestBackgroundTasks(unittest.TestCase):
    def test_tasks_write_only_in_the_server_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp, "friends/creatif/logs")
            logs.mkdir(parents=True)
            settings = Settings.from_env({
                "SERVERS_FILE": f"{tmp}/servers.json", "SERVERS_ROOT": f"{tmp}/friends",
                "NOTIFICATION_CONFIG_FILE": f"{tmp}/notifications.json", "PROMETHEUS_URL": ""})
            managed = build_managed_server(settings, EXTRA)
            self.assertEqual([name for name, _ in managed.tasks],
                             ["player-watcher", "tempban-scheduler", "restart-scheduler"])
            watcher = managed.tasks[0][1]
            watcher.start()
            try:
                self.assertTrue(watcher.ready.wait(5))
            finally:
                watcher.stop()
            watcher._handle_line("[12:00:00] [Server thread/INFO]: Zoe joined the game\n")
            self.assertEqual([p.player for p in managed.service._player_history.summary()], ["Zoe"])
            self.assertFalse(os.path.exists(f"{tmp}/players.db"))


class _RconServer:
    """Vrai serveur TCP parlant RCON : retient les mots de passe et commandes."""

    def __init__(self, player: str) -> None:
        self.passwords, self.commands = [], []
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                while True:
                    head = self.request.recv(4)
                    if len(head) < 4:
                        return
                    body = b""
                    while len(body) < struct.unpack("<i", head)[0]:
                        body += self.request.recv(4096)
                    req_id, kind, text = decode_packet(body)
                    if kind == 3:
                        outer.passwords.append(text)
                        self.request.sendall(encode_packet(req_id, 2, ""))
                    else:
                        outer.commands.append(text)
                        self.request.sendall(encode_packet(
                            req_id, 0, f"There are 1 of a max of 5 players online: {player}"))

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestRealApplication(unittest.TestCase):
    """L'application telle qu'elle démarre en production : servers.json relu,
    vrais adapters, vraies tâches de fond. Seul Docker est absent."""

    def test_two_servers_from_servers_json(self):
        from fastapi.testclient import TestClient

        from api.app import create_app

        main_rcon, extra_rcon = _RconServer("alice"), _RconServer("zoe")
        self.addCleanup(main_rcon.close)
        self.addCleanup(extra_rcon.close)
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        tmp = tmp_dir.name
        # Tous les fichiers d'état par défaut (/data/…) vont dans le dossier.
        defaults = {f.name: f"{tmp}/{Path(f.default).name}"
                    for f in dataclasses.fields(Settings)
                    if isinstance(f.default, str) and f.default.startswith("/data/")}
        settings = dataclasses.replace(Settings.from_env({
            "SESSION_SECRET": "s", "SESSION_COOKIE_SECURE": "false",
            "RCON_PASSWORD": "mdp-principal", "MC_LOG_FILE": f"{tmp}/latest.log",
            "RBAC_CONFIG": f"{tmp}/roles.yml", "AUDIT_LOG": f"{tmp}/audit.jsonl",
            "METRICS_CONFIG": f"{tmp}/metrics.yml", "PROMETHEUS_URL": "",
            "BACKUP_ARCHIVES_DIR": f"{tmp}/backups"}), **defaults)
        store = JsonServers(settings.servers_file)
        for entry, rcon in ((MAIN, main_rcon), (EXTRA, extra_rcon)):
            store.add(dataclasses.replace(entry, rcon_host="127.0.0.1", rcon_port=rcon.port))
        store.add(dataclasses.replace(EXTRA, id="double"))       # même conteneur
        FileRconSecret(f"{tmp}/servers/creatif").set("mdp-creatif")

        idle = mock.Mock()
        # Docker injoignable tout de suite, sans dépendre de la machine de test.
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "tcp://127.0.0.1:9"}), \
                self.assertLogs("mc_admin", "ERROR") as logs:
            app = create_app(settings, app_update_checker=idle)
            self.assertIn("conteneur déjà administré", logs.output[0])
            with TestClient(app, follow_redirects=False) as client:
                def csrf(page):
                    return re.search(r'name="csrf_token" value="([^"]+)"',
                                     client.get(page).text).group(1)
                client.post("/setup", data={
                    "username": "chef", "password": "un-long-mot-de-passe",
                    "password_confirm": "un-long-mot-de-passe",
                    "csrf_token": csrf("/setup")})
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/s/double/").status_code, 404)
                main_rcon.commands.clear()
                extra_rcon.commands.clear()
                res = client.post("/s/creatif/actions/rcon", data={
                    "command": "say coucou", "csrf_token": csrf("/s/creatif/")})
                self.assertEqual(res.headers["location"], "/s/creatif/#terminal")
        self.assertIn("say coucou", extra_rcon.commands)
        self.assertNotIn("say coucou", main_rcon.commands)
        self.assertEqual(set(extra_rcon.passwords), {"mdp-creatif"})
        self.assertEqual(set(main_rcon.passwords), {"mdp-principal"})
        self.assertIn("say coucou", "".join(
            p.read_text() for p in Path(tmp, "servers/creatif").glob("audit*")))
        self.assertNotIn("say coucou", "".join(
            p.read_text() for p in Path(tmp).glob("audit*")))


if __name__ == "__main__":
    unittest.main()
