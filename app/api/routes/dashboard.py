"""Tableau de bord : status, fragment pollé, cycle de vie du serveur,
console RCON, mise à jour contrôlée."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import urllib.parse

from fastapi import APIRouter, Form, HTTPException, Request
from starlette.background import BackgroundTask
from starlette.concurrency import iterate_in_threadpool
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from adapters.map_fetch import MapUnreachable
from api.routes.common import (
    _csrf,
    _current,
    _nav_context,
    _redirect_target,
    _require_csrf,
    accessible_servers,
    flash_error,
    is_main_server,
    templates,
)
from api.server_scope import service_of
from config import APP_VERSION, build_rcon_secret
from domain.errors import DomainError, InvalidGameValue, PermissionDenied
from domain.model import TICK_BUDGET_MS, Permission

router = APIRouter()


def _humanize_uptime(started_at) -> str | None:
    """« 3 j 14 h », « 5 h 12 min », « 8 min » — deux unités max, lisible."""
    if started_at is None:
        return None
    seconds = (datetime.now(timezone.utc) - started_at).total_seconds()
    if seconds < 0:
        return None
    minutes = int(seconds // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} j {hours} h" if hours else f"{days} j"
    if hours:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{mins} min" if mins else "moins d'une minute"


def _maintenance_view(request: Request, maintenance) -> dict | None:
    """Ce que l'accueil affiche d'une maintenance en cours : depuis quand, par
    qui, pour quoi, et la réouverture (heure, délai restant). None hors
    maintenance, pendant une restauration, ou sans session connue."""
    session = getattr(maintenance, "session", None) if maintenance else None
    if session is None:
        return None
    now = datetime.now(timezone.utc)
    by = session.requested_by
    by_label = ("maintenance programmée" if by == "maintenance"
                else request.app.state.display_names.get(by) or by)
    view = {"since": session.engaged_at.astimezone().strftime("%H:%M"),
            "message": session.message, "by": by_label,
            "reopen": "", "reopen_in": "", "reopen_value": ""}
    if session.reopen_at is not None:
        local = session.reopen_at.astimezone()
        today = now.astimezone().date()
        view["reopen"] = (f"{local:%H:%M}" if local.date() == today
                          else f"demain {local:%H:%M}")
        view["reopen_value"] = f"{local:%H:%M}"
        left = (session.reopen_at - now).total_seconds()
        if left > 0:
            hours, mins = divmod(int(left // 60), 60)
            view["reopen_in"] = (f"dans {hours} h {mins:02d}" if hours
                                 else f"dans {mins} min" if mins else "dans moins d'une minute")
    return view


def _minutes_until(hhmm: str) -> float:
    """Minutes d'ici la prochaine occurrence de HH:MM (heure locale ; demain si
    l'heure est déjà passée). Lève ValueError si le format est invalide."""
    hour, minute = (int(part) for part in hhmm.split(":"))
    local_now = datetime.now().astimezone()
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local_now:
        target += timedelta(days=1)
    return (target - local_now).total_seconds() / 60.0


def _game_state(status, maintenance=None) -> str | None:
    """Pastille honnête (retour Jeremy 18/07) : un conteneur allumé ne veut
    pas dire un jeu joignable. < 5 min d'uptime = démarrage en cours ;
    au-delà, le jeu est réellement injoignable (RCON muet). Une fermeture
    VOULUE (maintenance, restauration) prime : ce n'est pas une panne, et
    l'accueil ne doit plus l'afficher comme telle (revue UX du 03/11/2026)."""
    if maintenance is not None and getattr(maintenance, "active", False):
        return "restoring" if maintenance.restoring else "maintenance"
    if status is None or not status.container.running or status.players_available:
        return None
    started = status.container.started_at
    if started is not None and (datetime.now(timezone.utc) - started).total_seconds() < 300:
        return "starting"
    return "unreachable"

