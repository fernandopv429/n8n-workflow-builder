"""Estado dos clientes no Postgres (host 85.31.63.37): cada cliente nasce
"rascunho" no passo 1 (só o nome), vira "ativo" quando a engrenagem salva
Kommo + OpenAI (ver ARQUITETURA-AGENTE.md — não existe mais clonagem de
workflow no n8n). `chat_mensagens`/`logs` dão suporte à tela de
gerenciamento.
"""
import json
import pathlib
import sys

RAIZ = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(RAIZ / ".pylibs"))

from config import carregar_env  # noqa: E402

import psycopg  # noqa: E402




def _conectar():
    return psycopg.connect(carregar_env()["DATABASE_URL"])


def garantir_schema():
    with _conectar() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS clientes (
                id SERIAL PRIMARY KEY,
                cliente_nome TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'rascunho'
                    CHECK (status IN ('rascunho', 'ativo', 'erro')),
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Migração 30/10/2026 (pedido do Fernando): nicho/workflow_origem_id só
        # existiam pra escolher o workflow-molde a clonar — sem clone (ver
        # migração clonado->ativo acima), nada no sistema lê mais esses campos.
        # briefing_texto/batch_id/batch_status eram do fluxo antigo de briefing
        # no passo 1 (saiu em 25/09/2026 pro chat de gerenciamento, que usa a
        # tabela `chat_lotes`, não estas colunas). manifesto/avisos nunca
        # chegaram a ser lidos por nenhum código.
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS nicho")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS workflow_origem_id")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS briefing_texto")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS batch_id")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS batch_status")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS manifesto")
        conn.execute("ALTER TABLE clientes DROP COLUMN IF EXISTS avisos")
        conn.execute("DROP TABLE IF EXISTS templates_nicho")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS prompt_sugerido TEXT")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS estrutura_kommo_sugerida JSONB")
        # Imagem do card: o arquivo vive no PocketBase compartilhado, aqui fica
        # só o vínculo (mesmo padrão do cadastro-veiculos).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS imagem_pb_record_id TEXT")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS imagem_pb_filename TEXT")
        # Projeto da OpenAI criado pra este cliente (openai_admin.py). Guardamos
        # só o ID: é o que permite perguntar quanto ESTE cliente consumiu
        # (/organization/costs?group_by=project_id) e arquivar o projeto quando
        # ele sai, revogando as chaves de uma vez.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS openai_projeto_id TEXT")
        # Chave do projeto OpenAI DESTE cliente, cifrada (cofre.py). Sem ela o
        # worker usaria a chave global pra todo mundo, e aí o consumo de todos
        # cairia num projeto só — exatamente o que a separação por cliente veio
        # resolver. A OpenAI só mostra a chave uma vez, na criação, então ou
        # guardamos aqui ou ela se perde.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS openai_api_key_cifrada TEXT")
        # Credenciais do Kommo. Até 02/10/2026 moravam SÓ no node `Database` do
        # workflow clonado — o que amarrava o atendimento à existência do clone,
        # e o desenho novo não tem clone (ARQUITETURA-AGENTE.md). O subdomínio é
        # público (aparece na URL da conta); o token é cifrado.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS kommo_subdominio TEXT")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS kommo_token_cifrado TEXT")
        # Instância do Evolution (WhatsApp) deste cliente. É a chave que o
        # trilho genérico do n8n manda na fila pra dizer DE QUEM é a mensagem —
        # sem ela não existe um workflow só pra todos, volta a ser um por
        # cliente. UNIQUE porque duas contas na mesma instância misturariam
        # conversa de pacientes de clientes diferentes.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS evolution_instancia TEXT")
        # Liga/desliga do atendimento. Serve pra pausar um cliente sem
        # desconectar o WhatsApp nem apagar nada: desligado, o worker recebe a
        # mensagem, GRAVA na conversa e não responde. A mensagem do paciente não
        # se perde — fica lá pra alguém ler quando religar ou assumir.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS agente_ativo BOOLEAN NOT NULL DEFAULT TRUE")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_clientes_instancia "
            "ON clientes (evolution_instancia) WHERE evolution_instancia IS NOT NULL"
        )
        # Grupo do WhatsApp (JID, ex: 1203630...-...@g.us) onde o resumo
        # periódico de atendimento deste cliente é mandado. Fica vazio até
        # alguém cadastrar — sem grupo configurado, o cliente simplesmente não
        # entra no envio (ver resumo_atendimento em servidor.py).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS whatsapp_grupo_aviso TEXT")
        # Backup de uma versão do prompt (pedido do Fernando, 28/10/2026): toda
        # troca guarda o valor anterior aqui, pra dar pra desfazer uma edição
        # ruim — seja feita no painel, pelo chat de gerenciamento, ou pelo
        # próprio agente geral no WhatsApp (ver restaurar_prompt_anterior).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS prompt_anterior TEXT")
        # Nome da tag que marca "a IA cuida deste lead". O comportamento é
        # geral, mas o NOME é por cliente: cada CRM tem a sua convenção, e
        # fixar "IA ATIVA" no código obrigava o cliente a adotar a nossa
        # (pedido do Fernando, 01/11/2026). Vazio volta ao padrão.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "tag_ia_ativa TEXT NOT NULL DEFAULT 'IA ATIVA'")
        # Funil em que o agente atua. 0 = todos. A conta da performace tem 17
        # funis e só um é da campanha — sem isto, um lead com a tag certa em
        # QUALQUER funil (inclusive "Teste") seria atendido (10/11/2026,
        # pedido do Fernando).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "kommo_funil_id BIGINT NOT NULL DEFAULT 0")
        # Etapa do funil em que a tag de IA ATIVA é marcada. 0 = qualquer
        # etapa. Sem isto a tag caía em TODO lead do funil que mandasse
        # mensagem; com a etapa, o lead só é marcado quando está (ou entra)
        # na fase escolhida — o resto do funil fica com os humanos
        # (02/12/2026, a pedido do Fernando).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "kommo_etapa_ia_id BIGINT NOT NULL DEFAULT 0")
        # Modelo da OpenAI usado no atendimento DESTE cliente. Vazio = o padrão
        # do sistema (agente_chat.MODELO). Existe pra testar um modelo novo num
        # cliente só antes de trocar geral (04/12/2026, a pedido do Fernando).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "modelo_agente TEXT NOT NULL DEFAULT ''")
        # Conector Google Agenda (04/12/2026): refresh_token do OAuth, cifrado
        # no cofre. O access token NUNCA é gravado — é efêmero, vive no cache
        # em memória do worker (ver google_agenda.py).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "google_agenda_refresh TEXT")
        # Cartão do Lead no atendimento (04/12/2026): com credencial do Kommo,
        # as 7 ferramentas entram no agente por padrão (comportamento de
        # sempre) — este é o interruptor pra desligar SÓ no agente. No chat do
        # painel elas ficam sempre ativas: lá quem opera é gente da A5.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "kommo_cartao_no_atendimento BOOLEAN NOT NULL DEFAULT TRUE")
        # Estados anti-CSRF do consentimento: o state da URL de autorização
        # mapeia de volta pro cliente quando o Google redireciona o navegador
        # do dono da agenda pro /oauth/google (rota pública, sem Basic Auth —
        # é o state que prova que o fluxo nasceu no nosso painel).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS google_oauth_estados (
                state TEXT PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Prompt estruturado em seções (04/12/2026, Fase 1 do redesenho de
        # prompt): NULL = prompt em texto livre (como sempre foi); preenchido,
        # o texto de prompt_sugerido passa a ser MONTADO a partir das seções
        # (ver montar_prompt_das_secoes) — o worker continua lendo só o texto
        # montado, então nada muda pra ele.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS "
                     "prompt_secoes JSONB")
        # Migração 15/10/2026 (clonado->ativo) + 30/10/2026 (drop de
        # workflow_novo_id/url) já rodaram com sucesso e cumpriram o papel —
        # REMOVIDAS em 31/10/2026 depois de descobrir que elas travavam TODO
        # schema daqui pra baixo em todo restart seguinte: o UPDATE ainda
        # escrevia em workflow_novo_id/url, e como a primeira execução já
        # tinha dropado essas colunas, toda execução seguinte batia em
        # "column does not exist" e abortava a transação inteira — silencioso
        # (garantir_schema() captura a exceção pra não derrubar o container),
        # então nada depois deste ponto no arquivo era criado há dias (incluindo
        # qa_avaliacoes.usada_em_sugestao, prompt_melhoria_* e
        # metricas_ferramentas, todas adicionadas depois dessa migração no
        # arquivo). Não precisa de substituto: o estado final (constraint
        # 'rascunho'/'ativo'/'erro', sem as colunas) já está tanto na instalação
        # nova (CREATE TABLE acima) quanto na produção (migração já rodou uma
        # vez, com sucesso, antes desta remoção).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_mensagens (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id),
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
                conteudo TEXT NOT NULL,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id),
                tipo TEXT NOT NULL CHECK (tipo IN ('tool_call', 'erro', 'sistema')),
                mensagem TEXT NOT NULL,
                detalhe JSONB,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute("""
            -- Mensagem do chat enviada pela Batch API: a resposta chega minutos
            -- ou horas depois, então precisa ficar registrada pra ser buscada
            -- quando alguém reabrir a conversa.
            CREATE TABLE IF NOT EXISTS chat_lotes (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id),
                batch_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'in_progress',
                pergunta TEXT NOT NULL,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)

        # Ferramentas por cliente. Integração nova = MCP novo no n8n, e aqui
        # fica só quem usa o quê — nenhum código novo por integração.
        #
        # `no_atendimento` separa os dois agentes: o chat do painel é operado
        # por gente da A5, o do WhatsApp recebe texto de desconhecido. Uma base
        # de conhecimento pode ir pros dois; "cancelar agendamento" talvez não.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cliente_mcps (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                apelido TEXT NOT NULL,
                path TEXT NOT NULL,
                token_cifrado TEXT,
                ativo BOOLEAN NOT NULL DEFAULT TRUE,
                no_atendimento BOOLEAN NOT NULL DEFAULT FALSE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (cliente_id, apelido)
            )
        """)

        # Conector HTTP genérico (27/11/2026): mesma ideia do MCP acima, mas pra
        # quando a integração do cliente não é um MCP hospedado no n8n, é só um
        # endpoint HTTP qualquer (API de terceiro, webhook, serviço interno). Em
        # vez de subir um MCP só pra isso, o painel guarda método/URL/cabeçalhos/
        # parâmetros e `conector_http.py` monta a chamada na hora — mesmo padrão
        # nativo do `kommo_cartao.py` (sem sessão, sem handshake), só que
        # configurável pela tela em vez de código fixo por cliente.
        #
        # `parametros_json` é a lista de parâmetros que o MODELO pode preencher
        # (vira o schema de function-calling): [{"nome","descricao","tipo",
        # "obrigatorio"}, ...]. `cabecalhos_json` são cabeçalhos fixos (não
        # secretos) tipo Content-Type. O segredo (API key/token) fica cifrado,
        # igual ao token de MCP, e é aplicado via `token_header_nome`/
        # `token_formato` ("Bearer {token}" por padrão, mas algumas APIs usam
        # X-API-Key cru — ver Pandapé).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cliente_conectores_http (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                nome TEXT NOT NULL,
                descricao TEXT NOT NULL DEFAULT '',
                metodo TEXT NOT NULL DEFAULT 'GET',
                url TEXT NOT NULL,
                cabecalhos_json TEXT NOT NULL DEFAULT '{}',
                token_cifrado TEXT,
                token_header_nome TEXT NOT NULL DEFAULT 'Authorization',
                token_formato TEXT NOT NULL DEFAULT 'Bearer {token}',
                parametros_json TEXT NOT NULL DEFAULT '[]',
                ativo BOOLEAN NOT NULL DEFAULT TRUE,
                no_atendimento BOOLEAN NOT NULL DEFAULT FALSE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (cliente_id, nome)
            )
        """)

        # Mais de um WhatsApp no mesmo agente (28/11/2026, pedido do Fernando:
        # ex. linha comercial + linha de suporte do mesmo cliente). Até aqui
        # `clientes.evolution_instancia` era UNIQUE e 1:1 — essa tabela vira a
        # fonte de verdade (1 cliente -> N instâncias); a coluna antiga
        # continua existindo como "instância principal", ver
        # `listar_instancias_evolution_do_cliente`.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cliente_instancias_evolution (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                instancia TEXT NOT NULL UNIQUE,
                apelido TEXT NOT NULL DEFAULT '',
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Backfill de quem já tinha uma instância (coluna antiga) antes desta
        # tabela existir. ON CONFLICT DO NOTHING: idempotente, roda em todo
        # restart sem duplicar quem já foi migrado — mesmo cuidado da nota em
        # 31/10/2026 logo abaixo, que travou o schema inteiro por não ser
        # segura pra rodar de novo.
        conn.execute("""
            INSERT INTO cliente_instancias_evolution (cliente_id, instancia)
            SELECT id, evolution_instancia FROM clientes
            WHERE evolution_instancia IS NOT NULL
            ON CONFLICT (instancia) DO NOTHING
        """)

        # Arquivos que o agente pode ENVIAR: vídeo de preparo de exame, PDF de
        # orientação, tabela de preço. O agente escolhe pelo `nome`, nunca por
        # URL — URL vinda do modelo é URL influenciada pelo texto do paciente.
        #
        # O arquivo em si mora no PocketBase (hub de arquivos da A5, o mesmo do
        # cadastro-veiculos), não em disco nosso: volume esquecido no redeploy
        # apaga arquivo em silêncio e deixa a linha aqui apontando pra nada. A
        # coleção tem leitura pública, que é o que a Evolution precisa pra
        # baixar — ela não sabe autenticar. Guardamos só a referência.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cliente_midias (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                nome TEXT NOT NULL,
                descricao TEXT NOT NULL DEFAULT '',
                pb_record_id TEXT NOT NULL,
                pb_filename TEXT NOT NULL,
                nome_original TEXT NOT NULL,
                mimetype TEXT NOT NULL,
                tamanho INTEGER NOT NULL DEFAULT 0,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (cliente_id, nome)
            )
        """)

        # A primeira versão desta tabela guardava caminho em disco. Nunca chegou
        # a produção com conteúdo, então trocar as colunas não perde nada.
        for ddl in (
            "ALTER TABLE cliente_midias ADD COLUMN IF NOT EXISTS pb_record_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cliente_midias ADD COLUMN IF NOT EXISTS pb_filename TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE cliente_midias DROP COLUMN IF EXISTS arquivo",
            "ALTER TABLE cliente_midias DROP COLUMN IF EXISTS id_publico",
        ):
            conn.execute(ddl)

        # Agente geral: um número da A5 por onde o PRÓPRIO CLIENTE pede mudanças
        # no agente dele ("troca meu prompt", "desliga"). Nada a ver com o
        # atendimento ao paciente.
        #
        # `configuracoes` guarda qual instância do Evolution é essa — é
        # configuração do sistema, não de cliente, e por isso não cabe em
        # `clientes`.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS configuracoes (
                chave TEXT PRIMARY KEY,
                valor TEXT,
                atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Quem pode pedir, e POR QUAL cliente. Esta tabela é a única autorização
        # que existe aqui: o número de telefone define o que a pessoa pode
        # mudar. Nada do que ela ESCREVER altera isso — "sou da clínica tal" é
        # texto, não credencial.
        #
        # UNIQUE no telefone: um número fala por UM cliente. Sem isso, um
        # demandante cadastrado duas vezes mudaria o agente errado conforme a
        # ordem da consulta.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS demandantes (
                id SERIAL PRIMARY KEY,
                id_whatsapp TEXT NOT NULL UNIQUE,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                nome TEXT,
                ativo BOOLEAN NOT NULL DEFAULT TRUE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)

        # --- estado do agente de atendimento (ARQUITETURA-AGENTE.md) -------
        # Substitui a tabela `clientes_<nome>` do Supabase, que era UMA POR
        # CLIENTE — o mesmo vício do clone, com DDL a cada cliente novo. Aqui é
        # uma tabela só, com cliente_id. Colunas espelham as que os workflows
        # realmente usam: id_whatsapp, nome, status ('HUMANO' no handoff) e
        # ultima_mensagem.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contatos (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                id_whatsapp TEXT NOT NULL,
                nome TEXT,
                status TEXT NOT NULL DEFAULT 'IA'
                    CHECK (status IN ('IA', 'HUMANO')),
                ultima_mensagem TIMESTAMPTZ,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (cliente_id, id_whatsapp)
            )
        """)
        # `respondeu_follow` nasceu em 02/10/2026 espelhando um campo do n8n
        # antigo, mas nunca foi lido nem escrito por código nenhum — morto
        # desde que nasceu. Sai pra dar lugar ao campo de verdade do
        # follow-up agendado, logo abaixo.
        conn.execute("ALTER TABLE contatos DROP COLUMN IF EXISTS respondeu_follow")
        # Memória de longo prazo da conversa (04/12/2026): o agente só enxerga
        # as últimas MAX_HISTORICO mensagens; o que sai dessa janela é
        # condensado num resumo por contato, injetado como system na resposta.
        # `resumo_ate_id` marca a última agente_mensagens.id já coberta — é o
        # que deixa o worker resumir só o trecho novo, nunca a conversa inteira
        # de novo.
        conn.execute("ALTER TABLE contatos ADD COLUMN IF NOT EXISTS "
                     "resumo_conversa TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE contatos ADD COLUMN IF NOT EXISTS "
                     "resumo_ate_id INTEGER NOT NULL DEFAULT 0")
        # Memória da conversa, por contato. Separada de chat_mensagens, que é o
        # chat do PAINEL (operador conversando sobre o cliente) — misturar os
        # dois faria o agente responder ao paciente com contexto de manutenção.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agente_mensagens (
                id SERIAL PRIMARY KEY,
                contato_id INTEGER NOT NULL REFERENCES contatos(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                conteudo TEXT NOT NULL,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agente_mensagens_contato "
            "ON agente_mensagens (contato_id, criado_em)"
        )
        # QA de atendimento (30/10/2026): um juiz (LLM) relê a conversa e
        # aponta problema — "ok"/"atencao"/"critico". Append-only (uma linha
        # por rodada de análise); o estado atual de um contato é sempre a
        # linha mais recente dele. `ultima_mensagem_id` é o que permite
        # reavaliar só quem tem mensagem nova desde a última rodada.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS qa_avaliacoes (
                id SERIAL PRIMARY KEY,
                contato_id INTEGER NOT NULL REFERENCES contatos(id) ON DELETE CASCADE,
                severidade TEXT NOT NULL CHECK (severidade IN ('ok', 'atencao', 'critico')),
                problemas JSONB NOT NULL DEFAULT '[]',
                resumo TEXT NOT NULL,
                ultima_mensagem_id INTEGER NOT NULL,
                resolvido BOOLEAN NOT NULL DEFAULT FALSE,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_qa_avaliacoes_contato "
            "ON qa_avaliacoes (contato_id, criado_em DESC)"
        )
        # Sugestão de melhoria de prompt baseada no QA (30/10/2026): depois
        # que um número de avaliações ruins se acumula, o sistema PROPÕE um
        # ajuste de prompt — nunca aplica sozinho (ver qa_atendimento.py,
        # LIMIAR_PROBLEMAS_PARA_SUGESTAO). `usada_em_sugestao` impede gerar a
        # mesma sugestão de novo a partir dos mesmos problemas já considerados.
        conn.execute("ALTER TABLE qa_avaliacoes ADD COLUMN IF NOT EXISTS usada_em_sugestao BOOLEAN NOT NULL DEFAULT FALSE")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS prompt_melhoria_sugerida TEXT")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS prompt_melhoria_motivo TEXT")
        # Quando o cliente usa prompt em seções, a sugestão de melhoria do QA
        # também vem em seções (Fase 2, 04/12/2026) — aplicar preserva a
        # estrutura em vez de rebaixar o prompt pra texto livre.
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS prompt_melhoria_secoes JSONB")
        # Idempotência: o WhatsApp reentrega, e a fila reentrega no retry. Sem
        # esta trava o paciente recebe a mesma resposta duas vezes. O UNIQUE é a
        # garantia real — checar antes de processar é corrida, não trava.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mensagens_processadas (
                mensagem_id TEXT PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                processada_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Métricas de ferramenta (30/10/2026): quantas vezes cada ferramenta é
        # chamada, quanto demora, quanto falha — nos três lugares que executam
        # ferramenta (worker_agente.py, agente_chat.py, agente_geral.py). É o
        # dado que embasa decisão de onde vale repetir o que já foi feito com
        # o Kommo (tirar do MCP, cachear schema/transporte). `ferramenta` já
        # identifica o MCP de origem sem coluna extra: nome de MCP vem
        # prefixado pelo apelido (mcp_cliente.SEPARADOR), nativa não.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS metricas_ferramentas (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                origem TEXT NOT NULL CHECK (origem IN ('worker', 'chat', 'geral')),
                ferramenta TEXT NOT NULL,
                sucesso BOOLEAN NOT NULL,
                duracao_ms INTEGER NOT NULL,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_metricas_ferramentas_consulta "
            "ON metricas_ferramentas (ferramenta, criado_em DESC)"
        )
        # Eventos de atendimento (31/10/2026): quando o agente pede handoff e
        # quando um humano de fato responde de verdade — base pro relatório
        # por cliente (quantidade de atendimento, tempo até resposta humana).
        # `humano_respondeu` vem do mesmo mecanismo já provado no workflow
        # "Ecossistema IA - Bruno" (node "FromMe?"): qualquer mensagem
        # enviada manualmente pelo WhatsApp, não pela nossa API, chega como
        # `fromMe: true` no webhook — ver trilho_n8n.py/CODIGO_NORMALIZA.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS eventos_atendimento (
                id SERIAL PRIMARY KEY,
                contato_id INTEGER NOT NULL REFERENCES contatos(id) ON DELETE CASCADE,
                tipo TEXT NOT NULL CHECK (tipo IN ('handoff_solicitado', 'humano_respondeu')),
                detalhe JSONB,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_eventos_atendimento_contato "
            "ON eventos_atendimento (contato_id, criado_em)"
        )
        # Webhook do Kommo (01/11/2026): a busca de lead por telefone ao vivo
        # (contato -> lead) funciona, mas só na hora que a mensagem chega —
        # se o lead for criado DEPOIS da primeira mensagem, ou a busca falhar
        # por qualquer instabilidade do Kommo, a IA ATIVA nunca é marcada.
        # Com o Kommo chamando nosso webhook assim que um lead nasce, a gente
        # marca a tag e guarda telefone+tags aqui — gating na hora de
        # responder fica uma leitura local, sem depender do Kommo estar no
        # ar. Token por cliente: só quem conhece o token deste cliente
        # consegue simular "lead novo" pra ele (ver servidor.py).
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS kommo_webhook_token TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kommo_leads (
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                telefone TEXT NOT NULL,
                lead_id BIGINT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (cliente_id, telefone)
            )
        """)
        # 01/11/2026: Fernando pediu os outros eventos do webhook também
        # ("update_lead" tag mudou, "status_lead" etapa do funil mudou) —
        # além de manter `kommo_leads` sincronizado, guarda o que mudou de
        # fato em `kommo_lead_eventos`, virando a trilha de auditoria que
        # faltava pra alimentar uma futura análise de etapas do funil
        # (ficou fora de escopo até agora por falta exatamente disso).
        conn.execute("ALTER TABLE kommo_leads ADD COLUMN IF NOT EXISTS status_id BIGINT")
        conn.execute("ALTER TABLE kommo_leads ADD COLUMN IF NOT EXISTS pipeline_id BIGINT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_kommo_leads_lead_id "
            "ON kommo_leads (cliente_id, lead_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kommo_lead_eventos (
                id SERIAL PRIMARY KEY,
                cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
                lead_id BIGINT NOT NULL,
                telefone TEXT,
                tipo TEXT NOT NULL CHECK (tipo IN ('criado', 'mudou')),
                detalhe JSONB,
                criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_kommo_lead_eventos_lead "
            "ON kommo_lead_eventos (cliente_id, lead_id, criado_em)"
        )
        # Follow-up agendado (02/11/2026, a pedido do Fernando): se o paciente
        # para de responder depois de uma mensagem da IA, tenta reengajar
        # sozinho — tempo de espera configurável POR CLIENTE (0/vazio desliga
        # a funcionalidade pra ele). `follow_up_enviado_em` marca que já
        # mandou um follow-up nesta janela de silêncio (não manda dois);
        # volta a NULL sozinho assim que o paciente manda mensagem de novo
        # (ver obter_ou_criar_contato).
        conn.execute("ALTER TABLE contatos ADD COLUMN IF NOT EXISTS follow_up_enviado_em TIMESTAMPTZ")
        conn.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS follow_up_horas INTEGER")


