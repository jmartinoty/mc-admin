"""Registre des serveurs pilotés (multi-serveurs, lot 1).

Associe chaque identifiant à SON AdminService et à SES tâches de fond. Le
domaine ne sait rien de tout cela : un service pilote toujours un seul
conteneur. Le serveur principal est construit par `create_app`, comme avant ;
le registre ne démarre et n'arrête que les serveurs supplémentaires.

Un serveur supplémentaire mal configuré est écarté et journalisé : il ne doit
jamais empêcher l'application, donc le serveur principal, de démarrer.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field

from domain.model import ServerEntry

logger = logging.getLogger("mc_admin")

# Sert d'adresse ET de nom de dossier : servers.json reste modifiable à la main.
_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


@dataclass
class ManagedServer:
    entry: ServerEntry
    service: object
    tasks: list[tuple[str, object]] = field(default_factory=list)


class ServerRegistry:
    def __init__(self, main_id: str, main_service, builder=None) -> None:
        self.main_id = main_id
        self._main_service = main_service
        # `builder(entry) -> ManagedServer` ; None = un seul serveur.
        self._builder = builder
        self._extra: dict[str, ManagedServer] = {}
        self._running = False
        self._lock = threading.RLock()

    def service(self, server_id: str):
        if server_id == self.main_id:
            return self._main_service
        managed = self._extra.get(server_id)
        return managed.service if managed else None

    def name(self, server_id: str) -> str:
        managed = self._extra.get(server_id)
        return managed.entry.name if managed else ""

    def extra_ids(self) -> list[str]:
        return list(self._extra)

    def register(self, entry: ServerEntry) -> bool:
        """Prend en charge un serveur, à chaud si l'application tourne."""
        with self._lock:
            if self._builder is None or entry.id == self.main_id or entry.id in self._extra:
                return False
            if not _SAFE_ID.match(entry.id):
                logger.error("serveur %r ignoré : identifiant invalide", entry.id)
                return False
            try:
                managed = self._builder(entry)
            except Exception:  # noqa: BLE001 — cf. docstring du module
                logger.exception("serveur %r ignoré : configuration inutilisable", entry.id)
                return False
            self._extra[entry.id] = managed
            if self._running:
                self._start(managed)
            return True

    # Contrat des tâches de fond de create_app.

    def start(self) -> None:
        with self._lock:
            self._running = True
            for managed in self._extra.values():
                self._start(managed)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            tasks = [(m.entry.id, name, task)
                     for m in self._extra.values() for name, task in m.tasks]
        for server_id, name, task in reversed(tasks):
            try:
                task.stop()
            except Exception:  # noqa: BLE001 — le nettoyage doit continuer
                logger.exception("échec de l'arrêt de %s (%s)", name, server_id)

    @staticmethod
    def _start(managed: ManagedServer) -> None:
        for name, task in managed.tasks:
            try:
                task.start()
            except Exception:  # noqa: BLE001 — n'arrête pas les autres serveurs
                logger.exception("échec du démarrage de %s (%s)", name, managed.entry.id)
