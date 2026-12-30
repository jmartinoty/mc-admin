"""Droits par serveur (lot 2) : un compte, un rôle SUR CHAQUE serveur.

Le balayage passe par TOUTES les routes déclarées. Une route ajoutée plus tard
est donc essayée d'office ; si elle répond à qui n'a aucun droit, il faut
l'inscrire ici explicitement.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter
from fastapi.routing import APIRoute
from starlette.routing import Mount

from api.server_scope import is_global_path
from domain.model import Permission, User
from domain.rbac import NO_ACCESS_ROLE, build_role, server_roles, user_on_server
from tests.test_multi_servers import MultiServerBase

# Ouvert à tout compte connecté : connexion et gestion de son propre compte.
SELF_SERVICE = {
    ("GET", "/healthz"), ("GET", "/setup"), ("POST", "/setup"),
    ("GET", "/login"), ("POST", "/login"), ("POST", "/login/verify"),
    ("POST", "/logout"),
}
SELF_SERVICE_PREFIXES = (
    "/compte", "/security", "/sessions", "/actions/sessions",
    "/actions/display-name", "/actions/password", "/updating",
)

# Vieilles adresses qui renvoient vers une page, sans rien lire elles-mêmes.
REDIRECTS = {"/events": "/audit", "/incidents": "/watch#incidents", "/map": "/"}
# État des opérations longues : au repos, il ne dit rien du serveur.
ACTIVITY = {"/activity-status", "/backups/activity-status", "/backups/restore-status"}

FORM = {"player": "zoe", "reason": "x", "role": "admin", "username": "paul",
        "password": "un-long-mot-de-passe", "server_id": "creatif", "level": "4",
        "delay_minutes": "1", "minutes": "5", "command": "say x", "name": "x",
        "value": "true", "label": "x", "filename": "manual/a.tar.gz",
        "owner": "1", "access": "principal", "rights": "principal:KICK",
        "at_time": "", "reopen_at": "", "time_hhmm": "04:00", "date": "2099-01-01"}


class AccessBase(MultiServerBase):
    def setUp(self):
        super().setUp()
        self.app.state.roles["moderator"] = build_role("moderator", [
            "STATUS", "LOGS_VIEW", "AUDIT_VIEW", "KICK", "BAN_MANAGE", "WHITELIST_MANAGE"])
        self.store = self.app.state.users_store
        from adapters.custom_roles import JsonCustomRoles
        self.roles_file = str(self.tmp / "custom_roles.json")
        self.app.state.custom_roles = JsonCustomRoles(self.roles_file)
        for name, user in self.app.state.users.items():
            self.store.add(name, user.role.name)

    def as_user(self, username, password):
        self.client.cookies.clear()
        self.login(username, password)
        page = self.client.get("/compte").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def set_main_role(self, username, role):
        self.store.add(username, role.name)
        self.app.state.users[username] = User(username=username, role=role)

    def set_access(self, username, server_id, value):
        """Rôle (ou droits) sur un serveur supplémentaire, None = retirer."""
        access = {**self.store.server_access(username), server_id: value}
        self.store.add(username, self.store.all().get(username, "none"),
                       {sid: v for sid, v in access.items() if v})

    def routes(self):
        """Toutes les routes, y compris celles des routeurs inclus : FastAPI
        les garde emballées, `app.routes` seul n'en montre presque aucune."""
        found, seen, todo = [], set(), [self.app.router]
        while todo:
            node = todo.pop()
            if id(node) in seen or isinstance(node, Mount):  # API à jetons : à part
                continue
            seen.add(id(node))
            if isinstance(node, APIRoute):
                found += [(m, node) for m in sorted(node.methods - {"HEAD", "OPTIONS"})]
                continue
            todo += getattr(node, "routes", None) or []
            todo += [v for v in vars(node).values() if isinstance(v, APIRouter)]
        # Le balayage ne doit jamais réussir à vide.
        sources = Path(__file__).parent.parent.glob("app/api/routes/*.py")
        declared = sum(len(re.findall(r"^@router\.(?:get|post)\(", f.read_text(), re.M))
                       for f in sources)
        self.assertGreater(declared, 80)
        self.assertEqual(len(found), declared)
        return found

    def call(self, method, route, prefix, token):
        path = re.sub(r"\{[^}]+\}", "creatif", route.path)
        # Tout champ attendu est fourni : un 422 ne prouverait rien sur les droits.
        data = {f.alias: FORM.get(f.alias, "1") for f in route.dependant.body_params}
        params = {f.alias: FORM.get(f.alias, "1") for f in route.dependant.query_params
                  if f.field_info.is_required()}
        data["csrf_token"] = token
        return self.client.request(method, prefix + path, params=params,
                                   data=data if method == "POST" else None)

    def is_self_service(self, method, path):
        return (method, path) in SELF_SERVICE or path.startswith(SELF_SERVICE_PREFIXES)


