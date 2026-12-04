"""Juiz (LLM) que relê a conversa do agente com um paciente/lead e aponta
problema — "o agente seguiu o próprio prompt?" — pra quem gerencia o cliente
não precisar ler cada conversa pra descobrir isso.

Só fala com a OpenAI, não grava nada (quem chama decide o que fazer com o
veredito — ver `servidor.py`: `/clientes/<id>/qa/rodar`). Chamada síncrona,
não Batch API: o volume por rodada é pequeno (`db.contatos_pendentes_de_qa`
já limita) e quem chama precisa da resposta na hora, pro botão do painel.
"""
import json
import pathlib
import sys

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))
sys.path.insert(0, str(RAIZ))

from config import carregar_env  # noqa: E402

from openai import OpenAI  # noqa: E402

MODELO = "gpt-4o-mini"

SEVERIDADES = ("ok", "atencao", "critico")

INSTRUCAO = """Você avalia a qualidade de um atendimento automático de WhatsApp.

Abaixo vêm as INSTRUÇÕES que o agente recebeu (o que ele deveria fazer) e a
CONVERSA real dele com o paciente/lead. Julgue só se o agente seguiu as
próprias instruções e atendeu bem — não dê opinião sobre as instruções em si.

Aponte problema real, concreto, com base no que está escrito — nunca invente
ou suponha o que "provavelmente" aconteceu fora do texto.

Marque "critico" quando o agente: contradisse a si mesmo, inventou uma
informação que não estava nas instruções, ignorou uma pergunta direta do
paciente, ou quebrou uma regra explícita das instruções.
Marque "atencao" quando o tom ficou ruim, uma resposta ficou confusa ou
incompleta, ou o agente repetiu pergunta que o paciente já tinha respondido —
mas sem o risco das categorias acima.
Marque "ok" quando não há nada digno de nota.

Devolva SÓ um JSON (sem comentário, sem markdown) no formato exato:
{{"severidade": "ok"|"atencao"|"critico", "problemas": ["string", ...], "resumo": "string"}}

"problemas" é uma lista curta (pode ser vazia) de apontamentos de uma frase
cada. "resumo" é 1 a 2 frases explicando o veredito — vazio não serve, mesmo
pra "ok" diga por que está ok (ex: "respondeu a pergunta e seguiu o roteiro
de agendamento").

INSTRUÇÕES DO AGENTE:
{prompt_cliente}

CONVERSA (role "user" é o paciente, "assistant" é o agente):
{conversa}
"""


def _formatar_conversa(mensagens: list) -> str:
    linhas = []
    for m in mensagens:
        quem = "paciente" if m["role"] == "user" else "agente"
        if m["role"] not in ("user", "assistant"):
            continue
        linhas.append(f"{quem}: {m['conteudo']}")
    return "\n".join(linhas)


