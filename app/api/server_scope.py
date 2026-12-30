"""Adresses par serveur : `/s/<id>/…` (multi-serveurs, lot 1).

Le serveur principal garde ses adresses d'origine (`/players`, `/backups`…).
Un serveur supplémentaire a les mêmes pages sous `/s/<id>/`. Ce middleware
retire le préfixe avant le routage : les routes restent écrites une seule fois
et demandent le service concerné à `service_of(request)`.

Il remet aussi le préfixe sur les redirections. C'est fait ICI et pas dans
chaque route : une route qui l'oublierait renverrait sans bruit l'utilisateur
sur le serveur principal, où il agirait en croyant être sur l'autre.
"""
from __future__ import annotations

import re

_SCOPED = re.compile(r"^/s/([a-z0-9][a-z0-9-]{0,39})(/.*)?$")

# Pages de l'APPLICATION (comptes, réglages communs) : une seule adresse,
# jamais sous un préfixe de serveur.
_GLOBAL = re.compile(
    r"^/(?:static|login|logout|setup|compte|security|sessions|users|api-tokens|"
    r"api|servers|watch|incidents|notifications|updating|healthz|"
    r"actions/(?:users|roles|sessions|display-name|password|api-tokens|servers|watch|"
    r"notify-channels|app-update))(?:[/?#]|$)"
)


def is_global_path(path: str) -> bool:
    return bool(_GLOBAL.match(path))


def prefix_url(prefix: str, url: str, host: str = "") -> str:
    """Ajoute le préfixe du serveur à une adresse interne de serveur.

    `host` : Starlette redirige « /players/ » vers « /players » avec une
    adresse ABSOLUE ; sur notre propre hôte, elle se traite comme interne."""
    if host:
        for scheme in ("http://", "https://"):
            if url.startswith(f"{scheme}{host}/"):
                url = url[len(scheme) + len(host):]
                break
    if not prefix or not url.startswith("/") or url.startswith(("//", "/s/")):
        return url
    return url if is_global_path(url) else prefix + url


class ServerScopeMiddleware:
    """`scope["mc_server"]` = identifiant demandé, absent = serveur principal."""

    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send):
        match = _SCOPED.match(scope["path"]) if scope["type"] == "http" else None
        if match is None:
            await self._app(scope, receive, send)
            return
        server_id = match.group(1)
        # Un seul « / » en tête : « /s/x//site.tld » ne doit jamais devenir une
        # redirection vers un autre site.
        path = "/" + (match.group(2) or "").lstrip("/")
        registry = scope["app"].state.registry
        if server_id == registry.main_id or is_global_path(path):
            await self._redirect(scope, send, path)
            return

        prefix = f"/s/{server_id}"
        inner = dict(scope)
        inner["path"] = path
        inner["raw_path"] = path.encode("utf-8")
        inner["mc_server"] = server_id
        inner["mc_prefix"] = prefix

        host = next((value.decode("latin-1") for name, value in scope["headers"]
                     if name == b"host"), "")

        async def send_prefixed(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [
                    (name, prefix_url(prefix, value.decode("latin-1"), host).encode("latin-1"))
                    if name.lower() == b"location" else (name, value)
                    for name, value in message.get("headers", [])
                ]}
            await send(message)

        await self._app(inner, receive, send_prefixed)

    @staticmethod
    async def _redirect(scope, send, path: str) -> None:
        """307 vers l'adresse d'origine (conserve la méthode et le formulaire)."""
        from urllib.parse import quote
        location = quote(path, safe="/-._~")
        if scope.get("query_string"):
            location += "?" + scope["query_string"].decode("latin-1")
        await send({"type": "http.response.start", "status": 307,
                    "headers": [(b"location", location.encode("latin-1"))]})
        await send({"type": "http.response.body", "body": b""})


def server_prefix(request) -> str:
    return request.scope.get("mc_prefix", "")


def service_of(request):
    """Le service du serveur visé par l'adresse. 404 s'il n'existe pas."""
    server_id = request.scope.get("mc_server")
    if server_id is None:
        return request.app.state.service
    service = request.app.state.registry.service(server_id)
    if service is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="serveur inconnu")
    return service
