"""Helpers partagés des routes (adapter entrant / driving).

La RBAC autoritative vit dans AdminService (qui audite refus/succès) ; ici on
ne fait que : authentifier, valider le CSRF, appeler le service, et masquer
les boutons selon le rôle (UX uniquement).
"""
from __future__ import annotations

import re

from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from api.activity import activity_payload
from api.security import csrf_ok, new_csrf_token
from api.server_scope import server_prefix, service_of
from config import APP_VERSION
from domain.model import Permission
from domain.rbac import server_roles, user_on_server

# `base` : préfixe du serveur affiché (« » pour le principal, « /s/<id> »
# sinon), à mettre devant tout lien vers une page DE SERVEUR.
templates = Jinja2Templates(
    directory=str(Path(__file__).parent.parent / "templates"),
    context_processors=[lambda request: {"base": server_prefix(request)}],
)
templates.env.globals["app_version"] = APP_VERSION


def spark_points(history, width: float = 100.0, height: float = 28.0, pad: float = 2.0) -> str:
    """Convertit une série (floats) en points de <polyline> SVG normalisés.

    Présentation pure : le domaine fournit les valeurs (MetricReading.history),
    la géométrie SVG reste dans la couche vue. Série plate = ligne médiane."""
    values = list(history or ())
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    step = (width - 2 * pad) / (len(values) - 1)
    if hi == lo:  # série plate : ligne médiane (plutôt que collée en bas)
        return " ".join(f"{pad + i * step:.1f},{height / 2:.1f}" for i in range(len(values)))
    span = hi - lo
    return " ".join(
        f"{pad + i * step:.1f},{height - pad - (v - lo) / span * (height - 2 * pad):.1f}"
        for i, v in enumerate(values)
    )


templates.env.globals["spark_points"] = spark_points


def metric_display(value, unit: str) -> tuple[str, str]:
    """Valeur + unité prêtes à afficher. Les Mio passent en Gio dès 1024
    (« 4598.5 Mio » se lit mal, « 4.5 Gio » se lit tout de suite) — pur
    affichage, la métrique et son unité source ne changent pas."""
    v = float(value)
    u = unit or ""
    if u == "Mio" and abs(v) >= 1024:
        v, u = v / 1024, "Gio"
    r = round(v, 1)
    text = str(int(r)) if r == int(r) else f"{r:.1f}"
    return text, u


templates.env.globals["metric_display"] = metric_display

# Libellés des rôles LIVRÉS avec l'application. Les noms de rôles restent
# libres (roles.yml) : un rôle maison s'affiche tel qu'il a été nommé, jamais
# traduit de force.
ROLE_LABELS = {
    "none": "Aucun accès",
    "server_owner": "Responsable du serveur",
    "owner": "Propriétaire",
    "admin": "Administrateur",
    "moderator": "Modérateur",
    "viewer": "Observateur",
    "custom": "Droits sur mesure",
}


def role_label(name: str) -> str:
    return ROLE_LABELS.get(str(name), str(name))


templates.env.globals["role_label"] = role_label

# Droits proposés dans un rôle composé, en langage d'utilisateur. STATUS est
# toujours compris ; les droits réservés n'y sont pas (cf. rbac.GRANTABLE).
PERMISSION_GROUPS = (
    ("Joueurs", (
        ("KICK", "Exclure un joueur"),
        ("BAN_MANAGE", "Bannir et lever un ban"),
        ("WHITELIST_MANAGE", "Gérer la whitelist"),
        ("OP_MANAGE", "Nommer des opérateurs (tous les pouvoirs en jeu)"),
    )),
    ("Serveur", (
        ("START", "Démarrer"),
        ("RESTART", "Redémarrer"),
        ("STOP", "Arrêter"),
        ("MAINTENANCE", "Mettre en maintenance"),
        ("UPDATE", "Mettre à jour Minecraft"),
        ("GAME_SETTINGS", "Régler le jeu (difficulté, règles, météo)"),
    )),
    ("Sauvegardes", (
        ("BACKUP_TRIGGER", "Voir et lancer une sauvegarde"),
        ("BACKUP_DOWNLOAD", "Télécharger une sauvegarde"),
        ("BACKUP_MANAGE", "Régler les sauvegardes automatiques"),
        ("BACKUP_RETENTION", "Régler la durée de conservation"),
        ("BACKUP_RESTORE", "Restaurer (écrase le monde)"),
    )),
    ("Consultation", (
        ("LOGS_VIEW", "Lire les logs du serveur"),
        ("AUDIT_VIEW", "Lire le journal des actions"),
    )),
)
PERMISSION_LABELS = {key: label for _, items in PERMISSION_GROUPS for key, label in items}

# Notes de release (bandeau MAJ) : Markdown GitHub -> HTML sûr et lisible.
from api.release_notes import render_release_notes  # noqa: E402 — après l'env Jinja

templates.env.filters["release_notes"] = render_release_notes

