"""Routes d'authentification et de profil (self-service, hors RBAC)."""
from __future__ import annotations

import logging
import re
import time

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from api import qr, totp
from api.auth import authenticate
from api.routes.common import (
    PERMISSION_GROUPS,
    PERMISSION_LABELS,
    ROLE_LABELS,
    _csrf,
    _current,
    _redirect_target,
    _register_session,
    _require_csrf,
    accessible_servers,
    account_on,
    role_label,
    templates,
)
from api.server_scope import service_of
from domain.errors import PermissionDenied
from domain.model import Permission, User
from domain.rbac import (
    NO_ACCESS,
    NO_ACCESS_ROLE,
    build_custom_role,
    decode_rights,
    encode_rights,
    server_roles,
)

router = APIRouter()
logger = logging.getLogger("mc_admin")

# Longueur alignée sur les pseudos Minecraft (3 à 16) plutôt que sur une
# valeur maison : c'est la convention que connaissent les utilisateurs de
# l'outil, et beaucoup nomment leur compte comme leur pseudo en jeu. Ne
# s'applique qu'à la CRÉATION : un compte plus ancien, plus long, continue
# de se connecter normalement.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,16}$")
_PERSISTENCE_ERRORS = (OSError, ValueError)
_ROLE_NAME_RE = re.compile(r"^[^\W_][\w '-]{1,29}$")


def _persist_new_account(request: Request, username: str, role: str, password: str,
                         access: dict[str, str] | None = None) -> None:
    """Persiste le secret avant le compte, avec compensation si la suite échoue."""
    credentials = request.app.state.password_overrides
    credentials.set(username, request.app.state.hasher.hash(password))
    try:
        request.app.state.users_store.add(username, role, access)
    except Exception:
        try:
            credentials.remove(username)
        except Exception:
            logger.exception(
                "nettoyage impossible après l'échec de création du compte %s",
                username,
            )
        raise


def _log_persistence_error(action: str, exc: Exception) -> None:
    logger.error("%s : stockage local indisponible : %s", action, exc, exc_info=True)


def _revoke_all_sessions(request: Request, username: str) -> int:
    """Déconnecte tous les appareils de `username`. 0 sans registre."""
    registry = getattr(request.app.state, "sessions", None)
    return registry.revoke_all(username) if registry is not None else 0


def _revoke_other_sessions(request: Request, username: str) -> int:
    """Déconnecte les appareils de `username` SAUF la session en cours."""
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return 0
    return registry.revoke_others(request.session.get("sid") or "", username)


def _forget_account_traces(request: Request, username: str) -> None:
    """Efface ce qu'un compte laisse hors de users.json et passwords.json :
    son secret de double authentification et ses sessions.

    Sans ça, un compte supprimé puis RECRÉÉ sous le même identifiant héritait
    des deux (revue du 02/11/2026) : la 2FA restait exigée avec l'ancien
    secret — le nouveau titulaire ne pouvait pas se connecter, l'ancien
    téléphone passait — et un ancien cookie redevenait valide (le registre
    ne vérifie que l'identifiant et l'âge de la session). Lève en cas
    d'échec de stockage : l'appelant décide."""
    request.app.state.totp.remove(username)
    _revoke_all_sessions(request, username)


# --- premier lancement (V6.2) : créer le compte administrateur dans l'UI ---

def _setup_needed(request: Request) -> bool:
    return not request.app.state.users


@router.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request):
    if not _setup_needed(request):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request, "setup.html", {"csrf_token": _csrf(request), "error": None}
    )


@router.post("/setup")
def setup_create(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    csrf_token: str = Form(...),
):
    _require_csrf(request, csrf_token)
    # Verrou : dès qu'UN compte existe, cette route est morte — aucune
    # possibilité de s'ajouter un compte sur une instance déjà configurée.
    if not _setup_needed(request):
        return RedirectResponse("/login", status_code=303)
    username = username.strip()
    error = None
    if not _USERNAME_RE.match(username):
        error = "Nom invalide : 3 à 16 caractères (lettres, chiffres, - et _)."
    elif len(password) < 8:
        error = "Mot de passe trop court (8 caractères minimum)."
    elif password != password_confirm:
        error = "Les deux mots de passe ne correspondent pas."
    if error:
        return templates.TemplateResponse(
            request, "setup.html", {"csrf_token": _csrf(request), "error": error},
            status_code=400,
        )
    owner_role = request.app.state.roles.get("owner")
    try:
        _persist_new_account(request, username, "owner", password)
    except _PERSISTENCE_ERRORS as exc:
        _log_persistence_error("création du premier compte", exc)
        return templates.TemplateResponse(
            request,
            "setup.html",
            {
                "csrf_token": _csrf(request),
                "error": (
                    "Impossible d'enregistrer le compte pour le moment. "
                    "Les données existantes ont été conservées."
                ),
            },
            status_code=503,
        )
    request.app.state.users[username] = User(username=username, role=owner_role)
    service_of(request).record_first_account(username)
    # Connexion directe : la personne vient de choisir ses identifiants, les
    # lui redemander serait une friction inutile (retour Jeremy).
    request.session["user"] = username
    _register_session(request, username)
    request.session["flash"] = f"Bienvenue, {username}. Prochaine étape : brancher le serveur."
    return RedirectResponse("/servers", status_code=303)