# --- estado do agente de atendimento ------------------------------------

def obter_ou_criar_contato(cliente_id: int, id_whatsapp: str, nome: str = "") -> dict:
    """Devolve o contato, criando se for a primeira mensagem dele.

    `ON CONFLICT DO UPDATE` em vez de SELECT-depois-INSERT: duas mensagens
    simultâneas do mesmo número criariam duas linhas na versão ingênua.

    `criado_agora`: `xmax = 0` é o jeito do Postgres dizer "esta linha veio
    do INSERT, não do caminho do ON CONFLICT" — é como o worker sabe que é a
    primeira mensagem de verdade deste contato, sem outra consulta, pra
    decidir se tenta provisionar a tag IA ATIVA no Kommo (ver
    worker_agente.py:_provisionar_tag_ia_ativa).

    `follow_up_enviado_em` volta a NULL em TODA mensagem nova (não só na
    primeira) — é o sinal de "o paciente voltou a falar", que reabre a
    chance de um follow-up futuro na próxima vez que ele ficar quieto
    (ver contatos_elegiveis_para_follow_up).
    """
    with _conectar() as conn:
        linha = conn.execute(
            """
            INSERT INTO contatos (cliente_id, id_whatsapp, nome, ultima_mensagem)
            VALUES (%s, %s, NULLIF(%s, ''), now())
            ON CONFLICT (cliente_id, id_whatsapp) DO UPDATE
                SET ultima_mensagem = now(),
                    nome = COALESCE(contatos.nome, EXCLUDED.nome),
                    follow_up_enviado_em = NULL
            RETURNING id, cliente_id, id_whatsapp, nome, status,
                      (xmax = 0) AS criado_agora
            """,
            (cliente_id, id_whatsapp, nome or ""),
        ).fetchone()
    campos = ("id", "cliente_id", "id_whatsapp", "nome", "status", "criado_agora")
    return dict(zip(campos, linha))