def _status_context(request: Request, user) -> dict:
    svc = service_of(request)
    try:
        status = svc.get_status(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError:
        # Conteneur/proxy injoignable (ex. installation pas terminée) : la
        # page doit VIVRE et le dire, pas renvoyer une erreur 500 brute.
        status = None
    # 300 = plafond : l'adapter coupe au dernier démarrage du serveur s'il est plus proche.
    logs = svc.recent_logs(user, 300) if user.can(Permission.LOGS_VIEW) else []
    try:
        metrics = svc.metrics_snapshot(user)
    except DomainError:
        metrics = None  # Prometheus injoignable -> panneau « indisponible »
    can_restart = user.can(Permission.RESTART)
    uptime = None
    if status is not None and status.container.running:
        uptime = _humanize_uptime(status.container.started_at)
    try:
        server_address = svc.server_address(user)
    except DomainError:
        server_address = ""
    try:
        maintenance = svc.maintenance_status(user)
    except DomainError:
        maintenance = None  # jamais de 500 : le bandeau disparaît, c'est tout
    return {
        "server_address": server_address,
        "maintenance": maintenance,
        "maintenance_view": _maintenance_view(request, maintenance),
        "can_maintenance": user.can(Permission.MAINTENANCE) and is_main_server(request),
        "metrics": metrics,
        "status": status,
        "game_state": _game_state(status, maintenance),
        "uptime": uptime,
        "logs": logs,
        "csrf_token": _csrf(request),
        "can_restart": can_restart,
        "can_start": user.can(Permission.START),
        "can_stop": user.can(Permission.STOP),
        "can_kick": user.can(Permission.KICK),
        "can_logs": user.can(Permission.LOGS_VIEW),
        "can_console": user.can(Permission.RCON_RAW),
    }


def _rcon_context(request: Request, user) -> dict:
    return {
        "can_logs": user.can(Permission.LOGS_VIEW),
        "can_console": user.can(Permission.RCON_RAW),
        "last_command": request.session.pop("rcon_command", None),
        "last_output": request.session.pop("rcon_output", None),
        "last_error": request.session.pop("rcon_error", None),
        "csrf_token": _csrf(request),
    }


# --- status (page + fragment pour le polling) ---

@router.get("/", response_class=HTMLResponse)
def index(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.can(Permission.STATUS):
        # Compte sans accès au serveur principal : on l'ouvre sur le sien.
        servers = accessible_servers(request, user)
        if servers:
            return RedirectResponse(servers[0]["url"], status_code=303)
        return templates.TemplateResponse(
            request, "no_server.html", _nav_context(request, user, "status"))
    ctx = {
        **_nav_context(request, user, "status"),
        **_status_context(request, user),
        **_rcon_context(request, user),
    }
    # Carte mise à jour : page complète uniquement (le check interroge Mojang —
    # pas question de le mettre dans le fragment pollé toutes les 5 s).
    ctx["recurring_restart"] = (
        service_of(request).recurring_restart_status(user) if user.can(Permission.RESTART) else None
    )
    ctx["scheduled_maintenance"] = (
        service_of(request).list_scheduled_maintenance(user)
        if user.can(Permission.MAINTENANCE) else []
    )
    ctx["weekday_labels"] = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")
    ctx["show_infra"] = user.can(Permission.SERVER_MANAGE)
    ctx["show_runtime_health"] = ctx["show_infra"]
    ctx["dashboard_mode"] = (
        "operations"
        if any(
            user.can(permission)
            for permission in (
                Permission.RESTART,
                Permission.START,
                Permission.STOP,
                Permission.UPDATE,
                Permission.GAME_SETTINGS,
                Permission.RCON_RAW,
            )
        )
        else "overview"
    )
    ctx["infra"] = None
    if ctx["show_infra"]:
        try:
            infra = service_of(request).infra_status(user)
            ctx["infra"] = infra if len(infra) > 1 else None
        except DomainError:
            pass
    try:
        ctx["mod_count"] = len(service_of(request).mods_list(user))
    except DomainError:
        ctx["mod_count"] = None
    ctx["can_game"] = user.can(Permission.GAME_SETTINGS)
    from api.gamerule_help import GAMERULE_HELP
    ctx["rule_help"] = GAMERULE_HELP
    ctx["game"] = None
    if ctx["can_game"]:
        try:
            ctx["game"] = service_of(request).game_settings(user)
        except DomainError:
            ctx["game"] = None  # RCON injoignable -> carte « indisponible »
    ctx["can_update"] = user.can(Permission.UPDATE)
    ctx["update"] = None
    ctx["app_update"] = None
    if ctx["can_update"]:
        try:
            ctx["update"] = service_of(request).update_status(user)
        except DomainError:
            ctx["update"] = None
        try:
            status = service_of(request).app_update_status(user, APP_VERSION)
            ctx["app_update"] = status if (status.update_available and not status.snoozed) else None
        except DomainError:
            ctx["app_update"] = None
    return templates.TemplateResponse(request, "status.html", ctx)


@router.post("/actions/app-update")
def action_app_update(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).apply_app_update(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "La mise à jour de mc-admin n'a pas pu être lancée",
                    code="MAJ-01", details=str(exc))
        return RedirectResponse("/", status_code=303)
    return RedirectResponse("/updating", status_code=303)


@router.post("/actions/app-update/snooze")
def action_app_update_snooze(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).snooze_app_update(user)
        request.session["flash"] = "Rappel reporté à demain."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Impossible de reporter le rappel", code="MAJ-02", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.get("/updating")
def updating_page(request: Request):
    """Page d'attente pendant que l'updater recrée mc-admin : sonde /healthz
    et revient à l'accueil quand l'application répond de nouveau."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "updating.html",
                                      {"csrf_token": _csrf(request)})


# --- console RCON live (owner : RCON_RAW, aucune restriction supplémentaire —
# c'est l'échappatoire volontairement complète, cf. domain/services.py) ---

@router.get("/console", response_class=HTMLResponse)
def console_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service_of(request).can_access_console(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    ctx = _nav_context(request, user, "console")
    ctx["last_command"] = request.session.pop("rcon_command", None)
    ctx["last_output"] = request.session.pop("rcon_output", None)
    ctx["last_error"] = request.session.pop("rcon_error", None)
    return templates.TemplateResponse(request, "console.html", ctx)


@router.post("/actions/rcon")
def action_rcon(request: Request, command: str = Form(...), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    request.session["rcon_command"] = command
    try:
        request.session["rcon_output"] = service_of(request).run_rcon(user, command)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        request.session["rcon_error"] = str(exc)
    # Ancre : ne pas renvoyer l'utilisateur en haut de page alors que le
    # terminal (et le résultat de sa commande) est en bas.
    return RedirectResponse("/#terminal", status_code=303)


@router.get("/fragment/status", response_class=HTMLResponse)
def fragment_status(request: Request):
    user = _current(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Non authentifié")
    return templates.TemplateResponse(request, "partials/status_body.html", _status_context(request, user))


# --- actions (POST, protégées CSRF ; RBAC appliquée par le service) ---

@router.post("/actions/restart")
def action_restart(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).restart(user)
        request.session["flash"] = "Redémarrage demandé."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le redémarrage a échoué", code="SRV-01", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/schedule-restart")
def action_schedule_restart(
    request: Request,
    minutes: str = Form(""),
    seconds: str = Form(""),
    defer_if_players: str = Form(""),
    csrf_token: str = Form(...),
):
    """Délai en secondes (dialogue, défaut 30 s -> décompte in-game) ou en
    minutes (compat). <= 0 = redémarrage immédiat sans avertissement."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        minutes_value = float(minutes) if minutes.strip() else float(seconds or "0") / 60.0
        if minutes_value <= 0:
            service_of(request).restart(user)
            request.session["flash"] = "Redémarrage demandé."
        else:
            service_of(request).schedule_restart(
                user, minutes_value, defer_if_players=bool(defer_if_players)
            )
            delay_txt = (
                f"{minutes_value:g} minute(s)" if minutes_value >= 1
                else f"{int(minutes_value * 60)} seconde(s)"
            )
            request.session["flash"] = f"Redémarrage programmé dans {delay_txt}."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, ValueError) as exc:
        flash_error(request, "La programmation du redémarrage a échoué", code="SRV-02", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/recurring-restart")
def action_recurring_restart(
    request: Request,
    time_hhmm: str = Form(""),
    lead_seconds: str = Form("300"),
    defer_if_players: str = Form(""),
    disable: str = Form(""),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        if disable:
            service_of(request).clear_recurring_restart(user)
            request.session["flash"] = "Redémarrage quotidien désactivé."
        else:
            service_of(request).set_recurring_restart(
                user, time_hhmm.strip(), int(lead_seconds),
                defer_if_players=bool(defer_if_players),
            )
            request.session["flash"] = f"Redémarrage quotidien activé : tous les jours à {time_hhmm.strip()}."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, ValueError) as exc:
        flash_error(request, "Le redémarrage quotidien n'a pas pu être réglé", code="SRV-03", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/cancel-restart")
def action_cancel_restart(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).cancel_scheduled_restart(user)
        request.session["flash"] = "Programmation de redémarrage annulée."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return RedirectResponse("/", status_code=303)


@router.post("/actions/start")
def action_start(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).start(user)
        request.session["flash"] = "Démarrage demandé."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le démarrage a échoué", code="SRV-04", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/stop")
def action_stop(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).stop(user)
        request.session["flash"] = "Arrêt demandé."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "L'arrêt a échoué", code="SRV-05", details=str(exc))
    return RedirectResponse("/", status_code=303)


# --- mode maintenance (owner : MAINTENANCE, garde-fous dans le service) ---

@router.post("/actions/maintenance")
def action_enter_maintenance(
    request: Request,
    message: str = Form(""),
    until: str = Form(""),
    grace_minutes: str = Form(""),
    at_time: str = Form(""),
    defer_if_players: str = Form(""),
    reopen_at: str = Form(""),
    csrf_token: str = Form(...),
):
    """Ferme le serveur derrière le portier. Trois modes de délai : vide/<=0 =
    tout de suite ; `grace_minutes` = dans X minutes ; `at_time` (HH:MM) = à
    heure fixe (aujourd'hui, ou demain si l'heure est passée). `reopen_at`
    (HH:MM, facultatif) = réouverture automatique ; vide = manuelle."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        if at_time.strip():
            grace = _minutes_until(at_time.strip())
        else:
            grace = float(grace_minutes) if grace_minutes.strip() else 0.0
        service_of(request).enter_maintenance(
            user, message=message, until=until, grace_minutes=grace,
            defer_if_players=bool(defer_if_players), reopen_hhmm=reopen_at,
        )
        reopen_txt = f" Réouverture automatique à {reopen_at.strip()}." if reopen_at.strip() else ""
        request.session["flash"] = (
            f"Fermeture pour maintenance dans {grace:g} minute(s).{reopen_txt}" if grace > 0
            else f"Le serveur est en maintenance.{reopen_txt}"
        )
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, ValueError) as exc:
        flash_error(request, "La mise en maintenance a échoué", code="SRV-06", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/scheduled-maintenance/add")
def action_scheduled_maintenance_add(
    request: Request,
    kind: str = Form("once"),
    time_hhmm: str = Form(""),
    date: str = Form(""),
    weekdays: list[str] = Form(default=[]),
    lead_seconds: str = Form("300"),
    message: str = Form(""),
    until: str = Form(""),
    defer_if_players: str = Form(""),
    reopen_hhmm: str = Form(""),
    csrf_token: str = Form(...),
):
    """Ajoute une maintenance programmée : date précise (kind=once) OU jours de
    semaine cochés (kind=weekly), avec une heure de réouverture facultative."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        days = tuple(int(w) for w in weekdays if w.strip().lstrip("-").isdigit())
        service_of(request).add_scheduled_maintenance(
            user, kind=kind.strip(), time_hhmm=time_hhmm.strip(),
            date=date.strip(), weekdays=days, lead_seconds=int(lead_seconds),
            message=message, until=until, defer_if_players=bool(defer_if_players),
            reopen_hhmm=reopen_hhmm,
        )
        request.session["flash"] = "Maintenance programmée ajoutée."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, ValueError) as exc:
        flash_error(request, "La maintenance programmée n'a pas pu être ajoutée",
                    code="SRV-07", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/scheduled-maintenance/remove")
def action_scheduled_maintenance_remove(
    request: Request,
    entry_id: str = Form(...),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).remove_scheduled_maintenance(user, entry_id.strip())
        request.session["flash"] = "Maintenance programmée retirée."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "La maintenance programmée n'a pas pu être retirée",
                    code="SRV-07", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/maintenance/cancel")
def action_cancel_maintenance(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).cancel_pending_maintenance(user)
        request.session["flash"] = "Fermeture annulée : le serveur reste ouvert."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "L'annulation a échoué", code="SRV-07", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/maintenance/reopen")
def action_maintenance_reopen(request: Request, reopen_at: str = Form(""),
                              csrf_token: str = Form(...)):
    """Change l'heure de réouverture d'une maintenance en cours (vide =
    réouverture manuelle)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).set_maintenance_reopen(user, reopen_at)
        request.session["flash"] = (
            f"Réouverture automatique à {reopen_at.strip()}." if reopen_at.strip()
            else "Réouverture manuelle : le serveur reste fermé jusqu'au bouton « Rouvrir »."
        )
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "L'heure de réouverture n'a pas pu être changée",
                    code="SRV-08", details=str(exc))
    return RedirectResponse("/", status_code=303)


@router.post("/actions/maintenance/end")
def action_exit_maintenance(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).exit_maintenance(user)
        request.session["flash"] = "Maintenance terminée : le serveur redémarre."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        # Cas le plus utile à expliquer : le portier tient encore l'adresse,
        # redémarrer maintenant échouerait sur un conflit d'IP.
        flash_error(request, "La réouverture a échoué", code="SRV-08", details=str(exc))
    return RedirectResponse("/", status_code=303)


# --- mise à jour contrôlée (owner : UPDATE, garde-fous dans le service) ---

@router.post("/actions/update")
def action_update(request: Request, csrf_token: str = Form(...), force: str = Form("")):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).apply_update(user, force=(force == "yes"))
        request.session["flash"] = "Mise à jour lancée : le serveur va être recréé dans quelques instants."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "La mise à jour a été refusée", code="SRV-06", details=str(exc))
    return RedirectResponse("/", status_code=303)



# --- réglages de jeu (barrière GAME_SETTINGS, appliquée par le service) ---

def _game_action(request: Request, csrf_token: str, apply, redirect_to: str = "/"):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        apply(service_of(request), user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le réglage de jeu n'a pas pu être appliqué", code="JEU-01", details=str(exc))
        return RedirectResponse(redirect_to, status_code=303)
    request.session["flash"] = "Réglage appliqué."
    return RedirectResponse(redirect_to, status_code=303)


@router.post("/actions/game/difficulty")
def action_game_difficulty(request: Request, level: str = Form(...), csrf_token: str = Form(...)):
    return _game_action(request, csrf_token, lambda svc, u: svc.set_difficulty(u, level))


@router.post("/actions/game/gamerule")
def action_game_gamerule(
    request: Request,
    name: str = Form(...),
    value: str = Form(...),
    redirect_to: str = Form("/"),
    csrf_token: str = Form(...),
):
    target = _redirect_target(redirect_to, "/")
    return _game_action(request, csrf_token,
                        lambda svc, u: svc.set_gamerule(u, name, value), target)


@router.get("/servers", response_class=HTMLResponse)
def servers_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    svc = service_of(request)
    registry = request.app.state.registry
    try:
        ctx = _nav_context(request, user, "servers")
        # Un serveur supplémentaire se teste à la demande : arrêté, ses tests
        # attendraient le réseau à chaque affichage de la page.
        checked = request.query_params.get("check", "")
        ctx["checked_id"] = checked if checked in registry.extra_ids() else ""
        ctx["extra_checks"] = (registry.service(checked).connection_checks(user)
                               if ctx["checked_id"] else [])
        ctx["extra_ids"] = registry.extra_ids()
        ctx["servers"] = svc.servers_list(user)
        ctx["checks"] = svc.connection_checks(user)
        ctx["detected"] = svc.discover_servers(user)
        ctx["active_container"] = svc.active_server_container(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return templates.TemplateResponse(request, "servers.html", ctx)


@router.post("/actions/servers/{server_id}/address")
def action_server_address(request: Request, server_id: str,
                          address: str = Form(""), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).set_server_address(user, server_id, address)
        request.session["flash"] = ("Adresse de connexion enregistrée — visible sur le tableau de bord."
                                    if address.strip() else "Adresse de connexion effacée.")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "L'adresse n'a pas pu être enregistrée", code="SRV-07", details=str(exc))
    return RedirectResponse("/servers", status_code=303)


@router.post("/actions/servers/{server_id}/rcon-password")
def action_server_rcon_password(request: Request, server_id: str,
                                rcon_password: str = Form(""), csrf_token: str = Form(...)):
    """Mot de passe RCON d'un serveur supplémentaire. Celui du principal reste
    dans l'environnement. Relu à chaque connexion : effet immédiat."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        if server_id not in request.app.state.registry.extra_ids():
            raise InvalidGameValue(f"serveur inconnu : {server_id}")
        _check_rcon_password(rcon_password)
        service_of(request).record_rcon_secret_change(user, server_id)
        build_rcon_secret(request.app.state.settings, server_id).set(rcon_password)
        request.session["flash"] = "Mot de passe RCON enregistré."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, OSError) as exc:
        flash_error(request, "Le mot de passe n'a pas pu être enregistré", code="SRV-10", details=str(exc))
    return RedirectResponse(f"/servers?check={urllib.parse.quote(server_id)}", status_code=303)


