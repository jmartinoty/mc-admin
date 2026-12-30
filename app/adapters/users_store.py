"""Adapter : LA source de vérité des comptes (V6.5).

`/data/users.json` : {"users": {username: role}, "yaml_import_done": bool,
                       "server_access": {username: {server_id: role}}}

`users` porte le rôle sur le serveur PRINCIPAL ; `server_access` les rôles sur
les autres serveurs (absent = aucun accès). Les deux vivent dans le même
fichier pour qu'un compte supprimé perde tout en une seule écriture : recréé
sous le même nom, il ne doit hériter de rien.

Depuis la V6.5, les comptes vivent ici et uniquement ici — roles.yml ne
définit plus que les rôles. Les comptes historiques d'un roles.yml sont
importés UNE FOIS (cf. config.migrate_yaml_users) ; le drapeau
`yaml_import_done` empêche une réimportation (donc la résurrection d'un
compte supprimé dans l'app). Effacer users.json = repartir de zéro : le
drapeau disparaît avec, et un roles.yml présent est réimporté.

Compat lecture : format plat V6.2 ({username: role}) et clé "removed"
V6.4 (tombstones — exposée via legacy_removed() pour que la migration ne
réimporte pas un compte supprimé, puis abandonnée à la première écriture).
"""
from __future__ import annotations

from adapters.atomic_json import atomic_write_json, load_json, shared_path_lock


class JsonUsers:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = shared_path_lock(path)

    def _load(self, *, strict: bool = False) -> dict:
        data = load_json(
            self._path,
            expected_type=dict,
            default_factory=dict,
            strict=strict,
        )
        if "users" not in data and "removed" not in data:
            data = {"users": data}  # format plat V6.2
        users = data.get("users")
        removed = data.get("removed")
        return {
            "users": {str(k): str(v) for k, v in users.items()} if isinstance(users, dict) else {},
            "removed": [str(u) for u in removed] if isinstance(removed, list) else [],
            "yaml_import_done": bool(data.get("yaml_import_done", False)),
            "server_access": self._clean_access(data.get("server_access")),
        }

    @staticmethod
    def _clean_access(raw) -> dict[str, dict[str, str]]:
        if not isinstance(raw, dict):
            return {}
        return {str(user): {str(sid): str(role) for sid, role in grants.items()}
                for user, grants in raw.items() if isinstance(grants, dict) and grants}

    def _write(self, data: dict) -> None:
        atomic_write_json(
            self._path,
            {"users": data["users"], "yaml_import_done": data["yaml_import_done"],
             "server_access": {u: g for u, g in data["server_access"].items() if g}},
            ensure_ascii=False,
            indent=2,
        )

    def all(self) -> dict[str, str]:
        return self._load()["users"]

    def add(self, username: str, role: str, access: dict[str, str] | None = None) -> None:
        """Crée un compte ou fixe ses droits : `role` sur le serveur principal,
        `access` sur les autres (None = inchangé), dans la même écriture."""
        with self._lock:
            data = self._load(strict=True)
            if username not in data["users"]:
                data["server_access"].pop(username, None)
            data["users"][username] = role
            if access is not None:
                data["server_access"][username] = dict(access)
            self._write(data)

    def remove(self, username: str) -> bool:
        with self._lock:
            data = self._load(strict=True)
            if username not in data["users"]:
                return False
            del data["users"][username]
            data["server_access"].pop(username, None)
            self._write(data)
            return True

    # ---- accès aux serveurs supplémentaires ----

    def server_access(self, username: str) -> dict[str, str]:
        """{server_id: role} d'un compte. Fichier illisible = aucun accès."""
        return self._load()["server_access"].get(username, {})

    def forget_server(self, server_id: str) -> None:
        """Retire tous les accès à un serveur : un nouveau serveur qui reprend
        l'identifiant d'un ancien ne doit pas hériter de ses accès."""
        with self._lock:
            data = self._load(strict=True)
            if not any(server_id in g for g in data["server_access"].values()):
                return
            for grants in data["server_access"].values():
                grants.pop(server_id, None)
            self._write(data)

    # ---- migration V6.5 (cf. config.migrate_yaml_users) ----

    def yaml_import_done(self) -> bool:
        return self._load()["yaml_import_done"]

    def legacy_removed(self) -> set[str]:
        """Tombstones V6.4 encore présents dans le fichier (jamais réécrits)."""
        return set(self._load()["removed"])

    def import_yaml_users(self, entries: dict[str, str]) -> None:
        """Ajoute les comptes importés (sans écraser l'existant) et pose le
        drapeau — une seule écriture, atomique."""
        with self._lock:
            data = self._load(strict=True)
            for username, role in entries.items():
                data["users"].setdefault(username, role)
            data["yaml_import_done"] = True
            self._write(data)
