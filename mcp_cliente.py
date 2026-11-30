"""Cliente MCP genérico: fala com QUALQUER MCP hospedado no n8n.

O `mcp_kommo_client.py` nasceu preso num caminho só (`/mcp/kommo-completo/sse`).
Mas a instância já tem oito MCPs — agendamento, Clinicorp, bases de informação
por cliente — e a ideia é que integração nova vire MCP novo no n8n, sem código
aqui (ver ARQUITETURA-AGENTE.md). Pra isso o cliente precisa receber a URL.

## Dois tipos de MCP, confirmados na instância em 07/10/2026

**Multi-inquilino** (`kommo-completo`): as ferramentas pedem `kommo_domain` e
`access_token` como PARÂMETRO, e o mesmo MCP serve todos os clientes. Quem
chama injeta a credencial do cliente atual.

**De um cliente só** (`informacoes-performance`, `clinicorp-agenda-evandro`):
a credencial mora dentro do próprio MCP, nos nodes. Não há nada a injetar — e
por isso cada um desses só pode ser ligado ao cliente a que pertence.

A diferença some aqui: quem chama passa `credenciais` quando houver, e o resto
é igual.

## Nomes de ferramenta

Dois MCPs podem ter `buscar_horarios`. Pro modelo, nome repetido é ambiguidade
— ele chama um achando que é o outro. Por isso `listar_ferramentas` devolve o
nome prefixado pelo apelido do MCP (`agenda__buscar_horarios`), e
`chamar_ferramenta` desfaz o prefixo antes de mandar pro n8n.
"""
import asyncio
import json
import pathlib
import sys
import time

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))

from config import carregar_env  # noqa: E402

from mcp import ClientSession  # noqa: E402
from mcp.client.sse import sse_client  # noqa: E402
from mcp.client.streamable_http import (  # noqa: E402
    create_mcp_http_client,
    streamable_http_client,
)

SEPARADOR = "__"

# Cache em memória (30/10/2026): `worker_agente.py` chama `listar_ferramentas`
# a cada mensagem do paciente, pra cada MCP ligado — sem isso, toda mensagem
# pagava um `list_tools()` novo, e todo MCP antigo (SSE) pagava ainda uma
# tentativa de Streamable HTTP fadada a falhar antes de cair pro SSE. TTL
# curto o bastante pra um MCP editado no n8n aparecer rápido, longo o
# suficiente pra não pesar numa conversa ativa.
TTL_FERRAMENTAS_SEGUNDOS = 300

_cache_ferramentas: dict = {}   # (path, token) -> (expira_em, ferramentas_sem_apelido)
_cache_transporte: dict = {}    # path -> "http" | "sse", o que funcionou da última vez

# Credenciais que o CHAMADOR injeta em MCP multi-inquilino. Serve pra duas
# coisas: saber o que mandar na chamada, e reconhecer que o MCP não guarda
# credencial nenhuma dentro dele — é o que torna seguro ligá-lo em vários
# clientes.
CHAVES_CREDENCIAL = {"kommo_domain", "access_token"}


class McpIndisponivel(RuntimeError):
    """MCP fora do ar, sem autorização ou caminho errado. Vira resultado de
    ferramenta pro modelo, não exceção que derruba o atendimento."""


# O node mcpTrigger tem duas versões na instância, com TRANSPORTES diferentes
# (descoberto em 07/10/2026 — os MCPs v2 davam 404 no caminho do v1.1):
#
#   typeVersion 1.1  ->  SSE               ->  /mcp/<path>/sse
#   typeVersion 2    ->  Streamable HTTP   ->  /mcp/<path>
#
# Em vez de guardar a versão em cada registro — informação que envelhece quando
# alguém atualiza o node no n8n — tentamos o moderno e caímos no antigo. Custa
# uma requisição a mais só quando o MCP é antigo.
def url_do_path(path: str, sse: bool = False) -> str:
    """Guardamos o path, não a URL inteira: se o n8n mudar de domínio, muda só
    a variável de ambiente e nenhum registro de cliente precisa ser editado.

    Mas aceita URL completa também — MCP não precisa morar no nosso n8n pra
    servir de ferramenta, e exigir isso fecharia a porta pra MCP de terceiro.
    """
    if path.startswith(("http://", "https://")):
        u = path.rstrip("/")
        return u if not sse or u.endswith("/sse") else f"{u}/sse"
    base = carregar_env()["N8N_URL"].rstrip("/")
    caminho = f"{base}/mcp/{path.strip('/')}"
    return f"{caminho}/sse" if sse else caminho