def _check_rcon_password(value: str) -> None:
    # Le message ne cite jamais la valeur refusée.
    if not value or len(value) > 200 or not value.isprintable():
        raise InvalidGameValue("mot de passe vide, trop long ou avec des caractères interdits")


@router.get("/map")
def map_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    ctx = _nav_context(request, user, "map")
    if not ctx["map_url"] and not user.can(Permission.SERVER_MANAGE):
        # Pas de carte configurée : seul l'owner voit l'assistant.
        return RedirectResponse("/", status_code=303)
    svc = service_of(request)
    if user.can(Permission.SERVER_MANAGE):
        first = svc.own_server(user)
        ctx["map_server_id"] = first.id if first else ""
        ctx["map_suggested"] = (f"http://{first.rcon_host}:8100"
                                if first and first.rcon_host else "http://minecraft:8100")
        ctx["map_draft"] = request.query_params.get("draft", "")
        try:
            mods = svc.mods_list(user)
            ctx["map_mod_detected"] = next(
                (m.name or m.filename for m in mods
                 if any(k in (m.name or m.filename).lower() for k in ("bluemap", "dynmap", "squaremap"))),
                "")
        except DomainError:
            ctx["map_mod_detected"] = ""
    return templates.TemplateResponse(request, "map.html", ctx)