# Faits de jeu : la base ne stocke que des identifiants (cf.
# domain/game_events.py), la langue vit dans un dictionnaire à part. Ces deux
# filtres sont le point de traduction pour les gabarits — le jour d'une version
# anglaise, c'est ici qu'on choisira le dictionnaire.
from domain.game_events_fr import cause_label as _cause_label  # noqa: E402
from domain.game_events_fr import mob_name as _mob_name  # noqa: E402

templates.env.filters["cause_label"] = _cause_label
templates.env.filters["mob_label"] = lambda nemesis: _mob_name(nemesis[0], nemesis[1])


# Guide public des messages et codes (dépôt public). Un code "JEU-90" pointe
# vers l'ancre GitHub "#jeu-90" du fichier docs/codes.md (les titres ### de ce
# fichier reprennent exactement le code, l'ancre est donc prévisible).
DOCS_CODES_URL = "https://github.com/jmartinoty/mc-admin/blob/main/docs/codes.md"


def docs_code_url(code: str) -> str:
    """URL du guide pour un code donné (ancre = code en minuscules)."""
    anchor = str(code or "").strip().lower()
    return f"{DOCS_CODES_URL}#{anchor}" if anchor else DOCS_CODES_URL


templates.env.globals["docs_code_url"] = docs_code_url
templates.env.globals["docs_codes_url"] = DOCS_CODES_URL


def flash_error(request: Request, message: str, *, code: str = "", details: str = "") -> None:
    """Flash d'erreur structuré (retour Jeremy 18/07/2026) : message court en
    langage utilisateur + code stable pour en parler + détails techniques
    complets relégués dans un dialogue « Détails » (copiables, jamais dans le
    toast). Un message trop long bascule de lui-même dans les détails."""
    text = " ".join(str(message).split())
    if len(text) > 140:
        details = text if not details else f"{text}\n\n{details}"
        text = text[:137].rsplit(" ", 1)[0] + "…"
    request.session["flash"] = {
        "error": True,
        "text": text,
        "code": code,
        "details": details.strip(),
    }


# --- helpers d'accès à l'état applicatif (peuplé dans create_app) ---

def _client_ip(request: Request) -> str:
    """IP observable du client, en passant par le résolveur de confiance
    (même barrière anti-spoofing que l'anti-bruteforce)."""
    resolver = getattr(request.app.state, "client_ip_resolver", None)
    peer_host = request.client.host if request.client is not None else None
    if resolver is None:
        return (peer_host or "").strip()
    return resolver.resolve(peer_host, request.headers.get("x-forwarded-for"))


def _register_session(request: Request, username: str) -> None:
    """Ouvre une session côté serveur et pose son `sid` dans le cookie signé.
    Appelé au login et au setup — c'est ce qui rend la session révocable."""
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return
    sid = registry.register(
        username, _client_ip(request), request.headers.get("user-agent", "")
    )
    request.session["sid"] = sid


def _current(request: Request):
    """Compte connecté, ou None. 404 si l'adresse vise un serveur inconnu ou
    interdit : les deux cas se ressemblent, pour ne pas révéler son existence.

    Le compte renvoyé porte le rôle qu'il a SUR LE SERVEUR VISÉ : routes,
    gabarits et AdminService appliquent donc leurs contrôles habituels, sans
    savoir qu'il existe plusieurs serveurs. L'accès est relu à chaque requête,
    un retrait est immédiat."""
    user = _session_user(request)
    server_id = request.scope.get("mc_server")
    if user is None or server_id is None:
        return user
    scoped = account_on(request, user, server_id)
    if scoped is None:
        raise HTTPException(status_code=404, detail="serveur inconnu")
    service_of(request)
    return scoped


def account_on(request: Request, account, server_id: str):
    """`account` avec son rôle sur un serveur supplémentaire, None sans accès."""
    state = request.app.state
    return user_on_server(
        account, state.users_store.server_access(account.username).get(server_id),
        server_roles(state.roles))


def accessible_servers(request: Request, account) -> list[dict]:
    """Serveurs que ce compte peut ouvrir, avec son rôle sur chacun."""
    registry = request.app.state.registry
    servers = []
    if account.can(Permission.STATUS):
        own = request.app.state.service.own_server(account)
        servers.append({"id": registry.main_id, "url": "/", "role": account.role.name,
                        "name": own.name if own else "Serveur principal"})
    for server_id in registry.extra_ids():
        scoped = account_on(request, account, server_id)
        if scoped is not None:
            servers.append({"id": server_id, "url": f"/s/{server_id}/",
                            "role": scoped.role.name, "name": registry.name(server_id)})
    return servers


def _session_user(request: Request):
    username = request.session.get("user")
    if not username:
        return None
    user = request.app.state.users.get(username)
    if user is None:
        return None
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return user
    sid = request.session.get("sid")
    if sid:
        # Session enrôlée : si son sid a été révoqué (ou a expiré), la session
        # n'est plus valide — on nettoie le cookie et on déconnecte.
        if not registry.is_valid(sid, username):
            request.session.clear()
            return None
        registry.touch(sid)
    else:
        # Cookie hérité (émis avant cette fonctionnalité) : on l'enrôle À LA
        # VOLÉE pour qu'il apparaisse et devienne révocable, sans forcer de
        # reconnexion. Le cookie étant signé, un sid ne peut pas être retiré
        # pour contourner la révocation.
        _register_session(request, username)
    return user


