#!/usr/bin/env python3
"""Backend web do painel de gerenciamento de agentes de IA (A5 Ecossistema).

    python3 servidor.py                 # sobe em 0.0.0.0:8099
    python3 servidor.py --porta 9001

Biblioteca padrão só (mesmo padrão de catalogo-brtw/servidor_pagamento.py —
sem framework). Fluxo:

    GET  /saude                     liveness/readiness — ÚNICA rota sem auth
    GET  /                        index.html
    GET  /clientes                  lista clientes (dashboard)
    POST /clientes                  cria cliente "rascunho" (passo 1: só o nome)
    GET  /clientes/<id>              detalhe de um cliente
    GET  /clientes/<id>/logs          últimas entradas de log desse cliente
    PUT  /clientes/<id>/credenciais    grava Kommo + chave OpenAI e marca o
                                       cliente ativo — a credencial OpenAI é
                                       CRIADA aqui (projeto próprio), não
                                       selecionada de uma lista. Desde
                                       15/10/2026 não existe mais clone de
                                       workflow no n8n: o worker_agente.py lê
                                       tudo direto do Postgres.
    GET  /clientes/<id>/mensagens      histórico do chat
    POST /clientes/<id>/chat           manda mensagem pro chat (agente_chat.py)

Todas as rotas (menos /saude) exigem basic auth — este sistema edita workflow
n8n e CRM de cliente real, e gasta crédito da OpenAI. Sem PAINEL_SENHA
configurada, o servidor recusa tudo (falha fechada, igual à API de ingestão do
projeto Petição).
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import pathlib
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))
sys.path.insert(0, str(RAIZ))

import agente_chat  # noqa: E402
import agente_geral  # noqa: E402
import db  # noqa: E402
import kommo_cartao  # noqa: E402
import mcp_cliente  # noqa: E402
import worker_agente  # noqa: E402
import mcp_kommo_client  # noqa: E402
import monitor_fila  # noqa: E402
import openai_admin  # noqa: E402
import pocketbase_client  # noqa: E402
import google_agenda  # noqa: E402
import qa_atendimento  # noqa: E402
import cofre  # noqa: E402
import evolution_client  # noqa: E402
from config import carregar_env  # noqa: E402

ENV = carregar_env()
USUARIO_ESPERADO = ENV.get("PAINEL_USUARIO", "admin").strip()
SENHA_ESPERADA = ENV.get("PAINEL_SENHA", "").strip()
# Hash em vez de senha em claro no ambiente (04/12/2026, a pedido do Fernando):
# com PAINEL_SENHA_SHA256 definida, o ambiente guarda só o hash — quem vê as
# variáveis do Coolify não vê a senha. Gerar com:
#   python3 -c "import hashlib;print(hashlib.sha256(input().encode()).hexdigest())"
# Nota: isto vale pra senha (só comparamos). Token de Kommo/Google/OpenAI não
# tem como ser hash — precisamos ENVIAR o valor pra API deles — então esses
# são cifrados no cofre (Fernet), que é a proteção certa pra segredo de uso.
SENHA_HASH_ESPERADA = ENV.get("PAINEL_SENHA_SHA256", "").strip().lower()

# O schema é criado na subida, mas um banco fora do ar não pode derrubar o
# container em loop — /saude reporta o problema e o Coolify mostra como não
# saudável, o que é mais fácil de diagnosticar que um crash-loop.
try:
    db.garantir_schema()
except Exception as e:  # noqa: BLE001
    sys.stderr.write(f"[servidor] AVISO: falha ao garantir schema no banco: {e}\n")

ROTA_CLIENTE_ID = re.compile(r"^/clientes/(\d+)$")
# Nome da tag de IA ativa, por cliente. O comportamento é geral; o nome é
# convenção de cada CRM (ver worker_agente.tag_ia_de).
ROTA_CLIENTE_TAG_IA = re.compile(r"^/clientes/(\d+)/tag-ia$")
# Modelo da OpenAI do atendimento, por cliente (vazio = padrão do sistema).
# Existe pro teste A/B: troca num cliente só, compara QA/consumo, depois decide.
ROTA_CLIENTE_MODELO = re.compile(r"^/clientes/(\d+)/modelo-agente$")
# Prompt estruturado em seções (Fase 1, 04/12/2026). O salvar grava as seções
# E o texto montado em prompt_sugerido; o fatiar só PROPÕE seções a partir do
# texto livre atual — nunca grava, a pessoa revisa no formulário e salva.
ROTA_CLIENTE_PROMPT_SECOES = re.compile(r"^/clientes/(\d+)/prompt-secoes$")
ROTA_CLIENTE_PROMPT_FATIAR = re.compile(r"^/clientes/(\d+)/prompt-secoes/fatiar$")
# Interruptor das ferramentas do Cartão do Lead no agente (chat sempre ativo).
ROTA_CLIENTE_KOMMO_CARTAO = re.compile(r"^/clientes/(\d+)/kommo-cartao$")
# Conector Google Agenda (OAuth 3 pernas — ver google_agenda.py).
ROTA_CLIENTE_GOOGLE_AGENDA = re.compile(r"^/clientes/(\d+)/google-agenda$")
ROTA_CLIENTE_GOOGLE_CONECTAR = re.compile(r"^/clientes/(\d+)/google-agenda/conectar$")
ROTA_CLIENTE_GOOGLE_DESCONECTAR = re.compile(r"^/clientes/(\d+)/google-agenda/desconectar$")
# Funis da conta Kommo do cliente, pro select da tela — digitar id de funil na
# mão é como digitar path de MCP: erra.
ROTA_CLIENTE_FUNIS = re.compile(r"^/clientes/(\d+)/funis$")
ROTA_CLIENTE_LOGS = re.compile(r"^/clientes/(\d+)/logs$")
ROTA_CLIENTE_CREDENCIAIS = re.compile(r"^/clientes/(\d+)/credenciais$")
ROTA_CLIENTE_MENSAGENS = re.compile(r"^/clientes/(\d+)/mensagens$")
ROTA_CLIENTE_CHAT = re.compile(r"^/clientes/(\d+)/chat$")
ROTA_CLIENTE_IMAGEM = re.compile(r"^/clientes/(\d+)/imagem$")
# Atendimento (ARQUITETURA-AGENTE.md): conversas do agente com os pacientes,
# separadas do chat do painel — que é o operador falando SOBRE o cliente.
ROTA_CLIENTE_CONTATOS = re.compile(r"^/clientes/(\d+)/contatos$")
ROTA_CONTATO_ID = re.compile(r"^/contatos/(\d+)$")
ROTA_CONTATO_MENSAGENS = re.compile(r"^/contatos/(\d+)/mensagens$")
ROTA_CONTATO_STATUS = re.compile(r"^/contatos/(\d+)/status$")
# Zera a memória de uma conversa sem apagar o contato (ver db.limpar_conversa).
ROTA_CONTATO_RESET = re.compile(r"^/contatos/(\d+)/reset$")
# QA de atendimento: um juiz (LLM) relê a conversa e aponta problema — ver
# qa_atendimento.py. /qa/rodar-todos existe pra já deixar pronto o alvo de um
# futuro Schedule Trigger do n8n (mesmo padrão do resumo de atendimento acima).
ROTA_CLIENTE_QA_RODAR = re.compile(r"^/clientes/(\d+)/qa/rodar$")
ROTA_CONTATO_QA_RESOLVER = re.compile(r"^/contatos/(\d+)/qa/resolver$")
ROTA_QA_RODAR_TODOS = re.compile(r"^/qa/rodar-todos$")
# Sugestão de melhoria de prompt baseada em problemas recorrentes do QA —
# só sugere, quem aplica é a rota de prompt que já existe (ver mais abaixo).
ROTA_CLIENTE_QA_PENDENTES = re.compile(r"^/clientes/(\d+)/qa/pendentes$")
ROTA_CLIENTE_QA_SUGERIR_MELHORIA = re.compile(r"^/clientes/(\d+)/qa/sugerir-melhoria$")
ROTA_CLIENTE_QA_DESCARTAR_SUGESTAO = re.compile(r"^/clientes/(\d+)/qa/descartar-sugestao$")
ROTA_FILA = re.compile(r"^/fila$")
ROTA_CLIENTE_CONSUMO = re.compile(r"^/clientes/(\d+)/consumo$")
ROTA_CLIENTE_PROMPT = re.compile(r"^/clientes/(\d+)/prompt$")
ROTA_CLIENTE_RESTAURAR_PROMPT = re.compile(r"^/clientes/(\d+)/restaurar-prompt$")
# WhatsApp: criar a instância e conectar pelo QR, sem sair do painel. O passo
# mais esquecido era o webhook — instância conectada sem webhook recebe
# mensagem e não entrega a ninguém, o que parece "o agente não respondeu".
ROTA_CLIENTE_WHATSAPP = re.compile(r"^/clientes/(\d+)/whatsapp$")
ROTA_CLIENTE_WHATSAPP_DESCONECTAR = re.compile(r"^/clientes/(\d+)/whatsapp/desconectar$")
# Mais de um WhatsApp no mesmo agente (28/11/2026): POST em ROTA_CLIENTE_WHATSAPP
# agora SEMPRE cria uma instância ADICIONAL; reconectar uma que já existe (QR
# novo, reapontar webhook) precisa dizer qual, por isso a rota própria.
ROTA_CLIENTE_WHATSAPP_RECONECTAR = re.compile(r"^/clientes/(\d+)/whatsapp/reconectar$")
ROTA_CLIENTE_ATIVO = re.compile(r"^/clientes/(\d+)/ativo$")
# Follow-up agendado: se o paciente para de responder depois de uma mensagem
# da IA, ela tenta reengajar sozinha — tempo de espera configurável por
# cliente (ver db.contatos_elegiveis_para_follow_up). /follow-up/rodar-todos
# existe pra já deixar pronto o alvo de um Schedule Trigger do n8n, mesmo
# padrão do QA e do resumo de atendimento.
ROTA_CLIENTE_FOLLOW_UP = re.compile(r"^/clientes/(\d+)/follow-up$")
ROTA_FOLLOW_UP_RODAR_TODOS = re.compile(r"^/follow-up/rodar-todos$")
# Resumo periódico de atendimento, mandado num grupo do WhatsApp por cliente
# (quem dispara o envio é um Schedule Trigger no n8n, chamando estas rotas).
ROTA_CLIENTE_GRUPO_AVISO = re.compile(r"^/clientes/(\d+)/grupo-aviso$")
ROTA_CLIENTE_RESUMO = re.compile(r"^/clientes/(\d+)/resumo$")
# Relatório de atendimento (handoff + tempo de resposta humana de verdade —
# ver eventos_atendimento em db.py). `/<dias>` opcional, padrão 30.
ROTA_CLIENTE_ATENDIMENTO_RELATORIO = re.compile(r"^/clientes/(\d+)/atendimento-relatorio(?:/(\d+))?$")
# Diagnóstico do Kommo (01/11/2026) — testar a busca por telefone e ver o
# cartão de um lead sem precisar mandar mensagem de WhatsApp a cada
# tentativa, nem esperar redeploy. Só leitura, usa a credencial já salva.
ROTA_CLIENTE_KOMMO_TELEFONE = re.compile(r"^/clientes/(\d+)/kommo/telefone/([\d+ ()-]+)$")
ROTA_CLIENTE_KOMMO_LEAD = re.compile(r"^/clientes/(\d+)/kommo/lead/(\d+)$")
ROTA_CLIENTE_KOMMO_CONTATO = re.compile(r"^/clientes/(\d+)/kommo/contato/(\d+)$")
ROTA_CLIENTE_KOMMO_WEBHOOK = re.compile(r"^/clientes/(\d+)/kommo/webhook$")
# Recebedor do webhook do Kommo — NÃO passa pela autenticação Basic normal
# (o Kommo não manda essas credenciais); o token no path é a autenticação.
ROTA_WEBHOOK_KOMMO = re.compile(r"^/webhooks/kommo/(\d+)/([A-Za-z0-9_-]+)$")
ROTA_CLIENTES_AVISO = re.compile(r"^/clientes-aviso$")
# Visão agregada de todos os clientes — quantas vezes cada ferramenta é
# chamada, quanto demora, quanto falha (ver metricas.py). `/metricas/<dias>`
# é opcional (padrão 7) — path, não query string, pro mesmo padrão das
# outras rotas daqui.
ROTA_METRICAS = re.compile(r"^/metricas(?:/(\d+))?$")
# Ferramentas por cliente: integração nova vira MCP novo no n8n, e aqui se
# escolhe quem usa o quê. O catálogo é descoberto do próprio n8n.
# Agente geral: número da A5 por onde o próprio cliente pede mudanças no
# agente dele. A autorização é o cadastro de demandantes, nada mais.
ROTA_GERAL = re.compile(r"^/geral$")
ROTA_GERAL_DEMANDANTES = re.compile(r"^/geral/demandantes$")
# Grupos que a instância do agente geral participa — pra escolher o destino
# do resumo periódico de atendimento sem caçar JID na mão (ver index.html).
ROTA_GERAL_GRUPOS = re.compile(r"^/geral/grupos$")
ROTA_GERAL_DESCONECTAR = re.compile(r"^/geral/desconectar$")
ROTA_MCPS_CATALOGO = re.compile(r"^/mcps$")
ROTA_CLIENTE_MCPS = re.compile(r"^/clientes/(\d+)/mcps$")
# Conector HTTP genérico (27/11/2026) — sem catálogo de descoberta automática
# (não existe "n8n" pra escanear aqui, é cadastro manual), por isso só a rota
# por cliente, sem equivalente a ROTA_MCPS_CATALOGO.
ROTA_CLIENTE_CONECTORES_HTTP = re.compile(r"^/clientes/(\d+)/conectores-http$")
# Arquivos que o agente envia. O arquivo em si fica no PocketBase, com leitura
# pública — por isso não há rota de download aqui: o painel tem senha e a
# Evolution, que baixa, não sabe autenticar.
ROTA_CLIENTE_MIDIAS = re.compile(r"^/clientes/(\d+)/midias$")
# Projeto da OpenAI por cliente, SEM depender de Kommo nem de clonagem. Antes
# isso só acontecia dentro de PUT /credenciais, que exige Kommo e dispara o
# clone inteiro — herança do desenho antigo. Quem só queria medir consumo
# ficava preso num 400, sem nem log pra explicar.
ROTA_CLIENTE_OPENAI = re.compile(r"^/clientes/(\d+)/openai$")


def _com_imagem(cliente: dict) -> dict:
    """Acrescenta a URL pública da imagem. Fica aqui, e não no db.py, porque
    montar a URL depende do PocketBase — o banco só guarda o vínculo."""
    if not cliente:
        return cliente
    cliente["imagem_url"] = pocketbase_client.url_publica(
        cliente.get("imagem_pb_record_id"), cliente.get("imagem_pb_filename")
    )
    return cliente


# Saber O QUE está rodando em produção não era possível: o Coolify não
# redeploya sozinho a cada push, e a única forma de descobrir se um commit
# tinha subido era reproduzir o bug. `/saude` passa a dizer.
#
# O commit vem de variável de ambiente porque a imagem não leva o .git dentro
# (ver .dockerignore). O Coolify injeta SOURCE_COMMIT nos deploys de git; se
# não vier, `no_ar_desde` já responde "houve redeploy depois de tal hora?".
VERSAO = (
    os.environ.get("SOURCE_COMMIT")
    or os.environ.get("APP_COMMIT")
    or "desconhecida"
)[:12]
SUBIU_EM = datetime.now(timezone.utc).isoformat(timespec="seconds")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, formato, *args):
        sys.stderr.write(f"[servidor] {self.address_string()} - {formato % args}\n")

    def _responder_json(self, status: int, corpo: dict):
        payload = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _ler_corpo(self) -> dict:
        tamanho = int(self.headers.get("Content-Length", 0))
        bruto = self.rfile.read(tamanho) if tamanho else b"{}"
        return json.loads(bruto)

    def _webhook_kommo(self, cliente_id: int, token: str):
        """Recebe os eventos do Kommo (form-urlencoded, não JSON — é assim
        que o Kommo manda webhook): "lead criado" (add_lead), "lead
        atualizado" (update_lead, inclui tag mudando) e "etapa do funil
        mudou" (status_lead) — ver registro em `_responder_json` mais
        abaixo. Nos três casos o payload só traz o lead_id; o estado de
        verdade (telefone, tags, etapa) vem de uma consulta à parte (ver
        kommo_cartao.telefone_e_tags_do_lead), e o que mudou é descoberto
        comparando com o que `kommo_leads` já tinha guardado.

        Responde 200 na hora, antes de processar: o Kommo espera resposta
        rápida e reenvia em retry se não receber — processar primeiro e
        responder depois arriscaria o Kommo achar que falhou e mandar de
        novo o que já deu certo."""
        tamanho = int(self.headers.get("Content-Length", 0))
        bruto = self.rfile.read(tamanho) if tamanho else b""
        self._responder_json(200, {"ok": True})

        if not db.webhook_kommo_token_confere(cliente_id, token):
            return
        credenciais = db.obter_credenciais_kommo(cliente_id)
        if not credenciais:
            return

        campos = urllib.parse.parse_qs(bruto.decode("utf-8", "replace"))
        ids_lead = sorted({
            v[0] for k, v in campos.items()
            if re.match(r"^leads\[(add|update|status)\]\[\d+\]\[id\]$", k) and v
        })
        for lead_id in ids_lead:
            try:
                self._processar_lead_kommo(cliente_id, credenciais, lead_id)
            except Exception as e:  # noqa: BLE001 — um lead falhando não pode travar os outros
                db.registrar_log(cliente_id, "erro",
                                 f"[webhook kommo] falha ao processar lead {lead_id}: {e}")

    def _processar_lead_kommo(self, cliente_id: int, credenciais: dict, lead_id: str):
        bruto_info = kommo_cartao.telefone_e_tags_do_lead(
            credenciais["kommo_domain"], credenciais["access_token"], lead_id)
        if bruto_info.startswith("erro"):
            raise RuntimeError(bruto_info)
        info = json.loads(bruto_info)
        telefone = info.get("telefone", "")
        tags, status_id, pipeline_id = (info.get("tags", []), info.get("status_id"),
                                        info.get("pipeline_id"))
        if not telefone:
            db.registrar_log(cliente_id, "sistema",
                             f"[webhook kommo] lead {lead_id} sem telefone cadastrado no "
                             "contato — não dá pra ligar a um contato do WhatsApp.")
            return
        if not db.existe_contato(cliente_id, telefone):
            # Uma conta Kommo normalmente serve vários funis, não só o do
            # WhatsApp — processar (e marcar tag em) um lead cujo telefone
            # nunca falou com a IA mexeria em gente fora do nosso escopo. Sem
            # log: pro cliente com Kommo bem movimentado isso é o caso comum,
            # não uma falha (01/11/2026, a pedido do Fernando).
            return

        anterior = db.obter_lead_kommo_por_id(cliente_id, lead_id)
        if anterior is None:
            # Primeira vez que vemos este lead (normalmente o "lead criado",
            # mas também cobre um "update"/"status" de um lead que nasceu
            # antes do webhook existir) — provisiona a tag como no contato
            # novo via WhatsApp (_provisionar_tag_ia_ativa), só que aqui a
            # gente já tem o lead_id, sem precisar buscar por telefone.
            cliente_fn = db.obter_cliente(cliente_id) or {}
            tag_ia = worker_agente.tag_ia_de(cliente_fn)
            if (tag_ia not in tags
                    and not worker_agente._fora_do_funil(cliente_fn, pipeline_id)
                    and not worker_agente._fora_da_etapa(cliente_fn, status_id)
                    and worker_agente.TAG_TRANSFERIDO_ATENDENTE not in tags):
                resultado = kommo_cartao.adicionar_tag(
                    credenciais["kommo_domain"], credenciais["access_token"],
                    lead_id, tag_ia, ", ".join(tags))
                if resultado.startswith("erro"):
                    raise RuntimeError(resultado)
                tags = json.loads(resultado).get("tags_agora", tags + [tag_ia])
            db.salvar_lead_kommo(cliente_id, telefone, int(lead_id), tags, status_id, pipeline_id)
            db.registrar_evento_lead_kommo(cliente_id, lead_id, telefone, "criado",
                                           {"tags": tags, "status_id": status_id,
                                            "pipeline_id": pipeline_id})
            db.registrar_log(cliente_id, "sistema",
                             f"[webhook kommo] lead {lead_id} novo: telefone {telefone}, "
                             f"tags {tags or '-'}.")
            return

        mudancas = {}
        if set(anterior["tags"]) != set(tags):
            mudancas["tags"] = {"antes": anterior["tags"], "depois": tags}
        if anterior["status_id"] != status_id or anterior["pipeline_id"] != pipeline_id:
            mudancas["etapa"] = {
                "antes": {"status_id": anterior["status_id"], "pipeline_id": anterior["pipeline_id"]},
                "depois": {"status_id": status_id, "pipeline_id": pipeline_id},
            }
        if not mudancas:
            return  # webhook chegou (ex: edição de campo que não rastreamos) mas nada que importa mudou
        if "etapa" in mudancas:
            # Lead ENTROU na etapa configurada: é agora que a IA passa a valer
            # para ele. Só acontece quando há etapa configurada — sem ela, a
            # primeira mensagem já marcou, e re-marcar a cada movimentação
            # desfaria a decisão de quem tirou a tag à mão.
            cliente_fn = db.obter_cliente(cliente_id) or {}
            tag_ia = worker_agente.tag_ia_de(cliente_fn)
            if (tag_ia and worker_agente.etapa_ia_de(cliente_fn)
                    and not worker_agente._fora_da_etapa(cliente_fn, status_id)
                    and not worker_agente._fora_do_funil(cliente_fn, pipeline_id)
                    and tag_ia not in tags
                    and worker_agente.TAG_TRANSFERIDO_ATENDENTE not in tags):
                resultado = kommo_cartao.adicionar_tag(
                    credenciais["kommo_domain"], credenciais["access_token"],
                    str(lead_id), tag_ia, ", ".join(tags))
                if resultado.startswith("erro"):
                    db.registrar_log(cliente_id, "erro",
                                     f"[webhook kommo] lead {lead_id} entrou na etapa da IA, "
                                     f"mas a tag falhou: {resultado}")
                else:
                    tags = json.loads(resultado).get("tags_agora", tags + [tag_ia])
                    mudancas["tags"] = {"antes": anterior["tags"], "depois": tags}
                    db.registrar_log(cliente_id, "sistema",
                                     f"[webhook kommo] lead {lead_id} entrou na etapa da IA "
                                     f"({status_id}): tag '{tag_ia}' marcada.")
        db.salvar_lead_kommo(cliente_id, telefone, int(lead_id), tags, status_id, pipeline_id)
        db.registrar_evento_lead_kommo(cliente_id, lead_id, telefone, "mudou", mudancas)
        db.registrar_log(cliente_id, "sistema",
                         f"[webhook kommo] lead {lead_id} mudou: {mudancas}")

    # --- autenticação -------------------------------------------------

    def _credencial_confere(self) -> bool:
        if not (SENHA_ESPERADA or SENHA_HASH_ESPERADA):
            return False  # falha fechada: sem senha configurada, ninguém entra
        cabecalho = self.headers.get("Authorization", "")
        if not cabecalho.startswith("Basic "):
            return False
        try:
            usuario, _, senha = base64.b64decode(cabecalho[6:]).decode("utf-8").partition(":")
        except Exception:  # noqa: BLE001 — header malformado é só credencial inválida
            return False
        if not hmac.compare_digest(usuario, USUARIO_ESPERADO):
            return False
        # Hash tem prioridade: definiu PAINEL_SENHA_SHA256, é ela que vale —
        # a comparação continua compare_digest pra não vazar nada por tempo.
        if SENHA_HASH_ESPERADA:
            digerida = hashlib.sha256(senha.encode("utf-8")).hexdigest()
            return hmac.compare_digest(digerida, SENHA_HASH_ESPERADA)
        return hmac.compare_digest(senha, SENHA_ESPERADA)

    def _autenticado(self) -> bool:
        """Chamada no início de todo handler. Devolve False já tendo respondido
        401 — quem chamou só precisa dar `return`."""
        if self._credencial_confere():
            return True
        if not (SENHA_ESPERADA or SENHA_HASH_ESPERADA):
            sys.stderr.write("[servidor] PAINEL_SENHA/PAINEL_SENHA_SHA256 não "
                             "configuradas — recusando tudo\n")
        corpo = b'{"error":"nao autorizado"}'
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Agentes de IA"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)
        return False

    def _pagina_simples(self, status: int, titulo: str, texto: str):
        """Paginazinha pro navegador do dono da agenda no fim do OAuth —
        quem chega ali não está logado no painel, só precisa saber se deu."""
        html = (f"<!doctype html><meta charset='utf-8'>"
                f"<body style='font:16px/1.6 sans-serif;background:#0a0a0c;"
                f"color:#e4e4e7;display:grid;place-items:center;height:100vh'>"
                f"<div style='max-width:420px;text-align:center'>"
                f"<h2>{titulo}</h2><p>{texto}</p></div>").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def _callback_google(self, state: str, code: str, erro: str):
        if erro:
            self._pagina_simples(400, "Autorização cancelada",
                                 "A agenda NÃO foi conectada. Pode fechar esta "
                                 "janela e tentar de novo pelo painel.")
            return
        cliente_id = db.resolver_estado_google(state) if state else None
        if not cliente_id or not code:
            self._pagina_simples(400, "Link vencido",
                                 "Este link de autorização expirou ou já foi "
                                 "usado. Gere outro pelo painel.")
            return
        try:
            refresh = google_agenda.trocar_codigo(code)
        except google_agenda.GoogleAgendaErro as e:
            db.registrar_log(cliente_id, "erro", f"Google Agenda: {e}")
            self._pagina_simples(502, "Não deu certo",
                                 "O Google recusou a troca do código. Tente de "
                                 "novo pelo painel; o erro ficou no log.")
            return
        db.salvar_google_refresh(cliente_id, refresh)
        google_agenda.esquecer_cliente(cliente_id)
        db.registrar_log(cliente_id, "sistema",
                         "Google Agenda conectada — o agente ganhou as "
                         "ferramentas de agenda na próxima mensagem.")
        self._pagina_simples(200, "Agenda conectada ✅",
                             "Pronto! O assistente já pode consultar horários "
                             "e marcar eventos. Pode fechar esta janela.")

    def _servir_arquivo(self, caminho: pathlib.Path, content_type: str):
        if not caminho.exists():
            self._responder_json(404, {"error": "não encontrado"})
            return
        conteudo = caminho.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(conteudo)))
        # Sem isto o navegador segura o index.html por heurística e cada
        # deploy de tela vira suporte de "dá um Ctrl+F5" (04/12/2026). O HTML
        # é um arquivo só e pequeno; revalidar a cada F5 custa nada.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(conteudo)

    # --- GET ---------------------------------------------------------

    def do_GET(self):
        # /saude fica ANTES da auth: o healthcheck do Coolify/Docker não tem
        # credencial, e um health que responde 401 marcaria o container como
        # quebrado mesmo estando de pé.
        if self.path == "/saude":
            try:
                db.listar_clientes()
            except Exception as e:  # noqa: BLE001
                self._responder_json(503, {"status": "degradado", "banco": str(e)})
                return
            self._responder_json(200, {
                "status": "ok", "banco": "ok",
                "versao": VERSAO, "no_ar_desde": SUBIU_EM,
            })
            return

        # Callback do OAuth do Google, ANTES da auth: quem chega aqui é o
        # navegador do DONO DA AGENDA (cliente da A5), redirecionado pelo
        # Google — ele não tem a senha do painel. O `state` de uso único é o
        # que amarra o retorno a um pedido feito de dentro do painel.
        if self.path.startswith("/oauth/google"):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._callback_google(
                (params.get("state") or [""])[0],
                (params.get("code") or [""])[0],
                (params.get("error") or [""])[0])
            return

        if not self._autenticado():
            return

        if self.path == "/" or self.path == "/index.html":
            self._servir_arquivo(RAIZ / "index.html", "text/html; charset=utf-8")
            return

        m = ROTA_CLIENTE_GOOGLE_AGENDA.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            self._responder_json(200, {
                "configurado": google_agenda.configurado(),
                "conectado": bool(db.obter_google_refresh(cliente_id)),
            })
            return
        if self.path == "/clientes":
            self._responder_json(200, {"clientes": [_com_imagem(c) for c in db.listar_clientes()]})
            return

        m = ROTA_CLIENTE_LOGS.match(self.path)
        if m:
            self._responder_json(200, {"logs": db.listar_logs(int(m.group(1)))})
            return

        m = ROTA_CLIENTE_MENSAGENS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            # Poll-on-read: não há worker em segundo plano, então a resposta de
            # um lote só é buscada quando alguém pede as mensagens. Quem chama
            # de tempos em tempos é a própria tela do chat (ver index.html),
            # enquanto `lotes_pendentes` for maior que zero.
            try:
                agente_chat.buscar_respostas_em_lote(cliente_id)
            except Exception as e:  # noqa: BLE001 — não impede de mostrar o histórico
                sys.stderr.write(f"[servidor] falha ao checar lotes do chat: {e}\n")
            self._responder_json(200, {
                "mensagens": db.listar_mensagens(cliente_id),
                "lotes_pendentes": len(db.listar_lotes_chat_pendentes(cliente_id)),
            })
            return

        m = ROTA_CLIENTE_CONTATOS.match(self.path)
        if m:
            self._responder_json(200, {"contatos": db.listar_contatos(int(m.group(1)))})
            return

        m = ROTA_CONTATO_MENSAGENS.match(self.path)
        if m:
            contato_id = int(m.group(1))
            contato = db.obter_contato(contato_id)
            if contato is None:
                self._responder_json(404, {"error": "contato não encontrado"})
                return
            self._responder_json(200, {
                "contato": contato,
                "mensagens": db.listar_mensagens_agente(contato_id, limite=200),
                "qa": db.obter_avaliacao_qa_atual(contato_id),
            })
            return

        if ROTA_FILA.match(self.path):
            self._responder_json(200, monitor_fila.resumo())
            return

        m = ROTA_CLIENTE_WHATSAPP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            instancias = db.listar_instancias_evolution_do_cliente(cliente_id)
            if not evolution_client.disponivel():
                self._responder_json(200, {"instancias": instancias})
                return
            saida = []
            for inst in instancias:
                try:
                    saida.append({**inst, "status": evolution_client.status(inst["instancia"]),
                                 "webhook": evolution_client.obter_webhook(inst["instancia"])})
                except evolution_client.EvolutionError as e:
                    saida.append({**inst, "status": f"erro: {e}"})
            self._responder_json(200, {"instancias": saida,
                                       "webhook_esperado": evolution_client.url_do_trilho()})
            return

        if ROTA_GERAL.match(self.path):
            inst = agente_geral.instancia_configurada()
            estado = "não configurada"
            if inst and evolution_client.disponivel():
                try:
                    estado = evolution_client.status(inst)
                except evolution_client.EvolutionError as e:
                    estado = f"erro: {e}"
            self._responder_json(200, {
                "instancia": inst, "status": estado,
                "demandantes": db.listar_demandantes(),
                "clientes": [{"id": c["id"], "nome": c["cliente_nome"]}
                             for c in db.listar_clientes()]})
            return

        if ROTA_GERAL_GRUPOS.match(self.path):
            inst = agente_geral.instancia_configurada()
            if not inst or not evolution_client.disponivel():
                self._responder_json(200, {"grupos": [], "erro":
                    "instância do agente geral ainda não configurada"})
                return
            try:
                self._responder_json(200, {"grupos": evolution_client.listar_grupos(inst)})
            except evolution_client.EvolutionError as e:
                # Vira lista vazia + motivo, não erro: a tela cai pro campo de
                # texto manual quando isto falha (ver index.html).
                self._responder_json(200, {"grupos": [], "erro": str(e)})
            return

        if ROTA_MCPS_CATALOGO.match(self.path):
            try:
                catalogo = mcp_cliente.catalogo()
            except Exception as e:  # noqa: BLE001 — n8n fora do ar é informação, não erro do painel
                self._responder_json(200, {"mcps": [], "erro": str(e)[:200]})
                return
            # Quem já usa cada MCP: a tela precisa disso pra não deixar ligar a
            # base de conhecimento de um cliente no agente de outro. O nome do
            # MCP não diz de quem ele é, e um clique vazaria dado entre clientes.
            usos = db.quem_usa_cada_mcp()
            for m in catalogo:
                m["em_uso_por"] = usos.get(m["path"], [])
            self._responder_json(200, {"mcps": catalogo})
            return

        m = ROTA_CLIENTE_MCPS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            ligados = db.listar_mcps_do_cliente(cliente_id)
            # o token não volta pra tela: ela não precisa dele pra nada
            for x in ligados:
                x["tem_token"] = bool(x.pop("token", ""))
            self._responder_json(200, {"mcps": ligados})
            return

        m = ROTA_CLIENTE_CONECTORES_HTTP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            conectores = db.listar_conectores_http_do_cliente(cliente_id)
            # mesmo cuidado do MCP: o token não volta pra tela
            for x in conectores:
                x["tem_token"] = bool(x.pop("token", ""))
            self._responder_json(200, {"conectores": conectores})
            return

        m = ROTA_CLIENTE_FUNIS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                self._responder_json(200, {"funis": [], "aviso": "cliente sem Kommo cadastrado"})
                return
            try:
                d = kommo_cartao._chamar(  # noqa: SLF001 — leitura de infra, não ferramenta do agente
                    credenciais["kommo_domain"], credenciais["access_token"],
                    "GET", "/api/v4/leads/pipelines")
            except Exception as e:  # noqa: BLE001 — Kommo fora não derruba a tela
                self._responder_json(502, {"error": f"Kommo não respondeu: {str(e)[:200]}"})
                return
            pipelines = (d.get("_embedded") or {}).get("pipelines") or []
            funis = [{"id": f["id"], "nome": f.get("name", "")} for f in pipelines]
            # Etapas por funil, do MESMO payload (vêm embutidas): é o que
            # permite o select de etapa sem outra chamada ao Kommo.
            etapas = {str(f["id"]): [{"id": e["id"], "nome": e.get("name", "")}
                                     for e in (f.get("_embedded") or {}).get("statuses") or []]
                      for f in pipelines}
            cli = db.obter_cliente(cliente_id) or {}
            self._responder_json(200, {
                "funis": funis,
                "etapas": etapas,
                "selecionado": int(cli.get("kommo_funil_id") or 0),
                "etapa_selecionada": int(cli.get("kommo_etapa_ia_id") or 0),
            })
            return

        m = ROTA_CLIENTE_MIDIAS.match(self.path)
        if m:
            itens = db.listar_midias_do_cliente(int(m.group(1)))
            for x in itens:
                x["url"] = pocketbase_client.url_midia(
                    x.pop("pb_record_id", ""), x.pop("pb_filename", ""))
            self._responder_json(200, {"midias": itens})
            return

        m = ROTA_CLIENTE_CONSUMO.match(self.path)
        if m:
            cliente = db.obter_cliente(int(m.group(1)))
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            # Sem projeto, a causa muda conforme o estado do cliente, e dizer
            # a errada manda a pessoa procurar no lugar errado: num cliente
            # recém-criado não é herança nenhuma, é só um passo que falta.
            projeto = cliente.get("openai_projeto_id") or ""
            if not projeto:
                if cliente["status"] == "rascunho":
                    motivo = ("Este cliente ainda não tem credenciais salvas. Abra a "
                              "engrenagem, deixe o campo da chave da OpenAI VAZIO e salve — "
                              "aí o painel cria o projeto dele e o consumo passa a aparecer aqui.")
                elif not openai_admin.disponivel():
                    motivo = ("OPENAI_ADMIN_KEY não está configurada no servidor, então o "
                              "painel não consegue criar projeto por cliente.")
                else:
                    motivo = ("Este cliente foi configurado com uma chave da OpenAI colada à "
                              "mão, ou antes da separação por projeto. Salve as credenciais de "
                              "novo com o campo da chave VAZIO pra ele ganhar projeto próprio.")
                self._responder_json(200, {"disponivel": False, "motivo": motivo, "dias": 30})
                return
            self._responder_json(200, openai_admin.consumo_do_projeto(projeto))
            return

        if ROTA_CLIENTES_AVISO.match(self.path):
            self._responder_json(200, {"clientes": db.listar_clientes_com_grupo_aviso()})
            return

        m = ROTA_METRICAS.match(self.path)
        if m:
            dias = int(m.group(1)) if m.group(1) else 7
            self._responder_json(200, {"metricas": db.agregado_metricas_ferramentas(dias)})
            return

        m = ROTA_CLIENTE_RESUMO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            self._responder_json(200, {
                "cliente_nome": cliente["cliente_nome"],
                "grupo": cliente.get("whatsapp_grupo_aviso") or "",
                **db.resumo_atendimento(cliente_id),
            })
            return

        m = ROTA_CLIENTE_ATENDIMENTO_RELATORIO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            dias = int(m.group(2)) if m.group(2) else 30
            self._responder_json(200, db.relatorio_atendimento(cliente_id, dias))
            return

        m = ROTA_CLIENTE_KOMMO_TELEFONE.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                self._responder_json(404, {"error": "cliente sem Kommo cadastrado"})
                return
            bruto = kommo_cartao.buscar_lead_por_telefone(
                credenciais["kommo_domain"], credenciais["access_token"], m.group(2))
            self._responder_json(200, json.loads(bruto) if not bruto.startswith("erro")
                                 else {"erro": bruto})
            return

        m = ROTA_CLIENTE_KOMMO_LEAD.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                self._responder_json(404, {"error": "cliente sem Kommo cadastrado"})
                return
            bruto = kommo_cartao.consultar_cartao_lead(
                credenciais["kommo_domain"], credenciais["access_token"], m.group(2))
            self._responder_json(200, json.loads(bruto) if not bruto.startswith("erro")
                                 else {"erro": bruto})
            return

        m = ROTA_CLIENTE_KOMMO_CONTATO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                self._responder_json(404, {"error": "cliente sem Kommo cadastrado"})
                return
            bruto = kommo_cartao.consultar_contato(
                credenciais["kommo_domain"], credenciais["access_token"], m.group(2))
            self._responder_json(200, json.loads(bruto) if not bruto.startswith("erro")
                                 else {"erro": bruto})
            return

        m = ROTA_CLIENTE_QA_PENDENTES.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            contagem = len(db.qa_problemas_pendentes(cliente_id))
            self._responder_json(200, {
                "contagem": contagem,
                "limiar": qa_atendimento.LIMIAR_PROBLEMAS_PARA_SUGESTAO,
            })
            return

        m = ROTA_CLIENTE_ID.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            self._responder_json(200, _com_imagem(cliente))
            return

        self._responder_json(404, {"error": "não encontrado"})

    # --- POST --------------------------------------------------------

    def do_POST(self):
        m = ROTA_WEBHOOK_KOMMO.match(self.path)
        if m:
            self._webhook_kommo(int(m.group(1)), m.group(2))
            return

        if not self._autenticado():
            return

        m = ROTA_CLIENTE_TAG_IA.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            corpo = self._ler_corpo()
            atual = db.definir_tag_ia(cliente_id, str(corpo.get("tag", "")))
            funil = 0
            if "funil_id" in corpo:
                try:
                    funil = int(corpo.get("funil_id") or 0)
                except (TypeError, ValueError):
                    funil = 0
                db.definir_funil_ia(cliente_id, funil)
            etapa = 0
            if "etapa_id" in corpo:
                try:
                    etapa = int(corpo.get("etapa_id") or 0)
                except (TypeError, ValueError):
                    etapa = 0
                # Etapa pertence a um funil: com "todos os funis" ela não
                # significa nada e guardá-la só criaria um filtro fantasma.
                if not funil:
                    etapa = 0
                db.definir_etapa_ia(cliente_id, etapa)
            db.registrar_log(cliente_id, "sistema",
                             f"Tag de IA ativa agora é '{atual or '(sem tag)'}'"
                             + (f", restrita ao funil {funil}" if funil else ", valendo em todos os funis")
                             + (f", etapa {etapa}" if etapa else "")
                             + ". Vale para as próximas marcações; leads já marcados "
                               "com o nome anterior continuam como estão.")
            cli = db.obter_cliente(cliente_id) or {}
            self._responder_json(200, {
                "tag": atual,
                "funil_id": int(cli.get("kommo_funil_id") or 0),
                "etapa_id": int(cli.get("kommo_etapa_ia_id") or 0),
            })
            return

        m = ROTA_CLIENTE_MODELO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            modelo = str(self._ler_corpo().get("modelo", "")).strip()
            # Formato de id de modelo da OpenAI, nada além: isto vai direto no
            # `model=` de toda chamada do atendimento — um typo aqui derruba a
            # conversa com erro 404 da API, então melhor recusar na porta.
            if modelo and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", modelo):
                self._responder_json(400, {"error": "nome de modelo inválido"})
                return
            salvo = db.definir_modelo_agente(cliente_id, modelo)
            db.registrar_log(cliente_id, "sistema",
                             f"Modelo do atendimento agora é "
                             f"'{salvo or '(padrão do sistema)'}'. Vale a partir "
                             "da próxima mensagem; o chat do painel e o QA "
                             "continuam no padrão.")
            self._responder_json(200, {"modelo": salvo})
            return

        m = ROTA_CLIENTE_KOMMO_CARTAO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            ligado = bool(self._ler_corpo().get("no_atendimento"))
            db.definir_kommo_cartao_atendimento(cliente_id, ligado)
            db.registrar_log(cliente_id, "sistema",
                             "Ferramentas do Kommo (Cartão do Lead) "
                             + ("LIGADAS" if ligado else "DESLIGADAS")
                             + " no atendimento. No chat do painel seguem ativas. "
                               "Vale a partir da próxima mensagem.")
            self._responder_json(200, {"no_atendimento": ligado})
            return

        m = ROTA_CLIENTE_GOOGLE_CONECTAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            if not google_agenda.configurado():
                self._responder_json(400, {"error":
                    "GOOGLE_OAUTH_CLIENT_ID/SECRET não configurados no ambiente do engine"})
                return
            url = google_agenda.url_consentimento(db.criar_estado_google(cliente_id))
            self._responder_json(200, {"url": url})
            return

        m = ROTA_CLIENTE_GOOGLE_DESCONECTAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            db.remover_google_refresh(cliente_id)
            google_agenda.esquecer_cliente(cliente_id)
            db.registrar_log(cliente_id, "sistema",
                             "Google Agenda desconectada — as ferramentas de "
                             "agenda saem do agente na próxima mensagem.")
            self._responder_json(200, {"ok": True})
            return

        m = ROTA_CLIENTE_PROMPT_FATIAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            texto = (cliente.get("prompt_sugerido") or "").strip()
            if not texto:
                self._responder_json(400, {"error": "este cliente ainda não tem prompt pra organizar"})
                return
            # Trava aprendida no AlbaCar (04/12/2026): o fatiador lê no máximo
            # ~12k caracteres — num prompt de 40k ele fatiou só o começo e a
            # proposta salva perdeu 97% do conteúdo (recuperado pelo backup).
            # Melhor recusar na porta do que organizar perdendo pedaço.
            if len(texto) > 12000:
                self._responder_json(400, {
                    "error": f"prompt grande demais pro organizador automático "
                             f"({len(texto)} caracteres; o limite é 12000) — "
                             "organizar esse exige trabalho manual, por partes"})
                return
            secoes = qa_atendimento.fatiar_prompt_em_secoes(texto)
            if not secoes:
                self._responder_json(502, {"error": "falha ao organizar o prompt, tente de novo"})
                return
            # Só proposta: nada é gravado até a pessoa revisar e salvar.
            self._responder_json(200, {"secoes": secoes})
            return

        m = ROTA_CLIENTE_PROMPT_SECOES.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            secoes = self._ler_corpo().get("secoes")
            if not isinstance(secoes, dict):
                self._responder_json(400, {"error": "corpo precisa de 'secoes' (objeto)"})
                return
            limpas = db.filtrar_secoes(secoes)
            if not limpas:
                self._responder_json(400, {"error": "todas as seções vieram vazias — escreva pelo menos uma"})
                return
            montado = db.salvar_prompt_secoes(cliente_id, limpas)
            faltando = [t for c, t, _ in db.SECOES_PROMPT if c not in limpas]
            db.registrar_log(cliente_id, "sistema",
                             f"Prompt salvo em seções ({len(limpas)} de "
                             f"{len(db.SECOES_PROMPT)} preenchidas). Vale da "
                             "próxima mensagem em diante.")
            self._responder_json(200, {
                "prompt": montado, "caracteres": len(montado),
                "faltando": faltando,
            })
            return

        if ROTA_GERAL.match(self.path):
            if not evolution_client.disponivel():
                self._responder_json(503, {"error": "EVOLUTION_URL/EVOLUTION_APIKEY não configuradas"})
                return
            nome = agente_geral.instancia_configurada() or "a5-central"
            try:
                if not evolution_client.existe(nome):
                    criada = evolution_client.criar_instancia(nome)
                    db.definir_config(agente_geral.CHAVE_INSTANCIA, nome)
                    self._responder_json(200, {**criada, "novo": True})
                    return
                evolution_client.definir_webhook(nome)
                db.definir_config(agente_geral.CHAVE_INSTANCIA, nome)
                estado = evolution_client.status(nome)
                if estado == "open":
                    self._responder_json(200, {"nome": nome, "status": estado, "conectada": True})
                    return
                self._responder_json(200, {"nome": nome, "status": estado,
                                           "conectada": False, **evolution_client.obter_qr(nome)})
                return
            except evolution_client.EvolutionError as e:
                self._responder_json(502, {"error": str(e)})
                return

        if ROTA_GERAL_DESCONECTAR.match(self.path):
            nome = agente_geral.instancia_configurada()
            if not nome or not evolution_client.disponivel():
                self._responder_json(400, {"error": "a5-central não tem WhatsApp conectado"})
                return
            try:
                evolution_client.desconectar_instancia(nome)
            except evolution_client.EvolutionError as e:
                self._responder_json(502, {"error": str(e)})
                return
            self._responder_json(200, {"desconectado": True})
            return

        if ROTA_GERAL_DEMANDANTES.match(self.path):
            corpo = self._ler_corpo()
            tel = "".join(ch for ch in str(corpo.get("id_whatsapp", "")) if ch.isdigit())
            cliente_id = int(corpo.get("cliente_id") or 0)
            if not tel or not cliente_id or db.obter_cliente(cliente_id) is None:
                self._responder_json(400, {"error": "telefone e cliente são obrigatórios"})
                return
            db.salvar_demandante(tel, cliente_id, str(corpo.get("nome", "")),
                                 bool(corpo.get("ativo", True)))
            db.registrar_log(
                cliente_id, "sistema",
                f"{tel} autorizado a pedir mudanças neste agente pelo WhatsApp da A5.")
            self._responder_json(200, {"salvo": True})
            return

        m = ROTA_CLIENTE_MIDIAS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            corpo = self._ler_corpo()
            nome = str(corpo.get("nome", "")).strip()
            if not nome:
                self._responder_json(400, {"error":
                    "dê um nome ao arquivo: é por ele que o agente escolhe o "
                    "que enviar, então 'vídeo de preparo do exame' funciona e "
                    "'arquivo1' não"})
                return
            try:
                conteudo = base64.b64decode(str(corpo.get("conteudo", "")), validate=True)
            except Exception:  # noqa: BLE001 — base64 quebrado vindo da tela
                self._responder_json(400, {"error": "conteúdo do arquivo inválido"})
                return
            if not conteudo:
                self._responder_json(400, {"error": "o arquivo chegou vazio"})
                return
            if not pocketbase_client.configurado():
                self._responder_json(503, {"error":
                    "PocketBase não configurado (POCKETBASE_URL/ADMIN_EMAIL/"
                    "ADMIN_PASSWORD) — é lá que os arquivos ficam"})
                return

            mimetype = str(corpo.get("mimetype", "")).strip() or "application/octet-stream"
            nome_original = str(corpo.get("nome_original", "")).strip() or nome
            try:
                enviado = pocketbase_client.enviar_midia(
                    cliente_id, nome, nome_original, conteudo)
            except pocketbase_client.PocketBaseError as e:
                # inclui o caso de passar de 16 MB, que o próprio cliente barra
                self._responder_json(400, {"error": str(e)})
                return
            db.salvar_midia(cliente_id, nome, str(corpo.get("descricao", "")).strip(),
                            enviado["record_id"], enviado["filename"],
                            nome_original, mimetype, len(conteudo))
            db.registrar_log(cliente_id, "sistema",
                             f"Arquivo '{nome}' ({mimetype}, "
                             f"{len(conteudo) // 1024} KB) disponível pro agente enviar.")
            self._responder_json(200, {"salvo": True, "nome": nome,
                                       "tamanho": len(conteudo)})
            return

        m = ROTA_CLIENTE_MCPS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            corpo = self._ler_corpo()
            apelido = str(corpo.get("apelido", "")).strip()
            path = str(corpo.get("path", "")).strip()
            if not apelido or not path:
                self._responder_json(400, {"error": "apelido e path são obrigatórios"})
                return

            # Testa ANTES de gravar: MCP que não responde cadastrado vira
            # ferramenta quebrada na mão do agente, e a falha só aparece no meio
            # de uma conversa com paciente.
            token = (str(corpo.get("token", "")).strip()
                     or ENV.get("MCP_TOKEN_INTERNO", "").strip())
            teste = mcp_cliente.testar(path, token)
            if not teste["ok"]:
                self._responder_json(400, {"error": f"o MCP não respondeu: {teste['motivo']}"})
                return

            # Trava server-side, não só na tela: ligar um MCP que já é de outro
            # cliente é vazamento de dado entre clientes, e a tela pode ser
            # contornada. `compartilhada` é a saída explícita pra MCP que
            # realmente serve todos (o do Kommo é multi-inquilino por desenho).
            # MCP multi-inquilino não precisa de ninguém marcar nada: ele não
            # guarda credencial dentro, recebe a de cada cliente na chamada.
            # Exigir a marcação manual aqui treinaria o operador a marcar
            # "serve a todos" por hábito — inclusive no MCP que não é.
            if not bool(corpo.get("compartilhada")) and not teste.get("multi_inquilino"):
                donos = [n for n in db.quem_usa_cada_mcp().get(path, [])
                         if n != db.obter_cliente(cliente_id)["cliente_nome"]]
                if donos:
                    self._responder_json(409, {"error":
                        f"esta ferramenta já é usada por {', '.join(donos)}. Se ela serve "
                        "a todos os clientes, marque 'serve a todos' — senão o agente "
                        "deste cliente passaria a ler dados do outro."})
                    return

            db.salvar_mcp_do_cliente(
                cliente_id, apelido, path,
                token=str(corpo.get("token", "")).strip(),
                ativo=bool(corpo.get("ativo", True)),
                no_atendimento=bool(corpo.get("no_atendimento", False)))
            db.registrar_log(
                cliente_id, "sistema",
                f"Ferramenta '{apelido}' ({path}) ligada — {teste['quantidade']} "
                f"ferramentas. No atendimento ao paciente: "
                f"{'sim' if corpo.get('no_atendimento') else 'não, só no chat do painel'}.")
            self._responder_json(200, {"salvo": True, **teste})
            return

        m = ROTA_CLIENTE_CONECTORES_HTTP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            corpo = self._ler_corpo()
            nome = str(corpo.get("nome", "")).strip()
            url = str(corpo.get("url", "")).strip()
            metodo = str(corpo.get("metodo", "GET")).strip().upper()
            if not nome or not url:
                self._responder_json(400, {"error": "nome e url são obrigatórios"})
                return
            if metodo not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                self._responder_json(400, {"error": f"método '{metodo}' não suportado"})
                return
            if not (url.startswith("http://") or url.startswith("https://")):
                self._responder_json(400, {"error": "url precisa começar com http:// ou https://"})
                return
            cabecalhos = corpo.get("cabecalhos") or {}
            if not isinstance(cabecalhos, dict):
                self._responder_json(400, {"error": "cabecalhos precisa ser um objeto {nome: valor}"})
                return
            parametros = corpo.get("parametros") or []
            if not isinstance(parametros, list) or any(
                    not isinstance(p, dict) or not p.get("nome") for p in parametros):
                self._responder_json(400, {"error":
                    "parametros precisa ser uma lista de objetos com pelo menos 'nome'"})
                return

            db.salvar_conector_http_do_cliente(
                cliente_id, nome, str(corpo.get("descricao", "")).strip(), metodo, url,
                cabecalhos=cabecalhos,
                token=str(corpo.get("token", "")).strip(),
                token_header_nome=str(corpo.get("token_header_nome", "Authorization")).strip(),
                token_formato=str(corpo.get("token_formato", "Bearer {token}")),
                parametros=parametros,
                ativo=bool(corpo.get("ativo", True)),
                no_atendimento=bool(corpo.get("no_atendimento", False)))
            db.registrar_log(
                cliente_id, "sistema",
                f"Conector HTTP '{nome}' ({metodo} {url}) salvo. No atendimento ao "
                f"paciente: {'sim' if corpo.get('no_atendimento') else 'não, só no chat do painel'}.")
            self._responder_json(200, {"salvo": True})
            return

        m = ROTA_CLIENTE_OPENAI.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            if cliente.get("openai_projeto_id"):
                self._responder_json(200, {"ja_existia": True,
                                           "projeto_id": cliente["openai_projeto_id"]})
                return
            if not openai_admin.disponivel():
                self._responder_json(503, {"error": "OPENAI_ADMIN_KEY não configurada no servidor"})
                return
            try:
                criado = openai_admin.criar_projeto_e_chave(cliente["cliente_nome"])
            except openai_admin.OpenAiAdminError as e:
                db.registrar_log(cliente_id, "erro", f"OpenAI Admin API: {e}")
                self._responder_json(502, {"error": str(e)})
                return
            if not cofre.disponivel():
                # sem cofre a chave não tem onde ser guardada, e um projeto sem
                # chave guardada é pior que nenhum: some do nosso alcance
                openai_admin.arquivar_projeto(criado["projeto_id"])
                self._responder_json(503, {"error":
                    "COFRE_CHAVE não configurada — sem ela a chave do cliente não pode "
                    "ser guardada com segurança. O projeto criado foi desfeito."})
                return
            db.definir_projeto_openai(cliente_id, criado["projeto_id"],
                                      cofre.cifrar(criado["api_key"]))
            db.registrar_log(
                cliente_id, "sistema",
                f"Projeto '{criado['projeto_nome']}' criado na OpenAI "
                f"({criado['projeto_id']}) com chave própria, guardada cifrada. "
                "O consumo deste cliente passa a ser medido separado.")
            self._responder_json(200, {"projeto_id": criado["projeto_id"],
                                       "projeto_nome": criado["projeto_nome"]})
            return

        m = ROTA_CLIENTE_WHATSAPP_DESCONECTAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            nome = str(self._ler_corpo().get("instancia", "")).strip()
            if not nome or not evolution_client.disponivel():
                self._responder_json(400, {"error": "informe a instância a desconectar"})
                return
            try:
                evolution_client.desconectar_instancia(nome)
            except evolution_client.EvolutionError as e:
                db.registrar_log(cliente_id, "erro", f"Falha ao desconectar WhatsApp: {e}")
                self._responder_json(502, {"error": str(e)})
                return
            db.registrar_log(
                cliente_id, "sistema",
                f"WhatsApp ('{nome}') desconectado manualmente pelo painel — o cadastro e o "
                "histórico continuam, só falta escanear o QR de novo pra reconectar.")
            self._responder_json(200, {"desconectado": True})
            return

        m = ROTA_CLIENTE_WHATSAPP_RECONECTAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            nome = str(self._ler_corpo().get("instancia", "")).strip()
            if not nome or not evolution_client.disponivel():
                self._responder_json(400, {"error": "informe a instância a reconectar"})
                return
            try:
                # reaponta o webhook (idempotente) e devolve QR novo — o
                # anterior expira em ~40s, então pedir outro é o caso comum
                evolution_client.definir_webhook(nome)
                estado = evolution_client.status(nome)
                if estado == "open":
                    self._responder_json(200, {"nome": nome, "status": estado, "conectada": True,
                                               "webhook": evolution_client.url_do_trilho()})
                    return
                qr = evolution_client.obter_qr(nome)
                self._responder_json(200, {"nome": nome, "status": estado, "conectada": False,
                                           "webhook": evolution_client.url_do_trilho(), **qr})
                return
            except evolution_client.EvolutionError as e:
                db.registrar_log(cliente_id, "erro", f"Evolution: {e}")
                self._responder_json(502, {"error": str(e)})
                return

        m = ROTA_CLIENTE_WHATSAPP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            if not evolution_client.disponivel():
                self._responder_json(503, {"error": "EVOLUTION_URL/EVOLUTION_APIKEY não configuradas"})
                return

            # Sempre cria uma instância NOVA (mais de um WhatsApp por cliente,
            # 28/11/2026) — reconectar uma já existente é ROTA_CLIENTE_WHATSAPP_RECONECTAR.
            # `apelido` diferencia o nome quando o cliente já tem instância(s):
            # sem ele, duas chamadas pro mesmo cliente colidiriam no mesmo slug.
            apelido = str(self._ler_corpo().get("apelido", "")).strip()
            base = f"{cliente['cliente_nome']} {apelido}".strip()
            nome = evolution_client.nome_da_instancia(base)
            if evolution_client.existe(nome):
                self._responder_json(
                    409, {"error": f"já existe uma instância '{nome}' — use um apelido "
                                   "diferente pra distinguir deste cliente"})
                return
            try:
                criada = evolution_client.criar_instancia(nome)
                db.adicionar_instancia_evolution(cliente_id, nome, apelido)
                db.registrar_log(
                    cliente_id, "sistema",
                    f"Instância de WhatsApp '{nome}' criada na Evolution, com o webhook "
                    f"já apontado pro trilho ({criada['webhook']}). Falta escanear o QR.")
                self._responder_json(200, {**criada, "novo": True, "instancia": nome})
                return
            except evolution_client.EvolutionError as e:
                db.registrar_log(cliente_id, "erro", f"Evolution: {e}")
                self._responder_json(502, {"error": str(e)})
                return


        m = ROTA_CLIENTE_CHAT.match(self.path)
        if m:
            self._chat(int(m.group(1)))
            return

        m = ROTA_CLIENTE_RESTAURAR_PROMPT.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            if not db.restaurar_prompt_anterior(cliente_id):
                self._responder_json(400, {"error": "não há versão anterior pra restaurar"})
                return
            db.registrar_log(cliente_id, "sistema",
                             "Prompt restaurado pra versão anterior, pelo painel.")
            self._responder_json(200, {"restaurado": True})
            return

        m = ROTA_CLIENTE_KOMMO_WEBHOOK.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            credenciais = db.obter_credenciais_kommo(cliente_id)
            if not credenciais:
                self._responder_json(400, {"error": "cliente sem Kommo cadastrado"})
                return
            base_painel = carregar_env().get("PAINEL_URL", "").rstrip("/")
            if not base_painel:
                self._responder_json(400, {
                    "error": "PAINEL_URL não configurada — é a URL pública deste "
                             "painel, pro Kommo saber onde mandar o webhook."})
                return
            token = db.obter_ou_criar_webhook_token_kommo(cliente_id)
            destino = f"{base_painel}/webhooks/kommo/{cliente_id}/{token}"
            try:
                resposta = kommo_cartao._chamar(  # noqa: SLF001 — registro é infra, não ferramenta do agente
                    credenciais["kommo_domain"], credenciais["access_token"], "POST",
                    "/api/v4/webhooks", {"destination": destino,
                                        "settings": ["add_lead", "update_lead", "status_lead"]})
            except RuntimeError as e:
                db.registrar_log(cliente_id, "erro",
                                 f"Falha ao registrar webhook do Kommo (destino {destino}): {e}")
                self._responder_json(502, {"error": str(e), "destino_tentado": destino})
                return
            db.registrar_log(cliente_id, "sistema",
                             f"Webhook do Kommo registrado (lead criado) -> {destino}")
            self._responder_json(200, {"registrado": True, "destino": destino,
                                       "resposta": resposta})
            return

        m = ROTA_CLIENTE_QA_RODAR.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            self._responder_json(200, self._rodar_qa(cliente))
            return

        m = ROTA_CONTATO_QA_RESOLVER.match(self.path)
        if m:
            contato_id = int(m.group(1))
            if db.obter_contato(contato_id) is None:
                self._responder_json(404, {"error": "contato não encontrado"})
                return
            db.marcar_qa_resolvida(contato_id)
            self._responder_json(200, {"resolvido": True})
            return

        if ROTA_QA_RODAR_TODOS.match(self.path):
            total = {"avaliados": 0, "atencao": 0, "critico": 0}
            for cliente in db.listar_clientes():
                if cliente["status"] != "ativo":
                    continue
                r = self._rodar_qa(cliente)
                for k in total:
                    total[k] += r[k]
            self._responder_json(200, total)
            return

        if ROTA_FOLLOW_UP_RODAR_TODOS.match(self.path):
            enviados, falhas = [], 0
            for c in db.contatos_elegiveis_para_follow_up():
                cliente = db.obter_cliente(c["cliente_id"])
                if not cliente:
                    continue
                try:
                    saida = worker_agente.processar_follow_up(cliente, c)
                except Exception as e:  # noqa: BLE001 — um contato falhando não trava os outros
                    falhas += 1
                    db.registrar_log(c["cliente_id"], "erro",
                                     f"[follow-up] falha ao reengajar {c['id_whatsapp']}: {e}")
                    continue
                if saida:
                    enviados.append({"cliente_id": c["cliente_id"], "id_whatsapp": c["id_whatsapp"]})
                    db.registrar_log(
                        c["cliente_id"], "sistema",
                        f"[follow-up] mensagem de reengajamento enviada pra {c['id_whatsapp']}.")
            self._responder_json(200, {"enviados": len(enviados), "falhas": falhas,
                                       "detalhe": enviados})
            return

        m = ROTA_CLIENTE_QA_SUGERIR_MELHORIA.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            cliente = db.obter_cliente(cliente_id)
            if cliente is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            problemas = db.qa_problemas_pendentes(cliente_id)
            if len(problemas) < qa_atendimento.LIMIAR_PROBLEMAS_PARA_SUGESTAO:
                self._responder_json(400, {
                    "error": f"ainda não há avaliações suficientes "
                             f"({len(problemas)} de {qa_atendimento.LIMIAR_PROBLEMAS_PARA_SUGESTAO} necessárias)"})
                return
            sugestao = qa_atendimento.sugerir_melhoria_prompt(
                cliente.get("prompt_sugerido"), problemas,
                secoes_atuais=cliente.get("prompt_secoes") or None)
            if sugestao is None:
                db.registrar_log(cliente_id, "erro", "QA: falha ao gerar sugestão de melhoria de prompt.")
                self._responder_json(502, {"error": "falha ao gerar a sugestão, tente de novo"})
                return
            db.salvar_sugestao_melhoria_prompt(
                cliente_id, sugestao["prompt_sugerido"], sugestao["motivo"],
                secoes=sugestao.get("secoes"))
            db.marcar_qa_usada_em_sugestao([p["id"] for p in problemas])
            db.registrar_log(cliente_id, "sistema",
                             f"QA: sugestão de melhoria de prompt gerada a partir de "
                             f"{len(problemas)} avaliação(ões).")
            self._responder_json(200, sugestao)
            return

        m = ROTA_CLIENTE_QA_DESCARTAR_SUGESTAO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            db.descartar_sugestao_melhoria_prompt(cliente_id)
            self._responder_json(200, {"descartado": True})
            return

        m = ROTA_CLIENTE_IMAGEM.match(self.path)
        if m:
            self._enviar_imagem(int(m.group(1)))
            return

        if self.path != "/clientes":
            self._responder_json(404, {"error": "não encontrado"})
            return

        try:
            corpo = self._ler_corpo()
        except json.JSONDecodeError:
            self._responder_json(400, {"error": "JSON inválido"})
            return

        cliente_nome = str(corpo.get("cliente_nome", "")).strip()

        if not cliente_nome:
            self._responder_json(400, {"error": "cliente_nome é obrigatório"})
            return

        # O briefing saiu daqui (25/09/2026): gerado neste passo, ele não tinha
        # credencial do Kommo pra consultar e a proposta de funil saía às cegas.
        # Agora é feito pelo chat, depois das credenciais — com a opção de ir
        # pela Batch API lá mesmo.
        cliente_id = db.criar_cliente_rascunho(cliente_nome)
        self._responder_json(200, _com_imagem(db.obter_cliente(cliente_id)))

    def _rodar_qa(self, cliente: dict) -> dict:
        """Reavalia só quem tem mensagem nova desde a última rodada (ver
        db.contatos_pendentes_de_qa) — quem não mudou não paga de novo pelo
        mesmo veredito. Usado tanto por /clientes/<id>/qa/rodar quanto, em
        loop, por /qa/rodar-todos."""
        resultado = {"avaliados": 0, "atencao": 0, "critico": 0}
        for contato in db.contatos_pendentes_de_qa(cliente["id"]):
            mensagens = db.listar_mensagens_agente(contato["id"], limite=200)
            veredito = qa_atendimento.avaliar_conversa(cliente.get("prompt_sugerido"), mensagens)
            if veredito is None:
                db.registrar_log(cliente["id"], "erro",
                                 f"QA: falha ao avaliar conversa do contato {contato['id']}.")
                continue
            db.registrar_avaliacao_qa(
                contato["id"], veredito["severidade"], veredito["problemas"],
                veredito["resumo"], contato["ultima_mensagem_id"],
            )
            resultado["avaliados"] += 1
            if veredito["severidade"] in ("atencao", "critico"):
                resultado[veredito["severidade"]] += 1
        return resultado

    def _enviar_imagem(self, cliente_id: int):
        """Recebe a imagem em base64 num JSON — evita ter que fazer o parse de
        multipart aqui (o módulo `cgi`, que faria isso, saiu do Python 3.13).
        O upload pro PocketBase é que monta o multipart."""
        cliente = db.obter_cliente(cliente_id)
        if cliente is None:
            self._responder_json(404, {"error": "cliente não encontrado"})
            return
        if not pocketbase_client.configurado():
            self._responder_json(503, {"error": "PocketBase não configurado (ver POCKETBASE_* no ambiente)"})
            return

        try:
            corpo = self._ler_corpo()
        except json.JSONDecodeError:
            self._responder_json(400, {"error": "JSON inválido"})
            return

        nome = str(corpo.get("nome_arquivo", "imagem.png")).strip() or "imagem.png"
        try:
            conteudo = base64.b64decode(str(corpo.get("conteudo_base64", "")), validate=True)
        except Exception:  # noqa: BLE001
            self._responder_json(400, {"error": "conteudo_base64 inválido"})
            return
        if not conteudo:
            self._responder_json(400, {"error": "imagem vazia"})
            return

        anterior = cliente.get("imagem_pb_record_id")
        try:
            r = pocketbase_client.enviar_imagem(cliente_id, nome, conteudo)
        except pocketbase_client.PocketBaseError as e:
            db.registrar_log(cliente_id, "erro", f"Falha ao enviar imagem: {e}")
            self._responder_json(502, {"error": str(e)})
            return

        db.definir_imagem(cliente_id, r["record_id"], r["filename"])
        # A troca só apaga a antiga DEPOIS que a nova entrou — se a remoção
        # falhar, sobra um arquivo órfão, o que é melhor que ficar sem imagem.
        if anterior:
            try:
                pocketbase_client.remover_imagem(anterior)
            except pocketbase_client.PocketBaseError as e:
                db.registrar_log(cliente_id, "erro", f"Imagem trocada, mas a anterior ficou no PocketBase: {e}")

        db.registrar_log(cliente_id, "sistema", "Imagem do cliente atualizada.")
        self._responder_json(200, {"imagem_url": r["url"]})

    def _chat(self, cliente_id: int):
        try:
            corpo = self._ler_corpo()
        except json.JSONDecodeError:
            self._responder_json(400, {"error": "JSON inválido"})
            return

        texto = str(corpo.get("mensagem", "")).strip()
        if not texto:
            self._responder_json(400, {"error": "mensagem é obrigatória"})
            return

        if bool(corpo.get("em_lote", False)):
            try:
                batch_id = agente_chat.enviar_em_lote(cliente_id, texto)
            except ValueError as e:
                self._responder_json(400, {"error": str(e)})
                return
            except Exception as e:  # noqa: BLE001
                db.registrar_log(cliente_id, "erro", f"Falha ao enviar pela Batch API: {e}")
                self._responder_json(502, {"error": f"falha ao enviar pra Batch API: {e}"})
                return
            self._responder_json(200, {"em_lote": True, "batch_id": batch_id})
            return

        try:
            resposta = agente_chat.processar_mensagem(cliente_id, texto)
        except ValueError as e:
            self._responder_json(400, {"error": str(e)})
            return
        except Exception as e:  # noqa: BLE001 — não derruba o processo por erro de chat
            db.registrar_log(cliente_id, "erro", f"Chat falhou: {e}")
            self._responder_json(500, {"error": f"erro inesperado: {e}"})
            return

        self._responder_json(200, {"resposta": resposta})

    # --- DELETE ------------------------------------------------------

    def do_DELETE(self):
        if not self._autenticado():
            return

        if ROTA_GERAL_DEMANDANTES.match(self.path):
            tel = str(self._ler_corpo().get("id_whatsapp", "")).strip()
            db.remover_demandante(tel)
            self._responder_json(200, {"removido": True})
            return

        m = ROTA_CLIENTE_MIDIAS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            record = db.apagar_midia(cliente_id, int(self._ler_corpo().get("id", 0)))
            # o arquivo sai do PocketBase junto: linha removida com arquivo
            # órfão deixa lixo acumulando no hub da A5
            if record:
                try:
                    pocketbase_client.remover_midia(record)
                except pocketbase_client.PocketBaseError as e:
                    db.registrar_log(cliente_id, "erro",
                                     f"arquivo removido do painel mas não do PocketBase: {e}")
            self._responder_json(200, {"removido": bool(record)})
            return

        m = ROTA_CLIENTE_MCPS.match(self.path)
        if m:
            apelido = str(self._ler_corpo().get("apelido", "")).strip()
            db.remover_mcp_do_cliente(int(m.group(1)), apelido)
            db.registrar_log(int(m.group(1)), "sistema",
                             f"Ferramenta '{apelido}' desligada deste cliente.")
            self._responder_json(200, {"removido": True})
            return

        m = ROTA_CLIENTE_CONECTORES_HTTP.match(self.path)
        if m:
            nome = str(self._ler_corpo().get("nome", "")).strip()
            db.remover_conector_http_do_cliente(int(m.group(1)), nome)
            db.registrar_log(int(m.group(1)), "sistema",
                             f"Conector HTTP '{nome}' removido deste cliente.")
            self._responder_json(200, {"removido": True})
            return

        m = ROTA_CLIENTE_WHATSAPP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            nome = str(self._ler_corpo().get("instancia", "")).strip()
            if not nome:
                self._responder_json(400, {"error": "informe a instância a remover"})
                return
            if evolution_client.disponivel():
                try:
                    evolution_client.remover_instancia(nome)
                except Exception as e:  # noqa: BLE001 — já pode ter sido removida na Evolution
                    db.registrar_log(cliente_id, "erro",
                                     f"'{nome}' não saiu da Evolution (segue removida do painel): {e}")
            db.remover_instancia_evolution(cliente_id, nome)
            db.registrar_log(cliente_id, "sistema", f"WhatsApp '{nome}' desligado deste cliente.")
            self._responder_json(200, {"removido": True})
            return

        m = ROTA_CONTATO_ID.match(self.path)
        if m:
            # Apaga o contato inteiro (mensagens e eventos de atendimento
            # juntos, via ON DELETE CASCADE) — diferente do reset, que só
            # limpa a conversa. Uso principal: contato de teste que precisa
            # "nascer" de novo pro provisionamento da tag IA ATIVA rodar
            # (ele só dispara na primeira mensagem de um contato que o
            # sistema nunca viu — ver worker_agente.py:_provisionar_tag_ia_ativa).
            removido = db.excluir_contato(int(m.group(1)))
            self._responder_json(200, {"removido": removido})
            return

        m = ROTA_CLIENTE_ID.match(self.path)
        if not m:
            self._responder_json(404, {"error": "não encontrado"})
            return
        cliente_id = int(m.group(1))

        cliente = db.obter_cliente(cliente_id)
        if cliente is None:
            self._responder_json(404, {"error": "cliente não encontrado"})
            return

        relatorio = []

        if cliente.get("imagem_pb_record_id"):
            try:
                pocketbase_client.remover_imagem(cliente["imagem_pb_record_id"])
                relatorio.append("imagem removida do PocketBase")
            except Exception as e:  # noqa: BLE001
                relatorio.append(f"imagem ficou no PocketBase: {e}")

        # Arquivar revoga as chaves do projeto. Sem isso a chave do cliente
        # continuaria valendo e gastando depois de ele sair do painel — e
        # ninguém lembra de limpar isso à mão no site da OpenAI.
        if evolution_client.disponivel():
            # Mais de um WhatsApp por cliente (28/11/2026) — apaga TODAS as
            # instâncias ligadas, não só a principal (clientes.evolution_instancia).
            for inst in db.listar_instancias_evolution_do_cliente(cliente_id):
                try:
                    evolution_client.remover_instancia(inst["instancia"])
                    relatorio.append(f"instância '{inst['instancia']}' removida da Evolution")
                except Exception as e:  # noqa: BLE001
                    relatorio.append(
                        f"ATENÇÃO: a instância '{inst['instancia']}' continua na "
                        f"Evolution, conectada ao WhatsApp do cliente: {e}")

        if cliente.get("openai_projeto_id"):
            try:
                openai_admin.arquivar_projeto(cliente["openai_projeto_id"])
                relatorio.append(
                    f"projeto {cliente['openai_projeto_id']} arquivado na OpenAI (chaves revogadas)"
                )
            except Exception as e:  # noqa: BLE001 — não travar a remoção no painel
                relatorio.append(
                    f"ATENÇÃO: o projeto {cliente['openai_projeto_id']} continua ativo na "
                    f"OpenAI e a chave dele ainda funciona — arquive à mão: {e}"
                )

        db.remover_cliente(cliente_id)
        self._responder_json(200, {
            "removido": True,
            "cliente_nome": cliente["cliente_nome"],
            "n8n": relatorio,
        })

    # --- PUT ---------------------------------------------------------

    def do_PUT(self):
        if not self._autenticado():
            return

        m = ROTA_CLIENTE_MIDIAS.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            corpo = self._ler_corpo()
            midia_id = int(corpo.get("id", 0))

            # Trocar o arquivo é opcional: o caso comum é corrigir o nome ou o
            # "quando usar", que é o texto que o agente lê pra decidir quando
            # mandar. Sem `conteudo`, o arquivo no PocketBase fica como está.
            bruto = str(corpo.get("conteudo", "") or "")
            if bruto:
                try:
                    conteudo = base64.b64decode(bruto, validate=True)
                except Exception:  # noqa: BLE001
                    self._responder_json(400, {"error": "conteúdo do arquivo inválido"})
                    return
                mimetype = str(corpo.get("mimetype", "")).strip() or "application/octet-stream"
                nome_original = str(corpo.get("nome_original", "")).strip() or "arquivo"
                try:
                    enviado = pocketbase_client.enviar_midia(
                        cliente_id, str(corpo.get("nome", "")).strip() or nome_original,
                        nome_original, conteudo)
                except pocketbase_client.PocketBaseError as e:
                    self._responder_json(400, {"error": str(e)})
                    return
                antigo = db.trocar_arquivo_midia(
                    cliente_id, midia_id, enviado["record_id"], enviado["filename"],
                    nome_original, mimetype, len(conteudo))
                # o anterior sai do PocketBase: substituir sem remover deixa
                # o arquivo velho pendurado no hub, sem nada apontando pra ele
                if antigo:
                    try:
                        pocketbase_client.remover_midia(antigo)
                    except pocketbase_client.PocketBaseError as e:
                        db.registrar_log(cliente_id, "erro",
                                         f"arquivo trocado mas o anterior ficou no "
                                         f"PocketBase: {e}")

            r = db.atualizar_midia(cliente_id, midia_id,
                                   str(corpo.get("nome", "")),
                                   str(corpo.get("descricao", "")))
            if r.get("erro"):
                self._responder_json(400, {"error": r["erro"]})
                return
            db.registrar_log(cliente_id, "sistema",
                             f"Arquivo '{r['nome']}' editado"
                             + (" (arquivo substituído)" if bruto else "")
                             + ". Se o nome mudou e ele é citado no prompt, "
                               "ajuste lá também — o agente escolhe pelo nome.")
            self._responder_json(200, {"salvo": True, **r})
            return

        m = ROTA_CONTATO_RESET.match(self.path)
        if m:
            contato_id = int(m.group(1))
            contato = db.obter_contato(contato_id)
            if contato is None:
                self._responder_json(404, {"error": "contato não encontrado"})
                return
            apagadas = db.limpar_conversa(contato_id)
            db.registrar_log(
                contato["cliente_id"], "sistema",
                f"Conversa com {contato['id_whatsapp']} zerada ({apagadas} mensagens "
                "apagadas). O agente volta a tratar como contato novo.")
            self._responder_json(200, {"apagadas": apagadas})
            return

        m = ROTA_CLIENTE_ATIVO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            ativo = bool(self._ler_corpo().get("ativo"))
            db.definir_agente_ativo(cliente_id, ativo)
            db.registrar_log(
                cliente_id, "sistema",
                "Agente LIGADO — volta a responder as mensagens que chegarem." if ativo
                else "Agente DESLIGADO — mensagens continuam sendo guardadas, "
                     "mas ninguém responde até religar.")
            self._responder_json(200, {"ativo": ativo})
            return

        m = ROTA_CLIENTE_FOLLOW_UP.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            horas = int(self._ler_corpo().get("horas") or 0)
            db.definir_follow_up_horas(cliente_id, horas)
            db.registrar_log(
                cliente_id, "sistema",
                f"Follow-up automático ligado — reengaja depois de {horas}h sem resposta."
                if horas > 0 else
                "Follow-up automático desligado.")
            self._responder_json(200, {"horas": horas or None})
            return

        m = ROTA_CLIENTE_GRUPO_AVISO.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            grupo = str(self._ler_corpo().get("grupo", "")).strip()
            db.definir_grupo_aviso(cliente_id, grupo)
            db.registrar_log(
                cliente_id, "sistema",
                f"Grupo de aviso de atendimento definido: {grupo}" if grupo
                else "Grupo de aviso de atendimento removido — este cliente para de "
                     "entrar no resumo periódico.")
            self._responder_json(200, {"grupo": grupo})
            return

        m = ROTA_CLIENTE_PROMPT.match(self.path)
        if m:
            cliente_id = int(m.group(1))
            if db.obter_cliente(cliente_id) is None:
                self._responder_json(404, {"error": "cliente não encontrado"})
                return
            texto = (self._ler_corpo().get("prompt") or "").strip()
            db.definir_prompt(cliente_id, texto)
            # Fica no log porque muda como o agente fala com o paciente a partir
            # da próxima mensagem — e, diferente de um clone, vale na hora.
            db.registrar_log(
                cliente_id, "sistema",
                f"Prompt do agente alterado à mão ({len(texto)} caracteres). "
                "Vale a partir da próxima mensagem recebida.",
            )
            self._responder_json(200, {"salvo": True, "caracteres": len(texto)})
            return

        m = ROTA_CONTATO_STATUS.match(self.path)
        if m:
            contato_id = int(m.group(1))
            contato = db.obter_contato(contato_id)
            if contato is None:
                self._responder_json(404, {"error": "contato não encontrado"})
                return
            status = (self._ler_corpo().get("status") or "").upper()
            if status not in ("IA", "HUMANO"):
                self._responder_json(400, {"error": "status deve ser IA ou HUMANO"})
                return
            db.definir_status_contato(contato_id, status)
            # Fica no log do cliente porque é uma mudança com efeito visível pro
            # paciente: em HUMANO o agente para de responder, e sem registro
            # ninguém lembra quem silenciou a conversa nem quando.
            db.registrar_log(
                contato["cliente_id"], "sistema",
                f"Atendimento de {contato['id_whatsapp']} passou para "
                f"{'ATENDENTE HUMANO (o agente não responde mais)' if status == 'HUMANO' else 'IA'}.",
            )
            self._responder_json(200, {"status": status})
            return

        m = ROTA_CLIENTE_CREDENCIAIS.match(self.path)
        if not m:
            self._responder_json(404, {"error": "não encontrado"})
            return
        cliente_id = int(m.group(1))

        cliente = db.obter_cliente(cliente_id)
        if cliente is None:
            self._responder_json(404, {"error": "cliente não encontrado"})
            return

        try:
            corpo = self._ler_corpo()
        except json.JSONDecodeError:
            self._responder_json(400, {"error": "JSON inválido"})
            return

        # Conexão com o Kommo é testada ANTES de gravar qualquer coisa: com
        # token errado o worker atenderia achando que a credencial vale, e a
        # falha só apareceria quando chegasse mensagem de paciente de verdade.
        subdominio = str(corpo.get("kommo_subdominio", "")).strip()
        token = str(corpo.get("kommo_token", "")).strip()
        if subdominio and token:
            checagem = mcp_kommo_client.validar_credenciais(subdominio, token)
            if not checagem["ok"]:
                db.registrar_log(cliente_id, "erro", f"Credenciais do Kommo recusadas: {checagem['mensagem']}")
                self._responder_json(400, {
                    "error": f"Kommo recusou a conexão: {checagem['mensagem']}",
                    "kommo_invalido": True,
                })
                return
            # Guarda só DEPOIS de o Kommo confirmar: credencial inválida no
            # banco é pior que ausente — o worker a usaria achando que vale.
            db.definir_credenciais_kommo(cliente_id, subdominio, token)
            funis = checagem.get("funis")
            db.registrar_log(
                cliente_id, "sistema",
                f"Conexão com o Kommo '{subdominio}' confirmada"
                + (f" ({funis} funis na conta)." if funis is not None else "."),
            )

        # Sem chave digitada e sem projeto ainda, cria um projeto próprio do
        # cliente na OpenAI e tira a chave de lá — é o que torna o custo
        # rastreável por cliente (ver _cliente_openai em worker_agente.py).
        # Já tendo projeto, não mexe: trocar a chave aqui invalidaria a antiga
        # sem motivo.
        chave_openai = corpo.get("openai_api_key", "").strip()
        if not chave_openai and not cliente.get("openai_projeto_id"):
            if not openai_admin.disponivel():
                self._responder_json(400, {"error":
                    "preencha a chave da OpenAI — a criação automática exige a variável "
                    "OPENAI_ADMIN_KEY configurada no servidor."})
                return
            try:
                criado = openai_admin.criar_projeto_e_chave(cliente["cliente_nome"])
            except openai_admin.OpenAiAdminError as e:
                db.registrar_log(cliente_id, "erro", f"OpenAI Admin API: {e}")
                self._responder_json(502, {"error": f"não consegui criar a chave da OpenAI: {e}"})
                return
            db.definir_projeto_openai(
                cliente_id, criado["projeto_id"],
                cofre.cifrar(criado["api_key"]) if cofre.disponivel() else "")
            if not cofre.disponivel():
                db.registrar_log(
                    cliente_id, "erro",
                    "COFRE_CHAVE não configurada: a chave da OpenAI deste cliente NÃO "
                    "foi guardada, então o worker vai usar a chave global e o consumo "
                    "dele não aparecerá separado.")
            db.registrar_log(
                cliente_id, "sistema",
                f"Projeto '{criado['projeto_nome']}' criado na OpenAI ({criado['projeto_id']}) "
                "com chave própria — o consumo deste cliente passa a ser medido separado.",
            )
        elif chave_openai:
            # Chave colada à mão: guarda sem projeto rastreado (comportamento
            # antigo, pra quem quiser reaproveitar uma chave que já existe).
            db.definir_projeto_openai(
                cliente_id, "", cofre.cifrar(chave_openai) if cofre.disponivel() else "")

        db.marcar_cliente_ativo(cliente_id)
        self._responder_json(200, {"ativo": True})


def main():
    parser = argparse.ArgumentParser()
    # Em container a porta vem do ambiente (PORT é o nome que o Coolify usa);
    # --porta continua valendo pra rodar local.
    parser.add_argument("--porta", type=int, default=int(os.environ.get("PORT", "8099")))
    args = parser.parse_args()

    if not SENHA_ESPERADA:
        sys.stderr.write(
            "[servidor] ATENÇÃO: PAINEL_SENHA não configurada — todas as rotas vão responder 401.\n"
        )

    servidor = ThreadingHTTPServer(("0.0.0.0", args.porta), Handler)
    print(f"servindo em http://0.0.0.0:{args.porta}")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
