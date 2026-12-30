"""Construction des rôles/utilisateurs depuis la config déjà parsée.

Fonctions PURES : elles reçoivent des structures Python (dicts/lists issus du
YAML) et renvoient des `Role`/`User`. La lecture du fichier YAML est un détail
d'I/O confié à un adapter ; ici on ne fait que valider et transformer, ce qui
rend toute la logique RBAC testable sans fichier.
"""
from __future__ import annotations

from .errors import ConfigError
from .model import WILDCARD, Permission, Role, User

# Rôles par défaut d'une installation SANS roles.yml (V6.2 — premier
# lancement en libre-service). Un roles.yml présent les remplace entièrement.
#
# Quatre échelons (22/08/2026), là où il n'y en avait que trois : il manquait
# le MODÉRATEUR, quelqu'un qui gère les joueurs sans pouvoir toucher au
# serveur — le cas courant d'une communauté, et le seul qui n'était couvert ni
# par l'observateur (rien) ni par l'administrateur (tout l'exploitation).
#
# Ce qui reste au propriétaire SEUL, et pourquoi :
#   RCON_RAW        l'échappatoire complète : toute commande, sans garde-fou ;
#   BACKUP_RESTORE  écrase le monde en place ;
#   STOP / UPDATE   arrêt définitif et changement de version du jeu ;
#   SERVER_MANAGE   rebranche l'application sur un autre serveur ;
#   USER_MANAGE     donne et retire les droits — la clé de toutes les autres.
DEFAULT_ROLES_SPEC: dict[str, list[str]] = {
    "owner": ["*"],
    "admin": [
        # tout ce que peut le modérateur…
        "STATUS", "LOGS_VIEW", "AUDIT_VIEW",
        "KICK", "BAN_MANAGE", "WHITELIST_MANAGE",
        # …plus l'exploitation courante du serveur
        "RESTART", "START", "MAINTENANCE",
        "BACKUP_TRIGGER", "BACKUP_DOWNLOAD",
        "GAME_SETTINGS", "OP_MANAGE",
    ],
    "moderator": [
        "STATUS", "LOGS_VIEW", "AUDIT_VIEW",
        "KICK", "BAN_MANAGE", "WHITELIST_MANAGE",
    ],
    "viewer": ["STATUS", "LOGS_VIEW"],   # lecture seule (état + logs)
}


# --- droits par serveur (multi-serveurs, lot 2) ---
#
# Un compte a un rôle SUR CHAQUE serveur. Celui du serveur principal est son
# rôle de compte ; les autres s'ajoutent un par un, et l'absence vaut refus.

# Rôle de compte de qui n'a rien à faire sur le serveur principal.
NO_ACCESS = "none"
NO_ACCESS_ROLE = Role(name=NO_ACCESS, permissions=frozenset())

# Ce qui dépasse UN serveur ne s'accorde jamais au titre d'un serveur : gérer
# les serveurs, gérer les comptes, et la console brute (elle contournerait
# toutes les autres permissions).
_NEVER_PER_SERVER = frozenset({
    Permission.SERVER_MANAGE, Permission.USER_MANAGE, Permission.RCON_RAW,
})

SERVER_OWNER = "server_owner"
_SERVER_OWNER_ROLE = Role(
    name=SERVER_OWNER, permissions=frozenset(Permission) - _NEVER_PER_SERVER)


# --- rôles composés dans l'interface ---

# Ce qu'un rôle composé peut accorder. Gérer les comptes ou les serveurs et la
# console brute n'y figurent pas : ils reviennent à donner tous les droits.
GRANTABLE = frozenset(Permission) - _NEVER_PER_SERVER


def build_custom_role(name: str, permission_names) -> Role:
    """Rôle composé dans l'interface. Un droit inconnu ou réservé est ignoré :
    le fichier est modifiable à la main, il ne doit ni élargir un rôle ni
    empêcher l'application de démarrer. Voir l'état est toujours compris."""
    allowed = {p.value: p for p in GRANTABLE}
    return Role(name=name, permissions=frozenset(
        {Permission.STATUS} | {allowed[p] for p in permission_names if p in allowed}))