# --- gestion des comptes (owner, V6.4) ---

@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    from api.routes.common import _nav_context
    ctx = _nav_context(request, user, "users")
    dn = request.app.state.display_names
    totp_store = request.app.state.totp
    ctx["accounts"] = sorted(
        ({
            "username": u.username,
            "display_name": dn.get(u.username) or u.username,
            "rights": _rights_summary(request, user, u),
            "is_me": u.username == user.username,
            "twofa": totp_store.is_enabled(u.username),
        } for u in request.app.state.users.values()),
        key=lambda a: a["username"].lower(),
    )
    ctx.update(_roles_context(request), **_rights_context(request, user))
    return templates.TemplateResponse(request, "users.html", ctx)


def _permission_keys(role) -> set[str]:
    """Droits d'un rôle parmi ceux qui se cochent."""
    return {k for k in PERMISSION_LABELS if role.allows(Permission(k))}


def _rights_models(request: Request) -> list[dict]:
    """Modèles qui préremplissent les cases, du plus léger au plus complet."""
    custom = request.app.state.custom_roles.all()
    models = [{"name": name, "keys": _permission_keys(role), "custom": name in custom}
              for name, role in server_roles(request.app.state.roles).items()]
    return sorted(models, key=lambda m: (m["custom"], len(m["keys"]), m["name"]))


def _roles_context(request: Request) -> dict:
    """Section « Modèles » : la liste, et le formulaire prérempli par
    `?role=<nom>` (modifier) ou `?copy=<nom>` (partir d'un modèle existant)."""
    models = _rights_models(request)
    by_name = {m["name"]: m for m in models}
    edited = request.query_params.get("role", "")
    edited = edited if edited in by_name and by_name[edited]["custom"] else ""
    source = by_name.get(edited or request.query_params.get("copy", ""))
    return {
        "role_rows": [{**m, "summary": [label for k, label in PERMISSION_LABELS.items()
                                        if k in m["keys"]]} for m in models],
        "edited_role": edited,
        "checked_permissions": source["keys"] if source else set(),
        "role_form_open": source is not None,
    }


# --- droits d'un compte, serveur par serveur ---

def _all_servers(request: Request, user) -> list[dict]:
    """Serveur principal d'abord, puis les autres."""
    registry = request.app.state.registry
    own = request.app.state.service.own_server(user) if user.can(Permission.STATUS) else None
    return [{"id": registry.main_id, "name": own.name if own else "Serveur principal"}] + [
        {"id": sid, "name": registry.name(sid)} for sid in registry.extra_ids()]


def _role_on(request: Request, account, server_id: str):
    """Rôle effectif de `account` sur ce serveur, None sans accès."""
    if server_id != request.app.state.registry.main_id:
        account = account_on(request, account, server_id)
    return account.role if account is not None and account.can(Permission.STATUS) else None


def _owner_role(request: Request) -> str | None:
    """Rôle qui accorde tout (« owner », sauf roles.yml qui le nomme autrement)."""
    return next((n for n, r in request.app.state.roles.items() if r.grants_all), None)


def _rights_context(request: Request, user, account=None) -> dict:
    """Cases à cocher de `account` ; sans compte, celles d'un compte à créer."""
    servers = _all_servers(request, user)
    is_owner = account is not None and account.role.grants_all
    for server in servers:
        if account is not None:
            # Un propriétaire qui cesse de l'être repart de zéro : rien ne
            # doit lui rester coché sans avoir été choisi.
            role = None if is_owner else _role_on(request, account, server["id"])
        else:
            # Un seul serveur : observateur, comme avant. Plusieurs : on choisit.
            role = request.app.state.roles.get("viewer") if len(servers) == 1 else None
        server["access"] = role is not None
        server["keys"] = _permission_keys(role) if role else set()
    reserved = account is not None and not is_owner and any(
        account.can(p) for p in Permission if p.value not in PERMISSION_LABELS
        and p is not Permission.STATUS)
    return {
        "rights_servers": servers,
        "rights_models": _rights_models(request),
        "rights_owner": is_owner,
        "rights_reserved": reserved,
        "owner_offered": _owner_role(request) is not None,
        "permission_groups": PERMISSION_GROUPS,
    }


