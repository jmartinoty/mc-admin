"""Mot de passe RCON des serveurs supplémentaires, un fichier par serveur.

`<dossier du serveur>/rcon-password`, en 0600. Jamais dans servers.json, jamais
renvoyé à l'UI ni écrit au journal. Celui du serveur principal reste dans
l'environnement et ne sert JAMAIS de repli : ce serait l'envoyer à un autre
conteneur.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


class FileRconSecret:
    def __init__(self, server_dir: str) -> None:
        self._path = Path(server_dir) / "rcon-password"

    def get(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def set(self, password: str) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # mkstemp crée en 0600 : le secret n'est lisible à aucun moment.
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".rcon-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(password)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