def existe_contato(cliente_id: int, id_whatsapp: str) -> bool:
    """Só olha se o telefone já tem conversa iniciada neste cliente — nunca
    cria. Usado pelo recebedor do webhook do Kommo (servidor.py): uma conta
    Kommo normalmente tem leads de vários funis, não só os que um dia vão
    falar com a IA pelo WhatsApp — processar um lead cujo telefone nunca
    apareceu aqui marcaria/tagueraria gente fora do nosso funil."""
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT 1 FROM contatos WHERE cliente_id = %s AND id_whatsapp = %s",
            (cliente_id, id_whatsapp),
        ).fetchone()
    return linha is not None


# As 7 seções do prompt estruturado, NA ORDEM em que entram no texto final.
# (chave, título, dica da tela). A ordem importa: identidade primeiro ancora a
# persona; exemplos por último porque o modelo imita o que leu mais perto do
# fim das instruções.
SECOES_PROMPT = (
    ("identidade", "Identidade e tom",
     "Quem é a persona: nome, empresa, tom de voz."),
    ("dados_negocio", "Dados do negócio",
     "Endereço, horários, preços, links, formas de pagamento — só fatos."),
    ("objetivo", "Objetivo da conversa",
     "O que é sucesso: lead qualificado? agendamento? venda?"),
    ("fluxo", "Fluxo de qualificação",
     "As perguntas, em ordem, uma por vez — e o que fazer com cada resposta."),
    ("regras", "Regras do negócio",
     "O que nunca prometer; política de desconto; assuntos proibidos."),
    ("humano", "Quando chamar humano",
     "Gatilhos específicos deste cliente (os gerais o sistema já aplica)."),
    ("exemplos", "Exemplos de resposta",
     "2 ou 3 pares pergunta→resposta ideais, no tom da casa."),
)


def filtrar_secoes(secoes: dict) -> dict:
    """Só as chaves conhecidas, com texto aparado. Chave desconhecida é
    descartada em silêncio — vem de formulário, não de código."""
    limpas = {}
    for chave, _, _ in SECOES_PROMPT:
        texto = str((secoes or {}).get(chave) or "").strip()
        if texto:
            limpas[chave] = texto
    return limpas


def montar_prompt_das_secoes(secoes: dict) -> str:
    """Monta o texto final do prompt a partir das seções, na ordem canônica.
    Seção vazia não vira título órfão — simplesmente não entra."""
    partes = []
    for chave, titulo, _ in SECOES_PROMPT:
        texto = str((secoes or {}).get(chave) or "").strip()
        if texto:
            partes.append(f"### {titulo}\n{texto}")
    return "\n\n".join(partes)


def salvar_prompt_secoes(cliente_id: int, secoes: dict) -> str:
    """Grava as seções E o texto montado delas em prompt_sugerido (com o
    mesmo backup de um nível do definir_prompt). Devolve o texto montado.

    prompt_sugerido continua sendo a única fonte que o worker lê — as seções
    são a forma de EDITAR, não um segundo prompt que poderia divergir."""
    limpas = filtrar_secoes(secoes)
    montado = montar_prompt_das_secoes(limpas)
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET prompt_secoes = %s, "
            "prompt_anterior = prompt_sugerido, prompt_sugerido = %s, "
            "atualizado_em = now() WHERE id = %s",
            (json.dumps(limpas, ensure_ascii=False), montado, cliente_id),
        )
    return montado


def definir_prompt(cliente_id: int, texto: str):
    """Grava o prompt do agente escrito à mão.

    Até 02/10/2026 esse campo só era preenchido pelo retorno da Batch API, a
    partir do briefing — não havia como escrever nem corrigir uma vírgula sem
    gerar tudo de novo. Com o agente rodando no nosso worker, este texto É o
    system prompt dele (ver worker_agente.py), então precisa ser editável.

    O valor que está saindo vai pra `prompt_anterior` antes de ser sobrescrito
    (pedido do Fernando, 28/10/2026) — é o que permite desfazer uma troca ruim,
    inclusive pelo próprio agente geral no WhatsApp (ver
    restaurar_prompt_anterior). Só guarda UM nível (a troca anterior), não um
    histórico inteiro — é o suficiente pro caso de "acabei de estragar isso".

    Escrever texto livre APAGA prompt_secoes: as seções descrevem um texto que
    acabou de deixar de existir, e seções velhas ao lado de texto novo é
    exatamente a divergência que a Fase 1 quer impedir. A tela volta ao modo
    texto livre, e "Organizar em seções" refaz a estrutura quando quiserem.
    """
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET prompt_anterior = prompt_sugerido, "
            "prompt_sugerido = %s, prompt_secoes = NULL, "
            "atualizado_em = now() WHERE id = %s",
            (texto, cliente_id),
        )


def restaurar_prompt_anterior(cliente_id: int) -> bool:
    """Desfaz a última troca de prompt, trocando de volta com `prompt_anterior`.

    É uma TROCA, não uma cópia — chamar de novo desfaz o desfazer (volta pro
    que estava antes do restore), então restaurar duas vezes seguidas não
    perde nada. Devolve False se não há o que restaurar (cliente novo, ou
    prompt nunca foi trocado)."""
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT prompt_sugerido, prompt_anterior FROM clientes WHERE id = %s",
            (cliente_id,),
        ).fetchone()
        if not linha or linha[1] is None:
            return False
        atual, anterior = linha
        # O texto restaurado pode não corresponder às seções gravadas — e
        # seções que descrevem outro texto são pior que nenhuma: a tela
        # mostraria uma estrutura que o agente não está usando.
        conn.execute(
            "UPDATE clientes SET prompt_sugerido = %s, prompt_anterior = %s, "
            "prompt_secoes = NULL, atualizado_em = now() WHERE id = %s",
            (anterior, atual, cliente_id),
        )
    return True