def _rights_summary(request: Request, user, account) -> list[dict]:
    """Une ligne par serveur : le modèle correspondant, sinon « sur mesure »."""
    if account.role.grants_all:
        return [{"server": "", "label": role_label(account.role.name)}]
    lines = []
    models = _rights_models(request)
    for server in _all_servers(request, user):
        role = _role_on(request, account, server["id"])
        if role is None:
            label = role_label(NO_ACCESS)
        else:
            keys = _permission_keys(role)
            names = [m["name"] for m in models if m["keys"] == keys]
            label = (role_label(role.name if role.name in names else names[0]) if names
                     else f"Sur mesure ({len(keys)} droit{'s' if len(keys) > 1 else ''})")
        lines.append({"server": server["name"], "label": label})
    return lines


def _read_rights(request: Request, owner: str, access: list[str], rights: list[str]):
    """Formulaire des droits → (valeur et rôle du serveur principal, accès aux
    autres). None si un serveur ou un droit n'est pas proposé. Un droit coché
    sur un serveur sans accès ne compte pas."""
    state = request.app.state
    if owner:
        name = _owner_role(request)
        return (name, state.roles[name], {}) if name else None
    known = {state.registry.main_id, *state.registry.extra_ids()}
    if not set(access) <= known:
        return None
    chosen: dict[str, set[str]] = {sid: set() for sid in access}
    for item in rights:
        server_id, _, key = item.partition(":")
        if server_id not in known or key not in PERMISSION_LABELS:
            return None
        if server_id in chosen:
            chosen[server_id].add(key)
    values = {sid: encode_rights(keys) for sid, keys in chosen.items()}
    main = values.pop(state.registry.main_id, None)
    if main is None:
        return NO_ACCESS, NO_ACCESS_ROLE, values
    return main, decode_rights(main), values


def _audited_rights(request: Request, user, account) -> str:
    """Droits accordés, en clair pour le journal."""
    if account.role.grants_all:
        return "propriétaire, tous les droits"
    parts = []
    for server in _all_servers(request, user):
        role = _role_on(request, account, server["id"])
        keys = _permission_keys(role) if role else set()
        text = "aucun accès" if role is None else ", ".join(
            label for k, label in PERMISSION_LABELS.items() if k in keys) or "voir l'état"
        parts.append(f"{server['name']} : {text}")
    return re.sub(r'["\\]', "'", " ; ".join(parts))


@router.get("/users/rights", response_class=HTMLResponse)
def user_rights_page(request: Request, username: str = ""):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    account = request.app.state.users.get(username)
    if account is None or username == user.username:
        request.session["flash"] = (
            "Échec : impossible de modifier ses propres droits." if account
            else "Échec : compte inconnu.")
        return RedirectResponse("/users", status_code=303)
    from api.routes.common import _nav_context
    ctx = _nav_context(request, user, "users")
    ctx.update(_rights_context(request, user, account), account_name=username)
    return templates.TemplateResponse(request, "user_rights.html", ctx)