class TestEveryRoute(AccessBase):
    def assert_untouched(self, game):
        self.assertEqual(
            (game.whitelist_calls, game.kick_calls, game.raw_calls, game.game_calls,
             game.stopped), ([], [], [], [], 0))

    def test_without_access_a_server_does_not_exist(self):
        token = self.as_user("paul", "admin-pw")   # administrateur du principal
        count, open_routes = 0, []
        for method, route in self.routes():
            if is_global_path(route.path):
                continue
            count += 1
            res = self.call(method, route, "/s/creatif", token)
            if route.path == "/events":
                self.assertEqual(res.headers["location"], "/s/creatif/audit")
            elif res.status_code != 404 or "Créatif" in res.text:
                open_routes.append((method, route.path, res.status_code))
        self.assertEqual(open_routes, [])
        self.assertGreater(count, 60)
        self.assert_untouched(self.extra_games["creatif"])

    def test_account_without_main_access_gets_nothing_from_it(self):
        self.set_main_role("paul", NO_ACCESS_ROLE)
        self.set_access("paul", "creatif", "server_owner")
        token = self.as_user("paul", "admin-pw")
        count, open_routes = 0, []
        for method, route in self.routes():
            if self.is_self_service(method, route.path):
                continue
            count += 1
            res = self.call(method, route, "", token)
            if (method, route.path) == ("GET", "/"):
                self.assertEqual(res.headers["location"], "/s/creatif/")
            elif route.path in REDIRECTS:
                self.assertEqual(res.headers["location"], REDIRECTS[route.path])
            elif route.path in ACTIVITY:
                self.assertEqual(res.json()["kind"], "idle")
            elif res.status_code not in (403, 404) or "alice" in res.text:
                open_routes.append((method, route.path, res.status_code))
        self.assertEqual(open_routes, [])
        self.assertGreater(count, 80)
        self.assert_untouched(self.game)
        self.assertEqual((self.backup.triggers, self.container.calls
                          if hasattr(self.container, "calls") else []), (0, []))

    def test_viewer_changes_nothing_on_the_server(self):
        self.set_access("sam", "creatif", self.viewer_role())
        token = self.as_user("sam", "friend-pw")
        self.assertEqual(self.client.get("/s/creatif/").status_code, 200)
        open_routes = []
        for method, route in self.routes():
            if method != "POST" or is_global_path(route.path):
                continue
            res = self.call(method, route, "/s/creatif", token)
            if res.status_code not in (403, 404):
                open_routes.append((route.path, res.status_code, res.headers.get("location")))
        self.assertEqual(open_routes, [])
        self.assert_untouched(self.extra_games["creatif"])

    def viewer_role(self):
        return self.app.state.users["sam"].role.name