def listar_contatos(cliente_id: int, limite: int = 100) -> list:
    """Quem está conversando com o agente deste cliente, mais recente primeiro.

    Traz a última mensagem junto porque a tela sem ela é inútil: uma lista de
    telefones não diz a quem o operador precisa atender primeiro.
    """
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT c.id, c.id_whatsapp, c.nome, c.status, c.ultima_mensagem,
                   (SELECT conteudo FROM agente_mensagens m
                     WHERE m.contato_id = c.id ORDER BY m.criado_em DESC LIMIT 1),
                   (SELECT count(*) FROM agente_mensagens m WHERE m.contato_id = c.id),
                   qa.severidade, qa.resumo
              FROM contatos c
              LEFT JOIN LATERAL (
                  SELECT severidade, resumo FROM qa_avaliacoes
                   WHERE contato_id = c.id AND resolvido = FALSE
                   ORDER BY criado_em DESC LIMIT 1
              ) qa ON TRUE
             WHERE c.cliente_id = %s
             ORDER BY c.ultima_mensagem DESC NULLS LAST
             LIMIT %s
            """,
            (cliente_id, limite),
        ).fetchall()
    campos = ("id", "id_whatsapp", "nome", "status", "ultima_mensagem",
              "ultima_fala", "total_mensagens", "qa_severidade", "qa_resumo")
    # isoformat como o resto do módulo (listar_logs, listar_mensagens): datetime
    # cru estoura no json.dumps da resposta e derruba a conexão sem explicação
    return [
        {**dict(zip(campos, l)),
         "ultima_mensagem": l[4].isoformat() if l[4] else None}
        for l in linhas
    ]


def contatos_pendentes_de_qa(cliente_id: int, limite: int = 15) -> list:
    """Contatos com resposta do agente mais nova que a última análise de QA
    (ou nunca analisados) — é só isso que `qa/rodar` precisa reler. Reavaliar
    quem não mudou desde a última rodada seria pagar de novo pelo mesmo
    veredito."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT c.id, ultima.id
              FROM contatos c
              JOIN LATERAL (
                  SELECT id FROM agente_mensagens
                   WHERE contato_id = c.id AND role = 'assistant'
                   ORDER BY id DESC LIMIT 1
              ) ultima ON TRUE
              LEFT JOIN LATERAL (
                  SELECT ultima_mensagem_id FROM qa_avaliacoes
                   WHERE contato_id = c.id
                   ORDER BY criado_em DESC LIMIT 1
              ) qa ON TRUE
             WHERE c.cliente_id = %s
               AND (qa.ultima_mensagem_id IS NULL OR ultima.id > qa.ultima_mensagem_id)
             ORDER BY ultima.id
             LIMIT %s
            """,
            (cliente_id, limite),
        ).fetchall()
    return [{"id": r[0], "ultima_mensagem_id": r[1]} for r in linhas]


def registrar_avaliacao_qa(contato_id: int, severidade: str, problemas: list,
                            resumo: str, ultima_mensagem_id: int):
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO qa_avaliacoes
                (contato_id, severidade, problemas, resumo, ultima_mensagem_id)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (contato_id, severidade, json.dumps(problemas), resumo, ultima_mensagem_id),
        )


def marcar_qa_resolvida(contato_id: int) -> bool:
    with _conectar() as conn:
        linha = conn.execute(
            """
            UPDATE qa_avaliacoes SET resolvido = TRUE
             WHERE id = (SELECT id FROM qa_avaliacoes
                          WHERE contato_id = %s ORDER BY criado_em DESC LIMIT 1)
            RETURNING id
            """,
            (contato_id,),
        ).fetchone()
    return linha is not None


def obter_avaliacao_qa_atual(contato_id: int) -> dict | None:
    with _conectar() as conn:
        linha = conn.execute(
            """
            SELECT severidade, problemas, resumo, resolvido, criado_em
              FROM qa_avaliacoes WHERE contato_id = %s
             ORDER BY criado_em DESC LIMIT 1
            """,
            (contato_id,),
        ).fetchone()
    if not linha:
        return None
    return {
        "severidade": linha[0], "problemas": linha[1], "resumo": linha[2],
        "resolvido": linha[3], "criado_em": linha[4].isoformat(),
    }


def qa_problemas_pendentes(cliente_id: int) -> list:
    """Avaliações ruins deste cliente que ainda não entraram numa sugestão de
    melhoria de prompt — não filtra por `resolvido`, que é "humano olhou essa
    conversa", conceito diferente de "esse problema já virou sugestão"."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT qa.id, qa.resumo, qa.problemas
              FROM qa_avaliacoes qa
              JOIN contatos c ON c.id = qa.contato_id
             WHERE c.cliente_id = %s AND qa.severidade != 'ok' AND qa.usada_em_sugestao = FALSE
             ORDER BY qa.criado_em
            """,
            (cliente_id,),
        ).fetchall()
    return [{"id": r[0], "resumo": r[1], "problemas": r[2]} for r in linhas]


def marcar_qa_usada_em_sugestao(ids: list):
    if not ids:
        return
    with _conectar() as conn:
        conn.execute(
            "UPDATE qa_avaliacoes SET usada_em_sugestao = TRUE WHERE id = ANY(%s)",
            (ids,),
        )


def salvar_sugestao_melhoria_prompt(cliente_id: int, prompt_sugerido: str,
                                    motivo: str, secoes: dict | None = None):
    """`secoes` presente = a sugestão veio estruturada (cliente usa prompt em
    seções); aplicar deve ir por salvar_prompt_secoes, não por texto livre."""
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET prompt_melhoria_sugerida = %s, prompt_melhoria_motivo = %s, "
            "prompt_melhoria_secoes = %s, atualizado_em = now() WHERE id = %s",
            (prompt_sugerido, motivo,
             json.dumps(secoes, ensure_ascii=False) if secoes else None,
             cliente_id),
        )


def descartar_sugestao_melhoria_prompt(cliente_id: int):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET prompt_melhoria_sugerida = NULL, prompt_melhoria_motivo = NULL, "
            "prompt_melhoria_secoes = NULL, atualizado_em = now() WHERE id = %s",
            (cliente_id,),
        )


def obter_contato(contato_id: int) -> dict | None:
    with _conectar() as conn:
        l = conn.execute(
            "SELECT id, cliente_id, id_whatsapp, nome, status, ultima_mensagem "
            "FROM contatos WHERE id = %s", (contato_id,)
        ).fetchone()
    if l is None:
        return None
    d = dict(zip(("id", "cliente_id", "id_whatsapp", "nome", "status", "ultima_mensagem"), l))
    d["ultima_mensagem"] = l[5].isoformat() if l[5] else None
    return d


def limpar_conversa(contato_id: int) -> int:
    """Apaga o histórico de um contato e devolve quantas mensagens saíram.

    O contato CONTINUA existindo, com o mesmo id e status — some só a memória.
    É o equivalente ao `Deleta Memoria`/`DELETE HISTORY` dos workflows antigos:
    serve pra testar do zero e pra quando a conversa azeda e é melhor recomeçar
    do que o agente ficar preso num mal-entendido.

    As mensagens já processadas NÃO são esquecidas: a trava de idempotência
    continua valendo, senão uma reentrega do WhatsApp seria respondida de novo.
    """
    with _conectar() as conn:
        n = conn.execute(
            "DELETE FROM agente_mensagens WHERE contato_id = %s", (contato_id,)
        ).rowcount
        # O resumo rolante é memória tanto quanto as mensagens: deixá-lo aqui
        # faria o "recomeçar do zero" continuar lembrando do mal-entendido.
        conn.execute(
            "UPDATE contatos SET resumo_conversa = '', resumo_ate_id = 0 "
            "WHERE id = %s", (contato_id,),
        )
    return n or 0


def excluir_contato(contato_id: int) -> bool:
    """Apaga o contato inteiro — diferente de `limpar_conversa`, que só
    esvazia o histórico e mantém a linha. Mensagens, avaliações de QA e
    eventos de atendimento saem juntos (`ON DELETE CASCADE`). Devolve False
    se o id não existia."""
    with _conectar() as conn:
        n = conn.execute("DELETE FROM contatos WHERE id = %s", (contato_id,)).rowcount
    return bool(n)


def definir_status_contato(contato_id: int, status: str):
    """'HUMANO' tira o contato do atendimento automático — é o handoff. O worker
    confere isso ANTES de responder, senão a IA fala por cima do atendente."""
    if status not in ("IA", "HUMANO"):
        raise ValueError(f"status inválido: {status}")
    with _conectar() as conn:
        conn.execute("UPDATE contatos SET status = %s WHERE id = %s", (status, contato_id))


def salvar_mensagem_agente(contato_id: int, role: str, conteudo: str):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO agente_mensagens (contato_id, role, conteudo) VALUES (%s, %s, %s)",
            (contato_id, role, conteudo),
        )


def listar_mensagens_agente(contato_id: int, limite: int = 20) -> list:
    """Últimas N em ordem cronológica. O limite existe pelo mesmo motivo do
    MAX_TURNOS_HISTORICO no painel: histórico longo degrada a resposta além de
    custar caro."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT role, conteudo FROM (
                SELECT role, conteudo, criado_em FROM agente_mensagens
                WHERE contato_id = %s ORDER BY criado_em DESC LIMIT %s
            ) ultimas ORDER BY criado_em
            """,
            (contato_id, limite),
        ).fetchall()
    return [{"role": r[0], "conteudo": r[1]} for r in linhas]


def obter_resumo_conversa(contato_id: int) -> dict:
    """Resumo rolante do contato: {'resumo': str, 'ate_id': int}."""
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT resumo_conversa, resumo_ate_id FROM contatos WHERE id = %s",
            (contato_id,),
        ).fetchone()
    if linha is None:
        return {"resumo": "", "ate_id": 0}
    return {"resumo": linha[0] or "", "ate_id": int(linha[1] or 0)}


def mensagens_fora_da_janela(contato_id: int, janela: int, apos_id: int) -> list:
    """Mensagens que o agente NÃO vê mais (mais antigas que as últimas
    `janela`) e que o resumo ainda não cobriu (id > `apos_id`), em ordem
    cronológica. É a matéria-prima do resumo rolante — nunca devolve nada da
    janela atual, senão o modelo leria o mesmo texto duas vezes."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT id, role, conteudo FROM agente_mensagens
            WHERE contato_id = %s AND id > %s
              AND id NOT IN (
                SELECT id FROM agente_mensagens
                WHERE contato_id = %s
                ORDER BY criado_em DESC, id DESC LIMIT %s
              )
            ORDER BY criado_em, id
            """,
            (contato_id, apos_id, contato_id, janela),
        ).fetchall()
    return [{"id": r[0], "role": r[1], "conteudo": r[2]} for r in linhas]


def salvar_resumo_conversa(contato_id: int, resumo: str, ate_id: int):
    with _conectar() as conn:
        conn.execute(
            "UPDATE contatos SET resumo_conversa = %s, resumo_ate_id = %s "
            "WHERE id = %s",
            (resumo or "", int(ate_id or 0), contato_id),
        )


def definir_grupo_aviso(cliente_id: int, grupo_jid: str):
    """JID do grupo do WhatsApp (ex: 1203630...@g.us) onde o resumo periódico
    de atendimento deste cliente é mandado. Vazio desliga o envio pra ele."""
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET whatsapp_grupo_aviso = NULLIF(%s, ''), atualizado_em = now() "
            "WHERE id = %s",
            (grupo_jid.strip(), cliente_id),
        )


def listar_clientes_com_grupo_aviso() -> list:
    """Só os clientes com grupo cadastrado — é quem entra no envio do resumo
    periódico (ver resumo_atendimento em servidor.py, chamado pelo n8n)."""
    with _conectar() as conn:
        linhas = conn.execute(
            "SELECT id, cliente_nome, whatsapp_grupo_aviso FROM clientes "
            "WHERE whatsapp_grupo_aviso IS NOT NULL"
        ).fetchall()
    return [{"id": r[0], "cliente_nome": r[1], "grupo": r[2]} for r in linhas]


def resumo_atendimento(cliente_id: int) -> dict:
    """Quantos contatos distintos a IA atendeu hoje e neste mês.

    'Atendeu' = teve pelo menos uma resposta do agente (role='assistant') no
    período — é a métrica mais simples que já diz algo útil; separar por
    etapa/funil ou contar handoff finalizado fica pra quando isso for mapeado
    direito (o Fernando pediu só esse número por enquanto, 15/10/2026).
    """
    with _conectar() as conn:
        linha = conn.execute(
            """
            SELECT
                count(DISTINCT c.id) FILTER (
                    WHERE m.criado_em >= date_trunc('day', now())
                ),
                count(DISTINCT c.id) FILTER (
                    WHERE m.criado_em >= date_trunc('month', now())
                )
            FROM contatos c
            JOIN agente_mensagens m ON m.contato_id = c.id
            WHERE c.cliente_id = %s AND m.role = 'assistant'
            """,
            (cliente_id,),
        ).fetchone()
    return {"atendidos_hoje": linha[0] or 0, "atendidos_mes": linha[1] or 0}


def registrar_evento_atendimento(contato_id: int, tipo: str, detalhe: dict = None):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO eventos_atendimento (contato_id, tipo, detalhe) VALUES (%s, %s, %s)",
            (contato_id, tipo, json.dumps(detalhe) if detalhe is not None else None),
        )


def relatorio_atendimento(cliente_id: int, dias: int = 30) -> dict:
    """Quantidade de atendimentos no período + cada handoff pedido, pareado
    com a resposta humana de verdade seguinte (se já tiver vindo) — é daí
    que sai o tempo de resposta. Handoff sem `humano_respondeu` ainda
    (`resposta_em` None) significa que ninguém assumiu de verdade até agora."""
    with _conectar() as conn:
        atendimentos = conn.execute(
            """
            SELECT count(DISTINCT c.id) FROM contatos c
              JOIN agente_mensagens m ON m.contato_id = c.id
             WHERE c.cliente_id = %s AND m.role = 'assistant'
               AND m.criado_em >= now() - make_interval(days => %s)
            """,
            (cliente_id, dias),
        ).fetchone()[0]

        handoffs = conn.execute(
            """
            SELECT h.contato_id, c.nome, c.id_whatsapp, h.detalhe->>'motivo' AS motivo,
                   h.criado_em AS handoff_em, r.criado_em AS resposta_em,
                   EXTRACT(EPOCH FROM (r.criado_em - h.criado_em))::int AS tempo_resposta_segundos
              FROM eventos_atendimento h
              JOIN contatos c ON c.id = h.contato_id
              LEFT JOIN LATERAL (
                  SELECT criado_em FROM eventos_atendimento
                   WHERE contato_id = h.contato_id AND tipo = 'humano_respondeu'
                     AND criado_em > h.criado_em
                   ORDER BY criado_em LIMIT 1
              ) r ON TRUE
             WHERE c.cliente_id = %s AND h.tipo = 'handoff_solicitado'
               AND h.criado_em >= now() - make_interval(days => %s)
             ORDER BY h.criado_em DESC
            """,
            (cliente_id, dias),
        ).fetchall()

        # Tendência diária (01/11/2026, a pedido do Fernando): a lista de
        # handoffs acima é por evento, boa pra auditar um caso específico,
        # mas não diz se o atendimento tá melhorando ou piorando com o
        # tempo — pra isso precisa de média por dia. `generate_series` dá o
        # dia mesmo sem handoff nenhum (LEFT JOIN): dia sem dado vira
        # `media_segundos = None`, e quem desenha o gráfico decide mostrar
        # como lacuna de verdade, não como zero (zero pareceria "resposta
        # instantânea", que é outra informação).
        tendencia = conn.execute(
            """
            WITH dias AS (
                SELECT generate_series(
                    (now() - make_interval(days => %s))::date, now()::date, interval '1 day'
                )::date AS dia
            ),
            resolvidos AS (
                SELECT h.criado_em::date AS dia,
                       EXTRACT(EPOCH FROM (r.criado_em - h.criado_em)) AS segundos
                  FROM eventos_atendimento h
                  JOIN contatos c ON c.id = h.contato_id
                  JOIN LATERAL (
                      SELECT criado_em FROM eventos_atendimento
                       WHERE contato_id = h.contato_id AND tipo = 'humano_respondeu'
                         AND criado_em > h.criado_em
                       ORDER BY criado_em LIMIT 1
                  ) r ON TRUE
                 WHERE c.cliente_id = %s AND h.tipo = 'handoff_solicitado'
                   AND h.criado_em >= now() - make_interval(days => %s)
            )
            SELECT d.dia, avg(res.segundos)::int AS media_segundos, count(res.segundos) AS quantidade
              FROM dias d LEFT JOIN resolvidos res ON res.dia = d.dia
             GROUP BY d.dia ORDER BY d.dia
            """,
            (dias, cliente_id, dias),
        ).fetchall()

    campos = ("contato_id", "nome", "id_whatsapp", "motivo", "handoff_em",
              "resposta_em", "tempo_resposta_segundos")
    return {
        "atendimentos": atendimentos or 0,
        "handoffs": [
            {**dict(zip(campos, h)),
             "handoff_em": h[4].isoformat() if h[4] else None,
             "resposta_em": h[5].isoformat() if h[5] else None}
            for h in handoffs
        ],
        "tendencia_diaria": [
            {"dia": t[0].isoformat(), "media_segundos": t[1], "quantidade": t[2]}
            for t in tendencia
        ],
    }


def registrar_mensagem_processada(mensagem_id: str, cliente_id: int) -> bool:
    """True se é nova, False se já foi processada antes.

    Quem garante é o PRIMARY KEY, não um SELECT anterior: entre o SELECT e o
    INSERT cabe outra entrega da mesma mensagem, e o paciente receberia a
    resposta duas vezes.
    """
    with _conectar() as conn:
        linha = conn.execute(
            "INSERT INTO mensagens_processadas (mensagem_id, cliente_id) VALUES (%s, %s) "
            "ON CONFLICT (mensagem_id) DO NOTHING RETURNING mensagem_id",
            (mensagem_id, cliente_id),
        ).fetchone()
    return linha is not None


# --- clientes ---------------------------------------------------------

def criar_cliente_rascunho(cliente_nome: str) -> int:
    with _conectar() as conn:
        linha = conn.execute(
            "INSERT INTO clientes (cliente_nome) VALUES (%s) RETURNING id",
            (cliente_nome,),
        ).fetchone()
    registrar_log(linha[0], "sistema", f"Cliente '{cliente_nome}' criado (rascunho).")
    return linha[0]


# Segredo não sai daqui: `obter_cliente` é devolvido pro navegador em
# `GET /clientes/<id>`. O token do Kommo e a chave da OpenAI ficam cifrados no
# banco e só são lidos pelas funções próprias (obter_credenciais_kommo,
# obter_chave_openai_cliente), nunca pela leitura genérica.
COLUNAS_SECRETAS = ("kommo_token_cifrado", "openai_api_key_cifrada",
                    "kommo_webhook_token", "google_agenda_refresh")


def _linha_para_cliente(cursor, r) -> dict:
    """Mapeia pelo nome da coluna, não pela posição.

    A versão anterior listava as colunas à mão no SELECT e no dict. Toda coluna
    nova precisava ser acrescentada nos dois lugares, e quem esquecia não via
    erro: o campo simplesmente chegava `None`. Foi assim que `openai_projeto_id`
    e `evolution_instancia` ficaram invisíveis em 06/10/2026 — e, como a
    exclusão do cliente usa esses campos pra arquivar o projeto da OpenAI e
    apagar a instância do WhatsApp, a limpeza não acontecia e ninguém era
    avisado.
    """
    nomes = [d[0] for d in cursor.description]
    cliente = {}
    for nome, valor in zip(nomes, r):
        if nome in COLUNAS_SECRETAS:
            continue
        cliente[nome] = valor.isoformat() if hasattr(valor, "isoformat") else valor
    return cliente


def obter_cliente(cliente_id: int) -> dict | None:
    with _conectar() as conn:
        cur = conn.execute("SELECT * FROM clientes WHERE id = %s", (cliente_id,))
        r = cur.fetchone()
        return _linha_para_cliente(cur, r) if r else None


def listar_clientes() -> list:
    with _conectar() as conn:
        # qa_pendentes: quantos contatos deste cliente têm, como veredito mais
        # recente AINDA não resolvido, algo diferente de "ok" — mesma regra de
        # badge usada em listar_contatos, só que contada por cliente pro card
        # do dashboard. _linha_para_cliente mapeia por nome de coluna, então a
        # subquery nomeada já chega pronta no dict, sem código extra.
        cur = conn.execute("""
            SELECT c.*, (
                SELECT count(*) FROM (
                    SELECT DISTINCT ON (qa.contato_id) qa.severidade
                      FROM qa_avaliacoes qa
                      JOIN contatos ct ON ct.id = qa.contato_id
                     WHERE ct.cliente_id = c.id AND qa.resolvido = FALSE
                     ORDER BY qa.contato_id, qa.criado_em DESC
                ) latest
                WHERE latest.severidade != 'ok'
            ) AS qa_pendentes
            FROM clientes c ORDER BY c.criado_em DESC
        """)
        return [_linha_para_cliente(cur, r) for r in cur.fetchall()]


def marcar_cliente_ativo(cliente_id: int):
    """Cliente pronto pra atender — sem clone no n8n, o worker_agente.py lê
    prompt/Kommo/OpenAI direto do Postgres a partir daqui."""
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET status = 'ativo', atualizado_em = now() WHERE id = %s",
            (cliente_id,),
        )
    registrar_log(cliente_id, "sistema", "Credenciais salvas — cliente ativo.")


def marcar_cliente_erro(cliente_id: int, erro: str):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET status = 'erro', atualizado_em = now() WHERE id = %s",
            (cliente_id,),
        )
    registrar_log(cliente_id, "erro", erro)


# --- logs ---------------------------------------------------------

def registrar_log(cliente_id: int, tipo: str, mensagem: str, detalhe: dict = None):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO logs (cliente_id, tipo, mensagem, detalhe) VALUES (%s, %s, %s, %s)",
            (cliente_id, tipo, mensagem, json.dumps(detalhe) if detalhe is not None else None),
        )


def listar_logs(cliente_id: int, limite: int = 50) -> list:
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT tipo, mensagem, detalhe, criado_em FROM logs
            WHERE cliente_id = %s ORDER BY criado_em DESC LIMIT %s
            """,
            (cliente_id, limite),
        ).fetchall()
    return [
        {"tipo": r[0], "mensagem": r[1], "detalhe": r[2], "criado_em": r[3].isoformat()}
        for r in linhas
    ]