def avaliar_conversa(prompt_cliente: str, mensagens: list) -> dict | None:
    """Pede pro modelo julgar a conversa. Devolve
    {"severidade", "problemas", "resumo"} ou None se a chamada falhar ou a
    resposta vier fora do formato — não dá pra inventar veredito, quem chama
    decide se tenta de novo depois (ver `db.contatos_pendentes_de_qa`, que
    não marca como avaliado até `registrar_avaliacao_qa` rodar)."""
    conversa = _formatar_conversa(mensagens)
    if not conversa.strip():
        return None

    client = OpenAI(api_key=carregar_env()["OPENAI_API_KEY"])
    instrucao = INSTRUCAO.format(
        prompt_cliente=(prompt_cliente or "(nenhuma instrução cadastrada)").strip()[:6000],
        conversa=conversa,
    )

    try:
        r = client.chat.completions.create(
            model=MODELO,
            messages=[{"role": "user", "content": instrucao}],
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        veredito = json.loads(r.choices[0].message.content)
    except Exception:  # noqa: BLE001 — chamada/parse ruim não pode travar o lote
        return None

    if veredito.get("severidade") not in SEVERIDADES:
        return None
    if not isinstance(veredito.get("problemas"), list):
        veredito["problemas"] = []
    if not str(veredito.get("resumo") or "").strip():
        return None

    return {
        "severidade": veredito["severidade"],
        "problemas": [str(p) for p in veredito["problemas"]],
        "resumo": str(veredito["resumo"]).strip(),
    }


# --- sugestão de melhoria de prompt baseada no QA ---------------------------
# Fecha o ciclo do QA sem deixar a IA mexer sozinha em algo que afeta TODO
# paciente de um cliente: propõe, nunca aplica — quem aplica de verdade é
# `db.definir_prompt` (via PUT /clientes/<id>/prompt no painel), com o mesmo
# backup/restauração que já existe pra qualquer troca manual de prompt.

LIMIAR_PROBLEMAS_PARA_SUGESTAO = 3

INSTRUCAO_MELHORIA = """Você ajuda a melhorar o prompt de um agente de WhatsApp a
partir de problemas reais encontrados em avaliações de qualidade das conversas
dele.

Abaixo vêm o PROMPT ATUAL (as instruções que o agente segue hoje) e uma lista
de PROBLEMAS RECORRENTES apontados em conversas reais. Proponha uma versão
revisada do prompt que resolva esses problemas especificamente — preserve tudo
que já funciona (tom, regras, formato) e mude só o necessário pra parar de
causar os problemas listados. Não invente regra nova que os problemas não
pedem.

Devolva SÓ um JSON (sem comentário, sem markdown) no formato exato:
{{"prompt_sugerido": "string", "motivo": "string"}}

"prompt_sugerido" é o prompt completo e final, pronto pra substituir o atual
— não um resumo nem um trecho. "motivo" é 2 a 4 frases dizendo exatamente o
que mudou e por quê, citando os problemas que cada mudança resolve — é o que
a pessoa lê pra decidir se aplica sem precisar comparar as duas versões linha
por linha.

PROMPT ATUAL:
{prompt_atual}

PROBLEMAS RECORRENTES:
{problemas}
"""


def _formatar_problemas(problemas: list) -> str:
    linhas = []
    for p in problemas:
        linhas.append(f"- {p['resumo']}")
        for item in (p.get("problemas") or []):
            linhas.append(f"    · {item}")
    return "\n".join(linhas)


INSTRUCAO_FATIAR = """Você organiza o prompt de um agente de WhatsApp em seções.

Abaixo vem o prompt atual, em texto corrido. Distribua TODO o conteúdo dele
nas seções a seguir, sem inventar nada novo e sem perder nenhuma informação —
se algo não couber em nenhuma seção, ponha na mais próxima. Seção sem
conteúdo no texto original fica como string vazia (""), nunca invente.

As seções (use exatamente estas chaves):
- "identidade": quem é a persona — nome, empresa, tom de voz.
- "dados_negocio": endereço, horários, preços, links, formas de pagamento.
- "objetivo": o que é sucesso na conversa (lead qualificado, agendamento...).
- "fluxo": as perguntas de qualificação, em ordem.
- "regras": o que nunca fazer/prometer; políticas; assuntos proibidos.
- "humano": quando transferir pra atendente humano.
- "exemplos": exemplos de pergunta→resposta no tom da casa.

Devolva SÓ um JSON (sem comentário, sem markdown) com essas 7 chaves.

PROMPT ATUAL:
{prompt_atual}
"""


def fatiar_prompt_em_secoes(prompt_atual: str) -> dict | None:
    """Fase 1 do prompt estruturado (04/12/2026): fatia o prompt em texto
    livre nas 7 seções canônicas (ver db.SECOES_PROMPT). Devolve o dict de
    seções ou None em falha — NUNCA grava nada: quem chama mostra o resultado
    no formulário pra pessoa revisar e salvar, porque um fatiamento errado
    gravado direto viraria o prompt de produção sem ninguém conferir."""
    import db

    texto = (prompt_atual or "").strip()
    if not texto:
        return None

    client = OpenAI(api_key=carregar_env()["OPENAI_API_KEY"])
    try:
        r = client.chat.completions.create(
            model=MODELO,
            messages=[{"role": "user", "content":
                       INSTRUCAO_FATIAR.format(prompt_atual=texto[:12000])}],
            temperature=0.1,
            response_format={"type": "json_object"},
        )
        secoes = json.loads(r.choices[0].message.content)
    except Exception:  # noqa: BLE001 — chamada/parse ruim não pode quebrar o painel
        return None

    limpas = db.filtrar_secoes(secoes if isinstance(secoes, dict) else {})
    return limpas or None


INSTRUCAO_MELHORIA_SECOES = """Você ajuda a melhorar o prompt de um agente de
WhatsApp a partir de problemas reais encontrados em avaliações de qualidade
das conversas dele. O prompt deste agente é organizado em SEÇÕES.

Abaixo vêm as SEÇÕES ATUAIS (JSON) e uma lista de PROBLEMAS RECORRENTES
apontados em conversas reais. Proponha as seções revisadas, resolvendo esses
problemas especificamente — preserve tudo que já funciona e mude só o
necessário. Mantenha intactas as seções que os problemas não tocam. Não
invente regra nova que os problemas não pedem.

As chaves possíveis são: "identidade", "dados_negocio", "objetivo", "fluxo",
"regras", "humano", "exemplos".

Devolva SÓ um JSON (sem comentário, sem markdown) no formato exato:
{{"secoes": {{...todas as seções, revisadas ou intactas...}}, "motivo": "string"}}

"motivo" é 2 a 4 frases dizendo QUAIS seções mudaram e por quê, citando os
problemas que cada mudança resolve.

SEÇÕES ATUAIS:
{secoes_atuais}

PROBLEMAS RECORRENTES:
{problemas}
"""


def sugerir_melhoria_prompt(prompt_atual: str, problemas: list,
                            secoes_atuais: dict | None = None) -> dict | None:
    """Lê os problemas recorrentes encontrados pelo QA (ver
    `db.qa_problemas_pendentes`) e propõe um ajuste de prompt que os
    endereça. Devolve {"prompt_sugerido", "motivo"} — e, quando o cliente usa
    prompt em seções (`secoes_atuais`), também {"secoes"} com a revisão
    estruturada (o prompt_sugerido vem montado delas). None se a chamada
    falhar ou vier fora do formato — quem chama só marca os problemas como
    usados (`db.marcar_qa_usada_em_sugestao`) depois de uma sugestão válida
    vir de volta, pra não perder o dado numa falha de rede/parse."""
    import db

    if not problemas:
        return None

    client = OpenAI(api_key=carregar_env()["OPENAI_API_KEY"])
    if secoes_atuais:
        instrucao = INSTRUCAO_MELHORIA_SECOES.format(
            secoes_atuais=json.dumps(secoes_atuais, ensure_ascii=False)[:6000],
            problemas=_formatar_problemas(problemas),
        )
    else:
        instrucao = INSTRUCAO_MELHORIA.format(
            prompt_atual=(prompt_atual or "(nenhum prompt cadastrado ainda)").strip()[:6000],
            problemas=_formatar_problemas(problemas),
        )

    try:
        r = client.chat.completions.create(
            model=MODELO,
            messages=[{"role": "user", "content": instrucao}],
            temperature=0.3,
            response_format={"type": "json_object"},
        )
        sugestao = json.loads(r.choices[0].message.content)
    except Exception:  # noqa: BLE001 — chamada/parse ruim não pode quebrar o painel
        return None

    motivo = str(sugestao.get("motivo") or "").strip()

    if secoes_atuais:
        secoes = db.filtrar_secoes(sugestao.get("secoes")
                                   if isinstance(sugestao.get("secoes"), dict) else {})
        if not secoes or not motivo:
            return None
        return {"prompt_sugerido": db.montar_prompt_das_secoes(secoes),
                "motivo": motivo, "secoes": secoes}

    prompt_sugerido = str(sugestao.get("prompt_sugerido") or "").strip()
    if not prompt_sugerido or not motivo:
        return None

    return {"prompt_sugerido": prompt_sugerido, "motivo": motivo}