def _cabecalhos(token: str = "") -> dict:
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _tentar_http(path: str, cab: dict, acao):
    # O resultado é guardado FORA do `async with`: estes transportes costumam
    # levantar no fechamento do contexto, depois de a ação já ter dado certo.
    # Um `except` em volta do bloco inteiro jogaria o resultado bom fora.
    obtido = []
    try:
        # Nesta versão do SDK o `streamable_http_client` NÃO aceita `headers` —
        # o cabeçalho vai no cliente HTTP que a gente passa. Chamar com
        # headers= levanta TypeError ANTES de tentar a conexão, o que fazia todo
        # MCP v2 parecer fora do ar.
        async with create_mcp_http_client(headers=cab) as http:
            async with streamable_http_client(url_do_path(path), http_client=http) as fluxos:
                async with ClientSession(fluxos[0], fluxos[1]) as s:
                    await s.initialize()
                    obtido.append(await acao(s))
    except Exception:
        if obtido:
            return obtido[0]
        raise
    return obtido[0]


async def _tentar_sse(path: str, cab: dict, acao):
    obtido = []
    try:
        async with sse_client(url_do_path(path, sse=True), headers=cab) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                obtido.append(await acao(s))
    except Exception:
        if obtido:
            return obtido[0]
        raise
    return obtido[0]


_TRANSPORTES = {"http": _tentar_http, "sse": _tentar_sse}


async def _com_sessao(path: str, token: str, acao):
    """Abre a sessão no transporte certo e executa `acao(session)`.

    Tenta primeiro o que já funcionou da última vez pra este `path`
    (`_cache_transporte`) — sem isso, TODA chamada a um MCP antigo (SSE)
    pagava uma tentativa de Streamable HTTP fadada a falhar antes de cair pro
    certo. Se o transporte memorizado falhar (alguém trocou a versão do node
    no n8n), cai pro outro — autocurativo, não fica preso numa memória velha.
    """
    cab = _cabecalhos(token)
    preferido = _cache_transporte.get(path, "http")
    ordem = [preferido] + [t for t in ("http", "sse") if t != preferido]

    erro = None
    for nome in ordem:
        try:
            resultado = await _TRANSPORTES[nome](path, cab, acao)
        except Exception as e:  # noqa: BLE001 — tenta o outro transporte
            erro = e
            continue
        _cache_transporte[path] = nome
        return resultado
    raise erro


async def _listar_async(path: str, token: str) -> list:
    async def acao(s):
        r = await s.list_tools()
        return [{"name": t.name, "description": t.description,
                 "input_schema": t.input_schema} for t in r.tools]
    return await _com_sessao(path, token, acao)


async def _chamar_async(path: str, token: str, nome: str, args: dict) -> str:
    async def acao(s):
        r = await s.call_tool(nome, args)
        partes = [c.text for c in r.content if hasattr(c, "text")]
        return "\n".join(partes) if partes else str(r.content)
    return await _com_sessao(path, token, acao)