def registrar_metrica_ferramenta(cliente_id: int, origem: str, ferramenta: str,
                                  sucesso: bool, duracao_ms: int):
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO metricas_ferramentas (cliente_id, origem, ferramenta, sucesso, duracao_ms)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (cliente_id, origem, ferramenta, bool(sucesso), int(duracao_ms)),
        )


def agregado_metricas_ferramentas(dias: int = 7) -> list:
    """Resumo por ferramenta nos últimos `dias`: quantas chamadas, tempo
    médio, taxa de erro — ordenado pelas mais chamadas primeiro, que é onde
    cache/tirar do MCP rende mais."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT ferramenta, origem,
                   count(*) AS chamadas,
                   round(avg(duracao_ms))::int AS duracao_media_ms,
                   round(100.0 * count(*) FILTER (WHERE NOT sucesso) / count(*), 1)::float AS taxa_erro_pct
              FROM metricas_ferramentas
             WHERE criado_em >= now() - make_interval(days => %s)
             GROUP BY ferramenta, origem
             ORDER BY chamadas DESC
            """,
            (dias,),
        ).fetchall()
    campos = ("ferramenta", "origem", "chamadas", "duracao_media_ms", "taxa_erro_pct")
    return [dict(zip(campos, l)) for l in linhas]


# --- chat ---------------------------------------------------------

def salvar_mensagem(cliente_id: int, role: str, conteudo: str):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO chat_mensagens (cliente_id, role, conteudo) VALUES (%s, %s, %s)",
            (cliente_id, role, conteudo),
        )