class TestRolePerServer(AccessBase):
    def test_admin_on_his_own_and_moderator_on_mine(self):
        """L'exemple de Jeremy : tout dépend du compte ET du serveur."""
        self.set_main_role("paul", self.app.state.roles["moderator"])
        self.set_access("paul", "creatif", "server_owner")
        token = self.as_user("paul", "admin-pw")

        def post(path, **data):
            return self.client.post(path, data={**data, "csrf_token": token}).status_code

        # Modérateur chez Jeremy : exclure oui, régler ou arrêter non.
        self.assertEqual(post("/actions/kick", player="alice", reason="x"), 303)
        self.assertEqual(post("/actions/game/difficulty", level="hard"), 403)
        self.assertEqual(post("/actions/stop"), 403)
        self.assertEqual(len(self.game.kick_calls), 1)
        self.assertEqual((self.game.game_calls, self.game.stopped), ([], 0))
        # Responsable chez lui.
        self.assertEqual(post("/s/creatif/actions/game/difficulty", level="hard"), 303)
        self.assertEqual(post("/s/creatif/actions/op/add", player="zoe", level="4"), 303)
        self.assertTrue(self.extra_games["creatif"].game_calls)
        # Jamais la console brute, ni les comptes, ni les serveurs.
        self.assertEqual(post("/s/creatif/actions/rcon", command="op paul"), 403)
        self.assertEqual(self.extra_games["creatif"].raw_calls, [])
        self.assertEqual(self.client.get("/users").status_code, 403)
        self.assertEqual(self.client.get("/servers").status_code, 403)
        # Chaque page affiche le rôle du serveur qu'elle montre.
        self.assertIn("Responsable du serveur", self.client.get("/s/creatif/").text)
        main = self.client.get("/").text
        self.assertIn('href="/s/creatif/"', main)
        self.assertNotIn('action="/actions/stop"', main)
        account = self.client.get("/compte").text
        self.assertIn("<b>Modérateur</b> sur", account)
        self.assertIn("<b>Responsable du serveur</b> sur Créatif", account)

    def test_audit_carries_the_role_held_on_that_server(self):
        self.set_access("sam", "creatif", "server_owner")
        token = self.as_user("sam", "friend-pw")
        self.client.post("/s/creatif/actions/whitelist/add",
                         data={"player": "Nouveau", "csrf_token": token})
        lines = [json.loads(line) for f in Path(self.tmp, "servers/creatif").glob("audit*")
                 for line in f.read_text().splitlines()]
        self.assertEqual({(e["username"], e["role"]) for e in lines}, {("sam", "server_owner")})

    def test_removal_is_immediate(self):
        self.set_access("sam", "creatif", "server_owner")
        self.as_user("sam", "friend-pw")
        self.assertEqual(self.client.get("/s/creatif/").status_code, 200)
        self.set_access("sam", "creatif", None)
        self.assertEqual(self.client.get("/s/creatif/").status_code, 404)

    def test_no_link_to_what_is_refused(self):
        self.set_main_role("sam", NO_ACCESS_ROLE)
        self.set_access("sam", "creatif", "server_owner")
        self.as_user("sam", "friend-pw")
        page = self.client.get("/s/creatif/").text
        links = set(re.findall(r'<a [^>]*href="(/[^"#]*)', page))
        self.assertIn("/s/creatif/players", links)
        for link in sorted(links):
            self.assertEqual(self.client.get(link).status_code, 200, link)

    def test_account_without_any_server(self):
        self.set_main_role("sam", NO_ACCESS_ROLE)
        self.as_user("sam", "friend-pw")
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("accès à aucun serveur", page.text)
        self.assertNotIn("alice", page.text)

    def test_tampered_grants_never_exceed_the_server(self):
        roles = {"boss": build_role("boss", ["*"]),
                 "chef": build_role("chef", ["STATUS", "SERVER_MANAGE", "USER_MANAGE", "RCON_RAW"]),
                 "muet": build_role("muet", ["KICK"])}
        scoped = server_roles(roles)
        self.assertNotIn("boss", scoped)
        ami = User("ami", NO_ACCESS_ROLE)
        for granted in ("chef", "server_owner"):
            user = user_on_server(ami, granted, scoped)
            for perm in (Permission.SERVER_MANAGE, Permission.USER_MANAGE, Permission.RCON_RAW):
                self.assertFalse(user.can(perm))
        for granted in (None, "", "boss", "inconnu", "none", "muet"):
            self.assertIsNone(user_on_server(ami, granted, scoped), granted)