@router.get("/map/embed")
@router.get("/map/embed/{path:path}")
def map_embed(request: Request, path: str = ""):
    """Relais borné de la carte : le navigateur ne voit que l'origine de
    mc-admin (HTTPS partout, adresse d'origine jamais exposée — anti-SSRF
    et normalisation du chemin dans adapters/map_fetch)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        base = service_of(request).server_map_url(user)  # barrière STATUS
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not base:
        raise HTTPException(status_code=404, detail="aucune carte configurée")
    try:
        status, headers, chunks = request.app.state.map_open(
            base, path, request.url.query,
            if_none_match=request.headers.get("if-none-match", ""),
            if_modified_since=request.headers.get("if-modified-since", ""),
            accept_encoding=request.headers.get("accept-encoding", ""))
    except MapUnreachable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return relayed_map_response(status, headers, chunks)


def relayed_map_response(status: int, headers: dict[str, str], body) -> StreamingResponse:
    """Réponse du relais de carte, qui ferme la connexion vers la carte dès
    que le navigateur s'en va (testée avec un vrai serveur, cf.
    tests/test_map_relais_deconnexion.py).

    Quand le navigateur se déconnecte, le serveur web interrompt l'envoi sans
    fermer ce qu'il itérait : la connexion vers BlueMap restait ouverte,
    orpheline (constaté le 02/11/2026). Deux fermetures, l'une ou l'autre
    suffit : la clause `finally` du relais (l'interruption le traverse) et la
    tâche de fin de réponse, que Starlette exécute aussi après une
    déconnexion."""
    media_type = headers.pop("Content-Type", "application/octet-stream")
    close = getattr(body, "close", None) or (lambda: None)  # corps injecté sans close()

    async def relay():
        try:
            async for chunk in iterate_in_threadpool(body):
                yield chunk
        finally:
            close()

    return StreamingResponse(relay(), status_code=status, media_type=media_type,
                             headers=headers, background=BackgroundTask(close))


@router.post("/actions/map/test")
def action_map_test(request: Request, map_url: str = Form(""), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        ok, detail = service_of(request).test_map_url(user, map_url)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    request.session["flash"] = (f"Test réussi : {detail} — la carte peut être activée."
                                if ok else f"Test : {detail}")
    return RedirectResponse(f"/map?draft={urllib.parse.quote(map_url.strip())}", status_code=303)


@router.post("/actions/map")
def action_map_save(request: Request, server_id: str = Form(...),
                    map_url: str = Form(""), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).set_server_map_url(user, server_id, map_url)
        request.session["flash"] = ("Carte activée — visible par tous les comptes."
                                    if map_url.strip() else "Carte désactivée.")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "La carte n'a pas pu être enregistrée", code="SRV-09", details=str(exc))
    return RedirectResponse("/map", status_code=303)


@router.post("/actions/servers/add")
def action_server_add(
    request: Request,
    name: str = Form(...),
    container: str = Form(...),
    rcon_host: str = Form(...),
    rcon_port: str = Form("25575"),
    world_dir: str = Form("world"),
    rcon_password: str = Form(""),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        was_empty = not service_of(request).servers_list(user)
        if rcon_password:
            _check_rcon_password(rcon_password)
        entry = service_of(request).add_server(
            user, name, container, rcon_host, int(rcon_port), world_dir)
        if was_empty:
            request.session["flash"] = (
                f"« {entry.name} » enregistré — redémarrer mc-admin pour le prendre en compte."
            )
        else:
            request.app.state.users_store.forget_server(entry.id)
            if rcon_password:
                build_rcon_secret(request.app.state.settings, entry.id).set(rcon_password)
            if request.app.state.registry.register(entry):
                request.session["flash"] = f"« {entry.name} » ajouté."
            else:
                flash_error(request, "Serveur enregistré, mais sa configuration est inutilisable",
                            code="SRV-08", details="Voir le journal du conteneur mc-admin.")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (DomainError, ValueError, OSError) as exc:
        flash_error(request, "Le serveur n'a pas pu être ajouté", code="SRV-08", details=str(exc))
    return RedirectResponse("/servers", status_code=303)


@router.get("/mods", response_class=HTMLResponse)
def mods_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    ctx = _nav_context(request, user, "mods")
    try:
        ctx["mods"] = service_of(request).mods_list(user)
        ctx["mod_updates"], ctx["mods_checked_at"] = service_of(request).mod_updates(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    ctx["mods_total_bytes"] = sum(m.size_bytes for m in ctx["mods"])
    return templates.TemplateResponse(request, "mods.html", ctx)


@router.get("/game", response_class=HTMLResponse)
def game_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    ctx = _nav_context(request, user, "game")
    try:
        difficulty, gamerules = service_of(request).full_game_settings(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError:
        difficulty, gamerules = None, None
    from api.gamerule_help import GAMERULE_HELP
    ctx["difficulty"] = difficulty
    ctx["gamerules"] = gamerules
    ctx["rule_help"] = GAMERULE_HELP
    return templates.TemplateResponse(request, "game.html", ctx)


@router.get("/fragments/vitals", response_class=HTMLResponse)
def vitals_fragment(request: Request):
    """Signes vitaux pollés par le tableau de bord (UI-3) : pastille + uptime
    + Infrastructure. Léger et sans état — mêmes sources que la page."""
    user = _current(request)
    if user is None:
        raise HTTPException(status_code=401)
    svc = service_of(request)
    try:
        status = svc.get_status(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError:
        status = None
    uptime = None
    if status is not None and status.container.running:
        uptime = _humanize_uptime(status.container.started_at)
    show_infra = user.can(Permission.SERVER_MANAGE)
    infra = None
    if show_infra:
        try:
            infra = svc.infra_status(user)
            infra = infra if len(infra) > 1 else None
        except DomainError:
            pass
    # Version du jeu : elle DISPARAÎT pendant un redémarrage (mc-monitor n'a
    # plus de mesure) et ne revenait qu'au rechargement manuel de la page
    # (constaté par Jeremy le 31/07). Le check est mis en cache 60 s côté
    # adapter : le poller ne martèle donc ni Prometheus ni Mojang.
    update = None
    if user.can(Permission.UPDATE):
        try:
            update = svc.update_status(user)
        except DomainError:
            update = None
    try:
        maintenance = svc.maintenance_status(user)
    except DomainError:
        maintenance = None
    return templates.TemplateResponse(
        request, "partials/vitals.html",
        {
            "status": status,
            "game_state": _game_state(status, maintenance),
            "uptime": uptime,
            "infra": infra,
            "show_runtime_health": show_infra,
            "update": update,
            "can_update": user.can(Permission.UPDATE),
        },
    )


@router.get("/watch", response_class=HTMLResponse)
def watch_page(request: Request):
    """Surveillance : ce qui est surveillé, et ce qui est tombé (23/08/2026).

    Les deux répondaient à la même question depuis deux pages. ATTENTION aux
    barrières, qui diffèrent : l'ÉTAT des compagnons et l'historique des
    incidents sont ouverts à quiconque a STATUS, tandis que CHOISIR ce qui est
    surveillé exige SERVER_MANAGE. La page s'ouvre donc à tous, mais la
    configuration n'est ni affichée ni exploitable sans le droit — le service
    refuserait de toute façon."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    svc = service_of(request)
    ctx = _nav_context(request, user, "watch")
    try:
        states = {st.name: st for st in svc.infra_status(user)}
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    ctx["server_state"] = next(iter(states.values()), None)

    # Configuration : seulement pour qui peut la modifier.
    ctx["can_manage_watch"] = user.can(Permission.SERVER_MANAGE)
    ctx["watched"], ctx["candidates"] = [], []
    if ctx["can_manage_watch"]:
        try:
            ctx["watched"] = [(nom, states.get(nom))
                              for nom in svc.watched_containers(user)]
            ctx["candidates"] = svc.watch_candidates(user)
        except (PermissionDenied, DomainError):
            pass
    else:
        # Sans le droit de configurer, on montre quand même l'état de ce qui
        # tourne : c'est déjà public (carte « Infrastructure » de l'accueil).
        ctx["watched"] = [(nom, etat) for nom, etat in states.items()]

    ctx.update(_incidents_context(request, user))
    return templates.TemplateResponse(request, "watch.html", ctx)


@router.post("/actions/watch/add")
def action_watch_add(request: Request, name: str = Form(...), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).watch_container(user, name)
        request.session["flash"] = f"« {name} » est maintenant surveillé (effectif sous ~30 s)."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le compagnon n'a pas pu être surveillé", code="SUR-01", details=str(exc))
    return RedirectResponse("/watch", status_code=303)


@router.post("/actions/watch/remove")
def action_watch_remove(request: Request, name: str = Form(...), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).unwatch_container(user, name)
        request.session["flash"] = f"« {name} » n'est plus surveillé."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "La surveillance n'a pas pu être retirée", code="SUR-02", details=str(exc))
    return RedirectResponse("/watch", status_code=303)


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        channels = service_of(request).notification_channels(user)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    ctx = _nav_context(request, user, "notifications")
    ctx["channels"] = channels
    from domain.services import NOTIFICATION_CHANNEL_TYPES
    ctx["channel_types"] = list(NOTIFICATION_CHANNEL_TYPES)
    ctx["event_labels"] = EVENT_LABELS
    return templates.TemplateResponse(request, "notifications.html", ctx)