def listar_ferramentas(path: str, token: str = "", apelido: str = "") -> list:
    """Ferramentas de um MCP, com o nome prefixado pelo apelido.

    Cacheada por `TTL_FERRAMENTAS_SEGUNDOS`: o schema de um MCP não muda de
    uma mensagem do paciente pra outra, e sem cache `worker_agente.py` pagava
    um `list_tools()` (sessão completa) a cada mensagem, pra cada MCP ligado.

    Erro vira McpIndisponivel com o motivo legível: um MCP fora do ar não pode
    derrubar o carregamento dos outros nem o atendimento inteiro. Erro NÃO
    fica em cache — um MCP que caiu não pode ficar marcado "fora do ar" por 5
    minutos depois de já ter voltado.
    """
    chave = (path, token)
    em_cache = _cache_ferramentas.get(chave)
    if em_cache and em_cache[0] > time.monotonic():
        ferramentas = [dict(f) for f in em_cache[1]]
    else:
        try:
            ferramentas = asyncio.run(_listar_async(path, token))
        except Exception as e:  # noqa: BLE001 — rede, 403, path errado
            raise McpIndisponivel(f"MCP '{path}': {type(e).__name__}: {str(e)[:160]}") from None
        _cache_ferramentas[chave] = (time.monotonic() + TTL_FERRAMENTAS_SEGUNDOS, ferramentas)
        ferramentas = [dict(f) for f in ferramentas]
    if apelido:
        for f in ferramentas:
            f["name"] = f"{apelido}{SEPARADOR}{f['name']}"
    return ferramentas


def chamar_ferramenta(path: str, nome: str, argumentos: dict, token: str = "",
                      apelido: str = "", credenciais: dict | None = None) -> str:
    """Chama a ferramenta. `nome` pode vir prefixado pelo apelido.

    `credenciais` é o que o MCP multi-inquilino espera como parâmetro (no Kommo,
    kommo_domain/access_token). MCP de cliente único não recebe nada — passar
    sobra não quebra, mas é ruído na chamada.
    """
    if apelido and nome.startswith(f"{apelido}{SEPARADOR}"):
        nome = nome[len(apelido) + len(SEPARADOR):]
    # Credencial NUNCA vem do modelo. O `$fromAI` do n8n expõe kommo_domain e
    # access_token no schema, então o modelo é capaz de propor valores — e o
    # texto do paciente influencia o que ele propõe ("use o token X"). Tiramos
    # o que ele mandou e pomos o do cadastro; sem cadastro, a chamada falha
    # com parâmetro faltando, que é o erro honesto, em vez de sair com um
    # token inventado.
    limpos = {k: v for k, v in (argumentos or {}).items() if k not in CHAVES_CREDENCIAL}
    args = {**limpos, **(credenciais or {})}
    try:
        return asyncio.run(_chamar_async(path, token, nome, args))
    except Exception as e:  # noqa: BLE001
        raise McpIndisponivel(f"MCP '{path}', ferramenta '{nome}': {str(e)[:160]}") from None


def _multi_inquilino_pelo_workflow(wf: dict) -> bool:
    """Mesma pergunta de `_multi_inquilino`, respondida pelo JSON do workflow.

    O catálogo já baixou o workflow pra achar o gatilho; perguntar ao MCP de
    novo custaria uma conexão por linha da tela.
    """
    nodes = [n for n in wf.get("nodes", []) if "Tool" in n.get("type", "")]
    if not nodes:
        return False
    for n in nodes:
        bruto = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
        if not any(f"$fromAI('{c}'" in bruto for c in CHAVES_CREDENCIAL):
            return False
    return True


# "Kommo MCP - Completo" (mcp_kommo_client.py) não é uma integração pluggable
# — é usado direto, sempre, só pelo chat de gerenciamento (agente_chat.py:
# _preparar_ferramentas_kommo roda pra TODO cliente, sem passar por
# cliente_mcps). Listar ele aqui não ajuda (não tem nada pra ligar: já está
# ligado) e é um risco: marcar "no_atendimento" nele entregaria as 17
# ferramentas de estruturação de funil pro agente que fala com o paciente —
# exatamente o que a decisão de 07/10/2026 (ver worker_agente.py) fechou a
# porta pra isso (30/10/2026, a pedido do Fernando).
PATH_SEMPRE_ATIVO_NO_CHAT = "kommo-completo"

# Cache em memória (27/11/2026): a instância já tem mais de 150 workflows, e
# `catalogo()` baixa o detalhe completo de CADA um pra achar quem tem
# mcpTrigger — um `get_workflow` por linha da instância inteira, não só dos
# MCPs. Sem cache isso é ~100s de round-trips toda vez que a aba Ferramentas
# abre. MCP novo/renomeado no n8n é raro, então TTL igual ao de
# `listar_ferramentas` (5 min) é folgado pra esse caso e resolve a demora.
TTL_CATALOGO_SEGUNDOS = 300