class TestAccountsPage(AccessBase):
    def main_id(self):
        return self.app.state.registry.main_id

    def save(self, token, username="sam", **data):
        return self.client.post("/actions/users/rights", data={
            "username": username, "csrf_token": token, **data})

    def test_each_account_has_its_own_boxes_on_each_server(self):
        main = self.main_id()
        self.save(self.as_user("jeremy", "owner-pw"), access=[main, "creatif"],
                  rights=[f"{main}:KICK", "creatif:KICK", "creatif:GAME_SETTINGS"])

        def statuses(username, password):
            token = self.as_user(username, password)
            return [self.client.post(f"{base}/actions/{action}", data={
                        "player": "zoe", "reason": "x", "level": "hard", "csrf_token": token}).status_code
                    for base in ("", "/s/creatif") for action in ("kick", "game/difficulty", "stop")]
        paul = statuses("paul", "admin-pw")
        self.assertEqual(statuses("sam", "friend-pw"), [303, 403, 403, 303, 303, 403])
        # Une case en moins : effet immédiat, et pour ce compte seulement.
        self.save(self.as_user("jeremy", "owner-pw"), access=[main, "creatif"],
                  rights=["creatif:GAME_SETTINGS"])
        self.assertEqual(statuses("sam", "friend-pw"), [403, 403, 403, 403, 303, 403])
        self.assertEqual(statuses("paul", "admin-pw"), paul)
        self.assertTrue(any("phase=rights_changed account=sam" in e.detail
                            and "Exclure un joueur" in e.detail for e in self.audit.entries))

    def test_page_shows_the_boxes_really_held(self):
        main = self.main_id()
        token = self.as_user("jeremy", "owner-pw")
        self.save(token, access=["creatif"], rights=["creatif:KICK", f"{main}:STOP"])
        page = self.client.get("/users/rights?username=sam").text
        checked = re.findall(r'name="(?:access|rights|owner)" value="([^"]+)"[^>]*? checked', page)
        self.assertEqual(checked, ["creatif", "creatif:KICK"])  # sans accès, STOP ne compte pas
        users = self.client.get("/users").text
        self.assertIn("Sur mesure (1 droit)", users)
        self.assertIn("Aucun accès", users)

    def test_original_role_is_shown_as_boxes_and_kept_when_saved(self):
        self.set_main_role("paul", self.app.state.roles["moderator"])
        token = self.as_user("jeremy", "owner-pw")
        page = self.client.get("/users/rights?username=paul").text
        checked = re.findall(r'name="rights" value="([^"]+)"[^>]*? checked', page)
        self.save(token, "paul", access=[self.main_id()], rights=checked)
        self.assertEqual(self.app.state.users["paul"].role.permissions,
                         self.app.state.roles["moderator"].permissions)
        self.assertIn("Modérateur", self.client.get("/users").text)

    def test_refusals_change_nothing(self):
        token, main = self.as_user("jeremy", "owner-pw"), self.main_id()
        before = Path(self.settings.users_file).read_text()
        for bad in ({"rights": f"{main}:RCON_RAW"}, {"rights": f"{main}:USER_MANAGE"},
                    {"rights": f"{main}:SERVER_MANAGE"}, {"rights": f"{main}:*"},
                    {"rights": "KICK"}, {"rights": "absent:KICK"}, {"rights": f"{main}:KICK,STOP"},
                    {"access": [main, "absent"]}, {"username": "absent"},
                    {"username": "jeremy", "owner": ""}):
            self.save(token, **{"access": main, **bad})
            self.assertEqual(Path(self.settings.users_file).read_text(), before, bad)
        for url in ("absent", "jeremy"):
            self.assertEqual(self.client.get(f"/users/rights?username={url}").status_code, 303)
        token = self.as_user("sam", "friend-pw")
        self.assertEqual(self.save(token, "paul", access=main).status_code, 403)
        self.assertEqual(self.save(token, "sam", owner="1").status_code, 403)
        self.assertEqual(self.client.get("/users/rights?username=paul").status_code, 403)
        self.assertEqual(Path(self.settings.users_file).read_text(), before)

    def test_owner_box_grants_then_leaves_nothing_behind(self):
        token = self.as_user("jeremy", "owner-pw")
        self.save(token, owner="1")
        self.assertTrue(self.app.state.users["sam"].role.grants_all)
        page = self.client.get("/users/rights?username=sam").text
        self.assertEqual(re.findall(r'name="(\w+)"[^>]*? checked', page), ["owner"])
        self.save(token)
        self.assertEqual(self.app.state.users["sam"].role, NO_ACCESS_ROLE)
        self.as_user("sam", "friend-pw")
        self.assertEqual(self.client.get("/users").status_code, 403)

    def test_failed_write_keeps_the_old_rights(self):
        token = self.as_user("jeremy", "owner-pw")
        before = self.app.state.users["sam"].role

        def fail(*_):
            raise OSError("disk full")
        self.store.add = fail
        self.save(token, owner="1")
        self.assertEqual(self.app.state.users["sam"].role, before)

    def test_rights_survive_restart_and_a_tampered_file_grants_no_more(self):
        from config import load_rbac
        self.save(self.as_user("jeremy", "owner-pw"), access=self.main_id(),
                  rights=f"{self.main_id()}:KICK")
        load = lambda: load_rbac(self.settings.rbac_config, self.settings.users_file)[0]["sam"].role  # noqa: E731
        self.assertEqual(load().permissions, {Permission.STATUS, Permission.KICK})
        self.store.add("sam", "perms:KICK,USER_MANAGE,RCON_RAW,*,X")
        self.assertEqual(load().permissions, {Permission.STATUS, Permission.KICK})
        self.assertFalse(load().grants_all)

    def test_deleted_then_recreated_account_inherits_nothing(self):
        self.set_access("sam", "creatif", "server_owner")
        token = self.as_user("jeremy", "owner-pw")
        self.client.post("/actions/users/delete", data={"username": "sam", "csrf_token": token})
        self.client.post("/actions/users/add", data={
            "username": "sam", "password": "un-long-mot-de-passe",
            "csrf_token": token})
        self.assertEqual(self.app.state.users["sam"].role, NO_ACCESS_ROLE)
        self.assertEqual(self.store.server_access("sam"), {})

    def test_new_server_inherits_no_access(self):
        self.set_access("sam", "aventure", "server_owner")  # reste d'un ancien
        token = self.as_user("jeremy", "owner-pw")
        self.client.post("/actions/servers/add", data={
            "name": "Aventure", "container": "mc-aventure", "rcon_host": "mc-aventure",
            "csrf_token": token})
        self.assertEqual(self.client.get("/s/aventure/").status_code, 200)
        self.assertEqual(self.store.server_access("sam"), {})

    def test_access_survives_other_account_changes_and_restart(self):
        from adapters.users_store import JsonUsers
        from config import load_rbac
        self.set_access("sam", "creatif", "server_owner")
        self.store.add("sam", "none")
        self.store.add("autre", "admin")
        path = self.settings.users_file
        self.assertEqual(JsonUsers(path).server_access("sam"), {"creatif": "server_owner"})
        users, _ = load_rbac(self.settings.rbac_config, path)
        self.assertEqual(users["sam"].role, NO_ACCESS_ROLE)

    def test_unreadable_store_closes_access(self):
        self.set_access("sam", "creatif", "server_owner")
        self.as_user("sam", "friend-pw")
        Path(self.settings.users_file).write_text("{cassé")
        self.assertEqual(self.client.get("/s/creatif/").status_code, 404)