# Libellés FR des filtres d'événements (ordre d'affichage sur les cartes).
EVENT_LABELS: list[tuple[str, str]] = [
    ("player", "Joueurs (arrivées/départs)"),
    ("new_player", "Nouveau joueur (première connexion)"),
    ("moderation", "Modération (kick, ban, op)"),
    ("backup", "Sauvegardes réussies"),
    ("restart", "Redémarrages effectués"),
    ("update", "Mises à jour du serveur de jeu"),
    ("app_update", "Mises à jour de mc-admin (l'application)"),
    ("health", "Pannes de conteneurs"),
    ("performance", "Lag serveur (MSPT soutenu au-dessus du seuil réglé)"),
    ("disk", "Espace disque bas (volume des sauvegardes)"),
    ("restore", "Restaurations"),
]


async def _events_from_request(request: Request) -> dict:
    """Les 8 interrupteurs depuis le formulaire (checkbox absente = False)."""
    from domain.services import EVENT_KEYS
    form = await request.form()
    return {key: bool(form.get(key)) for key in EVENT_KEYS}


def _send_channel_test(svc, user, channel: dict) -> str:
    """Envoie le message de test sur UN canal et renvoie le flash honnête."""
    from adapters.notifications import build_channel
    target = build_channel(channel["type"], channel["config"])
    if target is None:
        return f"Échec : canal « {channel['label']} » incomplet."
    try:
        target.notify("Test mc-admin", f"Canal « {channel['label']} » opérationnel 🎉", "info")
        svc.record_notification_test(user, channel["id"], ok=True)
        return f"Message de test envoyé sur « {channel['label']} » — vérifier qu'il est bien arrivé."
    except Exception as exc:  # noqa: BLE001 — l'échec du test EST l'information
        svc.record_notification_test(user, channel["id"], ok=False)
        return f"Échec du test « {channel['label']} » : {_explain_channel_error(exc)}"


def _explain_channel_error(exc: Exception) -> str:
    """Traduit les erreurs des API Discord/Telegram en correctif actionnable
    (vécu Jeremy 17/07 : « can't send messages to the bot » = chat_id qui
    pointe le bot lui-même)."""
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read()[:300].decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        if "can't send messages to the bot" in body:
            return ("le chat ID renseigné est celui du bot lui-même. Il faut l'identifiant "
                    "(un nombre) : envoyer /start au bot, puis récupérer l'ID via @userinfobot.")
        if "chat not found" in body:
            return ("chat ID introuvable : envoyer d'abord /start au bot (obligatoire pour "
                    "qu'il puisse écrire), puis vérifier l'ID via @userinfobot.")
        if exc.code in (401, 404):
            return "jeton ou webhook invalide (l'API répond " + str(exc.code) + ")."
        return f"HTTP {exc.code} — {body[:120]}"
    return str(exc)