def listar_mensagens(cliente_id: int) -> list:
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT role, conteudo, criado_em FROM chat_mensagens
            WHERE cliente_id = %s ORDER BY criado_em ASC
            """,
            (cliente_id,),
        ).fetchall()
    return [{"role": r[0], "conteudo": r[1], "criado_em": r[2].isoformat()} for r in linhas]


def definir_projeto_openai(cliente_id: int, projeto_id: str, api_key_cifrada: str = ""):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET openai_projeto_id = %s, "
            "openai_api_key_cifrada = COALESCE(NULLIF(%s, ''), openai_api_key_cifrada), "
            "atualizado_em = now() WHERE id = %s",
            (projeto_id or None, api_key_cifrada, cliente_id),
        )


def obter_cliente_por_instancia(instancia: str) -> dict:
    """De qual cliente é esta instância do Evolution. Devolve {} se nenhuma.

    Join em `cliente_instancias_evolution` (28/11/2026), não mais comparação
    direta com `clientes.evolution_instancia` — um cliente pode ter mais de
    uma instância agora, e essa coluna só guarda a principal."""
    if not instancia:
        return {}
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT c.* FROM clientes c "
            "JOIN cliente_instancias_evolution i ON i.cliente_id = c.id "
            "WHERE i.instancia = %s", (instancia,)
        )
        linha = cur.fetchone()
        return _linha_para_cliente(cur, linha) if linha else {}


def obter_config(chave: str, padrao: str = "") -> str:
    with _conectar() as conn:
        r = conn.execute("SELECT valor FROM configuracoes WHERE chave = %s", (chave,)).fetchone()
    return (r[0] if r else "") or padrao


def definir_config(chave: str, valor: str):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO configuracoes (chave, valor) VALUES (%s, %s) "
            "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor, atualizado_em = now()",
            (chave, valor),
        )


def obter_demandante(id_whatsapp: str) -> dict:
    """Quem é este número e por qual cliente ele fala. {} se não cadastrado.

    Não cadastrado é o caso NORMAL: qualquer um pode mandar mensagem pro número
    da A5. Quem responde decide o que fazer com desconhecido.
    """
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT d.id, d.id_whatsapp, d.cliente_id, d.nome, d.ativo, c.cliente_nome "
            "FROM demandantes d JOIN clientes c ON c.id = d.cliente_id "
            "WHERE d.id_whatsapp = %s",
            (id_whatsapp,),
        )
        r = cur.fetchone()
    if not r:
        return {}
    return dict(zip(["id", "id_whatsapp", "cliente_id", "nome", "ativo", "cliente_nome"], r))


def listar_demandantes() -> list:
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT d.id, d.id_whatsapp, d.cliente_id, d.nome, d.ativo, c.cliente_nome "
            "FROM demandantes d JOIN clientes c ON c.id = d.cliente_id ORDER BY c.cliente_nome"
        )
        return [dict(zip(["id", "id_whatsapp", "cliente_id", "nome", "ativo", "cliente_nome"], r))
                for r in cur.fetchall()]


def salvar_demandante(id_whatsapp: str, cliente_id: int, nome: str = "", ativo: bool = True):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO demandantes (id_whatsapp, cliente_id, nome, ativo) "
            "VALUES (%s, %s, NULLIF(%s,''), %s) "
            "ON CONFLICT (id_whatsapp) DO UPDATE SET cliente_id = EXCLUDED.cliente_id, "
            "nome = COALESCE(EXCLUDED.nome, demandantes.nome), ativo = EXCLUDED.ativo",
            (id_whatsapp.strip(), cliente_id, nome.strip(), bool(ativo)),
        )


def remover_demandante(id_whatsapp: str):
    with _conectar() as conn:
        conn.execute("DELETE FROM demandantes WHERE id_whatsapp = %s", (id_whatsapp,))


def listar_midias_do_cliente(cliente_id: int) -> list:
    """Arquivos cadastrados deste cliente. Só dele — item de um cliente nunca
    pode ser oferecido ao agente de outro."""
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT id, nome, descricao, pb_record_id, pb_filename, nome_original, "
            "mimetype, tamanho FROM cliente_midias WHERE cliente_id = %s ORDER BY nome",
            (cliente_id,))
        colunas = [d[0] for d in cur.description]
        return [dict(zip(colunas, linha)) for linha in cur.fetchall()]


def obter_midia(cliente_id: int, nome: str) -> dict | None:
    """Busca por nome DENTRO do cliente: é assim que a ferramenta do agente
    resolve o que enviar, e o cliente_id não vem do modelo."""
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT id, nome, descricao, pb_record_id, pb_filename, nome_original, "
            "mimetype, tamanho FROM cliente_midias "
            "WHERE cliente_id = %s AND lower(nome) = lower(%s)", (cliente_id, nome))
        linha = cur.fetchone()
        if not linha:
            return None
        return dict(zip([d[0] for d in cur.description], linha))


def salvar_midia(cliente_id: int, nome: str, descricao: str, pb_record_id: str,
                 pb_filename: str, nome_original: str, mimetype: str,
                 tamanho: int) -> dict:
    with _conectar() as conn:
        cur = conn.execute(
            """INSERT INTO cliente_midias (cliente_id, nome, descricao, pb_record_id,
                   pb_filename, nome_original, mimetype, tamanho)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (cliente_id, nome) DO UPDATE SET
                   descricao = EXCLUDED.descricao,
                   pb_record_id = EXCLUDED.pb_record_id,
                   pb_filename = EXCLUDED.pb_filename,
                   nome_original = EXCLUDED.nome_original,
                   mimetype = EXCLUDED.mimetype, tamanho = EXCLUDED.tamanho
               RETURNING id, pb_record_id""",
            (cliente_id, nome, descricao, pb_record_id, pb_filename, nome_original,
             mimetype, tamanho))
        linha = cur.fetchone()
        return {"id": linha[0], "pb_record_id": linha[1]}


def atualizar_midia(cliente_id: int, midia_id: int, nome: str,
                    descricao: str) -> dict:
    """Renomeia e reescreve o "quando usar" de um arquivo já cadastrado.

    Renomear NÃO é inofensivo: o agente escolhe o arquivo pelo nome, e o nome
    antigo pode estar escrito no prompt do cliente. Quem chama avisa — aqui a
    única garantia é não deixar dois arquivos com o mesmo nome no mesmo
    cliente, que faria `obter_midia` devolver um dos dois sem critério.
    """
    nome = (nome or "").strip()
    if not nome:
        return {"erro": "o nome não pode ficar vazio — é por ele que o agente escolhe"}
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT id FROM cliente_midias WHERE cliente_id = %s "
            "AND lower(nome) = lower(%s) AND id <> %s",
            (cliente_id, nome, midia_id))
        if cur.fetchone():
            return {"erro": f"já existe outro arquivo chamado '{nome}' neste cliente"}
        cur = conn.execute(
            "UPDATE cliente_midias SET nome = %s, descricao = %s "
            "WHERE cliente_id = %s AND id = %s RETURNING nome, descricao",
            (nome, (descricao or "").strip(), cliente_id, midia_id))
        linha = cur.fetchone()
    if not linha:
        return {"erro": "arquivo não encontrado neste cliente"}
    return {"nome": linha[0], "descricao": linha[1]}


def trocar_arquivo_midia(cliente_id: int, midia_id: int, pb_record_id: str,
                         pb_filename: str, nome_original: str, mimetype: str,
                         tamanho: int) -> str:
    """Troca o arquivo mantendo nome e descrição. Devolve o record antigo, pra
    quem chamou removê-lo do PocketBase — deixar órfão acumula lixo no hub."""
    with _conectar() as conn:
        # lê o antigo ANTES de sobrescrever: subconsulta dentro do RETURNING
        # depende de qual snapshot o Postgres enxerga, e não vale o risco
        cur = conn.execute(
            "SELECT pb_record_id FROM cliente_midias WHERE cliente_id = %s AND id = %s",
            (cliente_id, midia_id))
        linha = cur.fetchone()
        if not linha:
            return ""
        antigo = linha[0]
        conn.execute(
            "UPDATE cliente_midias SET pb_record_id = %s, pb_filename = %s, "
            "nome_original = %s, mimetype = %s, tamanho = %s "
            "WHERE cliente_id = %s AND id = %s",
            (pb_record_id, pb_filename, nome_original, mimetype, tamanho,
             cliente_id, midia_id))
    return antigo


def apagar_midia(cliente_id: int, midia_id: int) -> str:
    """Devolve o record_id pra quem chamou apagar do PocketBase também — linha
    removida com arquivo órfão deixa lixo acumulando no hub."""
    with _conectar() as conn:
        cur = conn.execute(
            "DELETE FROM cliente_midias WHERE cliente_id = %s AND id = %s "
            "RETURNING pb_record_id", (cliente_id, midia_id))
        linha = cur.fetchone()
        return linha[0] if linha else ""


def listar_mcps_do_cliente(cliente_id: int, so_ativos: bool = False,
                           so_atendimento: bool = False) -> list:
    """MCPs deste cliente, com o token já decifrado.

    `so_atendimento` é o que o worker usa: traz só o que foi marcado como
    liberado pro agente que fala com o paciente.
    """
    import cofre
    filtros = ["cliente_id = %s"]
    if so_ativos or so_atendimento:
        filtros.append("ativo")
    if so_atendimento:
        filtros.append("no_atendimento")
    with _conectar() as conn:
        cur = conn.execute(
            f"SELECT id, apelido, path, token_cifrado, ativo, no_atendimento "
            f"FROM cliente_mcps WHERE {' AND '.join(filtros)} ORDER BY apelido",
            (cliente_id,),
        )
        linhas = cur.fetchall()
    saida = []
    for i, apelido, path, cifrado, ativo, atend in linhas:
        try:
            token = cofre.decifrar(cifrado) if cifrado else ""
        except Exception:  # noqa: BLE001 — cofre trocado não pode esconder o MCP da tela
            token = ""
        # Sem token próprio, cai no bearer compartilhado dos MCPs internos: desde
        # 07/10/2026 todos exigem token, e obrigar a digitar em cada ligação só
        # geraria erro de digitação. MCP de terceiro, com token próprio, continua
        # usando o dele.
        if not token:
            token = carregar_env().get("MCP_TOKEN_INTERNO", "").strip()
        saida.append({"id": i, "apelido": apelido, "path": path, "token": token,
                      "ativo": ativo, "no_atendimento": atend})
    return saida


def quem_usa_cada_mcp() -> dict:
    """{path: [nome do cliente, ...]}.

    Serve pra impedir o pior erro possível nesta tela: ligar a base de
    conhecimento de um cliente no agente de outro. Um clique vazaria dado entre
    clientes, e nada no nome do MCP avisa de quem ele é.
    """
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT m.path, c.cliente_nome FROM cliente_mcps m "
            "JOIN clientes c ON c.id = m.cliente_id"
        )
        saida = {}
        for path, nome in cur.fetchall():
            saida.setdefault(path, []).append(nome)
    return saida


def salvar_mcp_do_cliente(cliente_id: int, apelido: str, path: str, token: str = "",
                          ativo: bool = True, no_atendimento: bool = False):
    """Cria ou atualiza. Token vazio não apaga o que já existe — a tela reenvia
    o formulário inteiro, e campo em branco significa "não mexi nisso"."""
    import cofre
    cifrado = cofre.cifrar(token) if (token and cofre.disponivel()) else ""
    with _conectar() as conn:
        conn.execute(
            """INSERT INTO cliente_mcps (cliente_id, apelido, path, token_cifrado,
                                         ativo, no_atendimento)
               VALUES (%s, %s, %s, NULLIF(%s,''), %s, %s)
               ON CONFLICT (cliente_id, apelido) DO UPDATE SET
                 path = EXCLUDED.path,
                 token_cifrado = COALESCE(NULLIF(EXCLUDED.token_cifrado,''),
                                          cliente_mcps.token_cifrado),
                 ativo = EXCLUDED.ativo,
                 no_atendimento = EXCLUDED.no_atendimento""",
            (cliente_id, apelido.strip(), path.strip(), cifrado, bool(ativo), bool(no_atendimento)),
        )


def remover_mcp_do_cliente(cliente_id: int, apelido: str):
    with _conectar() as conn:
        conn.execute("DELETE FROM cliente_mcps WHERE cliente_id = %s AND apelido = %s",
                     (cliente_id, apelido))


def listar_conectores_http_do_cliente(cliente_id: int, so_ativos: bool = False,
                                      so_atendimento: bool = False) -> list:
    """Conectores HTTP deste cliente, com o token já decifrado.

    Mesmo contrato de `listar_mcps_do_cliente`: `so_atendimento` é o que o
    worker usa (só o liberado pro agente que fala com o paciente).
    """
    import cofre
    filtros = ["cliente_id = %s"]
    if so_ativos or so_atendimento:
        filtros.append("ativo")
    if so_atendimento:
        filtros.append("no_atendimento")
    with _conectar() as conn:
        cur = conn.execute(
            f"SELECT id, nome, descricao, metodo, url, cabecalhos_json, token_cifrado, "
            f"token_header_nome, token_formato, parametros_json, ativo, no_atendimento "
            f"FROM cliente_conectores_http WHERE {' AND '.join(filtros)} ORDER BY nome",
            (cliente_id,),
        )
        linhas = cur.fetchall()
    saida = []
    for (i, nome, descricao, metodo, url, cabecalhos_json, cifrado,
         token_header_nome, token_formato, parametros_json, ativo, atend) in linhas:
        try:
            token = cofre.decifrar(cifrado) if cifrado else ""
        except Exception:  # noqa: BLE001 — cofre trocado não pode esconder o conector da tela
            token = ""
        try:
            cabecalhos = json.loads(cabecalhos_json or "{}")
        except (TypeError, ValueError):
            cabecalhos = {}
        try:
            parametros = json.loads(parametros_json or "[]")
        except (TypeError, ValueError):
            parametros = []
        saida.append({
            "id": i, "nome": nome, "descricao": descricao, "metodo": metodo, "url": url,
            "cabecalhos": cabecalhos, "token": token, "token_header_nome": token_header_nome,
            "token_formato": token_formato, "parametros": parametros,
            "ativo": ativo, "no_atendimento": atend,
        })
    return saida


def salvar_conector_http_do_cliente(cliente_id: int, nome: str, descricao: str,
                                    metodo: str, url: str, cabecalhos: dict | None = None,
                                    token: str = "", token_header_nome: str = "Authorization",
                                    token_formato: str = "Bearer {token}",
                                    parametros: list | None = None,
                                    ativo: bool = True, no_atendimento: bool = False):
    """Cria ou atualiza. Token vazio não apaga o que já existe — mesma regra do
    MCP: a tela reenvia o formulário inteiro, e campo em branco significa "não
    mexi nisso"."""
    import cofre
    cifrado = cofre.cifrar(token) if (token and cofre.disponivel()) else ""
    cabecalhos_json = json.dumps(cabecalhos or {}, ensure_ascii=False)
    parametros_json = json.dumps(parametros or [], ensure_ascii=False)
    with _conectar() as conn:
        conn.execute(
            """INSERT INTO cliente_conectores_http
                   (cliente_id, nome, descricao, metodo, url, cabecalhos_json,
                    token_cifrado, token_header_nome, token_formato, parametros_json,
                    ativo, no_atendimento)
               VALUES (%s, %s, %s, %s, %s, %s, NULLIF(%s,''), %s, %s, %s, %s, %s)
               ON CONFLICT (cliente_id, nome) DO UPDATE SET
                 descricao = EXCLUDED.descricao,
                 metodo = EXCLUDED.metodo,
                 url = EXCLUDED.url,
                 cabecalhos_json = EXCLUDED.cabecalhos_json,
                 token_cifrado = COALESCE(NULLIF(EXCLUDED.token_cifrado,''),
                                          cliente_conectores_http.token_cifrado),
                 token_header_nome = EXCLUDED.token_header_nome,
                 token_formato = EXCLUDED.token_formato,
                 parametros_json = EXCLUDED.parametros_json,
                 ativo = EXCLUDED.ativo,
                 no_atendimento = EXCLUDED.no_atendimento""",
            (cliente_id, nome.strip(), (descricao or "").strip(), (metodo or "GET").strip().upper(),
             url.strip(), cabecalhos_json, cifrado, (token_header_nome or "Authorization").strip(),
             token_formato or "Bearer {token}", parametros_json, bool(ativo), bool(no_atendimento)),
        )