@router.post("/actions/users/rights")
def action_user_rights(
    request: Request,
    username: str = Form(...),
    owner: str = Form(""),
    access: list[str] = Form([]),
    rights: list[str] = Form([]),
    csrf_token: str = Form(...),
):
    """Remplace TOUS les droits d'un compte. `access` : serveurs ouverts ;
    `rights` : « serveur:DROIT » pour chaque case cochée."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    parsed = _read_rights(request, owner, access, rights)
    # Se modifier soi-même est refusé : celui qui agit garde ainsi toujours
    # la gestion des comptes — impossible de scier la branche.
    if username == user.username:
        request.session["flash"] = "Échec : impossible de modifier ses propres droits."
    elif username not in request.app.state.users:
        request.session["flash"] = f"Échec : compte inconnu « {username} »."
    elif parsed is None:
        request.session["flash"] = "Échec : droit ou serveur inconnu. Rien n'a été modifié."
    else:
        value, role, others = parsed
        try:
            request.app.state.users_store.add(username, value, others)
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"changement des droits de {username}", exc)
            request.session["flash"] = "Échec : les droits n'ont pas été modifiés."
        else:
            account = User(username=username, role=role)
            request.app.state.users[username] = account
            service_of(request).record_account_change(
                user, f"phase=rights_changed account={username} "
                      f'rights="{_audited_rights(request, user, account)}"')
            request.session["flash"] = f"Droits de « {username} » enregistrés."
    return RedirectResponse("/users", status_code=303)


@router.post("/actions/roles/save")
def action_role_save(
    request: Request,
    name: str = Form(...),
    permissions: list[str] = Form([]),
    edit: str = Form(""),
    csrf_token: str = Form(...),
):
    """Crée un modèle de droits, ou change un modèle existant (`edit`). Les
    comptes gardent leurs cases ; les jetons d'API qui l'utilisent suivent."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    state = request.app.state
    name = " ".join(name.split())
    taken = {n.casefold() for n in (*state.roles, *ROLE_LABELS, *ROLE_LABELS.values())}
    unknown = set(permissions) - set(PERMISSION_LABELS)
    if edit and (edit != name or name not in state.custom_roles.all()):
        request.session["flash"] = "Échec : ce modèle ne se modifie pas."
    elif not edit and not _ROLE_NAME_RE.match(name):
        request.session["flash"] = "Échec : nom de modèle invalide (2 à 30 lettres ou chiffres)."
    elif not edit and name.casefold() in taken:
        request.session["flash"] = f"Échec : le modèle « {name} » existe déjà."
    elif unknown:
        request.session["flash"] = "Échec : droit inconnu ou réservé au propriétaire."
    else:
        role = build_custom_role(name, permissions)
        granted = sorted(p.value for p in role.permissions)
        try:
            state.custom_roles.set(name, granted)
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"enregistrement du rôle {name}", exc)
            request.session["flash"] = "Échec : le modèle n'a pas été enregistré."
        else:
            state.roles[name] = role
            service_of(request).record_account_change(
                user, f'phase=role_saved name="{name}" permissions={",".join(granted)}')
            request.session["flash"] = f"Modèle « {name} » enregistré."
    return RedirectResponse("/users#roles", status_code=303)