@router.post("/actions/notify-channels")
async def action_channel_add(
    request: Request,
    type: str = Form(...),
    label: str = Form(""),
    webhook_url: str = Form(""),
    bot_token: str = Form(""),
    chat_id: str = Form(""),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    svc = service_of(request)
    try:
        channel_id = svc.add_notification_channel(
            user, type, label,
            {"webhook_url": webhook_url, "bot_token": bot_token, "chat_id": chat_id},
            await _events_from_request(request))
        channel = next(c for c in svc.notification_channels(user) if c["id"] == channel_id)
        # « Créer et tester » : le canal reçoit immédiatement son test.
        request.session["flash"] = f"Canal créé. {_send_channel_test(svc, user, channel)}"
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le canal de notification n'a pas pu être créé", code="NOT-01", details=str(exc))
    return RedirectResponse("/notifications", status_code=303)


@router.post("/actions/notify-channels/detect-chats")
def action_detect_chats(request: Request, bot_token: str = Form(""), csrf_token: str = Form(...)):
    """Assistant Telegram : liste les chats vus par le bot pour préremplir le
    chat ID. Le jeton vient du FORMULAIRE (pas encore stocké) et ne part
    jamais au journal."""
    user = _current(request)
    if user is None:
        raise HTTPException(status_code=401)
    _require_csrf(request, csrf_token)
    svc = service_of(request)
    try:
        svc.notification_channels(user)  # barrière RBAC (SERVER_MANAGE)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    from fastapi.responses import JSONResponse
    bot_token = bot_token.strip()
    if not bot_token:
        return JSONResponse({"error": "Renseigner d'abord le jeton du bot."})
    import urllib.error
    from adapters.notifications import telegram_detect_chats
    try:
        chats = telegram_detect_chats(bot_token)
    except urllib.error.HTTPError as exc:
        msg = ("jeton invalide (l'API répond 401)." if exc.code in (401, 404)
               else f"l'API Telegram répond {exc.code}.")
        return JSONResponse({"error": f"Échec : {msg}"})
    except Exception:  # noqa: BLE001 — réseau : message honnête, pas de 500
        return JSONResponse({"error": "Échec : Telegram injoignable depuis le serveur."})
    if not chats:
        return JSONResponse({"error": "Aucun chat vu par ce bot — envoyer /start au bot "
                                      "(ou l'ajouter au groupe), puis relancer la détection."})
    return JSONResponse({"chats": chats})


@router.post("/actions/notify-channels/{channel_id}/update")
async def action_channel_update(
    request: Request,
    channel_id: str,
    label: str = Form(""),
    webhook_url: str = Form(""),
    bot_token: str = Form(""),
    chat_id: str = Form(""),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).update_notification_channel(
            user, channel_id, label=label,
            config={"webhook_url": webhook_url, "bot_token": bot_token, "chat_id": chat_id},
            events=await _events_from_request(request))
        request.session["flash"] = "Canal mis à jour — effectif au prochain envoi."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le canal n'a pas pu être modifié", code="NOT-02", details=str(exc))
    return RedirectResponse("/notifications", status_code=303)


@router.post("/actions/notify-channels/{channel_id}/event")
def action_channel_event(request: Request, channel_id: str,
                         event: str = Form(...), value: str = Form(""),
                         csrf_token: str = Form(...)):
    """Bascule d'UN interrupteur directement sur la carte (switch inline)."""
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    from domain.services import EVENT_KEYS
    svc = service_of(request)
    try:
        channel = next((c for c in svc.notification_channels(user) if c["id"] == channel_id), None)
        if channel is None or event not in EVENT_KEYS:
            request.session["flash"] = "Échec : canal ou événement inconnu."
        else:
            events = dict(channel["events"])
            events[event] = bool(value)
            svc.update_notification_channel(user, channel_id, events=events)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le filtre d'événement n'a pas pu être basculé", code="NOT-03", details=str(exc))
    return RedirectResponse("/notifications", status_code=303)


@router.post("/actions/notify-channels/{channel_id}/toggle")
def action_channel_toggle(request: Request, channel_id: str,
                          enabled: str = Form(""), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).update_notification_channel(
            user, channel_id, enabled=bool(enabled))
        request.session["flash"] = ("Canal réactivé." if enabled else "Canal suspendu.")
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le canal n'a pas pu être suspendu ou repris", code="NOT-04", details=str(exc))
    return RedirectResponse("/notifications", status_code=303)


@router.post("/actions/notify-channels/{channel_id}/delete")
def action_channel_delete(request: Request, channel_id: str, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).remove_notification_channel(user, channel_id)
        request.session["flash"] = "Canal supprimé."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le canal n'a pas pu être supprimé", code="NOT-05", details=str(exc))
    return RedirectResponse("/notifications", status_code=303)


@router.post("/actions/notify-channels/{channel_id}/test")
def action_channel_test(request: Request, channel_id: str, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    svc = service_of(request)
    try:
        channel = next((c for c in svc.notification_channels(user) if c["id"] == channel_id), None)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    request.session["flash"] = (_send_channel_test(svc, user, channel)
                                if channel else f"Échec : canal inconnu « {channel_id} ».")
    return RedirectResponse("/notifications", status_code=303)


@router.get("/performance", response_class=HTMLResponse)
def performance_page(request: Request):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    ctx = _nav_context(request, user, "performance")
    range_key = request.query_params.get("range", "24h")
    hours = _PERF_RANGES.get(range_key, 24)
    if hours == 24:
        range_key = "24h"  # clé inconnue re-normalisée (le service borne aussi)
    try:
        perf = service_of(request).performance_snapshot(user, hours)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError:
        perf = None  # Prometheus injoignable -> page « indisponible »
    ctx["perf"] = perf
    thresholds = service_of(request).alert_thresholds(user)
    ctx["alert_thresholds"] = thresholds
    # Le graphe passe TOUJOURS par mspt_range (une seule source pour la
    # courbe, MSPT + joueurs sur le même axe) ; les tuiles restent sur le
    # snapshot instantané. `?start=&end=` ancre la fenêtre dans le passé —
    # ce sont les liens des incidents, utilisables SANS JavaScript ; le
    # script les intercepte seulement pour éviter le rechargement.
    fenetre_libre = False
    try:
        demande_debut = float(request.query_params["start"])
        demande_fin = float(request.query_params["end"])
        fenetre_libre = True
    except (KeyError, ValueError):
        maintenant = datetime.now().astimezone().timestamp()
        demande_debut, demande_fin = maintenant - hours * 3600, maintenant
    ctx["mspt_chart"] = None
    if perf is not None:
        try:
            serie = service_of(request).mspt_range(user, demande_debut, demande_fin)
            events = service_of(request).performance_events(
                user, datetime.fromtimestamp(serie.start, timezone.utc))
            ctx["mspt_chart"] = _mspt_chart(
                serie.points, (serie.end - serie.start) / 3600.0, events=events,
                threshold_ms=thresholds.mspt_threshold_ms,
                fin=datetime.fromtimestamp(serie.end).astimezone(),
                players=serie.players,
            )
        except DomainError:
            pass  # tuiles affichées, courbe absente — dégradation partielle
    ctx["perf_range"] = "" if fenetre_libre else range_key
    ctx["perf_ranges"] = _PERF_RANGE_CHOICES
    # Ralentissements persistés par PerfWatcher : LA destination du
    # défilement. Chaque entrée porte une fenêtre prête à ancrer le graphe
    # (l'épisode, plus une marge égale de part et d'autre).
    ralentissements = []
    for incident, _actions in service_of(request).incidents(user):
        if incident.kind != "performance":
            continue
        debut_i = incident.started_at.timestamp()
        fin_i = (incident.ended_at or datetime.now(timezone.utc)).timestamp()
        marge = max(fin_i - debut_i, 900.0)
        ralentissements.append({
            "quand": incident.started_at.astimezone().strftime("%d/%m %H:%M"),
            "duree": _duree_incident(debut_i, fin_i, incident.ended_at is None),
            "en_cours": incident.ended_at is None,
            "debut": f"{debut_i - marge:.0f}",
            "fin": f"{fin_i + marge:.0f}",
        })
        if len(ralentissements) >= 8:
            break
    ctx["ralentissements"] = ralentissements
    ctx["can_spark"] = user.can(Permission.RCON_RAW)
    ctx["can_manage_alerts"] = user.can(Permission.SERVER_MANAGE)
    ctx["spark_profiles"] = (service_of(request).spark_profiles(user)
                             if ctx["can_spark"] else [])
    ctx["profiling_seconds"] = request.query_params.get("profiling", "")
    return templates.TemplateResponse(request, "performance.html", ctx)


@router.get("/fragments/mspt.json")
def mspt_fragment(request: Request):
    """Graphe MSPT sur une fenêtre arbitraire — ce que le composant de
    défilement recharge en arrière-plan.

    Le navigateur n'envoie que des BORNES : jamais de requête, jamais de pas
    d'échantillonnage (§7 — le PromQL ne vient jamais de l'UI, et la
    résolution reste choisie par l'adapter). Le service RAMÈNE toute borne
    aberrante dans le possible et renvoie la fenêtre réellement servie ; on
    la répercute ici pour que le composant sache où il a atterri quand il
    bute sur la rétention."""
    user = _current(request)
    if user is None:
        raise HTTPException(status_code=401)
    svc = service_of(request)
    maintenant = datetime.now().astimezone().timestamp()
    try:
        demande_debut = float(request.query_params.get("start", ""))
        demande_fin = float(request.query_params.get("end", ""))
    except ValueError:
        demande_debut, demande_fin = maintenant - 24 * 3600, maintenant
    try:
        serie = svc.mspt_range(user, demande_debut, demande_fin)
        seuils = svc.alert_thresholds(user)
        events = svc.performance_events(
            user, datetime.fromtimestamp(serie.start, timezone.utc))
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError:
        # Prometheus injoignable : le graphe le DIT au lieu de figer la
        # dernière image, qui passerait pour une mesure fraîche.
        return JSONResponse({"indisponible": True})
    chart = _mspt_chart(
        serie.points, (serie.end - serie.start) / 3600.0, events=events,
        threshold_ms=seuils.mspt_threshold_ms,
        fin=datetime.fromtimestamp(serie.end).astimezone(),
        players=serie.players,
    )
    if chart is None:
        return JSONResponse({"vide": True, "debut": serie.start, "fin": serie.end})
    return JSONResponse(chart)


_INCIDENT_KIND_LABELS = {
    "availability": "Indisponibilité",
    "performance": "Ralentissement",
    "disk": "Espace disque",
}
_ACTION_LABELS = {
    "restart": "Redémarrage",
    "restore": "Restauration",
    "backup": "Sauvegarde",
    "update": "Mise à jour",
    "maintenance": "Maintenance",
}


def _format_incident_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    rem = minutes % 60
    if hours < 24:
        return f"{hours} h {rem:02d}" if rem else f"{hours} h"
    days = hours // 24
    return f"{days} j {hours % 24} h"


@router.get("/incidents", response_class=HTMLResponse)
def incidents_page(request: Request):
    # Les incidents ont rejoint la page Surveillance : ils répondaient à la
    # même question depuis deux endroits. Redirection conservée pour les liens
    # et les signets existants.
    return RedirectResponse("/watch#incidents", status_code=303)


def _incidents_context(request: Request, user) -> dict:
    """Historique des incidents, pour l'onglet de la page Surveillance."""
    ctx: dict = {}
    try:
        raw = service_of(request).incidents(user)
    except PermissionDenied:
        return {"incidents": [], "incidents_ouverts": 0}
    now = datetime.now(timezone.utc)
    rows = []
    for incident, actions in raw:
        end = incident.ended_at or now
        try:
            duration = (end - incident.started_at).total_seconds()
        except TypeError:
            duration = 0
        rows.append({
            "label": incident.label or incident.subject,
            "kind": _INCIDENT_KIND_LABELS.get(incident.kind, incident.kind),
            "kind_key": incident.kind,
            "started": incident.started_at.astimezone().strftime("%d/%m %H:%M"),
            "ongoing": incident.ended_at is None,
            "duration": _format_incident_duration(duration),
            "detail": incident.detail,
            "actions": [
                {"when": when.astimezone().strftime("%H:%M"),
                 "label": _ACTION_LABELS.get(kind, kind)}
                for when, kind in actions
            ],
        })
    ctx["incidents"] = rows
    ctx["incidents_ouverts"] = sum(1 for ligne in rows if ligne["ongoing"])
    return ctx


@router.post("/actions/performance/thresholds")
def action_set_alert_thresholds(
    request: Request,
    mspt_threshold_ms: float = Form(...),
    disk_min_free_gib: float = Form(...),
    mspt_sustained_minutes: float = Form(...),
    csrf_token: str = Form(...),
):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).set_alert_thresholds(
            user, mspt_threshold_ms, disk_min_free_gib, mspt_sustained_minutes)
        request.session["flash"] = "Seuils d'alerte mis à jour."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Les seuils n'ont pas pu être enregistrés", code="PRF-03", details=str(exc))
    return RedirectResponse("/performance", status_code=303)


@router.post("/actions/performance/profile")
def action_spark_start(request: Request, seconds: int = Form(30), csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).start_spark_profile(user, seconds)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le profil spark n'a pas pu démarrer", code="PRF-01", details=str(exc))
        return RedirectResponse("/performance", status_code=303)
    # ?profiling=N : la page arme le compte à rebours puis déclenche le stop.
    return RedirectResponse(f"/performance?profiling={seconds}", status_code=303)


@router.post("/actions/performance/profile/stop")
def action_spark_stop(request: Request, csrf_token: str = Form(...)):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    _require_csrf(request, csrf_token)
    try:
        service_of(request).stop_spark_profile(user)
        request.session["flash"] = "Profil sauvegardé — le télécharger, puis le déposer sur spark.lucko.me."
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        flash_error(request, "Le profil spark n'a pas pu être arrêté", code="PRF-02", details=str(exc))
    return RedirectResponse("/performance", status_code=303)


@router.get("/performance/spark/{filename}/download")
def spark_download(request: Request, filename: str):
    user = _current(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    try:
        path = service_of(request).spark_profile_path(user, filename)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except DomainError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    from fastapi.responses import FileResponse
    return FileResponse(path, filename=filename, media_type="application/octet-stream")


_WORLD_LABELS = {"overworld": "Surface", "the_nether": "Nether", "the_end": "End"}


# Plages du graphe MSPT (clé URL -> heures) et libellés partagés route/template.
_PERF_RANGES = {"24h": 24, "3j": 72, "7j": 168}
_PERF_RANGE_CHOICES = (("24h", "24 h"), ("3j", "3 jours"), ("7j", "7 jours"))
# Graduations et libellé de fenêtre sont désormais DÉDUITS de la largeur
# et du pas réels (_format_graduation / _libelle_duree) : en navigation
# libre, la plage n'est plus l'une des trois valeurs figées.


_PERF_EVENT_LABELS = {"backup": "Sauvegarde", "restart": "Redémarrage", "update": "Mise à jour"}


def _duree_incident(debut: float, fin: float, en_cours: bool) -> str:
    """« 12 min », « 1 h 05 » — durée d'un ralentissement, pour sa ligne."""
    minutes = max(int(round((fin - debut) / 60)), 1)
    if minutes < 60:
        texte = f"{minutes} min"
    else:
        texte = f"{minutes // 60} h {minutes % 60:02d}" if minutes % 60 else f"{minutes // 60} h"
    return texte + (" — en cours" if en_cours else "")


def pct_budget(valeur_ms) -> str:
    """« 38 % » du budget d'un tick (50 ms, constante du jeu). En dessous de
    1 %, « <1 % » : un zéro laisserait croire à une absence de mesure."""
    if valeur_ms is None:
        return "–"
    pct = valeur_ms / TICK_BUDGET_MS * 100.0
    if 0 < pct < 1:
        return "<1 %"
    return f"{pct:.0f} %"


templates.env.globals["pct_budget"] = pct_budget


def _format_graduation(largeur_s: float) -> str:
    """Format des graduations selon la LARGEUR de fenêtre, plus selon une
    plage figée : en navigation libre la largeur est quelconque, et une
    fenêtre de 30 jours graduée en « 14:00 » ne dirait pas de quel jour."""
    if largeur_s <= 36 * 3600:
        return "%H:%M"
    if largeur_s <= 6 * 24 * 3600:
        return "%d/%m %Hh"
    return "%d/%m"


def _libelle_duree(secondes: float) -> str:
    """« 15 min », « 1 h », « 2 j » — pour annoncer la fenêtre du
    max_over_time, qui suit désormais le zoom au lieu d'être figée."""
    if secondes < 3600:
        return f"{int(round(secondes / 60))} min"
    if secondes < 86400:
        heures = secondes / 3600
        return f"{heures:.0f} h" if abs(heures - round(heures)) < 0.05 else f"{heures:.1f} h"
    return f"{secondes / 86400:.0f} j"


def _mspt_chart(history, hours=24, width=600.0, height=140.0, pad=6.0, events=(),
                threshold_ms=50.0, fin=None, players=()):
    """Points SVG du graphe MSPT + ordonnée du seuil réglable (échelle
    commune — backlog fiabilité n° 4). Contrairement aux sparklines (échelle
    min-max), l'échelle inclut TOUJOURS 0 et le seuil : une ligne plate à
    2 ms doit se voir loin du danger. Les repères horaires sont rendus SOUS
    le svg (preserveAspectRatio=none déformerait du texte embarqué).

    `events` (sauvegardes/redémarrages/màj, cf. performance_events) sont
    replacés sur le MÊME axe temporel que les points (`now` calculé une
    seule fois, ci-dessous) — sans ça, une petite dérive entre l'instant du
    scan d'audit et celui du rendu déplacerait le marqueur du mauvais côté
    d'un pic MSPT.

    `history` est une suite de couples (instant, valeur). Les points sont
    placés à leur INSTANT RÉEL, pas à leur rang : Prometheus n'émet rien
    quand il n'a pas mesuré, et un placement par rang contractait les trous
    à zéro pixel en décalant tout leur passé (12 h d'erreur sur le trou du
    31/07/2026). Un trou coupe la courbe au lieu d'être enjambé par un
    trait droit qui ferait croire à des mesures inexistantes."""
    if not history or len(history) < 2:
        return None
    valeurs = [v for _, v in history]
    top = max(max(valeurs), threshold_ms * 1.1)
    span = width - 2 * pad

    def y(value):
        return round(height - pad - (value / top) * (height - 2 * pad), 1)

    # `fin` absent = fenêtre ancrée sur maintenant (comportement d'origine).
    # Fournie, elle ancre la fenêtre dans le PASSÉ : c'est tout le défilement.
    now = fin if fin is not None else datetime.now().astimezone()
    since = now - timedelta(hours=hours)
    debut, duree = since.timestamp(), hours * 3600.0

    def x(at):
        return round(pad + min(max((at - debut) / duree, 0.0), 1.0) * span, 1)

    fmt = _format_graduation(duree)
    ticks = [(now - timedelta(hours=hours * (1.0 - f))).strftime(fmt)
             for f in (0.0, 0.25, 0.5, 0.75, 1.0)]

    # Pas nominal déduit des données (médiane des écarts) plutôt que supposé :
    # l'adaptateur choisit le pas selon la plage, la vue n'a pas à le savoir.
    ecarts = sorted(b - a for (a, _), (b, _) in zip(history, history[1:]))
    pas = ecarts[len(ecarts) // 2] if ecarts else 0.0
    coupure = pas * 2 if pas > 0 else float("inf")

    segments, courant, precedent = [], [], None
    for at, valeur in history:
        if precedent is not None and at - precedent > coupure:
            if len(courant) >= 2:
                segments.append(" ".join(courant))
            courant = []
        courant.append(f"{x(at)},{y(valeur)}")
        precedent = at
    if len(courant) >= 2:
        segments.append(" ".join(courant))
    if not segments:
        return None  # que des points isolés : aucune courbe honnête à tracer

    # Courbe joueurs : SON échelle à elle (0 -> pic de la fenêtre, plancher 2
    # pour qu'un joueur seul ne remplisse pas la hauteur), mêmes coupures aux
    # trous que le MSPT. Elle répond au « pourquoi » que le MSPT seul n'a
    # pas : qui était là quand ça a ramé.
    joueurs_segments: list[str] = []
    joueurs_max = 0
    if players:
        # ceil, pas int() : tronquer enverrait un pic à 2,5 joueurs (moyenne
        # d'une fenêtre max_over_time) au-dessus du viewBox, hors du graphe,
        # avec une légende « échelle 0–2 » mensongère (revue du 25/08).
        joueurs_max = max(math.ceil(max(v for _, v in players)), 2)

        def y_joueurs(value):
            return round(height - pad - (value / joueurs_max) * (height - 2 * pad), 1)

        ecarts_j = sorted(b - a for (a, _), (b, _) in zip(players, players[1:]))
        pas_j = ecarts_j[len(ecarts_j) // 2] if ecarts_j else 0.0
        coupure_j = pas_j * 2 if pas_j > 0 else float("inf")
        courant_j, precedent_j = [], None
        for at, valeur in players:
            if precedent_j is not None and at - precedent_j > coupure_j:
                if len(courant_j) >= 2:
                    joueurs_segments.append(" ".join(courant_j))
                courant_j = []
            courant_j.append(f"{x(at)},{y_joueurs(valeur)}")
            precedent_j = at
        if len(courant_j) >= 2:
            joueurs_segments.append(" ".join(courant_j))

    markers = []
    for timestamp, kind in events:
        at = timestamp.astimezone()
        if at < since or at > now:
            continue
        frac = (at - since).total_seconds() / (hours * 3600)
        markers.append({
            "x": round(pad + frac * span, 1),
            "kind": kind,
            "label": _PERF_EVENT_LABELS.get(kind, kind),
            "at": at.strftime("%d/%m %H:%M"),
        })

    return {
        "segments": segments,
        "trous": len(segments) - 1,
        "threshold_y": y(threshold_ms),
        "threshold_ms": threshold_ms,
        "max": round(max(valeurs), 1),
        "over": any(v > threshold_ms for v in valeurs),
        "ticks": ticks,
        "window": _libelle_duree(pas) if pas > 0 else "15 min",
        "markers": markers,
        "joueurs": joueurs_segments,
        "joueurs_max": joueurs_max,
        # Fenêtre RÉELLEMENT affichée : le composant de défilement en a besoin
        # pour savoir d'où il repart, et la page pour dire ce qu'elle montre.
        "debut": debut,
        "fin": since.timestamp() + duree,
    }


templates.env.globals["world_label"] = lambda w: _WORLD_LABELS.get(w, w)


@router.post("/actions/game/weather")
def action_game_weather(request: Request, kind: str = Form(...), csrf_token: str = Form(...)):
    return _game_action(request, csrf_token, lambda svc, u: svc.set_weather(u, kind))


@router.post("/actions/game/time")
def action_game_time(request: Request, moment: str = Form(...), csrf_token: str = Form(...)):
    return _game_action(request, csrf_token, lambda svc, u: svc.set_time(u, moment))
