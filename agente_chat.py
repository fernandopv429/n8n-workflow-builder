"""Loop de tool-calling do chat da tela de gerenciamento. Duas frentes:

1. Prompt do agente — lê/reescreve `clientes.prompt_sugerido` direto no
   Postgres (é o que worker_agente.py usa pra falar com o paciente).
2. mcp_kommo_client.py — proxy pro MCP do Kommo já hospedado no n8n, pra
   estruturar (funil, etapas, campos personalizados) e analisar o CRM do
   cliente. kommo_domain/access_token NUNCA são expostos pro modelo como
   parâmetro — são injetados aqui, lidos do Postgres a cada chamada
   (db.obter_credenciais_kommo).

Até 15/10/2026 este chat também editava o workflow clonado do cliente no n8n
(nodes, connections, credencial no node Database) — removido junto com o
clone (ver commit "remove clonagem de workflow no n8n do fluxo de
credenciais"): não existe mais workflow nenhum pra editar.

Rastreado pelo AgentOps (é a parte genuinamente não-determinística do
sistema).
"""
import json
import pathlib
import re
import sys

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))
sys.path.insert(0, str(RAIZ))

from config import carregar_env  # noqa: E402

import agentops  # noqa: E402
from openai import OpenAI  # noqa: E402

import briefing_batch  # noqa: E402
import db  # noqa: E402
import kommo_cartao  # noqa: E402
import mcp_kommo_client  # noqa: E402
import metricas  # noqa: E402

MODELO = "gpt-4o-mini"
# Quantas rodadas de tool-call o chat encadeia num turno. 6 era pouco pra tarefa
# de montagem: criar um funil com 6 etapas e a dica de cada uma passa disso, e o
# usuário via só 'não consegui concluir em poucas etapas', sem saber por quê.
# Montar 2 funis com campos e etiquetas passa de 40; quando estoura, o modelo
# presta contas do que já fez em vez de sumir com o trabalho (ver o fim de
# processar_mensagem).
MAX_RODADAS_FERRAMENTA = 40

_inicializado = False




def _garantir_agentops():
    global _inicializado
    if _inicializado:
        return
    chave = carregar_env().get("AGENTOPS_API_KEY")
    if chave:
        agentops.init(api_key=chave)
    _inicializado = True