def is_main_server(request: Request) -> bool:
    """Le serveur principal seul a les outils de sauvegarde, de restauration et
    de maintenance (conteneurs one-shot montés sur ses fichiers)."""
    return request.scope.get("mc_server") is None


def _csrf(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = new_csrf_token()
        request.session["csrf"] = token
    return token


def _require_csrf(request: Request, token: str) -> None:
    if not csrf_ok(request.session.get("csrf"), token):
        raise HTTPException(status_code=400, detail="Jeton CSRF invalide")


# Un chemin de retour acceptable : INTERNE et rien d'autre. La règle protège
# de la redirection ouverte (envoyer l'utilisateur vers un site tiers) sans
# énumérer les pages — une liste en dur se périme à chaque page ajoutée. C'est
# ce qui s'était produit : elle n'en contenait que 9 sur une vingtaine, si bien
# que fermer le bandeau d'activité depuis la Carte ou la Surveillance renvoyait
# l'utilisateur sur les Sauvegardes (constaté par Jeremy le 23/08/2026), et
# elle citait encore /sessions, fusionnée la veille dans /compte.
#
# Refusés : « //evil.tld » (URL sans schéma, donc EXTERNE), « http://… »,
# les antislashs (que certains navigateurs assimilent à « / ») et tout
# caractère hors du jeu attendu d'un chemin.
_CHEMIN_INTERNE = re.compile(r"^/(?!/)[A-Za-z0-9/_.-]{0,120}$")


def _redirect_target(value: str, default: str) -> str:
    value = (value or "").strip()
    return value if _CHEMIN_INTERNE.match(value) else default


def _nav_context(request: Request, user, active: str) -> dict:
    """Contexte commun au shell (sidebar) : présent sur CHAQUE page rendue
    (pas le fragment pollé, qui vit à l'intérieur d'une page déjà rendue)."""
    page_titles = {
        "status": "Tableau de bord",
        "console": "Console RCON",
        "performance": "Performances",
        "incidents": "Incidents",
        "map": "Carte",
        "players": "Joueurs",
        "whitelist": "Whitelist",
        "op": "Opérateurs",
        "bans": "Bannissements",
        "game": "Jeu",
        "mods": "Mods",
        "backups": "Sauvegardes",
        "audit": "Journal",
        "notifications": "Notifications",
        "watch": "Surveillance",
        "servers": "Serveurs",
        "users": "Comptes",
        "sessions": "Appareils connectés",
        "security": "Sécurité",
        "api_tokens": "Jetons d'API",
    }
    activity_enabled = (
        user.can(Permission.BACKUP_TRIGGER)
        or user.can(Permission.RESTART)
    )
    # Sélecteur : seulement s'il y a un choix à faire.
    server_choices, server_name = [], ""
    registry = request.app.state.registry
    # Le compte lui-même, pas `user` : celui-ci porte le rôle du serveur affiché.
    account = request.app.state.users.get(user.username, user)
    if registry.extra_ids():
        current_id = request.scope.get("mc_server") or registry.main_id
        servers = accessible_servers(request, account)
        server_name = next((s["name"] for s in servers if s["id"] == current_id), "")
        if len(servers) > 1 or not account.can(Permission.STATUS):
            server_choices = [{**s, "current": s["id"] == current_id} for s in servers]
    return {
        "user": user,
        "server_choices": server_choices,
        "server_name": server_name,
        "display_name": request.app.state.display_names.get(user.username) or user.username,
        "current_path": request.url.path,
        "csrf_token": _csrf(request),
        "flash": request.session.pop("flash", None),
        "active": active,
        "page_title": page_titles.get(active, "mc-admin"),
        "activity_enabled": activity_enabled,
        "activity": activity_payload(request, user) if activity_enabled else None,
        # L'entrée « Carte » n'apparaît que si une URL est configurée (page
        # Serveurs) — lecture par page rendue, servers.json est petit et local.
        "map_url": (service_of(request).server_map_url(user)
                    if user.can(Permission.STATUS) else ""),
        # Surveillance : page de l'application, au titre du serveur principal.
        "can_watch": account.can(Permission.STATUS),
        "can_players": user.can(Permission.STATUS),
        "can_whitelist": user.can(Permission.WHITELIST_MANAGE),
        "can_op": user.can(Permission.OP_MANAGE),
        "can_bans": user.can(Permission.BAN_MANAGE),
        "can_backups": user.can(Permission.BACKUP_TRIGGER),
        "can_backup_download": user.can(Permission.BACKUP_DOWNLOAD),
        "can_backup_retention": user.can(Permission.BACKUP_RETENTION),
        "can_game": user.can(Permission.GAME_SETTINGS),
        "can_servers": user.can(Permission.SERVER_MANAGE),
        "can_users": user.can(Permission.USER_MANAGE),
        "can_console": user.can(Permission.RCON_RAW),
        "can_audit": user.can(Permission.AUDIT_VIEW),
    }