@router.post("/actions/roles/delete")
def action_role_delete(request: Request, name: str = Form(...), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    state = request.app.state
    try:
        if name not in state.custom_roles.all():
            request.session["flash"] = "Échec : ce modèle ne se supprime pas."
        elif any(t.role == name for t in state.api_tokens.list()):
            request.session["flash"] = f"Échec : un jeton d'API utilise le modèle « {name} »."
        else:
            state.custom_roles.remove(name)
            state.roles.pop(name, None)
            service_of(request).record_account_change(user, f'phase=role_deleted name="{name}"')
            request.session["flash"] = f"Modèle « {name} » supprimé."
    except _PERSISTENCE_ERRORS as exc:
        _log_persistence_error(f"suppression du rôle {name}", exc)
        request.session["flash"] = "Échec : le modèle n'a pas été supprimé."
    return RedirectResponse("/users#roles", status_code=303)


@router.post("/actions/users/add")
def action_user_add(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    owner: str = Form(""),
    access: list[str] = Form([]),
    rights: list[str] = Form([]),
    csrf_token: str = Form(...),
):
    """Crée un compte avec ses droits (mêmes champs qu'`action_user_rights`)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    username = username.strip()
    parsed = _read_rights(request, owner, access, rights)
    if not _USERNAME_RE.match(username):
        request.session["flash"] = "Échec : nom invalide (3 à 16 caractères, lettres/chiffres/-/_)."
    elif username in request.app.state.users:
        request.session["flash"] = f"Échec : le compte « {username} » existe déjà."
    elif parsed is None:
        request.session["flash"] = "Échec : droit ou serveur inconnu."
    elif len(password) < 8:
        request.session["flash"] = "Échec : mot de passe trop court (8 caractères minimum)."
    else:
        value, role, others = parsed
        try:
            # Restes éventuels d'un ancien compte du même nom (supprimé avant
            # que la suppression ne nettoie tout) : effacés AVANT la création.
            _forget_account_traces(request, username)
            _persist_new_account(request, username, value, password, others)
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"création du compte {username}", exc)
            request.session["flash"] = (
                "Échec : stockage local indisponible. Aucun compte n'a été ajouté."
            )
        else:
            account = User(username=username, role=role)
            request.app.state.users[username] = account
            service_of(request).record_account_change(
                user, f"phase=account_created account={username} "
                      f'rights="{_audited_rights(request, user, account)}"')
            request.session["flash"] = f"Compte « {username} » créé."
    return RedirectResponse("/users", status_code=303)


@router.post("/actions/users/reset-password")
def action_user_reset_password(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if username not in request.app.state.users:
        request.session["flash"] = f"Échec : compte inconnu « {username} »."
    elif len(password) < 8:
        request.session["flash"] = "Échec : mot de passe trop court (8 caractères minimum)."
    else:
        try:
            request.app.state.password_overrides.set(
                username,
                request.app.state.hasher.hash(password),
            )
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"réinitialisation du mot de passe de {username}", exc)
            request.session["flash"] = "Échec : le mot de passe n'a pas été modifié."
        else:
            # Un mot de passe réinitialisé par un tiers l'est souvent parce
            # qu'il a fuité : les appareils déjà connectés ne doivent pas
            # survivre au changement (revue du 02/11/2026). Sur son propre
            # compte, on garde la session en cours.
            if username == user.username:
                revoked = _revoke_other_sessions(request, username)
            else:
                revoked = _revoke_all_sessions(request, username)
            service_of(request).record_account_change(
                user, f"phase=password_reset account={username} sessions_revoked={revoked}")
            request.session["flash"] = (
                f"Mot de passe de « {username} » réinitialisé."
                + (f" {revoked} appareil(s) déconnecté(s)." if revoked else "")
            )
    return RedirectResponse("/users", status_code=303)


@router.post("/actions/users/delete")
def action_user_delete(
    request: Request,
    username: str = Form(...),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if username == user.username:
        request.session["flash"] = "Échec : impossible de supprimer son propre compte."
    elif username not in request.app.state.users:
        request.session["flash"] = f"Échec : compte inconnu « {username} »."
    else:
        try:
            removed = request.app.state.users_store.remove(username)
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"suppression du compte {username}", exc)
            request.session["flash"] = "Échec : le compte n'a pas été supprimé."
        else:
            if not removed:
                request.session["flash"] = (
                    "Échec : le compte n'existe plus dans le stockage local."
                )
                return RedirectResponse("/users", status_code=303)
            request.app.state.users.pop(username, None)
            credentials_removed = True
            # Deux nettoyages indépendants : l'échec de l'un n'empêche pas
            # l'autre (et la recréation du compte refait le second).
            try:
                request.app.state.password_overrides.remove(username)
            except _PERSISTENCE_ERRORS as exc:
                credentials_removed = False
                _log_persistence_error(
                    f"nettoyage du mot de passe du compte supprimé {username}",
                    exc,
                )
            try:
                _forget_account_traces(request, username)
            except _PERSISTENCE_ERRORS as exc:
                credentials_removed = False
                _log_persistence_error(
                    f"nettoyage de la 2FA et des sessions du compte supprimé {username}",
                    exc,
                )
            service_of(request).record_account_change(
                user,
                (
                    f"phase=account_deleted account={username} "
                    f"credentials_removed={str(credentials_removed).lower()}"
                ),
            )
            if credentials_removed:
                request.session["flash"] = f"Compte « {username} » supprimé."
            else:
                request.session["flash"] = (
                    f"Compte « {username} » supprimé, mais le nettoyage de ses "
                    "anciens identifiants doit être vérifié."
                )
    return RedirectResponse("/users", status_code=303)


@router.post("/actions/users/reset-2fa")
def action_user_reset_twofa(
    request: Request,
    username: str = Form(...),
    csrf_token: str = Form(...),
):
    """Désactive la double authentification d'un AUTRE compte (téléphone
    perdu) : l'utilisateur se reconnecte avec son seul mot de passe, puis
    peut la réactiver depuis sa page Compte. Sans ce geste, l'owner n'avait
    aucun recours (la suppression-recréation ne l'effaçait même pas)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).authorize_user_management(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if username == user.username:
        # Sa propre 2FA se désactive depuis la page Compte, mot de passe
        # actuel à l'appui : ce raccourci ne doit pas la contourner.
        request.session["flash"] = "Échec : la double authentification se gère depuis la page Compte."
    elif username not in request.app.state.users:
        request.session["flash"] = f"Échec : compte inconnu « {username} »."
    else:
        try:
            removed = request.app.state.totp.remove(username)
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(f"réinitialisation de la 2FA de {username}", exc)
            request.session["flash"] = "Échec : la double authentification n'a pas été modifiée."
        else:
            if removed:
                service_of(request).record_account_change(
                    user, f"phase=twofa_reset account={username}")
                request.session["flash"] = (
                    f"Double authentification de « {username} » désactivée : "
                    "le compte se connecte avec son seul mot de passe."
                )
            else:
                request.session["flash"] = (
                    f"« {username} » n'avait pas de double authentification."
                )
    return RedirectResponse("/users", status_code=303)


# --- authentification ---

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if _setup_needed(request):
        return RedirectResponse("/setup", status_code=303)
    if _current(request) is not None:
        return RedirectResponse("/", status_code=303)
    # Signature Starlette moderne : TemplateResponse(request, name, context).
    return templates.TemplateResponse(
        request, "login.html", {"csrf_token": _csrf(request), "error": None}
    )


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
):
    _require_csrf(request, csrf_token)
    peer_host = request.client.host if request.client is not None else None
    client_ip = request.app.state.client_ip_resolver.resolve(
        peer_host,
        request.headers.get("x-forwarded-for"),
    )
    attempt = request.app.state.login_limiter.begin(client_ip, username)
    if attempt is None:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"csrf_token": _csrf(request), "error": "Trop de tentatives — réessayer dans quelques minutes."},
            status_code=429,
        )
    try:
        # V6.5 : le store /data est LA source des hash (roles.yml n'en porte plus).
        stored = request.app.state.password_overrides.get(username)
        user = authenticate(
            {username: stored} if stored else {},
            request.app.state.users,
            username,
            password,
            request.app.state.hasher,
            fallback_hash=request.app.state.login_dummy_hash,
        )
    except Exception:
        request.app.state.login_limiter.cancel(attempt)
        raise
    if user is None:
        request.app.state.login_limiter.failure(attempt)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"csrf_token": _csrf(request), "error": "Identifiants invalides"},
            status_code=401,
        )
    totp_store = getattr(request.app.state, "totp", None)
    if totp_store is not None and totp_store.is_enabled(user.username):
        # Mot de passe correct MAIS 2FA active : on ne connecte pas encore. On
        # ne résout pas l'essai (cancel, pas success) — le 2e facteur reste dû,
        # et un mot de passe correct ne doit pas relâcher le compteur d'échecs
        # tant que l'authentification n'est pas complète.
        request.app.state.login_limiter.cancel(attempt)
        request.session["pending_2fa"] = {
            "user": user.username,
            "exp": time.time() + _PENDING_2FA_TTL_SECONDS,
        }
        return templates.TemplateResponse(
            request, "login_totp.html", {"csrf_token": _csrf(request), "error": None}
        )
    request.app.state.login_limiter.success(attempt)
    return _complete_login(request, user.username)