class TestCreateWithRights(AccessBase):
    def add(self, token, **data):
        return self.client.post("/actions/users/add", data={
            "username": "leo", "password": "un-long-mot-de-passe", "access": "creatif",
            "rights": ["creatif:KICK", "creatif:STOP"], "csrf_token": token, **data})

    def test_rights_are_set_in_one_step(self):
        self.add(self.as_user("jeremy", "owner-pw"))
        self.assertEqual(self.store.server_access("leo"), {"creatif": "perms:KICK,STOP"})
        self.as_user("leo", "un-long-mot-de-passe")
        self.assertEqual(self.client.get("/").headers["location"], "/s/creatif/")
        self.assertEqual(self.client.get("/s/creatif/").status_code, 200)

    def test_one_bad_right_creates_nothing(self):
        token = self.as_user("jeremy", "owner-pw")
        for bad in ({"rights": "creatif:RCON_RAW"}, {"rights": "creatif:X"},
                    {"access": "absent"}, {"rights": "absent:KICK"}):
            self.add(token, **bad)
            self.assertNotIn("leo", self.app.state.users, bad)
            self.assertNotIn("leo", self.store.all(), bad)

    def test_nothing_is_ticked_when_there_is_a_choice_of_server(self):
        self.as_user("jeremy", "owner-pw")
        form = self.client.get("/users").text.split('action="/actions/users/add"')[1].split("</form>")[0]
        self.assertIn('value="creatif:KICK"', form)
        self.assertNotIn(" checked", form)


