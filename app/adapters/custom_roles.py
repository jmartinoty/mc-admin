"""Rôles composés dans l'interface : `/data/custom_roles.json`, {nom: [droits]}.

Ceux livrés avec l'application (ou définis dans roles.yml) n'y sont pas."""
from __future__ import annotations

from adapters.atomic_json import atomic_write_json, load_json, shared_path_lock


class JsonCustomRoles:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = shared_path_lock(path)

    def _read(self, *, strict: bool = False) -> dict[str, list[str]]:
        data = load_json(self._path, expected_type=dict, default_factory=dict, strict=strict)
        return {str(name): [str(p) for p in perms]
                for name, perms in data.items() if isinstance(perms, list)}

    def all(self) -> dict[str, list[str]]:
        return self._read()

    def set(self, name: str, permissions: list[str]) -> None:
        with self._lock:
            data = self._read(strict=True)
            data[name] = sorted(permissions)
            atomic_write_json(self._path, data, ensure_ascii=False, indent=2)

    def remove(self, name: str) -> None:
        with self._lock:
            data = self._read(strict=True)
            if data.pop(name, None) is not None:
                atomic_write_json(self._path, data, ensure_ascii=False, indent=2)
