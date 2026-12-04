"""Conector Google Agenda (04/12/2026, a pedido do Fernando).

O Google hospeda um servidor MCP do Calendar (calendarmcp.googleapis.com) com
as ferramentas prontas — criar/editar evento, sugerir horário etc. O que este
módulo resolve é só a parte que o nosso MCP genérico não cobre: OAuth de 3
pernas com token de acesso que EXPIRA (~1h).

Desenho:
- Guardamos SÓ o refresh_token, cifrado no cofre, em clientes.google_agenda_refresh.
- O access token é efêmero: cache em memória por worker, renovado ~10 min
  antes de vencer. Nunca vai pro banco.
- Usamos o endpoint /mcp/v1self — a variante que o Google oferece pra hosts
  sem suporte a "form elicitation" (o worker não tem tela pra aprovar form).
- O client_id/client_secret do app (um só, da A5) vêm do ambiente
  (GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET), nunca do banco.
"""
import json
import pathlib
import sys
import time
import urllib.parse
import urllib.request

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))
sys.path.insert(0, str(RAIZ))

from config import carregar_env  # noqa: E402

MCP_URL = "https://calendarmcp.googleapis.com/mcp/v1self"
APELIDO = "agenda"

URL_AUTORIZACAO = "https://accounts.google.com/o/oauth2/v2/auth"
URL_TOKEN = "https://oauth2.googleapis.com/token"

# Os 4 escopos que a doc do servidor MCP pede (leitura de agendas, busca de
# horário livre, leitura e escrita de eventos). Menos que isso, ferramentas
# falham; mais que isso, o consentimento assusta à toa.
ESCOPOS = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.freebusy",
    "https://www.googleapis.com/auth/calendar.events.readonly",
    "https://www.googleapis.com/auth/calendar.events",
)

# margem de renovação: o token dura ~3600s; renovar aos 50 min evita usar um
# token na iminência de vencer no meio de uma rodada de ferramentas.
_MARGEM_SEGUNDOS = 600
_cache_access = {}  # cliente_id -> (expira_em_epoch, access_token)


class GoogleAgendaErro(RuntimeError):
    """Falha de OAuth com o Google — mensagem já legível pra log."""


def _credenciais_app() -> tuple:
    env = carregar_env()
    return (env.get("GOOGLE_OAUTH_CLIENT_ID", "").strip(),
            env.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip())


def configurado() -> bool:
    cid, secret = _credenciais_app()
    return bool(cid and secret)


def url_redirect() -> str:
    return carregar_env().get(
        "GOOGLE_OAUTH_REDIRECT", "https://engine.a5ecossistema.tech/oauth/google"
    ).strip()


def url_consentimento(state: str) -> str:
    """URL que o dono da agenda abre pra autorizar. `access_type=offline` +
    `prompt=consent` é o que garante que um refresh_token volte — sem os dois,
    o Google só devolve refresh na PRIMEIRA autorização da conta."""
    cid, _ = _credenciais_app()
    if not cid:
        raise GoogleAgendaErro("GOOGLE_OAUTH_CLIENT_ID não configurado no ambiente")
    return URL_AUTORIZACAO + "?" + urllib.parse.urlencode({
        "client_id": cid,
        "redirect_uri": url_redirect(),
        "response_type": "code",
        "scope": " ".join(ESCOPOS),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })


def _post_token(parametros: dict) -> dict:
    corpo = urllib.parse.urlencode(parametros).encode()
    req = urllib.request.Request(
        URL_TOKEN, data=corpo,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detalhe = e.read().decode(errors="replace")[:300]
        raise GoogleAgendaErro(f"Google recusou ({e.code}): {detalhe}") from e
    except Exception as e:  # noqa: BLE001 — rede fora vira erro legível
        raise GoogleAgendaErro(f"não consegui falar com o Google: {e}") from e


def trocar_codigo(code: str) -> str:
    """Troca o code do consentimento pelo refresh_token. Devolve SÓ o
    refresh — o access token dessa primeira leva é descartado de propósito
    (o fluxo normal de renovação cuida dele)."""
    cid, secret = _credenciais_app()
    tokens = _post_token({
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": url_redirect(), "grant_type": "authorization_code",
    })
    refresh = str(tokens.get("refresh_token") or "").strip()
    if not refresh:
        # acontece quando a conta já tinha autorizado antes sem prompt=consent
        raise GoogleAgendaErro(
            "o Google não devolveu refresh_token — remova o acesso do app em "
            "myaccount.google.com/permissions e conecte de novo")
    return refresh


def access_token_do_cliente(cliente_id: int) -> str:
    """Access token válido pro cliente, renovando pelo refresh_token quando
    preciso. Levanta GoogleAgendaErro se o cliente não tem agenda conectada
    ou o refresh foi revogado."""
    import db

    agora = time.time()
    em_cache = _cache_access.get(cliente_id)
    if em_cache and em_cache[0] > agora:
        return em_cache[1]

    refresh = db.obter_google_refresh(cliente_id)
    if not refresh:
        raise GoogleAgendaErro("cliente sem Google Agenda conectada")

    cid, secret = _credenciais_app()
    tokens = _post_token({
        "refresh_token": refresh, "client_id": cid, "client_secret": secret,
        "grant_type": "refresh_token",
    })
    access = str(tokens.get("access_token") or "")
    if not access:
        raise GoogleAgendaErro("renovação não devolveu access_token")
    expira = agora + int(tokens.get("expires_in") or 3600) - _MARGEM_SEGUNDOS
    _cache_access[cliente_id] = (expira, access)
    return access


def esquecer_cliente(cliente_id: int):
    """Limpa o cache em memória (usado ao desconectar a agenda)."""
    _cache_access.pop(cliente_id, None)