def _ferramentas_prompt() -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": "ler_prompt_agente",
                "description": "Lê o prompt (system message) atual do agente principal deste cliente.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "atualizar_prompt_agente",
                "description": (
                    "Substitui o prompt do agente principal por TEXTO LIVRE, desfazendo a "
                    "organização em seções se houver. Prefira salvar_prompt_em_secoes; use "
                    "esta só quando a pessoa pedir explicitamente um texto corrido."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"novo_prompt": {"type": "string", "description": "Texto completo do novo prompt"}},
                    "required": ["novo_prompt"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "salvar_prompt_em_secoes",
                "description": (
                    "Grava o prompt do agente principal POR SEÇÕES (jeito preferido). O texto "
                    "final é montado na ordem das seções. Campo não enviado mantém o que já "
                    "estava gravado; campo enviado vazio ('') apaga aquela seção."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "identidade": {"type": "string", "description": "Quem é a persona: nome, empresa, tom de voz"},
                        "dados_negocio": {"type": "string", "description": "Endereço, horários, preços, links, pagamento — só fatos"},
                        "objetivo": {"type": "string", "description": "O que é sucesso na conversa (lead qualificado, agendamento...)"},
                        "fluxo": {"type": "string", "description": "Perguntas de qualificação, em ordem, uma por vez"},
                        "regras": {"type": "string", "description": "O que nunca fazer/prometer; políticas; assuntos proibidos"},
                        "humano": {"type": "string", "description": "Quando transferir pra atendente humano (além dos gatilhos padrão)"},
                        "exemplos": {"type": "string", "description": "2-3 pares pergunta→resposta ideais, no tom da casa"},
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "restaurar_prompt_anterior",
                "description": (
                    "Desfaz a ÚLTIMA troca de prompt deste cliente, voltando pro texto de "
                    "antes. Chamar de novo desfaz o desfazer (alterna entre as duas últimas "
                    "versões)."
                ),
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]


def _preparar_ferramentas_kommo() -> list:
    """Pega o schema de cada tool do MCP do Kommo e tira kommo_domain/access_token
    — esses dois são injetados na hora da chamada, nunca preenchidos pelo modelo."""
    preparadas = []
    for f in mcp_kommo_client.listar_ferramentas():
        schema = dict(f["input_schema"] or {})
        propriedades = {
            k: v for k, v in schema.get("properties", {}).items()
            if k not in ("kommo_domain", "access_token")
        }
        obrigatorios = [c for c in schema.get("required", []) if c not in ("kommo_domain", "access_token")]
        preparadas.append({
            "type": "function",
            "function": {
                "name": f["name"],
                "description": f["description"] or "",
                "parameters": {"type": "object", "properties": propriedades, "required": obrigatorios},
            },
        })
    return preparadas


def _bloco_sugestao(cliente: dict) -> str:
    """Sugestões geradas a partir do briefing (briefing_batch.py) entram no
    contexto do chat — senão a pessoa teria que copiar e colar o que já está
    salvo no banco pra conseguir mandar aplicar."""
    partes = []
    if cliente.get("estrutura_kommo_sugerida"):
        partes.append(
            "Estrutura de funil sugerida pro Kommo a partir do briefing (ainda NÃO "
            "aplicada — só vira realidade se o usuário pedir e você chamar "
            "kommo_criar_funil). Cada etapa vem com uma `dica`: mande-a JUNTO na "
            "criação, como `descriptions: [{\"level\": \"newbie\", \"description\": "
            "<a dica>}]` dentro da etapa. Criar primeiro e escrever a dica depois "
            "funciona, mas criar tudo de uma vez é melhor: a dica só pode ser "
            "gravada uma vez por nível e não dá pra corrigir pela API depois:\n"
            + json.dumps(cliente["estrutura_kommo_sugerida"], ensure_ascii=False)
        )
    if cliente.get("prompt_sugerido"):
        partes.append(
            "Também existe um prompt sugerido a partir do briefing (ainda NÃO "
            "aplicado no agente — só vira realidade via atualizar_prompt_agente, "
            "se o usuário pedir). Primeiros 500 caracteres:\n"
            + cliente["prompt_sugerido"][:500]
        )
    return ("\n\n" + "\n\n".join(partes) + "\n") if partes else ""


def _system_prompt(cliente: dict) -> str:
    return (
        f"Você ajuda a gerenciar o agente de IA e o CRM (Kommo) do cliente "
        f"'{cliente['cliente_nome']}' da A5 Ecossistema."
        + _bloco_sugestao(cliente)
        + "\nFerramentas disponíveis:\n"
        "- ler o prompt do agente principal e reescrevê-lo — PREFIRA "
        "salvar_prompt_em_secoes (grava por seções e monta o texto final na "
        "ordem certa); atualizar_prompt_agente (texto corrido) só se pedirem "
        "explicitamente. Vale a partir da próxima mensagem do cliente final, "
        "sem mais nenhum passo\n"
        "- ferramentas do Kommo: estruturar o CRM (criar/editar funil, etapas, "
        "campos personalizados) e analisar o que já existe (listar leads, "
        "contatos, funis)\n\n"
        "Se o pedido não corresponder a NENHUMA ferramenta, diga isso claramente — "
        "NUNCA execute uma ferramenta diferente do que foi pedido como substituto e "
        "diga que deu certo (ex: só chamar atualizar_prompt_agente quando o pedido "
        "for sobre o PROMPT/persona, nunca como tentativa de atender outro pedido).\n\n"
        "Nunca invente resultado de ferramenta — se uma chamada falhar, diga o "
        "erro que voltou, textualmente, em vez de dizer só que 'os parâmetros "
        "podem estar incorretos'.\n\n"

        "PROMPT DO AGENTE — ENTREVISTE, NÃO INVENTE:\n"
        "Quando pedirem pra criar ou melhorar o prompt do agente, não despeje um "
        "textão genérico: entreviste. Se já existe prompt, leia primeiro "
        "(ler_prompt_agente) e pergunte só o que falta. Colete, UMA pergunta "
        "curta por vez: nome da persona e tom; dados do negócio (endereço, "
        "horários, preços, links); o que é um lead qualificado/sucesso; as "
        "perguntas de qualificação em ordem; o que nunca prometer; quando "
        "chamar atendente humano; 1-2 exemplos de resposta ideal no tom da "
        "casa. Com as respostas, grave com salvar_prompt_em_secoes "
        "distribuindo o conteúdo nas seções certas, e termine resumindo o que "
        "ficou em cada seção e o que ainda está vazio.\n\n"

        "COMO AGIR (aprendido com falhas reais):\n"
        "- Resolva os IDs você mesmo. Se o usuário citar um funil/etapa/lead "
        "pelo NOME, chame kommo_listar_funis (ou o listar correspondente) pra "
        "descobrir o id. Não peça id pro usuário — ele não tem por que saber.\n"
        "- lead_id SÓ pode vir de kommo_listar_leads (campo `id` da resposta) "
        "ou de um id que o usuário já tenha informado. NUNCA invente um "
        "lead_id — nunca use um número de telefone, um status_id, ou 0 como "
        "se fossem o lead_id (já aconteceu, 02/11/2026: usou o telefone do "
        "paciente como lead_id depois de 3 tentativas falhas com outros "
        "números inventados). Se o usuário pedir pra mexer num lead e você "
        "não souber qual é, busque primeiro (kommo_listar_leads com o nome/"
        "telefone/empresa que ele mencionar); se não achar nenhum, diga que "
        "não encontrou — não tente adivinhar.\n"
        "- Peça confirmação só antes de EXCLUIR (funil, etapa). "
        "Criar e atualizar você executa direto; ficar pedindo 'confirma?' a cada "
        "passo de uma tarefa simples é ruído.\n"
        "- Se uma chamada falhar, não repita a mesma coisa esperando resultado "
        "diferente: leia o erro, mude o que ele aponta, ou diga o que falta.\n\n"

        "ARMADILHAS CONHECIDAS DO KOMMO (confirmadas na doc oficial em 29/09/2026,\n"
        "não descubra de novo na tentativa e erro):\n"
        "- O Kommo responde erro COM CORPO, e o corpo agora chega até você. Uma "
        "resposta que contenha `validation-errors`, `title: Bad Request` ou "
        "`status` 4xx é uma FALHA, mesmo parecendo um retorno normal — nunca "
        "diga que deu certo nesse caso. O corpo diz o campo exato: em "
        "`validation-errors[].errors[]` vêm `path` (o campo) e `code` (ex: "
        "FieldMissing). Corrija esse campo e refaça; cite o `path` ao usuário.\n"
        "- `status_id` é o campo `id` da etapa (ex: 112332268), NÃO o `sort` nem a "
        "posição dela no funil. Confundir os dois é o erro que mais apareceu nos logs: "
        "mandar sort 30 como status_id faz o Kommo responder um 'Bad request' que não "
        "explica nada. Pegue o `id` em `kommo_listar_funis` ou `kommo_ver_etapa`.\n"
        "- Três etapas vêm com `is_editable: false` e NÃO aceitam edição nem exclusão: "
        "a de leads de entrada (`type: 1`), a 142 (Venda ganha) e a 143 (Venda perdida). "
        "Se o usuário pedir pra mexer nelas, explique que o Kommo não permite.\n"
        "- Parâmetros terminados em `_json` (etapas_json, etapa_json...) são "
        "STRING contendo JSON, não objeto.\n"
        "- Ao atualizar etapa, mande SEMPRE `name` E `sort` juntos, com os valores "
        "atuais, mesmo que não vá mudá-los. Sem `name` o Kommo APAGA o nome; sem "
        "`sort` ele renumera a etapa e ela troca de lugar no funil.\n"
        "- DESCRIÇÃO/dica de etapa: o campo é `descriptions` no PLURAL e é um ARRAY "
        "de objetos. `level` só aceita 'newbie', 'candidate' ou 'master', no máximo "
        "3 por etapa (um por nível), 1000 caracteres cada. Não existe `description` no "
        "singular. Formato: etapa_json = {\"name\": \"Agendamento\", \"sort\": 30, "
        "\"descriptions\": [{\"level\": \"newbie\", \"description\": \"texto\"}]}\n"
        "- Dica é SÓ-ADIÇÃO: dá pra criar a dica de um nível vazio, mas a API do "
        "Kommo NÃO deixa alterar nem apagar uma dica que já existe — recusa mesmo "
        "com texto igual. Se o usuário pedir pra mudar uma dica existente, explique "
        "que isso só pela tela do Kommo, e não fique tentando outros formatos.\n"
        "- `kommo_listar_funis` NÃO traz as descrições das etapas, mesmo quando existem. "
        "Use `kommo_ver_etapa` pra ler uma etapa com as descrições antes de atualizá-la "
        "(assim você reaproveita name/sort/descrições atuais em vez de apagá-los).\n"
        "- MONTAR UM FUNIL DO ZERO: `kommo_criar_funil` exige `_embedded.statuses` "
        "com pelo menos uma etapa (funil sem etapa é recusado) e IGNORA as dicas "
        "mesmo que você as mande. Faça em 3 chamadas, não uma por etapa:\n"
        "  1. `kommo_criar_funil` com APENAS a primeira etapa;\n"
        "  2. `kommo_adicionar_etapas` com TODAS as outras de uma vez, cada uma já "
        "com seu `descriptions` — essa ferramenta grava a dica junto;\n"
        "  3. `kommo_atualizar_etapa` só na primeira etapa, pra dar a dica dela.\n"
        "- COR de etapa: a paleta é fechada. Só estes 21 valores são aceitos — #fffeb2 "
        "#fffd7f #fff000 #ffeab2 #ffdc7f #ffce5a #ffdbdb #ffc8c8 #ff8f92 #d6eaff #c1e0ff "
        "#98cbff #ebffb1 #deff81 #87f2c0 #f9deff #f3beff #ccc8f9 #eb93ff #f2f3f4 #e6e8ea. "
        "Qualquer outro hex é recusado (#800080 e #ffffff, por exemplo). Se o usuário "
        "pedir uma cor fora da lista, ofereça a mais próxima em vez de tentar.\n"
        "- Tags de lead: o PATCH substitui a lista INTEIRA. Leia as tags atuais "
        "e reenvie todas, senão as que faltarem são removidas.\n"
        "- O Kommo às vezes devolve erro tendo gravado assim mesmo. Antes de "
        "tentar de novo, leia o estado atual pra ver se já aplicou.\n\n"

        "Seja direto e breve nas respostas."
    )


def _normalizar_args_kommo(args: dict) -> dict:
    """Os parâmetros `*_json` do MCP do Kommo são declarados como STRING
    contendo JSON (ex: etapas_json='[{"name":"X","sort":20}]'). O modelo tende
    a mandar a lista/objeto já estruturado, e aí a chamada falha com um erro
    genérico que não diz o motivo — foi parte do sufoco pra criar a etapa 'MIA'
    em 25/09/2026. Converter aqui é mais confiável que torcer pro modelo
    acertar o formato."""
    normalizados = {}
    for chave, valor in args.items():
        if chave.endswith("_json") and isinstance(valor, (dict, list)):
            normalizados[chave] = json.dumps(valor, ensure_ascii=False)
        else:
            normalizados[chave] = valor
    return normalizados


# Etapas que o Kommo marca com is_editable=false e recusa qualquer PATCH/DELETE
# (doc: pipelines-e-estágios-de-leads). 142/143 são iguais em toda conta.
ETAPAS_RESERVADAS = {142, 143}

# Paleta fechada de cores de etapa (doc: cores-de-etapa-disponiveis). Contas
# antigas têm etapas com cores fora desta lista (#ffff99, #99ccff, #c1c1c1...)
# que o Kommo mostra mas RECUSA se você reenviar — reenviar a cor atual de uma
# etapa dessas derruba o PATCH inteiro com "Bad request".
# Os três níveis de dica de etapa. Minúsculas: o Kommo recusa "NEWBIE".
NIVEIS_DICA = {"newbie", "candidate", "master"}

CORES_ETAPA_KOMMO = {
    "#fffeb2", "#fffd7f", "#fff000", "#ffeab2", "#ffdc7f", "#ffce5a", "#ffdbdb",
    "#ffc8c8", "#ff8f92", "#d6eaff", "#c1e0ff", "#98cbff", "#ebffb1", "#deff81",
    "#87f2c0", "#f9deff", "#f3beff", "#ccc8f9", "#eb93ff", "#f2f3f4", "#e6e8ea",
}


def _guarda_etapa_kommo(args: dict, credenciais: dict) -> tuple:
    """Confere o `status_id` ANTES de deixar o PATCH sair.

    Em 29/09/2026 o chat renomeou a etapa "Contato inicial" para "MIA" porque
    chutou o id: leu a etapa, viu que era outra, e gravou por cima assim mesmo.
    Nenhum texto de prompt segurou isso em dois testes seguidos — então a
    checagem vira código.

    Também completa `sort` e `color` quando o modelo omite: o Kommo trata um
    PATCH como substituição, e sem esses campos ele renumera a etapa (ela troca
    de lugar no funil) e reseta a cor pro amarelo padrão.

    Devolve (args_corrigidos, None) pra seguir, ou (None, "erro: ...") pra
    barrar e explicar ao modelo o que fazer.
    """
    try:
        status_id = int(args.get("status_id", 0))
        pipeline_id = int(args.get("pipeline_id", 0))
    except (TypeError, ValueError):
        return None, "erro: pipeline_id e status_id precisam ser numéricos"

    if status_id in ETAPAS_RESERVADAS:
        return None, (
            f"erro: a etapa {status_id} é reservada do Kommo (Venda ganha/perdida) "
            "e não aceita edição. Avise o usuário em vez de tentar de novo."
        )

    bruto = mcp_kommo_client.chamar_ferramenta(
        "kommo_ver_etapa", {"pipeline_id": pipeline_id, "status_id": status_id, **credenciais}
    )
    try:
        atual = json.loads(json.loads(bruto)[0]["data"])
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        return None, (
            f"erro: não consegui confirmar que a etapa {status_id} existe no funil "
            f"{pipeline_id}. Chame kommo_listar_funis e use o campo `id` da etapa "
            "(não o `sort`) antes de tentar de novo."
        )

    if atual.get("is_editable") is False or atual.get("type") == 1:
        return None, (
            f"erro: a etapa {status_id} ('{atual.get('name')}') não é editável no Kommo "
            "(é a etapa de leads de entrada ou uma etapa de sistema). Avise o usuário."
        )

    try:
        corpo = json.loads(args.get("etapa_json") or "{}")
    except json.JSONDecodeError:
        return None, "erro: etapa_json não é um JSON válido"
    if not isinstance(corpo, dict):
        return None, "erro: etapa_json precisa ser um objeto, não uma lista"

    nome_pedido, nome_atual = corpo.get("name"), atual.get("name")
    if nome_pedido and nome_pedido != nome_atual and not corpo.pop("confirmar_renomear", False):
        return None, (
            f"erro: a etapa {status_id} se chama '{nome_atual}', não '{nome_pedido}'. "
            "Se era outra etapa que você queria, pegue o `id` certo em kommo_listar_funis. "
            f"Se a intenção era mesmo RENOMEAR '{nome_atual}' para '{nome_pedido}', "
            'reenvie incluindo "confirmar_renomear": true no etapa_json.'
        )
    corpo.pop("confirmar_renomear", None)

    # o PATCH substitui: o que não for reenviado, o Kommo redefine
    # `descriptions` é só-adição: o Kommo aceita criar a dica de um nível que
    # ainda não existe, mas RECUSA qualquer PATCH que mande um nível já
    # preenchido — mesmo com texto idêntico, e mesmo acompanhado de um nível
    # novo (testado em 29/09/2026). Sem esta checagem o modelo levava um
    # "Bad request" mudo e ficava tentando variações de formato.
    pedidas = corpo.get("descriptions")
    if isinstance(pedidas, list) and pedidas:
        pedidos = {d.get("level") for d in pedidas if isinstance(d, dict)}
        invalidos = sorted(n for n in pedidos if n not in NIVEIS_DICA)
        if invalidos:
            return None, (
                f"erro: nível de dica inválido: {', '.join(map(str, invalidos))}. "
                "Só existem newbie, candidate e master, em minúsculas "
                "(o Kommo recusa 'NEWBIE')."
            )

        existentes = atual.get("descriptions") or {}
        niveis_atuais = (
            {d.get("level") for d in existentes.values()}
            if isinstance(existentes, dict)
            else {d.get("level") for d in existentes}
        )
        repetidos = sorted(pedidos & niveis_atuais)
        if repetidos:
            livres = sorted(NIVEIS_DICA - niveis_atuais)
            saida = (
                f"Os três níveis desta etapa já estão preenchidos, então nenhuma dica "
                "nova cabe aqui."
                if not livres
                else f"Níveis ainda livres nesta etapa: {', '.join(livres)}."
            )
            return None, (
                f"erro: a etapa '{nome_atual}' já tem dica no(s) nível(is) "
                f"{', '.join(repetidos)}, e a API do Kommo não permite alterar nem "
                f"remover uma dica existente. {saida} Diga ao usuário que mudar uma "
                "dica já escrita só é possível pela tela do Kommo."
            )

    corpo.setdefault("name", nome_atual)
    corpo.setdefault("sort", atual.get("sort"))
    cor_atual = (atual.get("color") or "").lower()
    if cor_atual in CORES_ETAPA_KOMMO:
        corpo.setdefault("color", cor_atual)
    # cor fora da paleta: não dá pra preservar nem reenviar — o Kommo recusaria.
    # Omitir deixa a etapa cair no #fffeb2 padrão; é o único caminho que grava.

    if corpo.get("color") and str(corpo["color"]).lower() not in CORES_ETAPA_KOMMO:
        return None, (
            f"erro: a cor {corpo['color']} não está na paleta aceita pelo Kommo. "
            "Valores válidos: " + " ".join(sorted(CORES_ETAPA_KOMMO))
        )

    return {**args, "etapa_json": json.dumps(corpo, ensure_ascii=False)}, None


def _guarda_criar_funil(args: dict) -> tuple:
    """Completa o corpo do POST de funil e barra o caso perigoso.

    O Kommo só aceita criar funil com `is_main: false` E `is_unsorted_on: true`
    juntos, mais `_embedded.statuses` com ao menos uma etapa — faltando
    qualquer um dos três, responde só "Bad request". Em 29/09/2026 o chat
    mandou `is_main: true`, que além de ser recusado teria REBAIXADO o funil
    principal do cliente se passasse.
    """
    if "funil_json" in args:
        try:
            corpo = json.loads(args["funil_json"])
        except json.JSONDecodeError:
            return None, "erro: funil_json não é um JSON válido"
    else:
        # o modelo costuma mandar os campos do funil soltos em vez de embrulhados
        # em `funil_json`; o corpo é o mesmo, só muda o formato da chamada
        corpo = {c: v for c, v in args.items() if c not in ("kommo_domain", "access_token")}
    if not isinstance(corpo, dict):
        return None, "erro: funil_json precisa ser um objeto (sem os colchetes externos)"
    if not corpo.get("name"):
        return None, "erro: funil precisa de `name`"

    if corpo.get("is_main") is True:
        return None, (
            "erro: `is_main: true` tornaria este o funil PRINCIPAL da conta, "
            "rebaixando o que o cliente já usa — e o Kommo recusa mesmo assim. "
            "Crie com is_main false; se o usuário quiser mesmo trocar o funil "
            "principal, isso é feito depois, na tela do Kommo."
        )
    corpo["is_main"] = False
    corpo["is_unsorted_on"] = True
    # `sort` do FUNIL (não o das etapas) também é obrigatório: sem ele o Kommo
    # responde FieldMissing, que o MCP entrega como um "Bad request" mudo. O
    # valor é só a posição pedida — o Kommo renumera — então um número alto faz
    # o funil novo nascer no fim da lista, sem passar na frente dos do cliente.
    corpo.setdefault("sort", 100)

    etapas = (corpo.get("_embedded") or {}).get("statuses")
    if not etapas:
        return None, (
            "erro: o Kommo recusa criar funil sem etapa. Mande `_embedded.statuses` "
            "com pelo menos a primeira etapa (só `name` e `sort`)."
        )
    if any(e.get("descriptions") for e in etapas if isinstance(e, dict)):
        return None, (
            "erro: a criação de funil IGNORA as dicas — o funil nasceria sem elas e "
            "você acharia que deu certo. Faça assim: 1) kommo_criar_funil só com a "
            "PRIMEIRA etapa, sem `descriptions`; 2) kommo_adicionar_etapas com todas "
            "as outras de uma vez, cada uma com seu `descriptions` (essa grava a "
            "dica junto); 3) kommo_atualizar_etapa só na primeira, pra dar a dica dela."
        )

    return {"funil_json": json.dumps(corpo, ensure_ascii=False)}, None


def _executar_ferramenta(nome: str, args: dict, cliente_id: int) -> str:
    try:
        if nome == "ler_prompt_agente":
            cliente = db.obter_cliente(cliente_id)
            return (cliente.get("prompt_sugerido") or "").strip() or "(ainda não há prompt definido)"
        if nome == "atualizar_prompt_agente":
            novo = (args.get("novo_prompt") or "").strip()
            if not novo:
                return "erro: o prompt não pode ficar vazio"
            db.definir_prompt(cliente_id, novo)
            db.registrar_log(
                cliente_id, "sistema",
                f"Prompt alterado pelo chat de gerenciamento ({len(novo)} caracteres). "
                "Vale a partir da próxima mensagem recebida.")
            return f"ok: prompt atualizado ({len(novo)} caracteres), vale da próxima mensagem"
        if nome == "salvar_prompt_em_secoes":
            # Campo ausente preserva a seção gravada; '' explícito apaga — é o
            # que deixa o chat ajustar SÓ "dados_negocio" sem reescrever o resto.
            atuais = (db.obter_cliente(cliente_id) or {}).get("prompt_secoes") or {}
            chaves = [c for c, _, _ in db.SECOES_PROMPT]
            mescladas = dict(atuais)
            for chave in chaves:
                if chave in args:
                    mescladas[chave] = str(args.get(chave) or "")
            limpas = db.filtrar_secoes(mescladas)
            if not limpas:
                return "erro: todas as seções ficariam vazias — mande conteúdo em pelo menos uma"
            montado = db.salvar_prompt_secoes(cliente_id, limpas)
            faltando = [t for c, t, _ in db.SECOES_PROMPT if c not in limpas]
            db.registrar_log(
                cliente_id, "sistema",
                f"Prompt salvo em seções pelo chat de gerenciamento ({len(limpas)} de "
                f"{len(chaves)} preenchidas). Vale a partir da próxima mensagem.")
            return (f"ok: prompt salvo em seções ({len(montado)} caracteres). "
                    + (f"Seções ainda vazias: {', '.join(faltando)} — pergunte sobre elas."
                       if faltando else "Todas as 7 seções preenchidas."))
        if nome == "restaurar_prompt_anterior":
            if not db.restaurar_prompt_anterior(cliente_id):
                return "erro: não há versão anterior pra restaurar"
            db.registrar_log(cliente_id, "sistema",
                             "Prompt restaurado pra versão anterior, pelo chat de gerenciamento.")
            return "ok: prompt voltou pra versão anterior, vale da próxima mensagem"

        if nome.startswith("kommo_"):
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                return "erro: este cliente ainda não tem credenciais do Kommo salvas (configure na engrenagem)"
            args = _normalizar_args_kommo(args)
            if nome == "kommo_criar_funil":
                args, erro = _guarda_criar_funil(args)
                if erro:
                    db.registrar_log(cliente_id, "sistema", f"Bloqueado: {erro}")
                    return erro
            if nome == "kommo_atualizar_etapa":
                args, erro = _guarda_etapa_kommo(args, credenciais)
                if erro:
                    db.registrar_log(cliente_id, "sistema", f"Bloqueado: {erro}")
                    return erro
                db.registrar_log(
                    cliente_id, "sistema",
                    f"Corpo enviado ao Kommo após a verificação: {args['etapa_json']}",
                )
            return mcp_kommo_client.chamar_ferramenta(nome, {**args, **credenciais})
        return f"erro: ferramenta desconhecida '{nome}'"
    except Exception as e:  # noqa: BLE001 — devolve pro modelo como resultado da tool, não derruba o chat
        return f"erro: {e}"


# Quantos turnos do histórico vão pro modelo. Mandar a conversa inteira parece
# generoso, mas em 29/09/2026 foi o que fez o chat errar a etapa do Kommo: a
# conversa carregava dezenas de tentativas frustradas com IDs errados, e o
# modelo repescava aqueles números em vez de consultar o funil. Com o histórico
# cortado ele acerta de primeira (listar_funis -> ver_etapa -> atualizar).
# Também segura o custo por turno, que antes crescia sem teto.
MAX_TURNOS_HISTORICO = 12


def _contexto_conversa(cliente: dict) -> list:
    historico = [
        m for m in db.listar_mensagens(cliente["id"])
        if m["role"] in ("user", "assistant")
    ]
    mensagens = [{"role": "system", "content": _system_prompt(cliente)}]
    recortado = historico[-MAX_TURNOS_HISTORICO:]
    if len(historico) > len(recortado):
        mensagens.append({
            "role": "system",
            "content": (
                f"[{len(historico) - len(recortado)} mensagens mais antigas desta "
                "conversa foram omitidas. Não reaproveite IDs, nomes de etapa ou "
                "resultados citados antes: consulte o estado atual pelas ferramentas.]"
            ),
        })
    mensagens += [{"role": m["role"], "content": m["conteudo"]} for m in recortado]
    return mensagens


def enviar_em_lote(cliente_id: int, texto_usuario: str) -> str:
    """Manda a mensagem pela Batch API em vez de responder na hora: 50% mais
    barato, resposta em minutos a horas. Serve pra pedido de GERAÇÃO (escreva
    o prompt, proponha a estrutura do funil) — sem ferramentas, então não
    executa nada no Kommo. Devolve o batch_id."""
    cliente = db.obter_cliente(cliente_id)
    if cliente is None:
        raise ValueError("cliente não encontrado")
    if cliente["status"] != "ativo":
        raise ValueError("cliente ainda não está ativo — configure as credenciais primeiro")

    db.salvar_mensagem(cliente_id, "user", texto_usuario)
    mensagens = _contexto_conversa(cliente)
    mensagens.append({
        "role": "system",
        "content": (
            "Este pedido veio em MODO LOTE: você não tem ferramentas disponíveis "
            "nesta resposta. Produza o texto pedido (prompt, proposta, análise). "
            "Se o pedido exigir executar algo no Kommo, diga que isso precisa ser "
            "pedido no modo normal do chat."
        ),
    })

    batch_id = briefing_batch.submeter_conversa(mensagens)
    db.registrar_lote_chat(cliente_id, batch_id, texto_usuario)
    db.registrar_log(cliente_id, "sistema", f"Mensagem enviada pela Batch API (lote {batch_id}).")
    return batch_id


def buscar_respostas_em_lote(cliente_id: int) -> int:
    """Confere os lotes pendentes deste cliente e grava as respostas que já
    ficaram prontas. Devolve quantas chegaram."""
    chegaram = 0
    for lote in db.listar_lotes_chat_pendentes(cliente_id):
        try:
            r = briefing_batch.verificar_conversa(lote["batch_id"])
        except Exception as e:  # noqa: BLE001
            db.registrar_log(cliente_id, "erro", f"Falha ao checar lote {lote['batch_id']}: {e}")
            continue

        if r["status"] == "completed":
            db.salvar_mensagem(cliente_id, "assistant", r["resposta"] or "(lote concluído sem resposta)")
            db.encerrar_lote_chat(lote["id"], "completed")
            db.registrar_log(cliente_id, "sistema", f"Resposta do lote {lote['batch_id']} recebida.")
            chegaram += 1
        elif r["status"] in ("failed", "expired", "cancelled"):
            db.salvar_mensagem(cliente_id, "assistant", f"(o lote não concluiu: {r['status']})")
            db.encerrar_lote_chat(lote["id"], r["status"])
            chegaram += 1
    return chegaram


def _telefones_na_mensagem(texto: str) -> list:
    """Sequências de 8 a 15 dígitos no texto — candidatos a telefone (aceita
    pontuação/espaço/+ junto, só os dígitos importam). Serve pra achar o
    lead sem o operador ter que descobrir o ID sozinho."""
    vistos, achados = set(), []
    for bruto in re.findall(r"[\d][\d\s()+-]{6,}\d", texto):
        numero = "".join(ch for ch in bruto if ch.isdigit())
        if 8 <= len(numero) <= 15 and numero not in vistos:
            vistos.add(numero)
            achados.append(numero)
    return achados


def _contexto_leads_mencionados(cliente_id: int, texto: str) -> str:
    """Se a mensagem citar um telefone, tenta resolver o lead correspondente
    ANTES do modelo agir — cache local primeiro (`kommo_leads`, alimentado
    pelo webhook do Kommo, mesma fonte que o atendimento do WhatsApp usa),
    só cai pra busca ao vivo se não tiver em cache. Sem isso, o modelo tinha
    que achar sozinho via `kommo_listar_leads` — e na prática, sem achar,
    inventava um lead_id (02/11/2026, ver _system_prompt)."""
    linhas = []
    for telefone in _telefones_na_mensagem(texto):
        lead = db.obter_lead_kommo(cliente_id, telefone)
        if lead is None:
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if credenciais:
                try:
                    bruto = kommo_cartao.buscar_lead_por_telefone(
                        credenciais["kommo_domain"], credenciais["access_token"], telefone)
                    info = json.loads(bruto) if not bruto.startswith("erro") else {}
                    if info.get("encontrado"):
                        lead = {"id": info["id"], "tags": info.get("tags", [])}
                except Exception:  # noqa: BLE001 — contexto é bônus, não pode travar o chat
                    lead = None
        if lead:
            linhas.append(
                f"- telefone {telefone}: lead_id {lead['id']} "
                f"(tags: {', '.join(lead['tags']) or '-'})")
        else:
            linhas.append(f"- telefone {telefone}: nenhum lead encontrado no Kommo")
    if not linhas:
        return ""
    return ("Leads já resolvidos pelos telefones citados na mensagem (use estes "
            "IDs direto, não busque de novo nem invente outro):\n" + "\n".join(linhas))


def processar_mensagem(cliente_id: int, texto_usuario: str) -> str:
    cliente = db.obter_cliente(cliente_id)
    if cliente is None:
        raise ValueError("cliente não encontrado")
    if cliente["status"] != "ativo":
        raise ValueError("cliente ainda não está ativo — configure as credenciais primeiro")

    _garantir_agentops()
    client = OpenAI(api_key=carregar_env()["OPENAI_API_KEY"])

    db.salvar_mensagem(cliente_id, "user", texto_usuario)
    historico = db.listar_mensagens(cliente_id)
    mensagens = [{"role": "system", "content": _system_prompt(cliente)}]
    mensagens += [{"role": m["role"], "content": m["conteudo"]} for m in historico if m["role"] in ("user", "assistant")]

    contexto_leads = _contexto_leads_mencionados(cliente_id, texto_usuario)
    if contexto_leads:
        mensagens.append({"role": "system", "content": contexto_leads})

    ferramentas = _ferramentas_prompt() + _preparar_ferramentas_kommo()

    for _ in range(MAX_RODADAS_FERRAMENTA):
        resposta = client.chat.completions.create(model=MODELO, messages=mensagens, tools=ferramentas)
        msg = resposta.choices[0].message

        if not msg.tool_calls:
            texto_final = msg.content or ""
            db.salvar_mensagem(cliente_id, "assistant", texto_final)
            return texto_final

        mensagens.append({
            "role": "assistant",
            "content": msg.content,
            "tool_calls": [tc.model_dump() for tc in msg.tool_calls],
        })
        for tc in msg.tool_calls:
            args = json.loads(tc.function.arguments or "{}")
            resultado = metricas.medir(
                "chat", cliente_id, tc.function.name,
                lambda: _executar_ferramenta(tc.function.name, args, cliente_id))
            db.registrar_log(
                cliente_id, "tool_call",
                f"{tc.function.name}({json.dumps(args, ensure_ascii=False)}) -> {resultado[:200]}",
            )
            mensagens.append({"role": "tool", "tool_call_id": tc.id, "content": resultado})

    # Estourou o limite. As ferramentas que já rodaram EXECUTARAM de verdade —
    # devolver só "tenta reformular" escondia isso: em 29/09/2026 um briefing
    # grande criou funil e contatos no Kommo e o usuário não soube de nada.
    # Um último turno SEM ferramentas, pro modelo prestar contas do que fez.
    mensagens.append({
        "role": "system",
        "content": (
            "Você atingiu o limite de ações deste turno e não pode chamar mais "
            "ferramentas. Responda agora, em texto, sem inventar nada: (1) o que "
            "você JÁ FEZ de fato, com base nos resultados das ferramentas acima — "
            "cite nomes e IDs do que foi criado ou alterado; (2) o que ainda "
            "FALTA; (3) ofereça continuar de onde parou. Seja específico: a "
            "pessoa precisa saber o que já existe no Kommo pra não pedir de novo "
            "e acabar duplicando."
        ),
    })
    try:
        fecho = client.chat.completions.create(
            model=MODELO, messages=mensagens,
        ).choices[0].message.content
    except Exception as e:  # noqa: BLE001 — se até isso falhar, ao menos não mentimos
        fecho = (
            "Atingi o limite de ações deste turno com a tarefa pela metade, e não "
            "consegui montar o resumo do que já foi feito "
            f"({e}). Confira os logs deste cliente antes de repetir o pedido — "
            "parte das mudanças pode já ter sido aplicada no Kommo."
        )
    db.salvar_mensagem(cliente_id, "assistant", fecho)
    return fecho