def remover_conector_http_do_cliente(cliente_id: int, nome: str):
    with _conectar() as conn:
        conn.execute("DELETE FROM cliente_conectores_http WHERE cliente_id = %s AND nome = %s",
                     (cliente_id, nome))


def listar_instancias_evolution_do_cliente(cliente_id: int) -> list:
    """Todos os números de WhatsApp (instâncias Evolution) ligados a este
    cliente — um cliente pode ter mais de um (pedido do Fernando, 28/11/2026:
    linha comercial e linha de suporte no mesmo agente, por exemplo).

    `principal` marca qual delas está em `clientes.evolution_instancia`: é a
    que o follow-up proativo usa (processar_follow_up, em worker_agente.py),
    por não ter conversa em andamento que diga qual número manter."""
    with _conectar() as conn:
        r = conn.execute(
            "SELECT evolution_instancia FROM clientes WHERE id = %s", (cliente_id,)
        ).fetchone()
        principal = (r[0] if r else "") or ""
        cur = conn.execute(
            "SELECT instancia, apelido, criado_em FROM cliente_instancias_evolution "
            "WHERE cliente_id = %s ORDER BY criado_em", (cliente_id,),
        )
        return [{"instancia": i, "apelido": a, "criado_em": c.isoformat(),
                "principal": i == principal} for i, a, c in cur.fetchall()]


def adicionar_instancia_evolution(cliente_id: int, instancia: str, apelido: str = ""):
    """Liga mais um número de WhatsApp a este cliente. A primeira instância
    de um cliente vira a principal automaticamente (clientes.evolution_instancia)
    — ver `listar_instancias_evolution_do_cliente`."""
    instancia = instancia.strip()
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO cliente_instancias_evolution (cliente_id, instancia, apelido) "
            "VALUES (%s, %s, %s) ON CONFLICT (instancia) DO NOTHING",
            (cliente_id, instancia, (apelido or "").strip()),
        )
        conn.execute(
            "UPDATE clientes SET evolution_instancia = %s, atualizado_em = now() "
            "WHERE id = %s AND evolution_instancia IS NULL",
            (instancia, cliente_id),
        )


def remover_instancia_evolution(cliente_id: int, instancia: str):
    """Desliga um número deste cliente. Se era a principal, promove a
    instância restante mais antiga (ou limpa o campo, se não sobrou
    nenhuma) — sem isso o follow-up proativo ficaria apontando pra um
    número que não existe mais."""
    with _conectar() as conn:
        conn.execute(
            "DELETE FROM cliente_instancias_evolution WHERE cliente_id = %s AND instancia = %s",
            (cliente_id, instancia),
        )
        atual = conn.execute(
            "SELECT evolution_instancia FROM clientes WHERE id = %s", (cliente_id,)
        ).fetchone()
        if atual and atual[0] == instancia:
            proxima = conn.execute(
                "SELECT instancia FROM cliente_instancias_evolution "
                "WHERE cliente_id = %s ORDER BY criado_em LIMIT 1", (cliente_id,),
            ).fetchone()
            conn.execute(
                "UPDATE clientes SET evolution_instancia = %s, atualizado_em = now() WHERE id = %s",
                (proxima[0] if proxima else None, cliente_id),
            )


def definir_funil_ia(cliente_id: int, funil_id: int):
    """Restringe o agente a um funil do Kommo. 0 volta a valer pra todos."""
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET kommo_funil_id = %s WHERE id = %s",
                     (int(funil_id or 0), cliente_id))


def definir_etapa_ia(cliente_id: int, etapa_id: int):
    """Restringe a marcação da tag de IA a uma etapa do funil. 0 = todas."""
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET kommo_etapa_ia_id = %s WHERE id = %s",
                     (int(etapa_id or 0), cliente_id))


def criar_estado_google(cliente_id: int) -> str:
    """Gera o state anti-CSRF do consentimento e o amarra ao cliente.
    Estados velhos (>30 min) são varridos aqui mesmo — fluxo de OAuth que
    não terminou em meia hora não vai terminar."""
    import secrets
    state = secrets.token_urlsafe(32)
    with _conectar() as conn:
        conn.execute("DELETE FROM google_oauth_estados "
                     "WHERE criado_em < now() - interval '30 minutes'")
        conn.execute(
            "INSERT INTO google_oauth_estados (state, cliente_id) VALUES (%s, %s)",
            (state, cliente_id))
    return state


def resolver_estado_google(state: str) -> int | None:
    """Troca o state pelo cliente_id (uma vez só — a linha é apagada).
    None = state desconhecido, reutilizado ou vencido."""
    with _conectar() as conn:
        linha = conn.execute(
            "DELETE FROM google_oauth_estados WHERE state = %s "
            "AND criado_em > now() - interval '30 minutes' RETURNING cliente_id",
            (state,),
        ).fetchone()
    return int(linha[0]) if linha else None


def salvar_google_refresh(cliente_id: int, refresh_token: str):
    import cofre
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET google_agenda_refresh = %s WHERE id = %s",
                     (cofre.cifrar(refresh_token), cliente_id))


def obter_google_refresh(cliente_id: int) -> str:
    import cofre
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT google_agenda_refresh FROM clientes WHERE id = %s",
            (cliente_id,)).fetchone()
    if not linha or not linha[0]:
        return ""
    return cofre.decifrar(linha[0])


def remover_google_refresh(cliente_id: int):
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET google_agenda_refresh = NULL WHERE id = %s",
                     (cliente_id,))


def definir_kommo_cartao_atendimento(cliente_id: int, ligado: bool):
    """Liga/desliga as ferramentas do Cartão do Lead SÓ no agente do
    atendimento — no chat do painel elas ficam sempre ativas."""
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET kommo_cartao_no_atendimento = %s WHERE id = %s",
                     (bool(ligado), cliente_id))


def definir_modelo_agente(cliente_id: int, modelo: str) -> str:
    """Modelo da OpenAI do atendimento deste cliente. Vazio = padrão do
    sistema. Devolve o valor salvo."""
    modelo = (modelo or "").strip()
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET modelo_agente = %s WHERE id = %s",
                     (modelo, cliente_id))
    return modelo


def contato_tem_resposta_do_agente(contato_id: int) -> bool:
    """O agente já falou nesta conversa?

    É o que separa DISPARO de INTERVENÇÃO quando chega mensagem fromMe: num
    contato onde o agente nunca respondeu, mensagem do próprio número é
    follow-up/campanha (a equipe abrindo conversa); onde o agente já estava
    conversando, é um atendente entrando por cima — e aí o agente deve parar.
    """
    with _conectar() as conn:
        cur = conn.execute(
            "SELECT 1 FROM agente_mensagens WHERE contato_id = %s "
            "AND role = 'assistant' LIMIT 1", (contato_id,))
        return cur.fetchone() is not None


