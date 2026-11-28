"""Conector HTTP genérico: ferramenta do agente que faz uma chamada HTTP
configurável pelo painel, sem precisar de um MCP hospedado no n8n.

Mesmo molde do `kommo_cartao.py` (nativo, sem sessão, sem handshake), só que
aqui método/URL/cabeçalhos/parâmetros vêm do cadastro do cliente
(`cliente_conectores_http`) em vez de serem fixos no código. Pensado pra API
de terceiro simples (uma chamada, sem paginação/fluxo) — algo mais complexo
continua sendo caso de MCP de verdade.

Resolução de parâmetros, na ordem:
1. Qualquer `{nome}` que aparecer na URL é substituído pelo argumento de
   mesmo nome (e removido do que sobra).
2. O que sobrar vira query string (GET/DELETE) ou corpo JSON (demais
   métodos).
"""
import json
import urllib.error
import urllib.parse
import urllib.request


def _legivel(fn):
    """Decorator igual ao de `kommo_cartao.py`: quem lê o retorno é o modelo,
    não um humano — nunca deixa escapar um traceback."""
    def dentro(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            return f"erro: {e}"
    return dentro


def _montar_requisicao(conector: dict, args: dict):
    url = conector["url"]
    metodo = (conector.get("metodo") or "GET").upper()
    restantes = dict(args or {})

    for chave in list(restantes.keys()):
        marcador = "{" + chave + "}"
        if marcador in url:
            url = url.replace(marcador, urllib.parse.quote(str(restantes.pop(chave)), safe=""))

    cabecalhos = dict(conector.get("cabecalhos") or {})
    token = (conector.get("token") or "").strip()
    if token:
        nome_cab = conector.get("token_header_nome") or "Authorization"
        formato = conector.get("token_formato") or "Bearer {token}"
        cabecalhos[nome_cab] = formato.replace("{token}", token)

    corpo = None
    if metodo in ("GET", "DELETE"):
        if restantes:
            separador = "&" if "?" in url else "?"
            url = url + separador + urllib.parse.urlencode(restantes)
    else:
        corpo = json.dumps(restantes, ensure_ascii=False).encode("utf-8")
        cabecalhos.setdefault("Content-Type", "application/json")

    return url, metodo, cabecalhos, corpo


@_legivel
def chamar(conector: dict, args: dict, timeout_segundos: int = 20) -> str:
    """Executa a chamada configurada em `conector` com os argumentos `args`
    que o modelo forneceu. Devolve o corpo da resposta como texto (cortado em
    4000 caracteres — o mesmo limite que `worker_agente._executar` aplica ao
    resultado de qualquer ferramenta antes de devolver pro modelo)."""
    url, metodo, cabecalhos, corpo = _montar_requisicao(conector, args)
    req = urllib.request.Request(url, data=corpo, method=metodo, headers=cabecalhos)
    try:
        with urllib.request.urlopen(req, timeout=timeout_segundos) as resp:
            return resp.read().decode("utf-8", errors="replace")[:4000]
    except urllib.error.HTTPError as e:
        corpo_erro = e.read().decode("utf-8", errors="replace")[:1000]
        return f"erro: HTTP {e.code} — {corpo_erro}"
    except urllib.error.URLError as e:
        return f"erro: falha de rede — {e.reason}"


def ferramenta_schema(conector: dict) -> dict:
    """Monta o dict de function-calling (formato OpenAI) a partir dos
    `parametros` cadastrados — mesmo padrão manual de `_ferramenta_kommo` em
    `worker_agente.py`, só que os parâmetros vêm do banco, não do código."""
    propriedades, obrigatorios = {}, []
    for p in (conector.get("parametros") or []):
        nome = p.get("nome")
        if not nome:
            continue
        propriedades[nome] = {
            "type": p.get("tipo") or "string",
            "description": p.get("descricao") or "",
        }
        if p.get("obrigatorio"):
            obrigatorios.append(nome)
    return {"type": "function", "function": {
        "name": conector["nome"],
        "description": conector.get("descricao") or "",
        "parameters": {"type": "object", "properties": propriedades, "required": obrigatorios},
    }}
