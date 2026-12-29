"""Adapter MaintenanceSessionPort : la maintenance en cours, persistée.

Un seul objet JSON (`/data/maintenance_session.json`) : qui a fermé, quand,
avec quel message, et l'heure de réouverture automatique éventuelle. Écrit à
la fermeture, effacé à la réouverture. Primitives de `atomic_json` (§7.7) :
une mutation n'écrase jamais un fichier illisible en silence. Une lecture
illisible, elle, ne casse pas l'accueil : elle vaut « aucune session », et
le serveur reste simplement à rouvrir à la main.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime

from domain.model import MaintenanceSession

from .atomic_json import atomic_write_json, load_json, shared_path_lock


def _parse_dt(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


class JsonMaintenanceSession:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = shared_path_lock(path)

    def get(self) -> MaintenanceSession | None:
        data = load_json(self._path, expected_type=dict, default_factory=dict)
        engaged_at = _parse_dt(data.get("engaged_at"))
        if engaged_at is None:
            return None
        return MaintenanceSession(
            engaged_at=engaged_at,
            requested_by=str(data.get("requested_by") or ""),
            message=str(data.get("message") or ""),
            reopen_at=_parse_dt(data.get("reopen_at")),
        )

    def set(self, session: MaintenanceSession) -> None:
        with self._lock:
            load_json(self._path, expected_type=dict, default_factory=dict, strict=True)
            atomic_write_json(self._path, {
                "engaged_at": session.engaged_at.isoformat(),
                "requested_by": session.requested_by,
                "message": session.message,
                "reopen_at": session.reopen_at.isoformat() if session.reopen_at else None,
            })

    def clear(self) -> None:
        with self._lock:
            try:
                os.remove(self._path)
            except FileNotFoundError:
                pass


class InMemoryMaintenanceSession:
    """Variante en mémoire (tests, installation sans portier)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: MaintenanceSession | None = None

    def get(self) -> MaintenanceSession | None:
        with self._lock:
            return self._session

    def set(self, session: MaintenanceSession) -> None:
        with self._lock:
            self._session = session

    def clear(self) -> None:
        with self._lock:
            self._session = None