# --- droits cochés compte par compte ---

# Dans users.json, un accès vaut soit un nom de rôle (comptes d'origine), soit
# la liste des droits cochés : « perms:KICK,LOGS_VIEW ». Une version plus
# ancienne n'y reconnaît aucun rôle et refuse l'accès, elle ne l'élargit pas.
_RIGHTS_PREFIX = "perms:"
CUSTOM_RIGHTS = "custom"


def encode_rights(permission_names) -> str:
    return _RIGHTS_PREFIX + ",".join(sorted(set(permission_names)))


def decode_rights(value: str) -> Role | None:
    """Droits cochés, ou None si `value` est un nom de rôle."""
    if not value.startswith(_RIGHTS_PREFIX):
        return None
    return build_custom_role(CUSTOM_RIGHTS, value[len(_RIGHTS_PREFIX):].split(","))


def server_roles(roles: dict[str, Role]) -> dict[str, Role]:
    """Rôles attribuables sur un serveur supplémentaire : ceux de l'application
    sans les droits qui dépassent un serveur, plus « responsable du serveur ».
    Un rôle qui accorde tout n'est pas proposé."""
    scoped = {
        name: Role(name=name, permissions=role.permissions - _NEVER_PER_SERVER)
        for name, role in roles.items()
        if not role.grants_all and name != NO_ACCESS
    }
    scoped[SERVER_OWNER] = _SERVER_OWNER_ROLE
    return scoped


def user_on_server(user: User, granted: str | None, scoped: dict[str, Role]) -> User | None:
    """`user` avec le rôle qu'il a sur un serveur supplémentaire, ou None s'il
    n'y a pas accès. Qui gère les serveurs garde partout son rôle."""
    if user.can(Permission.SERVER_MANAGE):
        return user
    role = decode_rights(granted or "") or scoped.get(granted or "")
    if role is None or not role.allows(Permission.STATUS):
        return None
    return User(username=user.username, role=role)


def build_role(name: str, permission_names: list[str]) -> Role:
    """Construit un Role depuis une liste de noms de permissions (dont "*")."""
    perms: set[Permission] = set()
    grants_all = False
    for raw in permission_names or []:
        token = str(raw).strip()
        if token == WILDCARD:
            grants_all = True
            continue
        try:
            perms.add(Permission(token))
        except ValueError as exc:
            raise ConfigError(f"rôle '{name}' : permission inconnue '{token}'") from exc
    return Role(name=name, permissions=frozenset(perms), grants_all=grants_all)


def build_roles(spec: dict[str, list[str]]) -> dict[str, Role]:
    """Transforme la section `roles:` du YAML en {nom: Role}."""
    if not isinstance(spec, dict):
        raise ConfigError("section 'roles' invalide (dict attendu)")
    return {name: build_role(name, perms) for name, perms in spec.items()}


def build_users(spec: dict[str, dict], roles: dict[str, Role]) -> dict[str, User]:
    """Transforme la section `users:` du YAML en {username: User}.

    Ne gère PAS les mots de passe (concern auth/adapter) : uniquement le mapping
    utilisateur → rôle.
    """
    if not isinstance(spec, dict):
        raise ConfigError("section 'users' invalide (dict attendu)")
    users: dict[str, User] = {}
    for username, cfg in spec.items():
        cfg = cfg or {}
        role_name = cfg.get("role")
        if role_name is None:
            raise ConfigError(f"utilisateur '{username}' : champ 'role' manquant")
        role = roles.get(role_name)
        if role is None:
            raise ConfigError(f"utilisateur '{username}' : rôle inconnu '{role_name}'")
        users[username] = User(username=username, role=role)
    return users
