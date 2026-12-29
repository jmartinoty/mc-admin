"""Mode maintenance : fermeture annoncée du serveur, portier en relais.

Le geste métier est « fermer le serveur SANS le rendre muet » : Minecraft est
arrêté (donc plus aucune charge, plus aucun monde ouvert) mais son endpoint
réseau reste tenu par le portier `mc-doorman`, qui répond aux joueurs à la
place du serveur (MOTD de maintenance dans la liste, refus de connexion
expliqué). Sans lui, le joueur ne lit qu'un « connexion refusée » brut.

Quatre garde-fous structurent ce module :

1. **L'état réel n'est jamais déduit.** « Sommes-nous en maintenance ? » se
   répond en interrogeant Docker (`DoormanPort.is_running()`), jamais une
   variable locale : mc-admin peut redémarrer pendant une maintenance, et un
   portier oublié en poste empêcherait le serveur de redémarrer.
2. **On ne redémarre JAMAIS le serveur avant que le portier ait rendu
   l'adresse.** Les deux se disputent la même IP statique (celle que le tunnel
   playit cible en dur, spike du 19/07/2026) : `DoormanPort.release()` attend
   la libération effective et lève sinon — on préfère refuser la réouverture
   plutôt que la voir échouer sur un conflit d'adresse.
3. **Un portier qui ne prend pas son poste ne rouvre pas le serveur tout
   seul.** Si l'arrêt réussit mais que le portier échoue, le serveur reste
   arrêté, l'échec est audité ET notifié : `exit_maintenance` est le chemin de
   reprise (il relève un portier absent sans broncher, puis redémarre).
4. **On n'arrête pas le serveur pour un portier qu'on sait inapte.** Le
   portier est un conteneur pré-créé qui fige son image et ses réseaux : après
   une mise à jour incomplète ou un réseau recréé, il ne tiendrait pas
   l'adresse. Le contrôle d'alignement des one-shots est donc consulté AVANT
   tout arrêt — à la demande, à l'armement d'une maintenance programmée, et
   de nouveau à l'échéance d'une fermeture différée (le portier a pu se
   périmer entre-temps). Un portier inapte = refus audité, serveur laissé
   ouvert. Un état invérifiable ne bloque pas : l'arrêt échouerait alors de
   lui-même, sans rien casser (seule la restauration, destructive, bloque
   sur l'invérifiable).

Permission dédiée `MAINTENANCE` plutôt que réemploi de `STOP` : `STOP` est un
arrêt sec et définitif, la maintenance est une fermeture annoncée, réversible
par un bouton — deux gestes de sensibilité différente, que l'audit doit
distinguer. Les notifications réutilisent en revanche l'événement `restart`
(même famille « disponibilité du serveur ») : pas de 11e interrupteur pour un
cas que les joueurs vivent exactement comme un redémarrage long.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date as Date, datetime, timedelta

from domain.errors import InvalidDuration, MaintenanceUnavailable, ServerUnavailable
from domain.model import MaintenanceSession, MaintenanceStatus, Permission, ScheduledMaintenance, User
from domain.services.base import _format_seconds, local_at

# Laissé à Minecraft pour sauvegarder ses mondes avant le SIGKILL. Le défaut
# docker (10 s) le tuait en pleine sauvegarde (spike 19/07/2026 : ~2 min
# observées sur le monde réel avant un arrêt propre).
MAINTENANCE_STOP_TIMEOUT_SECONDS = 120

_DEFAULT_MOTD_TITLE = "§e⚙ Maintenance en cours"
_DEFAULT_MESSAGE = "Le serveur est fermé pour maintenance."


def build_maintenance_messages(message: str, until: str = "") -> tuple[str, str]:
    """(MOTD 2 lignes pour la liste des serveurs, message de refus au login).

    Fonction PURE, testée à part : c'est le seul endroit où l'on décide ce que
    le joueur lit, et le portier n'a aucune logique de présentation.
    """
    body = " ".join((message or "").split())[:120]
    horizon = " ".join((until or "").split())[:40]
    # Le TITRE dit déjà « Maintenance en cours » : la 2e ligne ne le répète pas
    # (retour Jeremy 31/07 — « Maintenance en cours » suivi de « Le serveur est
    # fermé pour maintenance » était redondant). Elle ne porte que ce qui AJOUTE
    # de l'information : le message personnalisé et/ou le retour prévu.
    if body and horizon:
        second_line = f"{body} §7(retour prévu : {horizon})"
    elif body:
        second_line = body
    elif horizon:
        second_line = f"§7retour prévu : {horizon}"
    else:
        second_line = ""
    if not second_line:
        motd = _DEFAULT_MOTD_TITLE
    else:
        # Pas de §f devant une ligne qui porte déjà sa couleur (évite « §f§7 »).
        prefix = "" if second_line.startswith("§") else "§f"
        motd = f"{_DEFAULT_MOTD_TITLE}\n{prefix}{second_line}"
    # Refus au login : le joueur n'a PAS le titre sous les yeux, il faut donc
    # une phrase complète -> le message par défaut reprend sa place ici.
    kick_body = body or _DEFAULT_MESSAGE
    kick = kick_body if not horizon else f"{kick_body}\n\nRetour prévu : {horizon}"
    return motd, kick


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def next_reopen(after: datetime, hhmm: str) -> datetime:
    """Prochaine occurrence LOCALE de `hhmm` strictement après `after` : une
    fermeture à 23:00 avec réouverture « 01:00 » rouvre le lendemain. Fonction
    pure, testée à part (le fuseau est celui de l'hôte, comme les autres
    heures saisies dans l'interface)."""
    day = after.astimezone().date()
    candidate = local_at(day, hhmm)
    if candidate <= after:
        candidate = local_at(day + timedelta(days=1), hhmm)
    return candidate


def reopen_label(close_at: datetime, reopen_at: datetime) -> str:
    """« 14:30 », ou « demain 14:30 » si la réouverture tombe le lendemain de
    la fermeture — c'est le « retour prévu » que lisent les joueurs."""
    local_reopen = reopen_at.astimezone()
    if local_reopen.date() != close_at.astimezone().date():
        return f"demain {local_reopen:%H:%M}"
    return f"{local_reopen:%H:%M}"


def _unfit_message(issues: list[str]) -> str:
    return ("le portier de maintenance ne peut pas prendre le relais, le serveur "
            "reste ouvert — " + " ; ".join(issues))


class MaintenanceMixin:
    # ---- lecture ----

    def maintenance_status(self, user: User) -> MaintenanceStatus:
        """Barrière STATUS : tout le monde a le droit de savoir que le serveur
        est fermé (le bandeau s'affiche pour tous). Non auditée en succès —
        elle est appelée à chaque poll du tableau de bord."""
        self._authorize(user, Permission.STATUS)
        if self._doorman is None:
            return MaintenanceStatus(active=False)
        try:
            active = self._doorman.is_running()
        except Exception:  # noqa: BLE001 — lecture : dégradation propre, jamais de 500
            active = False
        pending = (
            self._pending_maintenance.status()
            if self._pending_maintenance is not None
            else None
        )
        restoring = active and self._restoring()
        session = None
        if active and not restoring and self._maintenance_session is not None:
            try:
                session = self._maintenance_session.get()
            except Exception:  # noqa: BLE001 — affichage : sans détail plutôt qu'en erreur
                session = None
        return MaintenanceStatus(
            active=active,
            pending=pending,
            motd=pending.motd if pending is not None else "",
            restoring=restoring,
            session=session,
        )

    def _restoring(self) -> bool:
        """Une restauration est-elle en attente ou en cours ? Restauration et
        maintenance s'excluent : la restauration arrête et redémarre elle-même
        le serveur, et depuis la V7b c'est SON portier qui tient l'adresse
        pendant ce temps — un « Rouvrir » démarrerait Minecraft sur un monde à
        moitié remplacé (revue du 02/11/2026). État illisible = prudence."""
        in_progress = getattr(self, "_restore_in_progress", None)
        if in_progress is None:
            return False
        try:
            return bool(in_progress())
        except Exception:  # noqa: BLE001
            return True

    # ---- fermeture ----

    def _doorman_unfit_issues(self) -> list[str]:
        """Problèmes CONNUS du portier (image périmée, réseau disparu, conteneur
        absent) — garde-fou n° 4. L'invérifiable n'en est pas un."""
        integrity = getattr(self, "_worker_integrity", None)
        if integrity is None:
            return []
        try:
            return integrity.issues("maintenance")
        except Exception:  # noqa: BLE001 — contrôle illisible = invérifiable
            return []

    def _check_reopen_hhmm(self, reopen_hhmm: str) -> str:
        """Heure de réouverture saisie : vide (manuelle) ou HH:MM valide, et
        seulement si la session peut être retenue au-delà d'un redémarrage."""
        reopen_hhmm = (reopen_hhmm or "").strip()
        if not reopen_hhmm:
            return ""
        if not _HHMM_RE.match(reopen_hhmm):
            raise InvalidDuration(f"heure de réouverture invalide : {reopen_hhmm!r} (attendu HH:MM)")
        if self._maintenance_session is None:
            raise MaintenanceUnavailable(
                "réouverture automatique indisponible sur cette installation"
            )
        return reopen_hhmm

    def enter_maintenance(
        self,
        user: User,
        *,
        message: str = "",
        until: str = "",
        grace_minutes: float = 0.0,
        defer_if_players: bool = False,
        reopen_hhmm: str = "",
    ) -> None:
        """Ferme le serveur, soit tout de suite, soit après un délai de grâce
        annoncé in-game (avertissements dégressifs par `tick_maintenance`).

        `defer_if_players` (uniquement avec un délai de grâce) : la fermeture
        est reportée tant que des joueurs sont connectés — le tick attend le
        serveur vide au lieu de les déconnecter à l'échéance.

        `reopen_hhmm` (« 14:30 ») : réouverture AUTOMATIQUE à cette heure, la
        prochaine après la fermeture ; c'est aussi le « retour prévu » affiché
        aux joueurs. Vide = réouverture manuelle, et `until` reste alors un
        simple texte pour les joueurs."""
        self._authorize(user, Permission.MAINTENANCE)
        if self._doorman is None:
            raise MaintenanceUnavailable(
                "mode maintenance indisponible : aucun portier configuré"
            )
        if grace_minutes < 0:
            raise InvalidDuration(f"délai invalide : {grace_minutes}min (doit être >= 0)")
        reopen_hhmm = self._check_reopen_hhmm(reopen_hhmm)
        # Avant le test « déjà en maintenance » : pendant une restauration, le
        # portier en poste est le SIEN, et le message serait faux.
        if self._restoring():
            self._record(user, Permission.MAINTENANCE, "denied",
                         f"phase=maintenance_blocked raison=restauration-en-cours "
                         f"requested_by={user.username}")
            raise MaintenanceUnavailable(
                "une restauration est en cours : réessayer une fois terminée"
            )
        if self._doorman.is_running():
            raise MaintenanceUnavailable("le serveur est déjà en maintenance")
        unfit = self._doorman_unfit_issues()
        if unfit:
            self._record(user, Permission.MAINTENANCE, "denied",
                         f"phase=maintenance_blocked raison=portier-inapte "
                         f"requested_by={user.username}")
            raise MaintenanceUnavailable(_unfit_message(unfit))

        close_at = self._clock.now() + timedelta(minutes=max(grace_minutes, 0.0))
        reopen_at = next_reopen(close_at, reopen_hhmm) if reopen_hhmm else None
        clean_message = self._sanitize_reason(message)
        motd, kick = build_maintenance_messages(
            clean_message,
            reopen_label(close_at, reopen_at) if reopen_at else self._sanitize_reason(until),
        )

        if grace_minutes <= 0:
            self._drop_superseded_announcement(user)
            self._engage_maintenance(user, motd, kick, requested_by=user.username,
                                     message=clean_message, reopen_at=reopen_at)
            return

        if self._pending_maintenance is None:
            raise MaintenanceUnavailable(
                "délai de grâce indisponible : aucun suivi d'annonce configuré"
            )
        engage_at = self._clock.now() + timedelta(minutes=grace_minutes)
        self._pending_maintenance.schedule(
            engage_at, user.username, motd, kick, grace_minutes * 60,
            defer_if_players=defer_if_players,
            message=clean_message, reopen_at=reopen_at,
        )
        delay_txt = _format_seconds(int(grace_minutes * 60))
        try:
            self._game.say(f"⚠ Fermeture du serveur pour maintenance dans {delay_txt}.")
        except Exception:  # noqa: BLE001 — best-effort, comme schedule_restart
            pass
        self._record(
            user,
            Permission.MAINTENANCE,
            "allowed",
            f'phase=maintenance_scheduled delay="{delay_txt}" '
            f"requested_by={user.username} "
            f"operation_id=maintenance::{engage_at.isoformat()}",
        )

    def _drop_superseded_announcement(self, user: User) -> None:
        """Une fermeture immédiate remplace celle qui était annoncée : sans ça,
        l'annonce arrivait à échéance serveur déjà fermé, et concluait à tort à
        un portier absent."""
        pending = (
            self._pending_maintenance.status()
            if self._pending_maintenance is not None
            else None
        )
        if pending is None:
            return
        self._pending_maintenance.cancel()
        self._record(
            user, Permission.MAINTENANCE, "allowed",
            f"phase=maintenance_cancelled raison=fermeture-immediate "
            f"requested_by={user.username} operation_id={pending.operation_id}",
        )

    def cancel_pending_maintenance(self, user: User) -> None:
        self._authorize(user, Permission.MAINTENANCE)
        pending = (
            self._pending_maintenance.status()
            if self._pending_maintenance is not None
            else None
        )
        had = self._pending_maintenance.cancel() if self._pending_maintenance else False
        if had and pending is not None:
            try:
                self._game.say("✅ Maintenance annulée : le serveur reste ouvert.")
            except Exception:  # noqa: BLE001
                pass
            self._record(
                user,
                Permission.MAINTENANCE,
                "allowed",
                f"phase=maintenance_cancelled requested_by={user.username} "
                f"operation_id={pending.operation_id}",
            )
            return
        self._record(user, Permission.MAINTENANCE, "allowed", "rien à annuler")

    def _engage_maintenance(
        self,
        user: User,
        motd: str,
        kick: str,
        *,
        requested_by: str,
        operation_id: str = "",
        message: str = "",
        reopen_at: datetime | None = None,
    ) -> None:
        """Arrêt du serveur puis prise de poste du portier. L'ORDRE est le
        garde-fou : le portier ne peut pas prendre l'adresse d'un serveur
        vivant (Docker refuserait), on arrête donc d'abord — et si le portier
        échoue ensuite, on laisse le serveur arrêté en le disant fort."""
        op_id = operation_id or f"maintenance::{self._clock.now().isoformat()}"
        common = f"requested_by={requested_by} operation_id={op_id}"

        # Prévenir puis sauvegarder : best-effort, comme apply_update. Un RCON
        # muet ne doit pas empêcher une maintenance (c'est souvent POUR ça
        # qu'on la déclenche).
        try:
            self._game.say("⚠ Fermeture du serveur pour maintenance.")
            self._game.save_all()
        except Exception:  # noqa: BLE001
            pass

        try:
            self._container.stop(timeout=MAINTENANCE_STOP_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — audité puis relayé
            self._record(
                user, Permission.MAINTENANCE, "error",
                f"phase=maintenance_stop_failed {common}",
            )
            self._notify.notify("Mise en maintenance échouée", str(exc), "error")
            raise

        try:
            self._doorman.engage(motd, kick)
        except Exception as exc:  # noqa: BLE001
            # Le serveur est arrêté mais personne ne tient l'adresse : les
            # joueurs verront « connexion refusée ». On le dit franchement —
            # « Rouvrir » reste le chemin de reprise.
            self._record(
                user, Permission.MAINTENANCE, "error",
                f"phase=maintenance_doorman_failed {common}",
            )
            self._notify.notify(
                "Portier de maintenance absent",
                (
                    "Le serveur est bien arrêté, mais le portier n'a pas pris "
                    f"son poste ({exc}). Les joueurs ne verront aucun message. "
                    "Utilisez « Rouvrir le serveur » pour revenir en ligne."
                ),
                "error",
                event="restart",
            )
            raise

        reopen_txt = f"{reopen_at.astimezone():%H:%M}" if reopen_at else "manuelle"
        self._record(
            user, Permission.MAINTENANCE, "allowed",
            f"phase=maintenance_engaged {common} reopen={reopen_txt}",
        )
        self._remember_session(user, MaintenanceSession(
            engaged_at=self._clock.now(), requested_by=requested_by,
            message=message, reopen_at=reopen_at,
        ), common)
        self._notify.notify(
            "Serveur en maintenance",
            f"Fermé par {requested_by}. Le portier répond aux joueurs à sa place."
            + (f" Réouverture automatique à {reopen_txt}." if reopen_at else ""),
            "info",
            event="restart",
        )

    def _remember_session(self, user: User, session: MaintenanceSession, common: str) -> None:
        """Retient la maintenance en cours. Un échec n'annule pas la fermeture
        (le serveur EST fermé et le portier en poste) : il est audité, et
        signalé s'il emporte une réouverture automatique."""
        if self._maintenance_session is None:
            return
        try:
            self._maintenance_session.set(session)
        except Exception as exc:  # noqa: BLE001
            self._record(user, Permission.MAINTENANCE, "error",
                         f"phase=maintenance_session_failed {common}")
            if session.reopen_at is not None:
                self._notify.notify(
                    "Réouverture automatique non enregistrée",
                    f"Le serveur est fermé, mais l'heure de réouverture n'a pas pu "
                    f"être retenue ({exc}). Utilisez « Rouvrir le serveur » à l'heure voulue.",
                    "error", event="restart",
                )

    # ---- réouverture ----

    def exit_maintenance(self, user: User, *, automatic: bool = False) -> None:
        """Relève le portier PUIS redémarre le serveur. Jamais l'inverse : les
        deux se disputent la même adresse. Idempotent côté portier (relever un
        portier absent ne lève pas), ce qui en fait aussi le chemin de reprise
        après un engagement à moitié réussi. `automatic` : réouverture à l'heure
        prévue, par la tâche de fond (même chemin, trace distincte)."""
        self._authorize(user, Permission.MAINTENANCE)
        if self._doorman is None:
            raise MaintenanceUnavailable(
                "mode maintenance indisponible : aucun portier configuré"
            )
        if self._restoring():
            self._record(user, Permission.MAINTENANCE, "denied",
                         f"phase=maintenance_release_blocked raison=restauration-en-cours "
                         f"requested_by={user.username}")
            raise MaintenanceUnavailable(
                "le serveur est fermé pour une restauration en cours : il "
                "rouvrira de lui-même une fois celle-ci terminée"
            )
        if self._pending_maintenance is not None:
            self._pending_maintenance.cancel()

        try:
            self._doorman.release()
        except Exception as exc:  # noqa: BLE001
            self._record(
                user, Permission.MAINTENANCE, "error",
                f"phase=maintenance_release_failed requested_by={user.username}",
            )
            self._notify.notify("Réouverture impossible", str(exc), "error")
            raise

        try:
            self._container.start()
        except Exception as exc:  # noqa: BLE001
            self._record(
                user, Permission.MAINTENANCE, "error",
                f"phase=maintenance_restart_failed requested_by={user.username}",
            )
            self._notify.notify("Réouverture échouée", str(exc), "error")
            raise

        if self._maintenance_session is not None:
            try:
                self._maintenance_session.clear()
            except Exception:  # noqa: BLE001 — session périmée, effacée au prochain tick
                pass
        self._record(
            user, Permission.MAINTENANCE, "allowed",
            f"phase=maintenance_ended requested_by={user.username}"
            + (" reopen=auto" if automatic else ""),
        )
        self._notify.notify(
            "Serveur rouvert",
            ("Réouverture automatique à l'heure prévue. Le serveur redémarre."
             if automatic else
             f"La maintenance est terminée ({user.username}). Le serveur redémarre."),
            "info",
            event="restart",
        )

    def set_maintenance_reopen(self, user: User, reopen_hhmm: str) -> None:
        """Change l'heure de réouverture d'une maintenance EN COURS (avancer,
        prolonger, ou repasser en réouverture manuelle avec une heure vide).
        Le message lu par les joueurs suit : la consigne du portier est
        réécrite, et le portier la relit à chaque visite."""
        self._authorize(user, Permission.MAINTENANCE)
        if self._doorman is None or self._maintenance_session is None:
            raise MaintenanceUnavailable("réouverture automatique indisponible sur cette installation")
        if self._restoring():
            raise MaintenanceUnavailable("une restauration est en cours : le serveur rouvrira de lui-même")
        if not self._doorman.is_running():
            raise MaintenanceUnavailable("le serveur n'est pas en maintenance")
        reopen_hhmm = self._check_reopen_hhmm(reopen_hhmm)
        now = self._clock.now()
        session = self._maintenance_session.get() or MaintenanceSession(
            engaged_at=now, requested_by=user.username)
        reopen_at = next_reopen(now, reopen_hhmm) if reopen_hhmm else None
        self._maintenance_session.set(replace(session, reopen_at=reopen_at))
        motd, kick = build_maintenance_messages(
            session.message, reopen_label(now, reopen_at) if reopen_at else "")
        try:
            self._doorman.prime(motd, kick)
        except Exception:  # noqa: BLE001 — l'heure est retenue ; seul le texte joueur tarde
            pass
        self._record(
            user, Permission.MAINTENANCE, "allowed",
            f"phase=maintenance_reopen_changed requested_by={user.username} "
            f"reopen={f'{reopen_at.astimezone():%H:%M}' if reopen_at else 'manuelle'}",
        )

    # ---- tâche de fond ----

    def tick_maintenance(self, system_user: User) -> None:
        """Appelé à chaque poll par `MaintenanceScheduler` : diffuse
        l'avertissement dû, ou ferme le serveur une fois l'échéance atteinte.
        Même discipline que `tick_scheduled_restart` — le thread ne connaît
        que le service, jamais les ports."""
        self._authorize(system_user, Permission.MAINTENANCE)
        self._tick_auto_reopen(system_user)
        self._tick_scheduled_maintenance(system_user)
        if self._pending_maintenance is None:
            return
        pending = self._pending_maintenance.status()
        if pending is None:
            return
        now = self._clock.now()
        if pending.engage_at <= now:
            # Une restauration a démarré pendant le délai : elle arrête et
            # redémarre elle-même le serveur. La fermeture attend sa fin (une
            # trace, une notification), puis s'engage au tick suivant.
            if self._restoring():
                hold_key = f"{pending.operation_id}::restauration"
                if hold_key not in self._deferred_ops_announced:
                    self._deferred_ops_announced.add(hold_key)
                    self._record(system_user, Permission.MAINTENANCE, "allowed",
                                 f"phase=maintenance_deferred raison=restauration-en-cours "
                                 f"operation_id={pending.operation_id}")
                    self._notify.notify(
                        "Maintenance reportée",
                        "Une restauration est en cours : la fermeture aura lieu "
                        "dès qu'elle sera terminée.",
                        "info", event="restart",
                    )
                return
            # Serveur déjà fermé entre-temps : l'annonce n'a plus d'objet.
            # État illisible = on ne conclut rien, le tick suivant tranchera.
            try:
                already_closed = self._doorman is not None and self._doorman.is_running()
            except Exception:  # noqa: BLE001
                return
            if already_closed:
                self._pending_maintenance.cancel()
                self._record(
                    system_user, Permission.MAINTENANCE, "denied",
                    f"phase=maintenance_blocked raison=deja-en-maintenance "
                    f"requested_by={pending.requested_by} operation_id={pending.operation_id}",
                )
                return
            # Garde-fou « ne pas exécuter tant que joueurs connectés » : à
            # l'échéance, on ne déconnecte personne — la fermeture reste en
            # attente (jamais annulée) et s'engage dès le serveur vide.
            if pending.defer_if_players and not self._server_confirmed_empty():
                self._note_deferred_once(
                    system_user, Permission.MAINTENANCE,
                    pending.operation_id, "Maintenance",
                )
                return
            self._deferred_ops_announced.discard(pending.operation_id)
            self._deferred_ops_announced.discard(f"{pending.operation_id}::restauration")
            self._pending_maintenance.cancel()
            if pending.reopen_at is not None and now >= pending.reopen_at:
                # Reportée (joueurs connectés) au-delà de sa propre heure de
                # réouverture : la fenêtre est passée, fermer maintenant ne
                # servirait qu'à rouvrir aussitôt.
                try:
                    self._game.say("✅ Maintenance annulée : le serveur reste ouvert.")
                except Exception:  # noqa: BLE001
                    pass
                self._record(
                    system_user, Permission.MAINTENANCE, "denied",
                    f"phase=maintenance_blocked raison=fenetre-depassee "
                    f"requested_by={pending.requested_by} operation_id={pending.operation_id}",
                )
                self._notify.notify(
                    "Maintenance annulée",
                    "Le serveur n'a pas pu fermer avant l'heure de réouverture prévue "
                    "(joueurs connectés jusque-là) : il reste ouvert.",
                    "info", event="restart",
                )
                return
            unfit = self._doorman_unfit_issues()
            if unfit:
                # Le portier s'est périmé pendant le délai de grâce : les
                # joueurs ont été prévenus d'une fermeture qui n'aura pas lieu,
                # on le leur dit, et l'owner apprend pourquoi.
                try:
                    self._game.say("✅ Maintenance annulée : le serveur reste ouvert.")
                except Exception:  # noqa: BLE001
                    pass
                self._record(
                    system_user, Permission.MAINTENANCE, "denied",
                    f"phase=maintenance_blocked raison=portier-inapte "
                    f"requested_by={pending.requested_by} "
                    f"operation_id={pending.operation_id}",
                )
                self._notify.notify("Maintenance annulée", _unfit_message(unfit),
                                    "error", event="restart")
                return
            self._engage_maintenance(
                system_user,
                pending.motd,
                pending.kick,
                requested_by=pending.requested_by,
                operation_id=pending.operation_id,
                message=pending.message,
                reopen_at=pending.reopen_at,
            )
            return
        threshold = self._pending_maintenance.take_due_warning(now)
        if threshold is not None:
            try:
                self._game.say(
                    f"⚠ Fermeture pour maintenance dans {_format_seconds(threshold)}"
                )
            except Exception:  # noqa: BLE001
                pass

    # ---- maintenances programmées (liste ; barrière MAINTENANCE) ----

    def add_scheduled_maintenance(
        self,
        user: User,
        *,
        kind: str,
        time_hhmm: str,
        date: str = "",
        weekdays: tuple[int, ...] = (),
        lead_seconds: int = 300,
        message: str = "",
        until: str = "",
        defer_if_players: bool = False,
        reopen_hhmm: str = "",
    ) -> str:
        """Ajoute une maintenance programmée à la liste. `kind="once"` = une
        date précise (`date`="AAAA-MM-JJ") ; `kind="weekly"` = des jours de
        semaine (`weekdays`, 0=lundi). Renvoie l'identifiant créé. Le tick de
        fond arme la fermeture annoncée `lead_seconds` avant l'heure."""
        self._authorize(user, Permission.MAINTENANCE)
        if self._scheduled_maintenance is None:
            raise ServerUnavailable("maintenances programmées non configurées côté serveur")
        if kind not in ("once", "weekly"):
            raise InvalidDuration(f"type de programmation invalide : {kind!r}")
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time_hhmm or ""):
            raise InvalidDuration(f"heure invalide : {time_hhmm!r} (attendu HH:MM)")
        if lead_seconds <= 0:
            raise InvalidDuration(f"préavis invalide : {lead_seconds}s (doit être > 0)")
        reopen_hhmm = self._check_reopen_hhmm(reopen_hhmm)
        if reopen_hhmm and reopen_hhmm == time_hhmm:
            raise InvalidDuration("l'heure de réouverture doit différer de l'heure de fermeture")
        clean_date = ""
        clean_weekdays: tuple[int, ...] = ()
        if kind == "once":
            try:
                d = datetime.strptime(date or "", "%Y-%m-%d").date()
            except ValueError as exc:
                raise InvalidDuration(f"date invalide : {date!r} (attendu AAAA-MM-JJ)") from exc
            if d < self._clock.now().astimezone().date():
                raise InvalidDuration("date déjà passée")
            if local_at(d, time_hhmm) <= self._clock.now():
                raise InvalidDuration(f"heure déjà passée aujourd'hui : {time_hhmm}")
            clean_date = d.isoformat()
        else:  # weekly
            clean_weekdays = tuple(sorted({int(w) for w in weekdays if 0 <= int(w) <= 6}))
            if not clean_weekdays:
                raise InvalidDuration("aucun jour de semaine sélectionné")
        entry_id = self._scheduled_maintenance.add(
            ScheduledMaintenance(
                id="", kind=kind, time_hhmm=time_hhmm,
                date=clean_date, weekdays=clean_weekdays,
                lead_seconds=lead_seconds,
                message=self._sanitize_reason(message),
                until=self._sanitize_reason(until),
                defer_if_players=defer_if_players,
                reopen_hhmm=reopen_hhmm,
            )
        )
        when = clean_date if kind == "once" else "jours=" + ",".join(str(w) for w in clean_weekdays)
        self._record(user, Permission.MAINTENANCE, "allowed",
                     f"maintenance programmée ajoutée (id={entry_id} {kind} {when} {time_hhmm})")
        return entry_id

    def remove_scheduled_maintenance(self, user: User, entry_id: str) -> None:
        self._authorize(user, Permission.MAINTENANCE)
        had = (
            self._scheduled_maintenance.remove(entry_id)
            if self._scheduled_maintenance is not None else False
        )
        self._record(
            user, Permission.MAINTENANCE, "allowed",
            f"maintenance programmée retirée (id={entry_id})" if had else "rien à retirer",
        )

    def list_scheduled_maintenance(self, user: User) -> list[ScheduledMaintenance]:
        """Lecture (même barrière que la configuration, non auditée en succès)."""
        self._authorize(user, Permission.MAINTENANCE)
        return (
            self._scheduled_maintenance.list()
            if self._scheduled_maintenance is not None else []
        )

    @staticmethod
    def _scheduled_target_on(entry: ScheduledMaintenance, day: Date) -> datetime | None:
        """Échéance du jour `day` pour cette entrée, ou None si elle ne
        s'applique pas ce jour-là (mauvais jour de semaine / autre date)."""
        if entry.kind == "once":
            if entry.date != day.isoformat():
                return None
        elif entry.kind != "weekly" or day.weekday() not in entry.weekdays:
            return None
        try:
            return local_at(day, entry.time_hhmm)
        except (ValueError, TypeError):
            return None

    def _tick_auto_reopen(self, system_user: User) -> None:
        """Rouvre le serveur à l'heure retenue. Une session dont le
        serveur TOURNE est périmée (réouverture faite ailleurs) : elle est
        effacée. Portier absent mais serveur arrêté (NAS redémarré pendant la
        maintenance) : l'heure est conservée, et honorée. Un
        échec de réouverture est déjà audité et notifié par `exit_maintenance` ;
        l'heure est alors oubliée, pour ne pas réessayer en boucle."""
        store = self._maintenance_session
        if store is None or self._doorman is None:
            return
        try:
            session = store.get()
            if session is None:
                return
            reopened = (not self._doorman.is_running()
                        and self._container.status().running)
        except Exception:  # noqa: BLE001 — état illisible : on réessaiera au tick suivant
            return
        if reopened:
            store.clear()
            return
        if session.reopen_at is None or self._clock.now() < session.reopen_at:
            return
        if self._restoring():
            return
        try:
            self.exit_maintenance(system_user, automatic=True)
        except Exception:  # noqa: BLE001 — audité et notifié par exit_maintenance
            self._record(system_user, Permission.MAINTENANCE, "error",
                         "phase=maintenance_auto_reopen_failed")
            try:
                store.set(replace(session, reopen_at=None))
            except Exception:  # noqa: BLE001
                pass

    def _tick_scheduled_maintenance(self, system_user: User) -> None:
        """Arme la fermeture annoncée pour la première entrée entrée dans sa
        fenêtre de préavis. Une seule armée par tick, une seule fois par jour et
        par entrée (persisté). Pas de rattrapage si mc-admin a démarré après
        l'heure (fermer par surprise serait pire). Les entrées `once` passées
        sont nettoyées."""
        if self._scheduled_maintenance is None or self._pending_maintenance is None:
            return
        if self._doorman is None:
            return  # aucun portier : rien à armer (comme enter_maintenance)
        entries = self._scheduled_maintenance.list()
        if not entries:
            return
        # Ne jamais écraser une fermeture déjà annoncée ni fermer un serveur
        # déjà en maintenance.
        if self._pending_maintenance.status() is not None:
            return
        try:
            if self._doorman.is_running():
                return
        except Exception:  # noqa: BLE001 — état inconnu : on réessaiera au tick suivant
            return
        if self._restoring():
            return  # n'annonce rien pendant une restauration ; réessaie au tick suivant
        local_now = self._clock.now().astimezone()
        today = local_now.date().isoformat()
        for entry in entries:
            if entry.kind == "once" and entry.date and entry.date < today:
                self._scheduled_maintenance.remove(entry.id)  # date passée : ménage
                continue
            # Aujourd'hui ET demain : le préavis d'une fermeture à 00:00
            # commence la veille. `last_fired` ne recule jamais (dates ISO
            # comparables), une échéance de demain déjà armée compte donc
            # aussi pour aujourd'hui.
            fired = self._scheduled_maintenance.last_fired(entry.id) or ""
            target = None
            for day in (local_now.date(), local_now.date() + timedelta(days=1)):
                due = self._scheduled_target_on(entry, day)
                if due is None or fired >= day.isoformat():
                    continue
                if local_now >= due:
                    self._scheduled_maintenance.mark_fired(entry.id, day.isoformat())  # fenêtre passée
                    if entry.kind == "once":
                        self._scheduled_maintenance.remove(entry.id)
                    continue
                target, target_day = due, day.isoformat()
                break
            if target is None:
                continue
            remaining = (target - local_now).total_seconds()
            if remaining > entry.lead_seconds:
                continue  # pas encore dans la fenêtre de préavis
            unfit = self._doorman_unfit_issues()
            if unfit:
                # Ne pas annoncer aux joueurs une fermeture qui n'aura pas
                # lieu. Marquée comme passée pour aujourd'hui : un seul audit
                # et une seule notification, pas un par tick.
                self._scheduled_maintenance.mark_fired(entry.id, target_day)
                self._record(system_user, Permission.MAINTENANCE, "denied",
                             f"phase=maintenance_blocked raison=portier-inapte "
                             f"programmee={entry.time_hhmm}")
                self._notify.notify("Maintenance programmée non engagée",
                                    _unfit_message(unfit), "error", event="restart")
                return
            reopen_at = (next_reopen(target, entry.reopen_hhmm)
                         if entry.reopen_hhmm and self._maintenance_session is not None else None)
            motd, kick = build_maintenance_messages(
                entry.message, reopen_label(target, reopen_at) if reopen_at else entry.until)
            self._pending_maintenance.schedule(
                target, system_user.username, motd, kick, remaining,
                defer_if_players=entry.defer_if_players,
                message=entry.message, reopen_at=reopen_at,
            )
            try:
                self._game.say(
                    "⚠ Fermeture programmée pour maintenance dans "
                    f"{_format_seconds(int(remaining))}."
                )
            except Exception:  # noqa: BLE001
                pass
            self._record(system_user, Permission.MAINTENANCE, "allowed",
                         f"maintenance programmée armée (à {entry.time_hhmm})")
            self._scheduled_maintenance.mark_fired(entry.id, target_day)
            return  # une seule armée par tick