_PENDING_2FA_TTL_SECONDS = 300


def _complete_login(request: Request, username: str):
    # Anti-fixation de session : on repart d'une session propre après login.
    request.session.clear()
    request.session["user"] = username
    _register_session(request, username)  # session révocable (appareils)
    return RedirectResponse("/", status_code=303)


@router.post("/login/verify")
def login_verify(request: Request, code: str = Form(...), csrf_token: str = Form(...)):
    _require_csrf(request, csrf_token)
    pending = request.session.get("pending_2fa")
    if not isinstance(pending, dict) or pending.get("exp", 0) < time.time():
        request.session.pop("pending_2fa", None)
        return RedirectResponse("/login", status_code=303)
    username = pending.get("user") or ""
    peer_host = request.client.host if request.client is not None else None
    client_ip = request.app.state.client_ip_resolver.resolve(
        peer_host, request.headers.get("x-forwarded-for")
    )
    attempt = request.app.state.login_limiter.begin(client_ip, username)
    if attempt is None:
        return templates.TemplateResponse(
            request,
            "login_totp.html",
            {"csrf_token": _csrf(request), "error": "Trop de tentatives — réessayer dans quelques minutes."},
            status_code=429,
        )
    secret = request.app.state.totp.secret(username) or ""
    if totp.verify(secret, code):
        request.app.state.login_limiter.success(attempt)
        request.session.pop("pending_2fa", None)
        return _complete_login(request, username)
    request.app.state.login_limiter.failure(attempt)
    return templates.TemplateResponse(
        request,
        "login_totp.html",
        {"csrf_token": _csrf(request), "error": "Code invalide"},
        status_code=401,
    )


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(...)):
    _require_csrf(request, csrf_token)
    registry = getattr(request.app.state, "sessions", None)
    sid = request.session.get("sid")
    if registry is not None and sid:
        registry.revoke(sid, request.session.get("user") or "")
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.post("/actions/display-name")
def action_display_name(
    request: Request,
    display_name: str = Form(""),
    csrf_token: str = Form(...),
    redirect_to: str = Form(""),
):
    """Change le nom affiché (préférence UI, per-user) — pas soumis à la RBAC :
    chacun modifie le sien. Le pseudo de connexion (clé RBAC + audit) est
    inchangé. Nom vide = retour au pseudo par défaut."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    clean = " ".join((display_name or "").split())[:32]  # trim + borne, pas de retour ligne
    request.app.state.display_names.set(user.username, clean)
    request.session["flash"] = "Nom affiché mis à jour." if clean else "Nom affiché réinitialisé."
    return RedirectResponse(_redirect_target(redirect_to, "/"), status_code=303)


@router.post("/actions/password")
def action_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    csrf_token: str = Form(...),
    redirect_to: str = Form(""),
):
    """Change SON propre mot de passe (self-service, pas de RBAC).
    Vérifie d'abord le mot de passe actuel."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    hasher = request.app.state.hasher
    current_hash = request.app.state.password_overrides.get(user.username)
    if not current_hash or not hasher.verify(current_hash, current_password):
        request.session["flash"] = "Mot de passe actuel incorrect."
    elif len(new_password) < 8:
        request.session["flash"] = "Le nouveau mot de passe doit faire au moins 8 caractères."
    else:
        try:
            request.app.state.password_overrides.set(
                user.username,
                hasher.hash(new_password),
            )
        except _PERSISTENCE_ERRORS as exc:
            _log_persistence_error(
                f"changement du mot de passe de {user.username}",
                exc,
            )
            request.session["flash"] = "Échec : le mot de passe n'a pas été modifié."
        else:
            # Changer son mot de passe déconnecte ses AUTRES appareils (celui
            # d'où l'on agit reste connecté) : c'est le geste attendu quand
            # on soupçonne une fuite.
            revoked = _revoke_other_sessions(request, user.username)
            request.session["flash"] = "Mot de passe mis à jour." + (
                f" Les autres appareils connectés ({revoked}) ont été déconnectés."
                if revoked else ""
            )
    return RedirectResponse(_redirect_target(redirect_to, "/"), status_code=303)