class TestCustomRoles(AccessBase):
    def save(self, token, name="Animateur", permissions=("KICK", "GAME_SETTINGS"), **data):
        return self.client.post("/actions/roles/save", data={
            "name": name, "permissions": list(permissions), "csrf_token": token, **data})

    def delete(self, token, name="Animateur"):
        return self.client.post("/actions/roles/delete", data={"name": name, "csrf_token": token})

    def test_model_fills_boxes_but_never_touches_accounts(self):
        token = self.as_user("jeremy", "owner-pw")
        self.save(token)
        self.assertIn('data-keys="GAME_SETTINGS KICK"', self.client.get("/users").text)
        self.store.add("sam", "perms:KICK")
        before = Path(self.settings.users_file).read_text()
        self.save(token, permissions=["STOP"], edit="Animateur")
        self.assertIn('data-keys="STOP"', self.client.get("/users/rights?username=sam").text)
        self.assertEqual(Path(self.settings.users_file).read_text(), before)

    def test_reserved_rights_cannot_be_granted(self):
        token = self.as_user("jeremy", "owner-pw")
        for perm in ("USER_MANAGE", "SERVER_MANAGE", "RCON_RAW", "*", "X"):
            self.save(token, permissions=["KICK", perm])
            self.assertNotIn("Animateur", self.app.state.roles, perm)
        # Fichier modifié à la main : le droit réservé est ignoré au démarrage.
        from config import load_rbac
        Path(self.roles_file).write_text(json.dumps(
            {"Chef": ["*", "USER_MANAGE", "KICK"], "owner": [], "none": ["KICK"]}))
        _, roles = load_rbac(self.settings.rbac_config, "", self.roles_file)
        self.assertEqual(roles["Chef"].permissions, {Permission.STATUS, Permission.KICK})
        self.assertTrue(roles["owner"].grants_all)
        self.assertNotIn("none", roles)

    def test_every_right_is_offered_once(self):
        from api.routes.common import PERMISSION_GROUPS
        from domain.rbac import GRANTABLE
        offered = [key for _, items in PERMISSION_GROUPS for key, _ in items]
        self.assertEqual(sorted(offered), sorted(p.value for p in GRANTABLE - {Permission.STATUS}))

    def test_shipped_roles_are_protected_and_names_unique(self):
        token = self.as_user("jeremy", "owner-pw")
        before = dict(self.app.state.roles)
        for name in ("owner", "Admin", "administrateur", "Aucun accès", "server_owner", "x", "<b>", "a" * 31):
            self.save(token, name=name)
        self.save(token, name="admin", edit="admin")
        self.delete(token, "admin")
        self.assertEqual(self.app.state.roles, before)

    def test_model_used_by_a_token_is_not_deleted(self):
        token = self.as_user("jeremy", "owner-pw")
        self.save(token)
        token_id, _ = self.app.state.api_tokens.create("script", "Animateur")
        self.delete(token)
        self.assertIn("Animateur", self.app.state.roles)
        self.app.state.api_tokens.revoke(token_id)
        self.delete(token)
        self.assertNotIn("Animateur", self.app.state.roles)
        self.assertEqual(self.app.state.custom_roles.all(), {})

    def test_model_survives_restart(self):
        from config import load_rbac
        self.save(self.as_user("jeremy", "owner-pw"))
        _, roles = load_rbac(self.settings.rbac_config, self.settings.users_file, self.roles_file)
        self.assertTrue(roles["Animateur"].allows(Permission.KICK))
        self.assertFalse(roles["Animateur"].allows(Permission.STOP))

    def test_form_is_prefilled_from_a_copy(self):
        self.as_user("jeremy", "owner-pw")
        page = self.client.get("/users?copy=moderator").text
        self.assertRegex(page, r'value="BAN_MANAGE" checked')
        self.assertNotRegex(page, r'value="STOP" checked')
        self.assertNotIn('name="edit"', page)

    def test_only_account_managers(self):
        token = self.as_user("paul", "admin-pw")
        self.assertEqual(self.save(token).status_code, 403)
        self.assertEqual(self.delete(token).status_code, 403)


class TestApiTokenPerServer(AccessBase):
    def get(self, raw, path="/api/v1/status"):
        return self.client.get(path, headers={"Authorization": f"Bearer {raw}"})

    def test_token_reads_only_its_server(self):
        self.app.state.api_tokens.create("general", "admin")
        _, raw = self.app.state.api_tokens.create("ami", "moderator", "creatif")
        res = self.get(raw)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["players_online"], ["zoe"])
        self.assertEqual(self.get(raw, "/api/v1/status?server=principal").json()["players_online"],
                         ["zoe"])
        _, main = self.app.state.api_tokens.create("moi", "admin")
        self.assertEqual(self.get(main).json()["players_online"], ["alice"])

    def test_token_of_a_missing_server_is_refused(self):
        _, raw = self.app.state.api_tokens.create("ami", "moderator", "disparu")
        self.assertEqual(self.get(raw).status_code, 403)
        # Un rôle propre à un serveur ne vaut rien sur le principal.
        _, raw = self.app.state.api_tokens.create("ami", "server_owner")
        self.assertEqual(self.get(raw).status_code, 403)