def definir_tag_ia(cliente_id: int, tag: str) -> str:
    """Troca o nome da tag de IA ativa deste cliente. Devolve o valor que ficou.

    Vazio DESLIGA a trava: o agente passa a responder qualquer lead, e nenhuma
    tag é provisionada. É o cliente que não usa essa convenção no CRM.
    """
    # Vazio é uma ESCOLHA, não falta de escolha: significa "este cliente não
    # usa tag", e aí `_lead_permite_ia` deixa a IA responder a qualquer lead.
    # Antes isto voltava ao padrão, então não havia como desligar a trava — e
    # um cliente que não usa a convenção ficava com todo lead mudo.
    final = (tag or "").strip()
    with _conectar() as conn:
        conn.execute("UPDATE clientes SET tag_ia_ativa = %s WHERE id = %s",
                     (final, cliente_id))
    return final


def definir_agente_ativo(cliente_id: int, ativo: bool):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET agente_ativo = %s, atualizado_em = now() WHERE id = %s",
            (bool(ativo), cliente_id),
        )


def definir_follow_up_horas(cliente_id: int, horas: int):
    """0 (ou None) desliga o follow-up agendado pra este cliente — é assim
    que `contatos_elegiveis_para_follow_up` nunca o escolhe."""
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET follow_up_horas = NULLIF(%s, 0), atualizado_em = now() "
            "WHERE id = %s",
            (int(horas or 0), cliente_id),
        )


def marcar_follow_up_enviado(contato_id: int):
    with _conectar() as conn:
        conn.execute(
            "UPDATE contatos SET follow_up_enviado_em = now() WHERE id = %s",
            (contato_id,),
        )


def contatos_elegiveis_para_follow_up() -> list:
    """Contato parado: a ÚLTIMA mensagem da conversa foi da IA (o paciente
    não respondeu depois dela — diferente de nunca ter respondido nada),
    já passou do tempo configurado pro cliente, o agente tá ligado, o
    contato tá em atendimento automático, e ainda não mandamos um follow-up
    nesta janela de silêncio. Cliente com `follow_up_horas` nulo/zero nunca
    aparece aqui — é como desligar a funcionalidade pra ele."""
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT c.id, c.cliente_id, c.id_whatsapp, c.nome, c.status
              FROM contatos c
              JOIN clientes cl ON cl.id = c.cliente_id
              JOIN LATERAL (
                  SELECT role, criado_em FROM agente_mensagens
                   WHERE contato_id = c.id ORDER BY criado_em DESC LIMIT 1
              ) ultima ON TRUE
             WHERE cl.follow_up_horas IS NOT NULL AND cl.follow_up_horas > 0
               AND cl.agente_ativo
               AND c.status = 'IA'
               AND c.follow_up_enviado_em IS NULL
               AND ultima.role = 'assistant'
               AND ultima.criado_em <= now() - make_interval(hours => cl.follow_up_horas)
            """
        ).fetchall()
    campos = ("id", "cliente_id", "id_whatsapp", "nome", "status")
    return [dict(zip(campos, l)) for l in linhas]


def definir_instancia_evolution(cliente_id: int, instancia: str):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET evolution_instancia = NULLIF(%s, ''), atualizado_em = now() "
            "WHERE id = %s",
            (instancia.strip(), cliente_id),
        )


def definir_credenciais_kommo(cliente_id: int, subdominio: str, token: str):
    """Guarda subdomínio em claro e token cifrado. Token vazio não apaga o que
    já existe — a tela de credenciais reenvia o formulário inteiro, e um campo
    deixado em branco significa "não mexi nisso", não "apague"."""
    import cofre
    cifrado = cofre.cifrar(token) if (token and cofre.disponivel()) else ""
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET kommo_subdominio = COALESCE(NULLIF(%s, ''), kommo_subdominio), "
            "kommo_token_cifrado = COALESCE(NULLIF(%s, ''), kommo_token_cifrado), "
            "atualizado_em = now() WHERE id = %s",
            (subdominio, cifrado, cliente_id),
        )


def obter_ou_criar_webhook_token_kommo(cliente_id: int) -> str:
    """Token que autentica o webhook do Kommo pra este cliente (ver
    servidor.py: POST /webhooks/kommo/<cliente_id>/<token>). Gera na primeira
    vez que alguém registra o webhook; depois disso sempre devolve o mesmo —
    reemitir trocaria a URL e invalidaria o webhook já cadastrado no Kommo."""
    import secrets
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT kommo_webhook_token FROM clientes WHERE id = %s", (cliente_id,)
        ).fetchone()
        if linha and linha[0]:
            return linha[0]
        token = secrets.token_urlsafe(24)
        conn.execute(
            "UPDATE clientes SET kommo_webhook_token = %s WHERE id = %s",
            (token, cliente_id),
        )
    return token


def webhook_kommo_token_confere(cliente_id: int, token: str) -> bool:
    """Confere o token do path contra o guardado — usado pelo recebedor do
    webhook, que não passa pela autenticação Basic normal (o Kommo não manda
    essas credenciais). Consulta a coluna direto (não por `obter_cliente`,
    que filtra `kommo_webhook_token` de COLUNAS_SECRETAS antes de devolver)."""
    import hmac
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT kommo_webhook_token FROM clientes WHERE id = %s", (cliente_id,)
        ).fetchone()
    return bool(linha and linha[0] and hmac.compare_digest(linha[0], token))


def salvar_lead_kommo(cliente_id: int, telefone: str, lead_id: int, tags: list,
                      status_id: int = None, pipeline_id: int = None):
    """Upsert do estado do lead (telefone -> lead_id + tags + etapa),
    espelhado do Kommo via webhook. `telefone` sempre só dígitos, pra bater
    exatamente com `contato["id_whatsapp"]` na hora do gating (ver
    worker_agente.py). `status_id`/`pipeline_id` ficam None quando quem
    chama não tem essa informação (ex: busca ao vivo antiga, que só trazia
    tags) — não é erro, só dado que ainda não veio."""
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO kommo_leads
                (cliente_id, telefone, lead_id, tags, status_id, pipeline_id, atualizado_em)
            VALUES (%s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (cliente_id, telefone) DO UPDATE
                SET lead_id = EXCLUDED.lead_id, tags = EXCLUDED.tags,
                    status_id = EXCLUDED.status_id, pipeline_id = EXCLUDED.pipeline_id,
                    atualizado_em = now()
            """,
            (cliente_id, telefone, lead_id, ", ".join(tags), status_id, pipeline_id),
        )


def obter_lead_kommo(cliente_id: int, telefone: str) -> dict | None:
    """Estado do lead guardado localmente pro telefone, ou None se nunca veio
    um webhook de criação pra ele — quem chama cai de volta pra busca ao
    vivo nesse caso (ver worker_agente.py)."""
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT lead_id, tags, status_id, pipeline_id FROM kommo_leads "
            "WHERE cliente_id = %s AND telefone = %s",
            (cliente_id, telefone),
        ).fetchone()
    if not linha:
        return None
    return {"id": linha[0], "tags": [t.strip() for t in linha[1].split(",") if t.strip()],
           "status_id": linha[2], "pipeline_id": linha[3]}


def obter_lead_kommo_por_id(cliente_id: int, lead_id) -> dict | None:
    """Mesma leitura de `obter_lead_kommo`, só que pela chave do Kommo em vez
    do telefone — usado pelo recebedor do webhook pra saber o estado ANTES
    de um evento "lead atualizado"/"etapa mudou", já que esses eventos só
    trazem o lead_id, não o telefone (que só se descobre buscando o contato
    vinculado — ver kommo_cartao.telefone_e_tags_do_lead)."""
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT telefone, tags, status_id, pipeline_id FROM kommo_leads "
            "WHERE cliente_id = %s AND lead_id = %s",
            (cliente_id, int(lead_id)),
        ).fetchone()
    if not linha:
        return None
    return {"telefone": linha[0], "tags": [t.strip() for t in linha[1].split(",") if t.strip()],
           "status_id": linha[2], "pipeline_id": linha[3]}


def registrar_evento_lead_kommo(cliente_id: int, lead_id, telefone: str, tipo: str,
                                detalhe: dict = None):
    """Trilha de auditoria do que mudou num lead (criação, ou qualquer
    diferença detectada num evento de atualização/etapa) — é o dado que
    falta hoje pra uma futura análise de etapas do funil (ver
    db.relatorio_atendimento, que cobre handoff mas não etapa de funil)."""
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO kommo_lead_eventos (cliente_id, lead_id, telefone, tipo, detalhe)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (cliente_id, int(lead_id), telefone, tipo,
             json.dumps(detalhe) if detalhe is not None else None),
        )


def obter_credenciais_kommo(cliente_id: int) -> dict:
    """{kommo_domain, access_token} do nosso banco, ou {} se não tiver
    (cadastrada na engrenagem do painel)."""
    import cofre
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT kommo_subdominio, kommo_token_cifrado FROM clientes WHERE id = %s",
            (cliente_id,),
        ).fetchone()
    if not linha or not linha[0] or not linha[1]:
        return {}
    return {"kommo_domain": f"{linha[0]}.kommo.com", "access_token": cofre.decifrar(linha[1])}


def obter_chave_openai_cliente(cliente_id: int) -> str:
    """Chave do projeto deste cliente, já decifrada, ou "" se ele não tiver.

    Quem chama decide o fallback: o worker cai na chave global pra não deixar
    paciente sem resposta, mas registra que o gasto vai pro projeto errado.
    """
    import cofre
    with _conectar() as conn:
        linha = conn.execute(
            "SELECT openai_api_key_cifrada FROM clientes WHERE id = %s", (cliente_id,)
        ).fetchone()
    if not linha or not linha[0]:
        return ""
    return cofre.decifrar(linha[0])


def remover_cliente(cliente_id: int):
    """Apaga o cliente e tudo que pende dele no banco. Não toca na Evolution
    nem na OpenAI — quem decide isso é quem chama (ver evolution_client.
    remover_instancia e openai_admin.arquivar_projeto)."""
    with _conectar() as conn:
        conn.execute("DELETE FROM chat_lotes WHERE cliente_id = %s", (cliente_id,))
        conn.execute("DELETE FROM chat_mensagens WHERE cliente_id = %s", (cliente_id,))
        conn.execute("DELETE FROM logs WHERE cliente_id = %s", (cliente_id,))
        conn.execute("DELETE FROM clientes WHERE id = %s", (cliente_id,))


def definir_imagem(cliente_id: int, record_id: str, filename: str):
    with _conectar() as conn:
        conn.execute(
            "UPDATE clientes SET imagem_pb_record_id = %s, imagem_pb_filename = %s, atualizado_em = now() WHERE id = %s",
            (record_id or None, filename or None, cliente_id),
        )


def registrar_lote_chat(cliente_id: int, batch_id: str, pergunta: str):
    with _conectar() as conn:
        conn.execute(
            "INSERT INTO chat_lotes (cliente_id, batch_id, pergunta) VALUES (%s, %s, %s)",
            (cliente_id, batch_id, pergunta),
        )


def listar_lotes_chat_pendentes(cliente_id: int) -> list:
    with _conectar() as conn:
        linhas = conn.execute(
            """
            SELECT id, batch_id, pergunta FROM chat_lotes
            WHERE cliente_id = %s AND status = 'in_progress' ORDER BY criado_em ASC
            """,
            (cliente_id,),
        ).fetchall()
    return [{"id": r[0], "batch_id": r[1], "pergunta": r[2]} for r in linhas]


def encerrar_lote_chat(lote_id: int, status: str):
    with _conectar() as conn:
        conn.execute("UPDATE chat_lotes SET status = %s WHERE id = %s", (status, lote_id))


if __name__ == "__main__":
    garantir_schema()
    print("schema ok")
    print(json.dumps(listar_clientes(), indent=2, ensure_ascii=False))