# --- appareils connectés (self-service : chacun gère SES sessions) ---


def _describe_user_agent(user_agent: str) -> str:
    """Étiquette courte et lisible à partir du User-Agent (best-effort, pur
    affichage). On ne cherche pas l'exactitude, juste « Chrome sur Windows »."""
    ua = user_agent or ""
    low = ua.lower()
    if "iphone" in low or "ipad" in low:
        os_name = "iOS"
    elif "android" in low:
        os_name = "Android"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = ""
    if "edg/" in low:
        browser = "Edge"
    elif "chrome/" in low and "chromium" not in low:
        browser = "Chrome"
    elif "firefox/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome/" not in low:
        browser = "Safari"
    else:
        browser = ""
    if browser and os_name:
        return f"{browser} · {os_name}"
    if browser or os_name:
        return browser or os_name
    return "Appareil inconnu"


def _relative_since(seconds_ago: float) -> str:
    seconds = max(0, int(seconds_ago))
    if seconds < 60:
        return "à l'instant"
    minutes = seconds // 60
    if minutes < 60:
        return f"il y a {minutes} min"
    hours = minutes // 60
    if hours < 24:
        return f"il y a {hours} h"
    days = hours // 24
    return f"il y a {days} j"


def _sessions_rows(request: Request, user) -> list[dict]:
    """Appareils connectés du compte, pour la page Compte."""
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return []
    current_sid = request.session.get("sid")
    now = time.time()
    return [
        {
            "sid": info.sid,
            "device": _describe_user_agent(info.user_agent),
            "ip": info.ip or "—",
            "current": info.sid == current_sid,
            "created": _relative_since(now - info.created_at),
            "last_seen": _relative_since(now - info.last_seen),
        }
        for info in registry.list_for(user.username)
    ]


def _twofa_context(request: Request, user) -> dict:
    """État de la double authentification, pour la page Compte."""
    store = getattr(request.app.state, "totp", None)
    context = {
        "twofa_enabled": bool(store and store.is_enabled(user.username)),
        "twofa_pending": bool(store and store.has_pending(user.username)),
    }
    if store is not None and store.has_pending(user.username) and not context["twofa_enabled"]:
        secret = store.secret(user.username) or ""
        uri = totp.provisioning_uri(secret, user.username)
        context["twofa_secret"] = totp.format_secret(secret)
        context["twofa_uri"] = uri
        # None si l'URI sort de la norme : la page retombe alors sur la clé à
        # recopier, jamais sur une image bancale.
        context["twofa_qr"] = qr.svg(uri)
    return context


