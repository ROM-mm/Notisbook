"""Token authentication for REST and WebSocket, plus Origin/Host guard for WS.

Disjoint credentials: the UI token (whole API, `require_token`), the per-session runtime token of a Docker kernel
(the runtime routes, `require_runtime_token`, and the SigV4 secret of the Glue endpoint) and the per-session token of
the terminal `spark-pipelines` shim (`require_sdp_token`); none is accepted where another one is expected.
"""

import ipaddress
import secrets
from dataclasses import dataclass, field

from fastapi import HTTPException, Request, Response, WebSocket, status

from .config import Settings

COOKIE_NAME = "notisbook_token"
WS_POLICY_VIOLATION = 1008


def _valid(candidate: str | None, expected: str) -> bool:
    if not candidate:
        return False
    return secrets.compare_digest(candidate.encode(), expected.encode())


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


async def require_token(request: Request, response: Response) -> None:
    """FastAPI dependency: Bearer header, cookie, or `?token=` (which sets the cookie)."""
    settings: Settings = request.app.state.settings
    if _valid(_bearer(request.headers.get("authorization")), settings.token):
        return
    if _valid(request.cookies.get(COOKIE_NAME), settings.token):
        return
    if _valid(request.query_params.get("token"), settings.token):
        response.set_cookie(
            COOKIE_NAME,
            settings.token,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")


@dataclass(frozen=True)
class RuntimeGrant:
    """O que um token de runtime autoriza: as pastas LOCAIS montadas na sessão (`roots`).

    O bucket notislake não entra aqui: as áreas `s3a` são constantes de `notislake.locations`.
    """

    session_id: str
    roots: tuple[str, ...]
    # Digest da conexão S3A com que o kernel abriu (None: sem S3A); só comparação interna, nunca em API/log.
    s3a_fingerprint: str | None = field(default=None, repr=False)
    # Só o runtime Docker Glue fala com o endpoint `/glue`; os demais tokens são recusados lá.
    glue: bool = False


class RuntimeTokens:
    """Tokens de runtime vivos, um por sessão Docker ou DuckDB; só vivem na memória do backend."""

    def __init__(self) -> None:
        self._by_session: dict[str, tuple[str, RuntimeGrant]] = {}

    def issue(self, grant: RuntimeGrant) -> str:
        """Gera o token da sessão, invalidando o anterior (restart)."""
        token = secrets.token_urlsafe(32)
        self._by_session[grant.session_id] = (token, grant)
        return token

    def revoke(self, session_id: str) -> None:
        self._by_session.pop(session_id, None)

    def credentials(self, session_id: str) -> tuple[str, RuntimeGrant] | None:
        """Token e grant vivos da sessão: o endpoint Glue usa o id como access key e o token como secret do SigV4."""
        return self._by_session.get(session_id)

    def find(self, candidate: str | None) -> RuntimeGrant | None:
        """Grant do token, comparando com todos em tempo constante (sem sair no primeiro acerto)."""
        found: RuntimeGrant | None = None
        for token, grant in list(self._by_session.values()):
            if _valid(candidate, token):
                found = grant
        return found


async def require_runtime_token(request: Request) -> RuntimeGrant:
    """FastAPI dependency das rotas de runtime: só `Authorization: Bearer <token de runtime>`; 401 caso contrário."""
    tokens: RuntimeTokens = request.app.state.kernels.runtime_tokens
    grant = tokens.find(_bearer(request.headers.get("authorization")))
    if grant is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")
    return grant


@dataclass(frozen=True)
class SdpGrant:
    """O que um token do `spark-pipelines` autoriza: preparar e encerrar runs da sessão de terminal `session_id`."""

    session_id: str


class SdpTokens:
    """Tokens do shim `spark-pipelines`, um por sessão de terminal Spark >= 4.1; só vivem na memória do backend.

    Disjuntos dos demais: o token da UI não vale nas rotas do shim e o do shim não vale em nenhuma outra rota.
    """

    def __init__(self) -> None:
        self._by_session: dict[str, str] = {}

    def issue(self, session_id: str) -> str:
        """Gera o token da sessão, invalidando o anterior (restart)."""
        token = secrets.token_urlsafe(32)
        self._by_session[session_id] = token
        return token

    def revoke(self, session_id: str) -> None:
        self._by_session.pop(session_id, None)

    def has(self, session_id: str) -> bool:
        return session_id in self._by_session

    def find(self, candidate: str | None) -> SdpGrant | None:
        """Sessão do token, comparando com todos em tempo constante (sem sair no primeiro acerto)."""
        found: SdpGrant | None = None
        for session_id, token in list(self._by_session.items()):
            if _valid(candidate, token):
                found = SdpGrant(session_id)
        return found


async def require_sdp_token(request: Request) -> SdpGrant:
    """FastAPI dependency das rotas do shim: só `Authorization: Bearer <token do shim>`; 401 caso contrário."""
    tokens: SdpTokens = request.app.state.terminal_sdp.tokens
    grant = tokens.find(_bearer(request.headers.get("authorization")))
    if grant is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")
    return grant


async def require_loopback_client(request: Request) -> None:
    """Recusa (403) quem não chega por loopback: as rotas do shim só atendem processos desta máquina."""
    host = request.client.host if request.client else ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Forbidden client")


async def require_runtime_host(request: Request) -> None:
    """Como `require_trusted_host`, mas aceita também o host pelo qual o container alcança o backend."""
    settings: Settings = request.app.state.settings
    if request.headers.get("host") not in settings.runtime_allowed_hosts:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Forbidden host")


async def require_trusted_host(request: Request) -> None:
    """FastAPI dependency: reject a Host header outside `allowed_hosts` (DNS-rebinding guard)."""
    settings: Settings = request.app.state.settings
    if request.headers.get("host") not in settings.allowed_hosts:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Forbidden host")


async def guard_websocket(websocket: WebSocket) -> bool:
    """Validate token, Origin and Host before `accept()`.

    On failure the handshake is refused (the server answers HTTP 403, so the
    client never sees a close code) and False is returned; callers must then
    return immediately.
    """
    settings: Settings = websocket.app.state.settings
    headers = websocket.headers
    token = (
        _bearer(headers.get("authorization"))
        or websocket.cookies.get(COOKIE_NAME)
        or websocket.query_params.get("token")
    )
    ok = (
        _valid(token, settings.token)
        and headers.get("origin") in settings.allowed_origins
        and headers.get("host") in settings.allowed_hosts
    )
    if not ok:
        await websocket.close(code=WS_POLICY_VIOLATION)
    return ok