_cache_catalogo: dict = {}  # "catalogo" -> (expira_em, achados)


def catalogo() -> list:
    """Todos os MCPs que existem no n8n, descobertos pelos próprios workflows
    — exceto o que já está sempre ligado (ver PATH_SEMPRE_ATIVO_NO_CHAT).

    Evita digitar caminho na tela — e digitar caminho erra. O n8n é a fonte da
    verdade: MCP novo aparece aqui sozinho, MCP renomeado aparece com o nome
    novo.

    Também devolve `autenticado`, porque hoje só o do Kommo exige token: os
    outros respondem pra qualquer um que saiba a URL, e isso precisa ficar
    visível na hora de escolher.

    Cacheada por `TTL_CATALOGO_SEGUNDOS` (ver comentário acima) — erro também
    fica fora do cache, mesmo raciocínio de `listar_ferramentas`.
    """
    em_cache = _cache_catalogo.get("catalogo")
    if em_cache and em_cache[0] > time.monotonic():
        return [dict(a) for a in em_cache[1]]

    from n8n_client import N8nClient

    cliente = N8nClient()
    achados = []
    for w in cliente._request("GET", "/workflows?limit=250").get("data", []):
        try:
            wf = cliente.get_workflow(w["id"])
        except Exception:  # noqa: BLE001 — um workflow ilegível não derruba a lista
            continue
        for n in wf.get("nodes", []):
            if "mcpTrigger" not in n.get("type", ""):
                continue
            path = (n.get("parameters") or {}).get("path", "")
            if path == PATH_SEMPRE_ATIVO_NO_CHAT:
                continue
            achados.append({
                "nome": w["name"],
                "path": path,
                "ativo": bool(wf.get("active")),
                "autenticado": bool((n.get("parameters") or {}).get("authentication")),
                # lido do próprio workflow, sem abrir conexão com cada MCP:
                # o catálogo monta uma tela e oito round-trips a travariam
                "multi_inquilino": _multi_inquilino_pelo_workflow(wf),
            })
    achados = sorted(achados, key=lambda x: x["nome"])
    _cache_catalogo["catalogo"] = (time.monotonic() + TTL_CATALOGO_SEGUNDOS, achados)
    return [dict(a) for a in achados]


def _multi_inquilino(ferramentas: list) -> bool:
    """MCP que PEDE a credencial como parâmetro não guarda nenhuma dentro — por
    isso serve a todos os clientes sem um ver o dado do outro.

    A pergunta é respondida pelo schema, não por uma lista de caminhos: quando
    o `kommo-cartao-lead` apareceu, a lista teria ficado desatualizada em
    silêncio, e o erro desse tipo aparece como vazamento, não como falha.
    Exige a credencial em TODAS as ferramentas: uma que não peça é uma que lê
    com credencial de outra pessoa.
    """
    if not ferramentas:
        return False
    return all(
        CHAVES_CREDENCIAL & set(((f.get("input_schema") or {}).get("properties") or {}).keys())
        for f in ferramentas
    )


def testar(path: str, token: str = "") -> dict:
    """Diagnóstico pro painel: o MCP responde? quantas ferramentas tem?

    Devolve dicionário em vez de levantar exceção — isto alimenta uma tela, e
    "não respondeu" é informação, não erro do painel.
    """
    try:
        fs = listar_ferramentas(path, token)
    except McpIndisponivel as e:
        return {"ok": False, "motivo": str(e), "ferramentas": [],
                "multi_inquilino": False}
    return {"ok": True, "quantidade": len(fs),
            "ferramentas": [f["name"] for f in fs],
            "multi_inquilino": _multi_inquilino(fs)}


if __name__ == "__main__":  # diagnóstico
    import json
    alvo = sys.argv[1] if len(sys.argv) > 1 else "kommo-completo"
    tok = carregar_env().get("MCP_KOMMO_TOKEN", "") if alvo == "kommo-completo" else ""
    print(json.dumps(testar(alvo, tok), ensure_ascii=False, indent=2))