@router.get("/compte", response_class=HTMLResponse)
def account_page(request: Request):
    """Page Compte : identité, mot de passe, double authentification et
    appareils connectés réunis (22/08/2026).

    Avant, le pseudo et le mot de passe se modifiaient dans des dépliants du
    menu de profil, tandis que la 2FA et les appareils avaient chacun leur
    page. Trois endroits pour un même sujet : tout est regroupé ici, et le
    menu ne garde qu'une entrée."""
    from api.routes.common import _nav_context  # local : évite un cycle d'import

    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    context = _nav_context(request, user, "compte")
    context["sessions"] = _sessions_rows(request, user)
    context["account_servers"] = accessible_servers(request, user)
    context.update(_twofa_context(request, user))
    return templates.TemplateResponse(request, "compte.html", context)


@router.get("/sessions", response_class=HTMLResponse)
def sessions_page(request: Request):
    # Ancienne page, conservée en redirection : des liens et des signets
    # existent encore.
    return RedirectResponse("/compte#appareils", status_code=303)


@router.post("/actions/sessions/revoke")
def action_revoke_session(
    request: Request,
    sid: str = Form(...),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return RedirectResponse("/compte#appareils", status_code=303)
    if sid == request.session.get("sid"):
        # Révoquer sa propre session courante = se déconnecter.
        registry.revoke(sid, user.username)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)
    revoked = registry.revoke(sid, user.username)
    request.session["flash"] = (
        "Appareil déconnecté." if revoked else "Cet appareil n'est plus connecté."
    )
    return RedirectResponse("/compte#appareils", status_code=303)


@router.post("/actions/sessions/revoke-others")
def action_revoke_other_sessions(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    registry = getattr(request.app.state, "sessions", None)
    if registry is None:
        return RedirectResponse("/compte#appareils", status_code=303)
    count = registry.revoke_others(request.session.get("sid") or "", user.username)
    request.session["flash"] = (
        f"{count} autre(s) appareil(s) déconnecté(s)." if count
        else "Aucun autre appareil connecté."
    )
    return RedirectResponse("/compte#appareils", status_code=303)


# --- double authentification (2FA / TOTP, self-service) ---


def _verify_own_password(request: Request, user, password: str) -> bool:
    hasher = request.app.state.hasher
    current_hash = request.app.state.password_overrides.get(user.username)
    return bool(current_hash and hasher.verify(current_hash, password))


@router.get("/security", response_class=HTMLResponse)
def security_page(request: Request):
    # Idem : la double authentification vit désormais dans la page Compte.
    return RedirectResponse("/compte#securite", status_code=303)


@router.post("/security/start")
def security_start(request: Request, csrf_token: str = Form(...)):
    """Génère un secret (non confirmé) à scanner. Sans effet si la 2FA est déjà
    active — on ne remplace pas un secret qui marche par un non confirmé."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    store = request.app.state.totp
    if not store.is_enabled(user.username):
        store.set_pending(user.username, totp.generate_secret())
    return RedirectResponse("/compte#securite", status_code=303)


@router.post("/security/enable")
def security_enable(request: Request, code: str = Form(...), csrf_token: str = Form(...)):
    """Confirme le secret en attente avec un premier code : à partir de là, un
    code sera demandé à chaque connexion."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    store = request.app.state.totp
    secret = store.secret(user.username) if store.has_pending(user.username) else None
    if not secret:
        request.session["flash"] = "Commence par générer un secret."
    elif totp.verify(secret, code):
        store.confirm(user.username)
        request.session["flash"] = "Double authentification activée."
    else:
        request.session["flash"] = "Code invalide — vérifier l'heure du téléphone, puis réessayer."
    return RedirectResponse("/compte#securite", status_code=303)


@router.post("/security/cancel")
def security_cancel(request: Request, csrf_token: str = Form(...)):
    """Abandonne une configuration en cours (secret non confirmé)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    store = request.app.state.totp
    if store.has_pending(user.username) and not store.is_enabled(user.username):
        store.remove(user.username)
    return RedirectResponse("/compte#securite", status_code=303)


@router.post("/security/disable")
def security_disable(
    request: Request,
    current_password: str = Form(...),
    csrf_token: str = Form(...),
):
    """Désactive la 2FA — exige le mot de passe actuel (défense : personne ne
    doit pouvoir la retirer depuis une session laissée ouverte)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    store = request.app.state.totp
    if not _verify_own_password(request, user, current_password):
        request.session["flash"] = "Mot de passe incorrect : la 2FA reste active."
    else:
        store.remove(user.username)
        request.session["flash"] = "Double authentification désactivée."
    return RedirectResponse("/compte#securite", status_code=303)
