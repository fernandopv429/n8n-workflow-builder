"""Testes do sistema de agentes (fora do motor de clonagem, removido em
30/10/2026 junto com cloner.py/manifest.py/n8n_edicao.py — ver
ARQUITETURA-AGENTE.md). Rodar: python3 testes.py

Cada teste cita o achado real da investigação (ver plano) que ele confirma.
"""
import json


def teste_converte_param_json_do_kommo_pra_string():
    """Falha real (25/09/2026): criar a etapa 'MIA' custou ~8 tentativas. Os
    parâmetros `*_json` do MCP do Kommo são STRING contendo JSON, e o modelo
    manda a lista estruturada — o erro que volta é genérico e não diz isso."""
    import agente_chat

    a = agente_chat._normalizar_args_kommo({
        "etapas_json": [{"name": "MIA", "sort": 15}],
        "pipeline_id": 12852327,
    })
    assert isinstance(a["etapas_json"], str), "lista tinha que virar string JSON"
    assert json.loads(a["etapas_json"]) == [{"name": "MIA", "sort": 15}]
    assert a["pipeline_id"] == 12852327, "o que não é *_json não pode ser mexido"

    # string já pronta passa intacta
    b = agente_chat._normalizar_args_kommo({"etapa_json": '{"name":"X"}'})
    assert b["etapa_json"] == '{"name":"X"}'


def teste_catalogo_esconde_o_kommo_completo_sempre_ativo():
    """"Kommo MCP - Completo" é usado direto pelo chat de gerenciamento, pra
    todo cliente, sem passar por cliente_mcps (ver agente_chat.py). Listar
    ele na aba Ferramentas (30/10/2026, a pedido do Fernando) não ajuda — já
    está ligado, não tem o que marcar — e marcar "no_atendimento" nele por
    engano entregaria as ferramentas de estruturação de funil pro agente que
    fala com o paciente, contra a decisão de 07/10/2026."""
    import n8n_client
    import mcp_cliente as m

    class FalsoN8n:
        def _request(self, metodo, caminho):
            return {"data": [{"id": "1", "name": "Kommo MCP - Completo"},
                             {"id": "2", "name": "Agenda"}]}
        def get_workflow(self, wid):
            path = "kommo-completo" if wid == "1" else "agenda"
            return {"active": True, "nodes": [
                {"type": "n8n-nodes-langchain.mcpTrigger",
                 "parameters": {"path": path, "authentication": "headerAuth"}}]}

    original = n8n_client.N8nClient
    n8n_client.N8nClient = FalsoN8n
    try:
        achados = {c["path"] for c in m.catalogo()}
    finally:
        n8n_client.N8nClient = original
    assert achados == {"agenda"}, achados


# --- cache de MCP (mcp_cliente.py, 30/10/2026) ------------------------------
# worker_agente.py chama listar_ferramentas a cada mensagem do paciente, pra
# cada MCP ligado — sem cache isso é uma sessão MCP inteira por mensagem, e
# pior ainda pra MCP antigo (SSE), que pagava uma tentativa de Streamable
# HTTP fadada a falhar toda vez antes de cair pro certo.

def teste_listar_ferramentas_usa_cache_e_nao_vaza_apelido_entre_chamadas():
    """Duas chamadas seguidas (mesmo path) não podem abrir duas sessões MCP —
    e dois apelidos diferentes pro MESMO path não podem ver o prefixo um do
    outro (bug possível se o cache devolvesse a mesma lista por referência,
    em vez de uma cópia pra cada chamador prefixar à vontade)."""
    import mcp_cliente as m

    chamadas = []
    async def _listar_falso(path, token):
        chamadas.append(1)
        return [{"name": "buscar_horarios", "description": "x", "input_schema": {}}]

    original = m._listar_async
    m._listar_async = _listar_falso
    m._cache_ferramentas.clear()
    try:
        a = m.listar_ferramentas("agenda", apelido="clinica")
        b = m.listar_ferramentas("agenda", apelido="dentista")
    finally:
        m._listar_async = original
        m._cache_ferramentas.clear()
    assert len(chamadas) == 1, "segunda chamada não devia ter reaberto sessão MCP"
    assert a[0]["name"] == "clinica__buscar_horarios"
    assert b[0]["name"] == "dentista__buscar_horarios"


def teste_cache_de_ferramentas_expira_pelo_ttl():
    import mcp_cliente as m

    chamadas = []
    async def _listar_falso(path, token):
        chamadas.append(1)
        return [{"name": "x", "description": "", "input_schema": {}}]

    original = m._listar_async
    m._listar_async = _listar_falso
    m._cache_ferramentas.clear()
    try:
        m.listar_ferramentas("p")
        # força a entrada a já ter expirado, sem precisar esperar o TTL de verdade
        _, ferramentas = m._cache_ferramentas[("p", "")]
        m._cache_ferramentas[("p", "")] = (0, ferramentas)
        m.listar_ferramentas("p")
    finally:
        m._listar_async = original
        m._cache_ferramentas.clear()
    assert len(chamadas) == 2, "entrada expirada devia ter buscado de novo"


def teste_cache_de_transporte_e_autocurativo():
    """Lembrar o transporte que funcionou da última vez acelera a próxima
    chamada — mas se ele parar de funcionar (node trocou de versão no n8n),
    cai pro outro em vez de ficar preso numa memória desatualizada."""
    import asyncio
    import mcp_cliente as m

    tentativas = []
    async def falso_sse(path, cab, acao):
        tentativas.append("sse")
        raise RuntimeError("sse não responde mais")
    async def falso_http(path, cab, acao):
        tentativas.append("http")
        return "ok"

    m._cache_transporte["algumpath"] = "sse"   # memória desatualizada
    originais = dict(m._TRANSPORTES)
    m._TRANSPORTES["sse"] = falso_sse
    m._TRANSPORTES["http"] = falso_http
    try:
        r = asyncio.run(m._com_sessao("algumpath", "", lambda s: None))
        assert tentativas == ["sse", "http"], tentativas
        assert r == "ok"
        assert m._cache_transporte["algumpath"] == "http", "devia ter atualizado a memória"
    finally:
        m._TRANSPORTES.clear()
        m._TRANSPORTES.update(originais)
        m._cache_transporte.pop("algumpath", None)


# --- métricas de ferramenta (metricas.py, 30/10/2026) -----------------------
# Dado pra decidir onde vale repetir o que já foi feito com o Kommo (tirar do
# MCP, cachear) — sem saber o que é mais chamado/mais lento, é chute.

def _com_metrica_dublada():
    """Troca db.registrar_metrica_ferramenta por um dublê que só guarda as
    chamadas — nenhum teste aqui precisa de Postgres de verdade."""
    import db
    gravadas = []
    original = db.registrar_metrica_ferramenta
    def falso(cliente_id, origem, ferramenta, sucesso, duracao_ms):
        gravadas.append((cliente_id, origem, ferramenta, sucesso, duracao_ms))
    db.registrar_metrica_ferramenta = falso
    return gravadas, original


def teste_medir_grava_sucesso_e_devolve_o_resultado_intacto():
    import db
    import metricas

    gravadas, original = _com_metrica_dublada()
    try:
        r = metricas.medir("worker", 7, "consultar_cartao_lead", lambda: "ok: 1 lead")
    finally:
        db.registrar_metrica_ferramenta = original
    assert r == "ok: 1 lead", "o resultado não pode vir alterado"
    assert len(gravadas) == 1
    cliente_id, origem, ferramenta, sucesso, duracao_ms = gravadas[0]
    assert (cliente_id, origem, ferramenta) == (7, "worker", "consultar_cartao_lead")
    assert sucesso is True
    assert duracao_ms >= 0


def teste_medir_reconhece_erro_sem_mudar_o_retorno():
    """Convenção do sistema: "erro: ..." é falha sem levantar exceção. A
    métrica tem que reconhecer isso como sucesso=False, mas o texto de erro
    ainda tem que chegar intacto em quem chamou — é o que o paciente/painel
    precisa ver."""
    import db
    import metricas

    gravadas, original = _com_metrica_dublada()
    try:
        r = metricas.medir("chat", 3, "kommo_criar_funil", lambda: "erro: campo sort faltando")
    finally:
        db.registrar_metrica_ferramenta = original
    assert r == "erro: campo sort faltando"
    assert gravadas[0][3] is False, "erro: ... tinha que marcar sucesso=False"


def teste_medir_deixa_excecao_subir_e_ainda_assim_grava():
    """agente_geral.py não captura exceção no dispatch (ao contrário de
    worker_agente.py/agente_chat.py) — medir() não pode mudar isso: a
    exceção tem que subir igual a antes, só que com a métrica já gravada."""
    import db
    import metricas

    gravadas, original = _com_metrica_dublada()
    def explode():
        raise RuntimeError("Kommo fora do ar")
    try:
        try:
            metricas.medir("geral", 9, "mudar_prompt", explode)
            raise AssertionError("devia ter deixado a exceção subir")
        except RuntimeError as e:
            assert "Kommo fora do ar" in str(e)
    finally:
        db.registrar_metrica_ferramenta = original
    assert len(gravadas) == 1
    assert gravadas[0][3] is False, "exceção tinha que marcar sucesso=False"


def teste_medir_nao_derruba_se_a_gravacao_falhar():
    """Falha ao gravar métrica (banco fora do ar, etc) não pode virar falha
    de atendimento — o resultado da ferramenta tem que chegar igual."""
    import db
    import metricas

    original = db.registrar_metrica_ferramenta
    def explode_ao_gravar(*a, **kw):
        raise RuntimeError("banco fora do ar")
    db.registrar_metrica_ferramenta = explode_ao_gravar
    try:
        r = metricas.medir("worker", 1, "chamar_humano", lambda: "ok: chamado")
    finally:
        db.registrar_metrica_ferramenta = original
    assert r == "ok: chamado"


# --- trava do kommo_atualizar_etapa (agente_chat._guarda_etapa_kommo) ---------
# Em 29/09/2026 o chat renomeou a etapa "Contato inicial" para "MIA" porque
# chutou o status_id, e em outra tentativa mandou PATCH pra etapa 142 e pra de
# leads de entrada. Prompt não segurou; estes testes cobrem a trava que segura.

def _etapa_falsa(**campos):
    """Dubla o kommo_ver_etapa: devolve no formato que o MCP realmente usa
    ([{"data": "<string JSON>"}]), pra trava ser testada contra o formato de
    verdade e não contra um dict conveniente."""
    padrao = {"id": 99116543, "name": "Oferta feita", "sort": 50,
              "is_editable": True, "type": 0, "color": "#ffff99"}
    padrao.update(campos)
    return json.dumps([{"data": json.dumps(padrao)}])


def _com_mcp_dublado(resposta):
    import agente_chat, mcp_kommo_client
    original = mcp_kommo_client.chamar_ferramenta
    mcp_kommo_client.chamar_ferramenta = lambda nome, args: resposta
    return agente_chat, original


def _restaura(original):
    import mcp_kommo_client
    mcp_kommo_client.chamar_ferramenta = original


def teste_trava_barra_patch_na_etapa_errada():
    ac, orig = _com_mcp_dublado(_etapa_falsa(name="Contato inicial"))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116539,
             "etapa_json": json.dumps({"name": "MIA", "sort": 15})}, {})
    finally:
        _restaura(orig)
    assert corr is None, "devia ter barrado o PATCH na etapa errada"
    assert "Contato inicial" in erro and "MIA" in erro, erro


def teste_trava_deixa_renomear_quando_confirmado():
    ac, orig = _com_mcp_dublado(_etapa_falsa(name="Contato inicial", color="#98cbff"))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116539,
             "etapa_json": json.dumps({"name": "MIA", "confirmar_renomear": True})}, {})
    finally:
        _restaura(orig)
    assert erro is None, erro
    corpo = json.loads(corr["etapa_json"])
    assert corpo["name"] == "MIA", corpo
    assert "confirmar_renomear" not in corpo, "flag interna não pode vazar pro Kommo"


def teste_trava_barra_etapas_que_o_kommo_nao_edita():
    for status_id, dublê, motivo in (
        (142, _etapa_falsa(), "reservada"),
        (99116535, _etapa_falsa(id=99116535, name="Incoming leads", type=1,
                                is_editable=False), "leads de entrada"),
    ):
        ac, orig = _com_mcp_dublado(dublê)
        try:
            corr, erro = ac._guarda_etapa_kommo(
                {"pipeline_id": 1, "status_id": status_id,
                 "etapa_json": json.dumps({"name": "x"})}, {})
        finally:
            _restaura(orig)
        assert corr is None, f"devia barrar etapa {motivo}"


def teste_trava_completa_sort_e_omite_cor_legada():
    """Sem `sort` a etapa troca de lugar no funil; com a cor legada (#ffff99,
    que o Kommo mostra mas recusa na escrita) o PATCH inteiro é rejeitado."""
    ac, orig = _com_mcp_dublado(_etapa_falsa(color="#ffff99"))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116543,
             "etapa_json": json.dumps({"descriptions": [
                 {"level": "newbie", "description": "dica"}]})}, {})
    finally:
        _restaura(orig)
    assert erro is None, erro
    corpo = json.loads(corr["etapa_json"])
    assert corpo["sort"] == 50, "sort atual tinha que ser reposto"
    assert corpo["name"] == "Oferta feita", "name atual tinha que ser reposto"
    assert "color" not in corpo, "cor fora da paleta não pode ser reenviada"


def teste_trava_preserva_cor_valida():
    ac, orig = _com_mcp_dublado(_etapa_falsa(color="#98cbff"))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116543,
             "etapa_json": json.dumps({"sort": 55})}, {})
    finally:
        _restaura(orig)
    assert erro is None, erro
    assert json.loads(corr["etapa_json"])["color"] == "#98cbff"


def teste_trava_avisa_que_dica_existente_nao_muda():
    """A API do Kommo recusa qualquer PATCH que mande um `level` que já tem
    texto — mesmo idêntico. Sem isto o modelo levava "Bad request" mudo e
    ficava tentando variações de formato (testado ao vivo em 29/09/2026)."""
    ac, orig = _com_mcp_dublado(_etapa_falsa(
        color="#98cbff",
        descriptions={"12": {"level": "newbie", "description": "dica que já existe"}}))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116543,
             "etapa_json": json.dumps({"descriptions": [
                 {"level": "newbie", "description": "texto novo"}]})}, {})
    finally:
        _restaura(orig)
    assert corr is None, "devia barrar antes de gastar a chamada"
    assert "newbie" in erro and "tela do Kommo" in erro, erro


def teste_trava_deixa_criar_dica_de_nivel_vazio():
    ac, orig = _com_mcp_dublado(_etapa_falsa(
        color="#98cbff",
        descriptions={"12": {"level": "newbie", "description": "já existe"}}))
    try:
        corr, erro = ac._guarda_etapa_kommo(
            {"pipeline_id": 1, "status_id": 99116543,
             "etapa_json": json.dumps({"descriptions": [
                 {"level": "candidate", "description": "nível ainda vazio"}]})}, {})
    finally:
        _restaura(orig)
    assert erro is None, erro
    assert json.loads(corr["etapa_json"])["descriptions"][0]["level"] == "candidate"


def teste_trava_rejeita_nivel_de_dica_invalido():
    """`level` é sensível a maiúscula e fechado em três valores; o Kommo recusa
    'NEWBIE' e 'expert' com o mesmo Bad request mudo (testado 29/09/2026)."""
    for nivel in ("expert", "NEWBIE"):
        ac, orig = _com_mcp_dublado(_etapa_falsa(color="#98cbff"))
        try:
            corr, erro = ac._guarda_etapa_kommo(
                {"pipeline_id": 1, "status_id": 99116543,
                 "etapa_json": json.dumps({"descriptions": [
                     {"level": nivel, "description": "x"}]})}, {})
        finally:
            _restaura(orig)
        assert corr is None, f"devia barrar o nível {nivel}"
        assert "inválido" in erro, erro


def teste_trava_diz_quais_niveis_sobraram():
    cheia = {str(i): {"level": n, "description": "x"}
             for i, n in enumerate(("newbie", "candidate", "master"))}
    for existentes, espera in ((cheia, "já estão preenchidos"),
                               ({"1": {"level": "newbie", "description": "x"}}, "candidate, master")):
        ac, orig = _com_mcp_dublado(_etapa_falsa(color="#98cbff", descriptions=existentes))
        try:
            _, erro = ac._guarda_etapa_kommo(
                {"pipeline_id": 1, "status_id": 99116543,
                 "etapa_json": json.dumps({"descriptions": [
                     {"level": "newbie", "description": "y"}]})}, {})
        finally:
            _restaura(orig)
        assert espera in erro, f"esperava '{espera}' em: {erro}"


# --- trava do kommo_criar_funil ---------------------------------------------

def teste_criar_funil_completa_campos_obrigatorios():
    """O Kommo só cria funil com is_main false E is_unsorted_on true juntos;
    faltando qualquer um responde só "Bad request" (testado 29/09/2026)."""
    import agente_chat
    corr, erro = agente_chat._guarda_criar_funil({"funil_json": json.dumps(
        {"name": "X", "_embedded": {"statuses": [{"name": "Etapa", "sort": 10}]}})})
    assert erro is None, erro
    corpo = json.loads(corr["funil_json"])
    assert corpo["is_main"] is False and corpo["is_unsorted_on"] is True, corpo
    # o `sort` do funil (não o das etapas) também é obrigatório — faltando ele o
    # Kommo devolve FieldMissing, que o MCP entrega como "Bad request" genérico
    assert corpo["sort"] == 100, corpo


def teste_criar_funil_aceita_campos_soltos():
    """O modelo manda os campos do funil soltos em vez de dentro de funil_json."""
    import agente_chat
    corr, erro = agente_chat._guarda_criar_funil(
        {"name": "X", "sort": 10, "_embedded": {"statuses": [{"name": "E", "sort": 10}]}})
    assert erro is None, erro
    assert json.loads(corr["funil_json"])["name"] == "X"


def teste_criar_funil_barra_is_main_e_funil_sem_etapa():
    import agente_chat
    etapas = {"_embedded": {"statuses": [{"name": "E", "sort": 10}]}}
    _, erro = agente_chat._guarda_criar_funil({"name": "X", "is_main": True, **etapas})
    assert erro and "PRINCIPAL" in erro, erro
    _, erro = agente_chat._guarda_criar_funil({"name": "X"})
    assert erro and "sem etapa" in erro, erro


def teste_criar_funil_barra_dica_na_criacao():
    """Criar funil IGNORA descriptions: o funil nasceria mudo e o modelo diria
    que deu certo. A trava obriga a receita de 3 chamadas."""
    import agente_chat
    _, erro = agente_chat._guarda_criar_funil({"name": "X", "_embedded": {"statuses": [
        {"name": "E", "sort": 10,
         "descriptions": [{"level": "newbie", "description": "dica"}]}]}})
    assert erro and "kommo_adicionar_etapas" in erro, erro


def teste_reconhece_corpo_de_erro_do_kommo():
    """Com `neverError` nos nodes do MCP o corpo do Kommo chega até nós — é o
    que diz qual campo faltou. O preço é que um 400/401 passa a ter a mesma
    forma de um sucesso, então quem checa precisa olhar dentro do corpo."""
    import mcp_kommo_client as mk

    falha_400 = json.dumps([{"data": json.dumps({
        "validation-errors": [{"request_id": "0", "errors": [
            {"code": "FieldMissing", "path": "sort", "detail": "This field is missing."}]}],
        "title": "Bad Request", "status": 400, "detail": "Request validation failed"})}])
    msg = mk.erro_do_kommo(falha_400)
    assert msg and "sort" in msg and "FieldMissing" in msg, msg

    falha_401 = json.dumps([{"data": json.dumps(
        {"title": "Unauthorized", "status": 401, "detail": "Invalid user name or password"})}])
    assert "401" in (mk.erro_do_kommo(falha_401) or ""), mk.erro_do_kommo(falha_401)

    # formato antigo, de node que ainda estoure NodeApiError
    assert mk.erro_do_kommo(json.dumps({"error": {"message": "Bad request"}}))

    sucesso = json.dumps([{"data": json.dumps({"_embedded": {"pipelines": [{"id": 1}]}})}])
    assert mk.erro_do_kommo(sucesso) is None, "sucesso não pode ser lido como erro"


# --- projeto/chave da OpenAI por cliente (openai_admin.py) -------------------
# Um projeto por cliente é o que torna o custo rastreável: até 29/09/2026 toda
# a organização usava um projeto só, e não havia como saber quanto cada cliente
# consumia. Estes testes dublam a Admin API — nunca tocam na conta real.

def _com_admin_dublado(respostas):
    """respostas: {(metodo, caminho): corpo}. Devolve (modulo, original)."""
    import openai_admin
    original = openai_admin._chamar
    def falso(metodo, caminho, corpo=None):
        # do padrão mais específico pro mais genérico: "/projects" também casa
        # com "/projects/X/service_accounts", e aí o dublê responderia errado
        for (m, c), resposta in sorted(respostas.items(), key=lambda kv: -len(kv[0][1])):
            if m == metodo and c in caminho:
                return resposta(corpo) if callable(resposta) else resposta
        raise AssertionError(f"chamada inesperada: {metodo} {caminho}")
    openai_admin._chamar = falso
    return openai_admin, original


def teste_cria_projeto_e_chave_do_cliente():
    oa, orig = _com_admin_dublado({
        ("POST", "/projects"): lambda corpo: {"id": "proj_X", "name": corpo["name"]},
        ("POST", "/projects/proj_X/service_accounts"): {"api_key": {"value": "sk-proj-abc", "id": "key_1"}},
    })
    try:
        r = oa.criar_projeto_e_chave("Dra. Fabiana")
    finally:
        oa._chamar = orig
    assert r["projeto_id"] == "proj_X", r
    assert r["api_key"] == "sk-proj-abc", r
    # prefixo deixa distinguir projeto de cliente de projeto interno no painel
    assert r["projeto_nome"] == "A5 Dra. Fabiana", r


def teste_nao_deixa_projeto_orfao_se_a_chave_nao_vier():
    """Projeto criado sem chave não serve pra nada e ficaria pendurado no painel
    da OpenAI — tem que ser arquivado antes de propagar o erro."""
    arquivados = []
    oa, orig = _com_admin_dublado({
        ("POST", "/projects"): {"id": "proj_Y", "name": "A5 X"},
        ("POST", "/projects/proj_Y/service_accounts"): {},   # sem api_key
        ("POST", "/projects/proj_Y/archive"): lambda _c: arquivados.append("proj_Y") or {},
    })
    try:
        try:
            oa.criar_projeto_e_chave("X")
            raise AssertionError("devia ter falhado")
        except oa.OpenAiAdminError:
            pass
    finally:
        oa._chamar = orig
    assert arquivados == ["proj_Y"], f"projeto ficou órfão: {arquivados}"


def teste_erro_da_openai_carrega_o_corpo():
    """Mesma lição do Kommo: erro sem o corpo faz a gente chutar."""
    import openai_admin
    e = openai_admin.OpenAiAdminError(403, '{"error":{"message":"insufficient permissions"}}')
    assert "403" in str(e) and "insufficient permissions" in str(e), str(e)


def teste_reset_so_dispara_em_comando_exato():
    """"reset" solto é comando; "preciso resetar minha senha" é conversa.

    Comparar por "contém" transformaria frase legítima em apagamento de
    histórico — e o paciente perderia o contexto sem pedir."""
    import worker_agente as w
    for comando in ("reset", "Reset", "RESET", "  reset  "):
        assert w._eh_comando_reset(comando), f"deveria ser comando: {comando!r}"
    # variantes saíram de propósito: quanto menos coisa apaga histórico, melhor
    for conversa in ("resetar", "/reset", "#reset", "reiniciar",
                     "preciso resetar minha senha", "como faco reset da conta",
                     "resetou?", "reset do aparelho", "", "oi"):
        assert not w._eh_comando_reset(conversa), f"NÃO deveria ser comando: {conversa!r}"


def teste_normalizador_classifica_cada_tipo_de_midia():
    """O Code do trilho roda no n8n, então é testado como JS de verdade.

    O defeito que isto tranca: imagem COM legenda caía no ramo de texto, a
    legenda seguia sozinha e a foto sumia sem ninguém ver — o paciente achava
    que tinha mostrado o exame.
    """
    import json as _json
    import subprocess
    import tempfile
    import trilho_n8n

    casos = [
        ("texto puro", {"conversation": "oi"}, {"tipo": "texto", "texto": "oi"}),
        ("audio", {"audioMessage": {}}, {"tipo": "audio", "texto": ""}),
        ("imagem sem legenda", {"imageMessage": {"mimetype": "image/png"}},
         {"tipo": "imagem", "texto": "", "mimetype": "image/png"}),
        ("imagem com legenda",
         {"imageMessage": {"caption": "isso ta normal?", "mimetype": "image/jpeg"}},
         {"tipo": "imagem", "texto": "isso ta normal?"}),
        ("video sem legenda", {"videoMessage": {}}, {"tipo": "video", "texto": ""}),
        ("video com legenda", {"videoMessage": {"caption": "olha isso"}},
         {"tipo": "video", "texto": "olha isso"}),
        ("documento", {"documentMessage": {}}, {"tipo": "nao_suportado"}),
        ("figurinha", {"stickerMessage": {}}, {"ignorado": True}),
        # 04/12/2026: reação (❤️ em cima de mensagem) caía em nao_suportado e o
        # agente respondia ao vazio; edição/apagamento e enquete, idem.
        ("reacao de emoji", {"reactionMessage": {"text": "❤️"}}, {"ignorado": True}),
        ("edicao/apagamento", {"protocolMessage": {}}, {"ignorado": True}),
        ("voto de enquete", {"pollUpdateMessage": {}}, {"ignorado": True}),
    ]

    codigo = trilho_n8n.CODIGO_NORMALIZA
    for nome, msg, esperado in casos:
        entrada = {"body": {"instance": "inst", "data": {
            "key": {"id": "ABC", "remoteJid": "5511999@s.whatsapp.net"},
            "pushName": "Claudio", "message": msg}}}
        js = (f"const entrada = {_json.dumps(entrada)};\n"
              "const $input = { first: () => ({ json: entrada }) };\n"
              f"const saida = (() => {{{codigo}}})();\n"
              "console.log(JSON.stringify(saida));\n")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
            caminho = f.name
        bruto = subprocess.run(["node", caminho], capture_output=True, text=True, timeout=30)
        assert bruto.returncode == 0, f"{nome}: node falhou: {bruto.stderr[:300]}"
        saida = _json.loads(bruto.stdout)
        assert len(saida) == 1, f"{nome}: esperava 1 item, veio {len(saida)}"
        obtido = saida[0]["json"]
        for k, v in esperado.items():
            assert obtido.get(k) == v, f"{nome}: {k} = {obtido.get(k)!r}, esperado {v!r}"
        # a chave de idempotência nunca pode faltar: sem ela, reentrega do
        # Evolution vira resposta repetida pro paciente
        if not obtido.get("ignorado"):
            assert obtido.get("mensagem_id") == "ABC", f"{nome}: perdeu o mensagem_id"


def teste_grupo_e_status_continuam_descartados_mesmo_com_fromme():
    """Grupo/status não é atendimento individual — tem que ser descartado
    mesmo quando a mensagem é fromMe=true (grupo + fromMe aconteceria se o
    próprio número da A5 estiver NO grupo e mandar uma mensagem nele)."""
    import json as _json
    import subprocess
    import tempfile
    import trilho_n8n

    casos = [
        ("grupo", {"id": "B", "remoteJid": "123456@g.us"}),
        ("grupo com fromMe", {"id": "B2", "remoteJid": "123456@g.us", "fromMe": True}),
        ("status", {"id": "C", "remoteJid": "status@broadcast"}),
    ]
    for nome, chave in casos:
        entrada = {"body": {"instance": "i", "data": {
            "key": chave, "message": {"imageMessage": {}}}}}
        js = (f"const entrada = {_json.dumps(entrada)};\n"
              "const $input = { first: () => ({ json: entrada }) };\n"
              f"const saida = (() => {{{trilho_n8n.CODIGO_NORMALIZA}}})();\n"
              "console.log(JSON.stringify(saida));\n")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
            caminho = f.name
        r = subprocess.run(["node", caminho], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"{nome}: {r.stderr[:200]}"
        assert _json.loads(r.stdout) == [], f"{nome}: deveria ser descartado"


def teste_reacao_com_fromme_nao_vira_humano_respondeu():
    """Atendente reagindo com 👍 numa mensagem vem com fromMe=true — sem o
    filtro de reação ANTES do ramo fromMe, isso viraria 'humano_respondeu' e
    calaria a IA sem ninguém ter escrito nada."""
    import json as _json
    import subprocess
    import tempfile
    import trilho_n8n

    entrada = {"body": {"instance": "i", "data": {
        "key": {"id": "R1", "remoteJid": "5511999@s.whatsapp.net", "fromMe": True},
        "message": {"reactionMessage": {"text": "👍"}},
    }}}
    js = (f"const entrada = {_json.dumps(entrada)};\n"
          "const $input = { first: () => ({ json: entrada }) };\n"
          f"const saida = (() => {{{trilho_n8n.CODIGO_NORMALIZA}}})();\n"
          "console.log(JSON.stringify(saida));\n")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(js)
        caminho = f.name
    r = subprocess.run(["node", caminho], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[:200]
    saida = _json.loads(r.stdout)
    assert saida and saida[0]["json"].get("ignorado") is True, saida


def teste_worker_ignora_reacao_vinda_de_trilho_antigo():
    """Enquanto o trilho antigo não for reaplicado, a reação ainda chega ao
    worker como nao_suportado/reactionMessage — ele descarta sem responder e
    sem nem marcar a mensagem como processada."""
    import db
    import worker_agente as w

    originais = (db.obter_cliente, db.registrar_mensagem_processada)
    db.obter_cliente = lambda cid: {"id": cid, "cliente_nome": "X",
                                    "evolution_instancia": ""}
    db.registrar_mensagem_processada = lambda *a: (_ for _ in ()).throw(
        AssertionError("reação não devia nem chegar na idempotência"))
    try:
        r = w.processar({"cliente_id": 1, "id_whatsapp": "5511999",
                         "tipo": "nao_suportado", "motivo": "reactionMessage",
                         "mensagem_id": "R9"})
        assert r is None
    finally:
        db.obter_cliente, db.registrar_mensagem_processada = originais


def teste_fromme_de_conversa_individual_vira_humano_respondeu():
    """31/10/2026: fromMe=true numa conversa individual deixou de ser eco
    descartado — nesta instância Evolution/Baileys, só mensagem mandada por
    uma pessoa de verdade (não pela nossa API) volta como fromMe=true (ver
    node "FromMe?" do workflow "Ecossistema IA - Bruno"), então agora vira
    sinal de resposta humana de verdade."""
    import json as _json
    import subprocess
    import tempfile
    import trilho_n8n

    entrada = {"body": {"instance": "minha-instancia", "data": {
        "key": {"id": "MSG123", "remoteJid": "5511999@s.whatsapp.net", "fromMe": True},
        "message": {"imageMessage": {}},
    }}}
    js = (f"const entrada = {_json.dumps(entrada)};\n"
          "const $input = { first: () => ({ json: entrada }) };\n"
          f"const saida = (() => {{{trilho_n8n.CODIGO_NORMALIZA}}})();\n"
          "console.log(JSON.stringify(saida));\n")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(js)
        caminho = f.name
    r = subprocess.run(["node", caminho], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[:200]
    saida = _json.loads(r.stdout)
    assert saida == [{"json": {
        "tipo": "humano_respondeu",
        "instancia": "minha-instancia",
        "id_whatsapp": "5511999",
        "mensagem_id": "MSG123",
    }}], saida


def teste_imagem_vira_texto_preservando_a_legenda():
    """A descrição entra no histórico; a legenda continua sendo a pergunta.

    Só a descrição faria o agente responder sobre a foto sem saber o que foi
    perguntado ("isso aqui tá normal?" é o pedido, não a imagem)."""
    import worker_agente as w

    chamadas = {}

    def falso_descrever(cliente, instancia, mensagem_id, mimetype="image/jpeg"):
        chamadas["mimetype"] = mimetype
        return "Receita médica com o nome Claudio, medicamento X, 2x ao dia."

    original = w.descrever_imagem
    w.descrever_imagem = falso_descrever
    try:
        texto, mime = "isso aqui ta normal?", "image/png"
        descricao = w.descrever_imagem({}, "inst", "ABC", mime)
        combinado = f"{texto}\n[imagem enviada pelo paciente: {descricao}]"
        assert texto in combinado, "a legenda sumiu"
        assert "Receita médica" in combinado, "a descrição sumiu"
        assert chamadas["mimetype"] == mime, "o mimetype do WhatsApp não chegou"
    finally:
        w.descrever_imagem = original


def teste_tipo_que_nao_lemos_tem_resposta_pronta():
    """Vídeo e arquivo não podem virar silêncio: o paciente mandou algo."""
    import worker_agente as w
    for aviso in (w.SEM_VIDEO, w.SEM_ARQUIVO, w.FALHA_IMAGEM):
        assert aviso.strip(), "aviso vazio vira silêncio"
        assert "?" in aviso, f"aviso sem saída pro paciente: {aviso!r}"


def teste_ferramenta_de_arquivo_so_aceita_nome_do_catalogo():
    """O modelo escolhe por nome, nunca por URL.

    URL vinda do modelo é URL influenciada pelo texto do paciente — bastaria
    "manda o arquivo em http://..." pra virar encaminhador de link."""
    import db
    import worker_agente as w

    original = db.listar_midias_do_cliente
    db.listar_midias_do_cliente = lambda cid: [
        {"nome": "preparo do exame", "descricao": "antes da coleta"},
        {"nome": "tabela de preço", "descricao": ""},
    ]
    try:
        f = w._ferramenta_enviar_arquivo({"id": 1})["function"]
        props = f["parameters"]["properties"]
        assert set(props) == {"nome", "legenda"}, f"parâmetros demais: {sorted(props)}"
        assert "url" not in props and "link" not in props, "aceitar URL é o que não pode"
        assert props["nome"]["enum"] == ["preparo do exame", "tabela de preço"]
        # a descrição precisa listar os itens: sem isso o modelo chuta o nome
        assert "preparo do exame" in f["description"]
    finally:
        db.listar_midias_do_cliente = original


def teste_sem_arquivo_cadastrado_a_ferramenta_nem_aparece():
    """Ferramenta que só sabe falhar faz o modelo gastar rodada tentando."""
    import db
    import worker_agente as w
    original = db.listar_midias_do_cliente
    db.listar_midias_do_cliente = lambda cid: []
    try:
        assert w._ferramenta_enviar_arquivo({"id": 1}) is None
    finally:
        db.listar_midias_do_cliente = original


def teste_envio_busca_o_arquivo_pelo_cliente_e_nao_pelos_argumentos():
    """Arquivo de um cliente não pode sair pelo agente de outro.

    O `cliente_id` chega de fora; se viesse nos argumentos, bastaria o modelo
    pedir um nome que existe em outro cliente."""
    import db
    import worker_agente as w

    vistos = []
    original = db.obter_midia
    db.obter_midia = lambda cid, nome: vistos.append((cid, nome)) or None
    try:
        r = w._executar("enviar_arquivo", {"nome": "tabela", "cliente_id": 999},
                        {}, 7, 0, None, cliente={"evolution_instancia": "i"},
                        contato={"id_whatsapp": "5511"})
        assert "não existe arquivo" in r, r
        assert vistos == [(7, "tabela")], f"consultou com {vistos}"
    finally:
        db.obter_midia = original


def teste_tipo_de_midia_mapeia_o_que_o_whatsapp_espera():
    """O Evolution recusa `mediatype` fora da lista dele."""
    import evolution_client as e
    assert e.tipo_de_midia("image/png") == "image"
    assert e.tipo_de_midia("video/mp4") == "video"
    assert e.tipo_de_midia("audio/ogg") == "audio"
    # qualquer outra coisa vira documento, que aceita tudo
    for m in ("application/pdf", "text/csv", "", None):
        assert e.tipo_de_midia(m) == "document", m


def teste_url_do_arquivo_aponta_pra_colecao_do_painel():
    """O arquivo é servido pelo PocketBase, não por rota nossa.

    A coleção é separada de propósito: `midia` genérica é de outro projeto da
    A5, e a de imagem tem teto de 5 MB e só aceita imagem."""
    import pocketbase_client as pb
    u = pb.url_midia("rec123", "arq.pdf")
    assert "/api/files/painel_agentes_midias/rec123/arq.pdf" in u, u
    # sem referência não há URL: melhor vazio que link quebrado no WhatsApp
    assert pb.url_midia("", "arq.pdf") == ""
    assert pb.url_midia("rec123", "") == ""


def teste_arquivo_grande_demais_e_barrado_antes_de_subir():
    """16 MB é o teto do WhatsApp: acima disso a falha apareceria no aparelho
    do paciente, não aqui."""
    import pocketbase_client as pb
    try:
        pb.enviar_midia(1, "grande", "a.mp4", b"x" * (pb.TAMANHO_MAXIMO_MIDIA + 1))
        assert False, "deveria ter barrado"
    except pb.PocketBaseError as e:
        assert "limite do WhatsApp" in str(e), str(e)


def teste_delay_das_bolhas_e_crescente_pra_manter_a_ordem():
    """O rabbitmqTrigger processa em paralelo por padrão.

    Com delay individual, a bolha curta teria espera menor e chegaria ANTES da
    primeira — a resposta sairia embaralhada no WhatsApp do paciente. Por isso
    o delay é acumulado, e o teste tranca justamente a monotonia."""
    import worker_agente as w

    # a segunda bolha é a mais curta de propósito: é o caso que inverte
    partes = ["Bom dia! Tudo bem com você?", "Sim.", "Posso agendar pra amanhã de manhã?"]
    d = w.delays_das_bolhas(partes)
    assert len(d) == len(partes)
    for anterior, seguinte in zip(d, d[1:]):
        assert seguinte > anterior, f"delay não cresceu: {d}"


def teste_delay_respeita_piso_teto_e_total():
    """Piso: ninguém responde instantaneamente. Teto: texto longo não justifica
    sumiço, e a soma não pode travar a conversa."""
    import worker_agente as w

    assert w.tempo_de_digitacao("") == w.DELAY_MINIMO_MS
    assert w.tempo_de_digitacao("oi") == w.DELAY_MINIMO_MS
    assert w.tempo_de_digitacao("x" * 10000) == w.DELAY_MAXIMO_MS
    # dez parágrafos longos não podem deixar o paciente meio minuto no vácuo
    d = w.delays_das_bolhas(["x" * 500] * 10)
    assert d[-1] == w.DELAY_TOTAL_MAXIMO_MS, d[-1]


def teste_delay_de_uma_bolha_so_e_o_tempo_dela():
    """A resposta de um parágrafo é o caso comum: não pode herdar acúmulo."""
    import worker_agente as w
    texto = "O preparo pede jejum de 8 horas."
    assert w.delays_das_bolhas([texto]) == [w.tempo_de_digitacao(texto)]


def teste_instancia_nasce_ignorando_grupos():
    """Instância criada sem `groupsIgnore` responde no grupo da clínica.

    O trilho já descarta `@g.us`, mas enquanto a Evolution entregar mensagem de
    grupo no webhook, qualquer caminho novo que esqueça o filtro reabre o
    problema. Era corrigido na mão a cada instância criada."""
    import evolution_client as e

    chamadas = []

    def falso(metodo, caminho, corpo=None):
        chamadas.append((metodo, caminho, corpo))
        if caminho == "/instance/create":
            return {"instance": {"status": "connecting"},
                    "qrcode": {"base64": "x", "code": "y"}}
        return {}

    original = e._chamar
    e._chamar = falso
    try:
        e.criar_instancia("teste")
    finally:
        e._chamar = original

    criacao = [c for c in chamadas if c[1] == "/instance/create"][0]
    assert criacao[2].get("groupsIgnore") is True, "criação sem groupsIgnore"
    # e reenviado em settings/set: nem toda versão da Evolution honra os
    # campos de configuração vindos no /instance/create
    ajuste = [c for c in chamadas if c[1].startswith("/settings/set/")]
    assert ajuste, "configurações não foram reenviadas após criar"
    assert ajuste[0][2].get("groupsIgnore") is True


def teste_mcp_local_tem_o_mesmo_contrato_do_n8n():
    """Trocar o MCP do n8n pelo local tem que ser mudar o caminho, nada mais.

    Se um nome de ferramenta ou de parâmetro divergir, a troca quebra o agente
    de um jeito que só aparece em produção, no meio de um atendimento."""
    import inspect
    import mcp_kommo_cartao as m

    esperado = {
        "consultar_cartao_lead": {"kommo_domain", "access_token", "lead_id"},
        "mover_lead": {"kommo_domain", "access_token", "lead_id", "status_id",
                       "pipeline_id"},
        "atualizar_campo_personalizado": {"kommo_domain", "access_token",
                                          "lead_id", "field_id", "valor"},
        "adicionar_tag": {"kommo_domain", "access_token", "lead_id", "tag_novo",
                          "tags_atuais"},
        "remover_tag": {"kommo_domain", "access_token", "lead_id", "tag_remover",
                        "tags_atuais"},
        "adicionar_nota": {"kommo_domain", "access_token", "lead_id", "texto"},
        "criar_tarefa": {"kommo_domain", "access_token", "lead_id", "texto",
                         "prazo_horas"},
    }
    for nome, params in esperado.items():
        fn = getattr(m, nome, None)
        assert fn is not None, f"ferramenta '{nome}' sumiu"
        assert set(inspect.signature(fn).parameters) == params, (
            f"{nome}: {sorted(inspect.signature(fn).parameters)}")


def teste_tags_preservam_as_existentes():
    """O PATCH do Kommo substitui a lista INTEIRA de tags.

    Mandar só a tag nova apaga todas as outras — é a armadilha que a descrição
    da ferramenta avisa, e aqui ela vira comportamento testado."""
    import mcp_kommo_cartao as m

    assert m.juntar_tags("vip, urgente", "novo") == ["vip", "urgente", "novo"]
    # duplicata não entra, mesmo com caixa diferente
    assert m.juntar_tags("vip, urgente", "VIP") == ["vip", "urgente"]
    assert m.juntar_tags("", "primeira") == ["primeira"]
    # remover compara sem diferenciar maiúscula, e preserva as demais
    assert m.tirar_tag("vip, urgente, novo", "URGENTE") == ["vip", "novo"]
    assert m.tirar_tag("vip", "nao-existe") == ["vip"]
    assert m.tirar_tag("", "qualquer") == []


def teste_erro_do_kommo_chega_legivel_no_modelo():
    """O SDK devolveria só "Error executing tool <nome>", engolindo o corpo da
    resposta — onde vêm `path` e `code` do campo recusado. Mesma falha que o
    `neverError` resolveu do lado do n8n."""
    import mcp_kommo_cartao as m

    @m._legivel
    def explode(x):
        raise RuntimeError("Kommo respondeu 400: campo status_id inválido")

    r = explode(1)
    assert r.startswith("erro: "), r
    assert "status_id" in r, "o detalhe do Kommo se perdeu"


# --- Kommo nativo no worker (30/10/2026) --------------------------------
# As 7 ferramentas do Cartão do Lead saíram do caminho MCP (sessão + handshake
# a cada mensagem) e viraram chamada direta: `kommo_cartao.py` tem só a
# lógica (zero dependência de MCP), `mcp_kommo_cartao.py` é casca fina em
# cima pra quem ainda precisa do protocolo (Claude Desktop, rede), e
# `worker_agente.py` importa `kommo_cartao` e chama as funções direto.

def teste_kommo_cartao_nao_depende_de_mcp():
    """`kommo_cartao.py` tem que importar em qualquer ambiente, mesmo sem o
    pacote `mcp` instalado (como este sandbox, de propósito) — é a prova de
    que a extração realmente não carregou nada do SDK de MCP. Se alguém
    importar `mcp`/`uvicorn`/`starlette` aqui por engano, este teste some da
    lista de "OK" e vira um ImportError explícito."""
    import kommo_cartao as k
    assert callable(k.consultar_cartao_lead)
    assert callable(k.mover_lead)


def teste_telefone_e_tags_do_lead_busca_contato_vinculado():
    """Lead vem sem telefone (mora no contato) — a função tem que seguir pro
    contato vinculado (primeiro de `_embedded.contacts`) pra achar o PHONE,
    e devolver junto as tags que já estavam no lead."""
    import kommo_cartao as k
    chamadas = []
    original = k._chamar
    def falso(dominio, token, metodo, caminho):
        chamadas.append(caminho)
        if caminho.startswith("/api/v4/leads/"):
            return {
                "status_id": 111, "pipeline_id": 222,
                "_embedded": {
                    "tags": [{"name": "vip"}],
                    "contacts": [{"id": 18815296}],
                },
            }
        assert caminho == "/api/v4/contacts/18815296"
        return {"custom_fields_values": [
            {"field_code": "PHONE", "values": [{"value": "+5511942029143"}]},
        ]}
    k._chamar = falso
    try:
        r = k.telefone_e_tags_do_lead("cliente", "tok", "28603587")
    finally:
        k._chamar = original
    info = json.loads(r)
    assert info == {"telefone": "5511942029143", "tags": ["vip"],
                    "status_id": 111, "pipeline_id": 222}
    assert chamadas == ["/api/v4/leads/28603587?with=contacts", "/api/v4/contacts/18815296"]


def teste_telefone_e_tags_do_lead_sem_contato_devolve_telefone_vazio():
    import kommo_cartao as k
    original = k._chamar
    k._chamar = lambda *a: {"_embedded": {"tags": []}}
    try:
        r = k.telefone_e_tags_do_lead("cliente", "tok", "1")
    finally:
        k._chamar = original
    assert json.loads(r) == {"telefone": "", "tags": [], "status_id": None, "pipeline_id": None}


def _handler_kommo_dublado(telefone_e_tags, obter_anterior, existe_contato=True):
    """Instância de servidor.Handler sem passar pelo __init__ do
    BaseHTTPRequestHandler (que exige socket de verdade) — válido porque
    `_processar_lead_kommo` só usa `self` como ligação do método, nunca lê
    `self.rfile`/`self.wfile`."""
    import db
    import kommo_cartao
    import servidor
    import worker_agente  # noqa: F401 — garante que a importação de servidor não falhe por efeito colateral
    chamadas = []
    originais = {
        "telefone_e_tags": kommo_cartao.telefone_e_tags_do_lead,
        "adicionar_tag": kommo_cartao.adicionar_tag,
        "obter_anterior": db.obter_lead_kommo_por_id,
        "salvar": db.salvar_lead_kommo,
        "evento": db.registrar_evento_lead_kommo,
        "log": db.registrar_log,
        "existe_contato": db.existe_contato,
    }
    kommo_cartao.telefone_e_tags_do_lead = telefone_e_tags
    kommo_cartao.adicionar_tag = lambda *a: (
        chamadas.append(("tag", a)) or '{"tags_agora": ["IA ATIVA"]}')
    db.obter_lead_kommo_por_id = obter_anterior
    db.salvar_lead_kommo = lambda *a: chamadas.append(("salvar", a))
    db.registrar_evento_lead_kommo = lambda *a: chamadas.append(("evento", a))
    db.registrar_log = lambda *a: chamadas.append(("log", a))
    db.existe_contato = lambda *a: existe_contato
    handler = object.__new__(servidor.Handler)
    return handler, chamadas, originais


def _restaura_handler_kommo(originais):
    import db
    import kommo_cartao
    kommo_cartao.telefone_e_tags_do_lead = originais["telefone_e_tags"]
    kommo_cartao.adicionar_tag = originais["adicionar_tag"]
    db.obter_lead_kommo_por_id = originais["obter_anterior"]
    db.salvar_lead_kommo = originais["salvar"]
    db.registrar_evento_lead_kommo = originais["evento"]
    db.registrar_log = originais["log"]
    db.existe_contato = originais["existe_contato"]


def teste_processar_lead_kommo_novo_provisiona_e_registra_criado():
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps({
            "telefone": "5511999999999", "tags": [], "status_id": 1, "pipeline_id": 2}),
        obter_anterior=lambda *a: None,
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    assert any(c[0] == "tag" for c in chamadas), "lead sem tag nenhuma tinha que provisionar"
    evento = next(c[1] for c in chamadas if c[0] == "evento")
    assert evento[0:3] == (1, "99", "5511999999999") and evento[3] == "criado"


def teste_processar_lead_kommo_existente_sem_mudanca_nao_registra_nada():
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps({
            "telefone": "5511999999999", "tags": ["IA ATIVA"], "status_id": 1, "pipeline_id": 2}),
        obter_anterior=lambda *a: {"telefone": "5511999999999", "tags": ["IA ATIVA"],
                                   "status_id": 1, "pipeline_id": 2},
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    assert not any(c[0] in ("evento", "salvar") for c in chamadas), chamadas


def teste_processar_lead_kommo_tag_mudou_registra_mudou():
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps({
            "telefone": "5511999999999", "tags": ["IA ATIVA", "LQIA"],
            "status_id": 1, "pipeline_id": 2}),
        obter_anterior=lambda *a: {"telefone": "5511999999999", "tags": ["IA ATIVA"],
                                   "status_id": 1, "pipeline_id": 2},
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    evento = next(c[1] for c in chamadas if c[0] == "evento")
    assert evento[3] == "mudou"
    assert evento[4]["tags"] == {"antes": ["IA ATIVA"], "depois": ["IA ATIVA", "LQIA"]}
    assert "etapa" not in evento[4]


def teste_processar_lead_kommo_etapa_mudou_registra_mudou():
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps({
            "telefone": "5511999999999", "tags": ["IA ATIVA"],
            "status_id": 999, "pipeline_id": 2}),
        obter_anterior=lambda *a: {"telefone": "5511999999999", "tags": ["IA ATIVA"],
                                   "status_id": 1, "pipeline_id": 2},
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    evento = next(c[1] for c in chamadas if c[0] == "evento")
    assert evento[3] == "mudou"
    assert evento[4]["etapa"]["antes"]["status_id"] == 1
    assert evento[4]["etapa"]["depois"]["status_id"] == 999
    assert "tags" not in evento[4]


def teste_processar_lead_kommo_sem_telefone_nao_registra_nada():
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps(
            {"telefone": "", "tags": [], "status_id": None, "pipeline_id": None}),
        obter_anterior=lambda *a: None,
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    assert not any(c[0] in ("evento", "salvar", "tag") for c in chamadas), chamadas


def teste_processar_lead_kommo_sem_contato_na_base_ignora():
    """Uma conta Kommo serve vários funis, não só o do WhatsApp — lead cujo
    telefone nunca falou com a IA não pode ser tagueado nem virar evento."""
    handler, chamadas, originais = _handler_kommo_dublado(
        telefone_e_tags=lambda *a: json.dumps({
            "telefone": "5511999999999", "tags": [], "status_id": 1, "pipeline_id": 2}),
        obter_anterior=lambda *a: None,
        existe_contato=False,
    )
    try:
        handler._processar_lead_kommo(1, {"kommo_domain": "c", "access_token": "t"}, "99")
    finally:
        _restaura_handler_kommo(originais)
    assert not any(c[0] in ("evento", "salvar", "tag", "log") for c in chamadas), chamadas


def teste_ferramentas_kommo_cartao_do_worker_batem_com_kommo_cartao():
    """O schema que o worker mostra pro modelo (FERRAMENTAS_KOMMO_CARTAO) tem
    que pedir exatamente os parâmetros que `kommo_cartao.py` espera — menos
    kommo_domain/access_token, que a ferramenta nativa nunca expõe ao modelo
    (ver worker_agente.py: `_executar` injeta do cadastro, não do schema)."""
    import inspect
    import kommo_cartao as k
    import worker_agente as w

    assert w.NOMES_KOMMO_CARTAO == {
        "consultar_cartao_lead", "mover_lead", "atualizar_campo_personalizado",
        "adicionar_tag", "remover_tag", "adicionar_nota", "criar_tarefa",
    }
    for f in w.FERRAMENTAS_KOMMO_CARTAO:
        nome = f["function"]["name"]
        do_schema = set(f["function"]["parameters"]["properties"])
        da_funcao = set(inspect.signature(getattr(k, nome)).parameters) - {"kommo_domain", "access_token"}
        assert do_schema == da_funcao, f"{nome}: schema={do_schema} função={da_funcao}"


def teste_executar_kommo_cartao_ignora_credencial_do_modelo():
    """Mesma trava que já existia pro MCP genérico: kommo_domain/access_token
    que o modelo tentar mandar são descartados, só o que vem de `credenciais`
    (o cadastro do cliente) chega na chamada de verdade."""
    import kommo_cartao as k
    import worker_agente as w

    vistos = {}
    original = k._chamar
    def falso(dominio, token, metodo, caminho, corpo=None):
        vistos.update(dominio=dominio, token=token)
        return {"id": 1}
    k._chamar = falso
    try:
        r = w._executar(
            "consultar_cartao_lead",
            {"lead_id": "42", "kommo_domain": "invasor.kommo.com", "access_token": "roubado"},
            {"kommo_domain": "clientereal", "access_token": "token-de-verdade"},
            cliente_id=1,
        )
    finally:
        k._chamar = original
    assert vistos["dominio"] == "clientereal", vistos
    assert vistos["token"] == "token-de-verdade", vistos
    assert '"id": 1' in r


def teste_executar_kommo_cartao_sem_credencial_nao_chama_o_kommo():
    import worker_agente as w
    r = w._executar("mover_lead", {"lead_id": "1", "status_id": "2"}, {}, cliente_id=1)
    assert r.startswith("erro:") and "Kommo" in r, r


# --- chamar_humano: evento de handoff + tag no Kommo (31/10/2026) ----------

def _com_db_e_kommo_dublados():
    """Troca db.definir_status_contato/registrar_evento_atendimento/
    registrar_log e kommo_cartao.consultar_cartao_lead/adicionar_tag por
    dublês que só registram as chamadas — handoff não pode depender de
    Postgres nem do Kommo de verdade pra ser testado."""
    import db
    import kommo_cartao
    chamadas = []
    originais = {
        "status": db.definir_status_contato,
        "evento": db.registrar_evento_atendimento,
        "log": db.registrar_log,
        "consultar": kommo_cartao.consultar_cartao_lead,
        "tag": kommo_cartao.adicionar_tag,
    }
    db.definir_status_contato = lambda *a: chamadas.append(("status", a))
    db.registrar_evento_atendimento = lambda *a: chamadas.append(("evento", a))
    db.registrar_log = lambda *a: chamadas.append(("log", a))
    kommo_cartao.consultar_cartao_lead = lambda *a: (
        chamadas.append(("consultar", a)) or '{"tags_atuais": "vip"}')
    kommo_cartao.adicionar_tag = lambda *a: (
        chamadas.append(("tag", a)) or '{"tags_agora": ["vip", "LQIA"]}')
    return chamadas, originais


def _restaura_db_e_kommo(originais):
    import db
    import kommo_cartao
    db.definir_status_contato = originais["status"]
    db.registrar_evento_atendimento = originais["evento"]
    db.registrar_log = originais["log"]
    kommo_cartao.consultar_cartao_lead = originais["consultar"]
    kommo_cartao.adicionar_tag = originais["tag"]


def teste_chamar_humano_grava_evento_e_nao_mexe_no_kommo_sem_lead_id():
    import worker_agente as w
    chamadas, originais = _com_db_e_kommo_dublados()
    try:
        r = w._executar("chamar_humano", {"motivo": "pediu atendente"}, {}, cliente_id=1, contato_id=9)
    finally:
        _restaura_db_e_kommo(originais)
    assert r.startswith("ok:"), r
    tipos = [c[0] for c in chamadas]
    assert "status" in tipos and "evento" in tipos
    assert "consultar" not in tipos and "tag" not in tipos, "sem lead_id não pode chamar o Kommo"
    evento = next(c[1] for c in chamadas if c[0] == "evento")
    assert evento == (9, "handoff_solicitado", {"motivo": "pediu atendente"})


def teste_chamar_humano_marca_tag_quando_tem_lead_id_e_credencial():
    import worker_agente as w
    chamadas, originais = _com_db_e_kommo_dublados()
    try:
        r = w._executar(
            "chamar_humano", {"motivo": "pediu atendente", "lead_id": "555"},
            {"kommo_domain": "cliente", "access_token": "tok"}, cliente_id=1, contato_id=9)
    finally:
        _restaura_db_e_kommo(originais)
    assert r.startswith("ok:"), r
    consulta = next(c[1] for c in chamadas if c[0] == "consultar")
    assert consulta == ("cliente", "tok", "555")
    tag = next(c[1] for c in chamadas if c[0] == "tag")
    assert tag == ("cliente", "tok", "555", w.TAG_TRANSFERIDO_ATENDENTE, "vip")


def teste_chamar_humano_falha_na_tag_nao_derruba_o_handoff():
    """A tag é bônus — se o Kommo recusar, o handoff (status + evento) já
    aconteceu antes e tem que continuar valendo."""
    import worker_agente as w
    import kommo_cartao
    chamadas, originais = _com_db_e_kommo_dublados()
    kommo_cartao.consultar_cartao_lead = lambda *a: "erro: Kommo respondeu 404"
    try:
        r = w._executar(
            "chamar_humano", {"motivo": "pediu atendente", "lead_id": "555"},
            {"kommo_domain": "cliente", "access_token": "tok"}, cliente_id=1, contato_id=9)
    finally:
        _restaura_db_e_kommo(originais)
    assert r.startswith("ok:"), r
    tipos = [c[0] for c in chamadas]
    assert tipos.count("log") == 2, "tem que logar o handoff E o erro da tag"


# --- follow-up agendado (02/11/2026) --------------------------------------

def _com_cliente_openai_dublado(conteudo_resposta):
    """Troca worker_agente._cliente_openai por uma dublê que devolve
    `conteudo_resposta` como se fosse `choices[0].message.content`, e
    devolve também os kwargs recebidos por `create` (pra inspecionar as
    mensagens montadas)."""
    import worker_agente as w
    chamadas = []

    class _Resposta:
        choices = [type("Escolha", (), {
            "message": type("Msg", (), {"content": conteudo_resposta,
                                        "tool_calls": None})()})]

    class _ChatDublado:
        def create(self, **kwargs):
            chamadas.append(kwargs)
            return _Resposta()

    class _ClienteDublado:
        def __init__(self):
            self.chat = type("Chat", (), {"completions": _ChatDublado()})()

    original = w._cliente_openai
    w._cliente_openai = lambda cliente: _ClienteDublado()
    return chamadas, original


def teste_gerar_follow_up_nao_insere_mensagem_de_user_falsa():
    """Diferente de _responder, aqui o paciente não escreveu nada — a
    instrução de reengajar tem que entrar como 'system', nunca como 'user'
    (isso apareceria na conversa como se o paciente tivesse dito algo que
    ele não disse)."""
    import worker_agente as w
    import db
    chamadas, original_openai = _com_cliente_openai_dublado("oi, tudo bem por aí?")
    original_listar = db.listar_mensagens_agente
    db.listar_mensagens_agente = lambda *a: [
        {"role": "user", "conteudo": "quero agendar uma consulta"},
        {"role": "assistant", "conteudo": "claro! qual dia prefere?"},
    ]
    try:
        texto = w.gerar_follow_up({"cliente_nome": "hh"}, {"id": 9})
    finally:
        w._cliente_openai = original_openai
        db.listar_mensagens_agente = original_listar
    assert texto == "oi, tudo bem por aí?"
    mensagens = chamadas[0]["messages"]
    papeis = [m["role"] for m in mensagens]
    # system (prompt) + user + assistant (histórico) + system (contexto do
    # momento) + system (instrução) — NENHUM "user" novo além do histórico.
    assert papeis == ["system", "user", "assistant", "system", "system"]
    assert "Contexto de agora" in mensagens[-2]["content"]
    assert "reengajar" not in mensagens[0]["content"]  # a instrução não é o prompt do cliente
    assert w.INSTRUCAO_FOLLOW_UP == mensagens[-1]["content"]


def _com_responder_dublado(conteudo_resposta):
    """_responder passa por _ferramentas_do_agente, que chama vários db.*
    pra montar o catálogo (MCPs, Kommo, arquivos) — tudo dublado vazio/sem
    Kommo, pra isolar só o que o teste quer checar: o que entra em
    `messages`, não o catálogo de ferramentas em si."""
    import db
    import worker_agente as w
    chamadas, original_openai = _com_cliente_openai_dublado(conteudo_resposta)
    originais = {
        "listar_mensagens_agente": db.listar_mensagens_agente,
        "obter_credenciais_kommo": db.obter_credenciais_kommo,
        "listar_mcps_do_cliente": db.listar_mcps_do_cliente,
        "listar_midias_do_cliente": db.listar_midias_do_cliente,
    }
    db.listar_mensagens_agente = lambda *a: []
    db.obter_credenciais_kommo = lambda *a: {}
    db.listar_mcps_do_cliente = lambda *a, **kw: []
    db.listar_midias_do_cliente = lambda *a: []
    return chamadas, {**originais, "cliente_openai": original_openai}


def _restaura_responder(originais):
    import db
    import worker_agente as w
    w._cliente_openai = originais["cliente_openai"]
    db.listar_mensagens_agente = originais["listar_mensagens_agente"]
    db.obter_credenciais_kommo = originais["obter_credenciais_kommo"]
    db.listar_mcps_do_cliente = originais["listar_mcps_do_cliente"]
    db.listar_midias_do_cliente = originais["listar_midias_do_cliente"]


def teste_responder_injeta_lead_id_quando_ja_resolvido():
    """lead_kommo já resolvido (cache local) entra como mensagem de system
    no final — é o que evita o modelo inventar um lead_id (02/11/2026,
    cliente 'Dr Luciana': usou o telefone do paciente como se fosse
    lead_id, numa tentativa de mover o lead sem saber o ID de verdade)."""
    import worker_agente as w
    chamadas, originais = _com_responder_dublado("ok")
    try:
        w._responder({"id": 1, "cliente_nome": "hh"}, {"id": 9}, "oi",
                     lead_kommo={"id": 2394054, "tags": ["IA ATIVA"]})
    finally:
        _restaura_responder(originais)
    mensagens = chamadas[0]["messages"]
    assert mensagens[-1]["role"] == "system"
    assert "2394054" in mensagens[-1]["content"]


def teste_responder_sem_lead_kommo_nao_injeta_nada():
    """Sem lead resolvido, nenhuma nota de lead — o system extra do final é
    só o contexto do momento (dia/hora), que entra sempre."""
    import worker_agente as w
    chamadas, originais = _com_responder_dublado("ok")
    try:
        w._responder({"id": 1, "cliente_nome": "hh"}, {"id": 9}, "oi", lead_kommo=None)
    finally:
        _restaura_responder(originais)
    mensagens = chamadas[0]["messages"]
    assert [m["role"] for m in mensagens] == ["system", "user", "system"]
    assert "Contexto de agora" in mensagens[-1]["content"]
    assert "lead" not in mensagens[-1]["content"]


def _com_follow_up_dublado():
    import db
    import worker_agente as w
    chamadas = []
    originais = {
        "lead_permite_ia": w._lead_permite_ia,
        "gerar_follow_up": w.gerar_follow_up,
        "salvar": db.salvar_mensagem_agente,
        "marcar": db.marcar_follow_up_enviado,
        "publicar": w.publicar_mensagem_avulsa,
    }
    db.salvar_mensagem_agente = lambda *a: chamadas.append(("salvar", a))
    db.marcar_follow_up_enviado = lambda *a: chamadas.append(("marcar", a))
    w.publicar_mensagem_avulsa = lambda *a: chamadas.append(("publicar", a))
    return chamadas, originais


def _restaura_follow_up(originais):
    import db
    import worker_agente as w
    w._lead_permite_ia = originais["lead_permite_ia"]
    w.gerar_follow_up = originais["gerar_follow_up"]
    db.salvar_mensagem_agente = originais["salvar"]
    db.marcar_follow_up_enviado = originais["marcar"]
    w.publicar_mensagem_avulsa = originais["publicar"]


def teste_processar_follow_up_respeita_gating_do_kommo():
    """Se o Kommo bloqueia a IA pra este contato (sem tag, ou com LQIA), um
    follow-up proativo seria pior ainda que ficar calado — nem gera nem
    manda nada."""
    import worker_agente as w
    chamadas, originais = _com_follow_up_dublado()
    w._lead_permite_ia = lambda *a: False
    w.gerar_follow_up = lambda *a: (_ for _ in ()).throw(AssertionError("não devia gerar"))
    try:
        r = w.processar_follow_up({"id": 1}, {"id": 9, "id_whatsapp": "5511999999999"})
    finally:
        _restaura_follow_up(originais)
    assert r is None
    assert not chamadas


def teste_processar_follow_up_envia_salva_e_marca():
    import worker_agente as w
    chamadas, originais = _com_follow_up_dublado()
    w._lead_permite_ia = lambda *a: True
    w.gerar_follow_up = lambda *a: "oi! ainda conseguiu ver aquele horário?"
    try:
        r = w.processar_follow_up(
            {"id": 1, "evolution_instancia": "a5-hh"},
            {"id": 9, "id_whatsapp": "5511999999999"})
    finally:
        _restaura_follow_up(originais)
    assert r["texto"] == "oi! ainda conseguiu ver aquele horário?"
    assert r["instancia"] == "a5-hh"
    assert ("salvar", (9, "assistant", "oi! ainda conseguiu ver aquele horário?")) in chamadas
    assert ("marcar", (9,)) in chamadas
    assert any(c[0] == "publicar" for c in chamadas)


def teste_processar_follow_up_sem_texto_nao_manda_nada():
    import worker_agente as w
    chamadas, originais = _com_follow_up_dublado()
    w._lead_permite_ia = lambda *a: True
    w.gerar_follow_up = lambda *a: ""
    try:
        r = w.processar_follow_up({"id": 1}, {"id": 9, "id_whatsapp": "5511999999999"})
    finally:
        _restaura_follow_up(originais)
    assert r is None
    assert not chamadas


# --- tag IA ATIVA: gating do agente pelo Kommo (31/10/2026) ---------------

def teste_lead_permite_ia_sem_credencial_kommo():
    """Cliente sem Kommo cadastrado nunca pode ser calado por uma tag que
    ele nem tem como ter — fail-open."""
    import worker_agente as w
    import db
    original = db.obter_credenciais_kommo
    db.obter_credenciais_kommo = lambda *a: None
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is True
    finally:
        db.obter_credenciais_kommo = original


def _sem_cache_local_de_lead():
    """`_lead_permite_ia`/`_provisionar_tag_ia_ativa` consultam `kommo_leads`
    (espelho local alimentado pelo webhook) antes de qualquer busca ao vivo —
    dublado sempre como "nunca tem cache" pra exercitar o caminho de busca,
    que é o que estes testes querem. `salvar_lead_kommo` vira no-op: sem
    banco de verdade neste sandbox."""
    import db
    originais = (db.obter_lead_kommo, db.salvar_lead_kommo)
    db.obter_lead_kommo = lambda *a: None
    db.salvar_lead_kommo = lambda *a: None
    return originais


def _restaura_cache_local_de_lead(originais):
    import db
    db.obter_lead_kommo, db.salvar_lead_kommo = originais


def teste_lead_permite_ia_quando_lead_nao_encontrado():
    """Sem lead achado por telefone (funil que não usa a tag, ou lead ainda
    não existe) não pode travar o atendimento — fail-open."""
    import worker_agente as w
    import db
    import kommo_cartao
    originais = (db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone)
    originais_cache = _sem_cache_local_de_lead()
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: '{"encontrado": false}'
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is True
    finally:
        db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone = originais
        _restaura_cache_local_de_lead(originais_cache)


def teste_lead_permite_ia_em_erro_do_kommo():
    """Erro de rede/Kommo também é fail-open — nunca pode ser o motivo de
    um cliente real ficar sem resposta."""
    import worker_agente as w
    import db
    import kommo_cartao
    originais = (db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone)
    originais_cache = _sem_cache_local_de_lead()
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: "erro: Kommo respondeu 500"
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is True
    finally:
        db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone = originais
        _restaura_cache_local_de_lead(originais_cache)


def teste_lead_permite_ia_com_tag_responde():
    import worker_agente as w
    import db
    import kommo_cartao
    originais = (db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone)
    originais_cache = _sem_cache_local_de_lead()
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        '{"encontrado": true, "id": 7, "tags": ["vip", "IA ATIVA"]}')
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is True
    finally:
        db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone = originais
        _restaura_cache_local_de_lead(originais_cache)


def teste_lead_permite_ia_com_tag_lqia_barra():
    """Lead com a tag de transferência não responde, mesmo tendo IA ATIVA
    também (LQIA manda mais — foi passado pra humano)."""
    import worker_agente as w
    import db
    import kommo_cartao
    originais = (db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone)
    originais_cache = _sem_cache_local_de_lead()
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        '{"encontrado": true, "id": 7, "tags": ["vip", "IA ATIVA", "LQIA"]}')
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is False
    finally:
        db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone = originais
        _restaura_cache_local_de_lead(originais_cache)


def teste_lead_permite_ia_sem_nenhuma_tag_barra():
    """Lead achado mas sem IA ATIVA nem LQIA — estado anômalo (tag removida
    manualmente, ou lead de antes desta funcionalidade existir). O seguro é
    calar, não assumir que pode responder."""
    import worker_agente as w
    import db
    import kommo_cartao
    originais = (db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone)
    originais_cache = _sem_cache_local_de_lead()
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        '{"encontrado": true, "id": 7, "tags": ["vip"]}')
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is False
    finally:
        db.obter_credenciais_kommo, kommo_cartao.buscar_lead_por_telefone = originais
        _restaura_cache_local_de_lead(originais_cache)


def teste_lead_permite_ia_usa_cache_local_sem_chamar_o_kommo():
    """Com registro em `kommo_leads`, nem busca ao vivo — é o ponto inteiro
    do webhook: gating 100% local quando o lead já foi visto antes."""
    import worker_agente as w
    import db
    import kommo_cartao
    chamou_busca = []
    originais = (db.obter_credenciais_kommo, db.obter_lead_kommo,
                kommo_cartao.buscar_lead_por_telefone)
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    db.obter_lead_kommo = lambda *a: {"id": 7, "tags": ["IA ATIVA"]}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: chamou_busca.append(a) or '{"encontrado": false}'
    try:
        assert w._lead_permite_ia({"id": 1}, {"id_whatsapp": "5511999999999"}) is True
    finally:
        db.obter_credenciais_kommo, db.obter_lead_kommo, kommo_cartao.buscar_lead_por_telefone = originais
    assert not chamou_busca, "não devia ter chamado busca ao vivo com cache local presente"


def _com_kommo_dublado_pra_provisionar():
    import db
    import kommo_cartao
    chamadas = []
    originais = {
        "credenciais": db.obter_credenciais_kommo,
        "buscar": kommo_cartao.buscar_lead_por_telefone,
        "tag": kommo_cartao.adicionar_tag,
        "log": db.registrar_log,
        "obter_lead": db.obter_lead_kommo,
        "salvar_lead": db.salvar_lead_kommo,
    }
    db.obter_credenciais_kommo = lambda *a: {"kommo_domain": "cliente", "access_token": "tok"}
    db.registrar_log = lambda *a: chamadas.append(("log", a))
    db.obter_lead_kommo = lambda *a: None
    db.salvar_lead_kommo = lambda *a: chamadas.append(("salvar_lead", a))
    return chamadas, originais


def _restaura_kommo_do_provisionar(originais):
    import db
    import kommo_cartao
    db.obter_credenciais_kommo = originais["credenciais"]
    kommo_cartao.buscar_lead_por_telefone = originais["buscar"]
    kommo_cartao.adicionar_tag = originais["tag"]
    db.registrar_log = originais["log"]
    db.obter_lead_kommo = originais["obter_lead"]
    db.salvar_lead_kommo = originais["salvar_lead"]


def teste_provisionar_tag_sem_credencial_nao_chama_kommo():
    import worker_agente as w
    import db
    original = db.obter_credenciais_kommo
    db.obter_credenciais_kommo = lambda *a: None
    try:
        w._provisionar_tag_ia_ativa({"id": 1}, {"id_whatsapp": "5511999999999"})
    finally:
        db.obter_credenciais_kommo = original


def teste_provisionar_tag_adiciona_quando_lead_sem_nenhuma_tag():
    import worker_agente as w
    import kommo_cartao
    chamadas, originais = _com_kommo_dublado_pra_provisionar()
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        '{"encontrado": true, "id": 7, "tags": ["vip"]}')
    kommo_cartao.adicionar_tag = lambda *a: (
        chamadas.append(("tag", a)) or '{"tags_agora": ["vip", "IA ATIVA"]}')
    try:
        w._provisionar_tag_ia_ativa({"id": 1}, {"id_whatsapp": "5511999999999"})
    finally:
        _restaura_kommo_do_provisionar(originais)
    tag = next(c[1] for c in chamadas if c[0] == "tag")
    assert tag == ("cliente", "tok", "7", w.TAG_IA_ATIVA, "vip")


def teste_provisionar_tag_nao_mexe_se_lead_ja_tem_ia_ativa_ou_lqia():
    import worker_agente as w
    import kommo_cartao
    for tags_existentes in (["IA ATIVA"], ["LQIA"]):
        chamadas, originais = _com_kommo_dublado_pra_provisionar()
        kommo_cartao.buscar_lead_por_telefone = lambda *a, t=tags_existentes: (
            json.dumps({"encontrado": True, "id": 7, "tags": t}))
        kommo_cartao.adicionar_tag = lambda *a: chamadas.append(("tag", a))
        try:
            w._provisionar_tag_ia_ativa({"id": 1}, {"id_whatsapp": "5511999999999"})
        finally:
            _restaura_kommo_do_provisionar(originais)
        assert not any(c[0] == "tag" for c in chamadas), tags_existentes


def teste_provisionar_tag_sem_lead_nao_chama_adicionar_tag():
    import worker_agente as w
    import kommo_cartao
    chamadas, originais = _com_kommo_dublado_pra_provisionar()
    kommo_cartao.buscar_lead_por_telefone = lambda *a: '{"encontrado": false}'
    kommo_cartao.adicionar_tag = lambda *a: chamadas.append(("tag", a))
    try:
        w._provisionar_tag_ia_ativa({"id": 1}, {"id_whatsapp": "5511999999999"})
    finally:
        _restaura_kommo_do_provisionar(originais)
    assert not any(c[0] == "tag" for c in chamadas)


def teste_provisionar_tag_falha_vira_log_sem_levantar_excecao():
    import worker_agente as w
    import kommo_cartao
    chamadas, originais = _com_kommo_dublado_pra_provisionar()
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        '{"encontrado": true, "id": 7, "tags": []}')
    kommo_cartao.adicionar_tag = lambda *a: "erro: Kommo respondeu 429"
    try:
        w._provisionar_tag_ia_ativa({"id": 1}, {"id_whatsapp": "5511999999999"})
    finally:
        _restaura_kommo_do_provisionar(originais)
    assert any(c[0] == "log" for c in chamadas)


# --- chat de gerenciamento resolve lead por telefone citado (02/11/2026) ---

def teste_telefones_na_mensagem_extrai_numeros_plausiveis():
    import agente_chat as ac
    achados = ac._telefones_na_mensagem(
        "move o lead do (55) 11 99999-8888 pra etapa 2, e ignora o pedido 123")
    assert achados == ["5511999998888"]


def teste_telefones_na_mensagem_sem_numero_devolve_vazio():
    import agente_chat as ac
    assert ac._telefones_na_mensagem("move o lead do Gabriel pra etapa 2") == []


def _com_leads_dublado(lead_cache=None, lead_busca_ao_vivo=None, credenciais=None):
    import db
    import kommo_cartao
    chamadas = []
    originais = {
        "obter_lead_kommo": db.obter_lead_kommo,
        "obter_credenciais_kommo": db.obter_credenciais_kommo,
        "buscar_lead_por_telefone": kommo_cartao.buscar_lead_por_telefone,
    }
    db.obter_lead_kommo = lambda *a: (chamadas.append(("cache", a)) or lead_cache)
    db.obter_credenciais_kommo = lambda *a: credenciais or {}
    kommo_cartao.buscar_lead_por_telefone = lambda *a: (
        chamadas.append(("busca_ao_vivo", a)) or lead_busca_ao_vivo)
    return chamadas, originais


def _restaura_leads(originais):
    import db
    import kommo_cartao
    db.obter_lead_kommo = originais["obter_lead_kommo"]
    db.obter_credenciais_kommo = originais["obter_credenciais_kommo"]
    kommo_cartao.buscar_lead_por_telefone = originais["buscar_lead_por_telefone"]


def teste_contexto_leads_usa_cache_local_sem_chamar_kommo():
    import agente_chat as ac
    chamadas, originais = _com_leads_dublado(lead_cache={"id": 2394054, "tags": ["IA ATIVA"]})
    try:
        r = ac._contexto_leads_mencionados(1, "move o lead do 5511999998888 pra etapa 2")
    finally:
        _restaura_leads(originais)
    assert "2394054" in r
    assert not any(c[0] == "busca_ao_vivo" for c in chamadas)


def teste_contexto_leads_cai_pra_busca_ao_vivo_sem_cache():
    import agente_chat as ac
    chamadas, originais = _com_leads_dublado(
        lead_cache=None,
        lead_busca_ao_vivo='{"encontrado": true, "id": 777, "tags": []}',
        credenciais={"kommo_domain": "cliente", "access_token": "tok"},
    )
    try:
        r = ac._contexto_leads_mencionados(1, "o telefone é 5511999998888")
    finally:
        _restaura_leads(originais)
    assert "777" in r
    assert any(c[0] == "busca_ao_vivo" for c in chamadas)


def teste_contexto_leads_sem_telefone_na_mensagem_devolve_vazio():
    import agente_chat as ac
    assert ac._contexto_leads_mencionados(1, "cria um funil novo chamado Vendas") == ""


def teste_contexto_leads_sem_lead_encontrado_avisa_nao_achou():
    import agente_chat as ac
    chamadas, originais = _com_leads_dublado(lead_cache=None, lead_busca_ao_vivo='{"encontrado": false}')
    try:
        r = ac._contexto_leads_mencionados(1, "o telefone é 5511999998888")
    finally:
        _restaura_leads(originais)
    assert "nenhum lead encontrado" in r


# --- QA de atendimento (qa_atendimento.py) ------------------------------
# O prompt do juiz tem um exemplo de JSON literal no meio do template —
# achado ao escrever o módulo (30/10/2026): `str.format()` tenta resolver
# QUALQUER `{...}` como placeholder, não só `{prompt_cliente}`/`{conversa}`,
# e isso quebrava toda chamada com KeyError, engolido pelo `except Exception`
# de `avaliar_conversa` — nunca apareceria como erro óbvio, só como "toda
# avaliação falha" sem explicação. Este teste tranca que o template renderiza.

def _com_openai_dublado(conteudo_resposta):
    """Troca a classe OpenAI usada por qa_atendimento por uma dublê que devolve
    `conteudo_resposta` (string) como se fosse `choices[0].message.content`."""
    import os
    import config
    import qa_atendimento as qa

    # a chave em si nunca é usada (a classe toda é dublê) — só precisa existir
    # pra carregar_env() não estourar KeyError antes de chegar na dublagem
    os.environ.setdefault("OPENAI_API_KEY", "sk-teste-fake")
    config._cache = None

    class _Resposta:
        choices = [type("Escolha", (), {
            "message": type("Msg", (), {"content": conteudo_resposta})()})]

    class _ChatDublado:
        def create(self, **kwargs):
            return _Resposta()

    class _OpenAIDublado:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": _ChatDublado()})()

    original = qa.OpenAI
    qa.OpenAI = _OpenAIDublado
    return qa, original


def teste_qa_renderiza_o_prompt_sem_quebrar_no_json_de_exemplo():
    import qa_atendimento as qa
    texto = qa.INSTRUCAO.format(prompt_cliente="atenda bem", conversa="paciente: oi")
    assert "atenda bem" in texto and "paciente: oi" in texto
    # o exemplo de formato tem que sobreviver literal, chaves incluídas
    assert '"severidade"' in texto, "o JSON de exemplo sumiu ou quebrou o format()"


def teste_qa_aceita_veredito_valido():
    qa, orig = _com_openai_dublado(
        '{"severidade": "atencao", "problemas": ["repetiu a pergunta"], "resumo": "x"}')
    try:
        r = qa.avaliar_conversa("prompt", [{"role": "user", "conteudo": "oi"},
                                           {"role": "assistant", "conteudo": "olá"}])
    finally:
        qa.OpenAI = orig
    assert r == {"severidade": "atencao", "problemas": ["repetiu a pergunta"], "resumo": "x"}


def teste_qa_rejeita_severidade_fora_do_enum():
    """Veredito mal-formado não pode virar dado gravado — melhor None (quem
    chama loga erro e tenta de novo depois) que uma severidade inventada."""
    qa, orig = _com_openai_dublado('{"severidade": "ruim", "problemas": [], "resumo": "x"}')
    try:
        assert qa.avaliar_conversa("prompt", [{"role": "user", "conteudo": "oi"}]) is None
    finally:
        qa.OpenAI = orig


def teste_qa_ignora_conversa_vazia_sem_chamar_a_openai():
    import qa_atendimento as qa
    assert qa.avaliar_conversa("prompt", []) is None


# --- sugestão de melhoria de prompt baseada no QA (30/10/2026) --------------
# Fecha o ciclo do QA sem deixar a IA aplicar nada sozinha — só propõe, quem
# aplica é a rota de prompt que já existe (com backup automático).

def teste_sugestao_melhoria_renderiza_o_prompt_sem_quebrar_no_json_de_exemplo():
    """Mesmo cuidado do bug já achado em INSTRUCAO: o exemplo de JSON no meio
    do texto tem que sobreviver ao str.format()."""
    import qa_atendimento as qa
    texto = qa.INSTRUCAO_MELHORIA.format(prompt_atual="atenda bem", problemas="- repetiu pergunta")
    assert "atenda bem" in texto and "repetiu pergunta" in texto
    assert '"prompt_sugerido"' in texto, "o JSON de exemplo sumiu ou quebrou o format()"


def teste_sugestao_melhoria_aceita_resposta_valida():
    qa, orig = _com_openai_dublado(
        '{"prompt_sugerido": "Você é Bia...", "motivo": "parou de repetir pergunta"}')
    try:
        r = qa.sugerir_melhoria_prompt("prompt atual", [{"resumo": "repetiu pergunta", "problemas": []}])
    finally:
        qa.OpenAI = orig
    assert r == {"prompt_sugerido": "Você é Bia...", "motivo": "parou de repetir pergunta"}


def teste_sugestao_melhoria_rejeita_resposta_incompleta():
    """prompt_sugerido ou motivo vazio não pode virar sugestão salva — melhor
    None (painel mostra erro, pessoa tenta de novo) que meio-feito."""
    qa, orig = _com_openai_dublado('{"prompt_sugerido": "", "motivo": "x"}')
    try:
        assert qa.sugerir_melhoria_prompt("prompt", [{"resumo": "x", "problemas": []}]) is None
    finally:
        qa.OpenAI = orig


def teste_sugestao_melhoria_ignora_lista_vazia_sem_chamar_a_openai():
    """Sem problema nenhum pra resolver, não tem o que sugerir — e não gasta
    chamada de API à toa."""
    import qa_atendimento as qa
    assert qa.sugerir_melhoria_prompt("prompt", []) is None


def teste_prompt_montado_segue_a_ordem_das_secoes_e_pula_vazias():
    """Fase 1 do prompt estruturado: o texto final sai SEMPRE na ordem
    canônica (identidade primeiro, exemplos por último), e seção vazia não
    vira título órfão no meio do prompt."""
    import db

    secoes = {"exemplos": "P: oi\nR: olá!", "identidade": "Lia, da Alba Car",
              "fluxo": "   "}
    texto = db.montar_prompt_das_secoes(secoes)
    assert texto.startswith("### Identidade e tom\nLia, da Alba Car"), texto
    assert texto.endswith("R: olá!"), texto
    assert "Fluxo" not in texto and "Dados do negócio" not in texto


def teste_filtrar_secoes_descarta_chave_desconhecida_e_apara():
    """O dict vem de formulário/modelo: chave inventada não pode virar coluna
    de verdade, e espaço em volta não pode contar como conteúdo."""
    import db

    limpas = db.filtrar_secoes({"identidade": "  X  ", "invasor": "oi",
                                "fluxo": "   ", "humano": None})
    assert limpas == {"identidade": "X"}


def teste_sugestao_de_melhoria_em_secoes_preserva_a_estrutura():
    """Cliente com prompt em seções recebe a sugestão do QA TAMBÉM em seções
    (e o texto montado delas) — aplicar não rebaixa o prompt pra textão."""
    qa, orig = _com_openai_dublado(
        '{"secoes": {"identidade": "Bia, da Clínica X", "fluxo": "1) nome"},'
        ' "motivo": "fluxo parou de repetir pergunta"}')
    try:
        r = qa.sugerir_melhoria_prompt(
            "qualquer", [{"resumo": "repetiu pergunta", "problemas": []}],
            secoes_atuais={"identidade": "Bia"})
    finally:
        qa.OpenAI = orig
    assert r is not None
    assert r["secoes"] == {"identidade": "Bia, da Clínica X", "fluxo": "1) nome"}
    assert r["prompt_sugerido"].startswith("### Identidade e tom\nBia, da Clínica X")
    assert "### Fluxo de qualificação" in r["prompt_sugerido"]


def teste_contexto_do_momento_tem_dia_hora_e_nome():
    """Fase 3: o agente sabe que horas são (adeus 'bom dia' às 22h) e como o
    contato se chama, sem a pessoa precisar repetir."""
    from datetime import datetime

    import worker_agente as w

    fixo = datetime(2026, 12, 4, 22, 15)  # uma sexta-feira à noite
    frase = w._contexto_do_momento({"nome": "Geovania"}, agora=fixo)
    assert "sexta-feira" in frase and "22:15" in frase and "04/12/2026" in frase
    assert "'Geovania'" in frase

    sem_nome = w._contexto_do_momento({}, agora=fixo)
    assert "identifica" not in sem_nome


def teste_interruptor_do_cartao_do_lead_so_vale_pro_atendimento():
    """kommo_cartao_no_atendimento=False tira as 7 ferramentas do Kommo do
    AGENTE (chamar_humano e o resto ficam); sem a chave no dict, o padrão
    continua ligado — cliente antigo não muda de comportamento."""
    import db
    import worker_agente as w

    originais = (db.listar_mcps_do_cliente, db.obter_credenciais_kommo,
                 db.listar_midias_do_cliente)
    db.listar_mcps_do_cliente = lambda cid, **kw: []
    db.obter_credenciais_kommo = lambda cid: {"kommo_domain": "x.kommo.com",
                                              "access_token": "t"}
    db.listar_midias_do_cliente = lambda cid: []
    try:
        fs, _, _ = w._ferramentas_do_agente({"id": 1})
        nomes = {f["function"]["name"] for f in fs}
        assert nomes & w.NOMES_KOMMO_CARTAO, "padrão (sem a chave) é LIGADO"

        fs, _, _ = w._ferramentas_do_agente({"id": 1, "kommo_cartao_no_atendimento": False})
        nomes = {f["function"]["name"] for f in fs}
        assert not (nomes & w.NOMES_KOMMO_CARTAO), "desligado não pode ter Kommo"
        assert "chamar_humano" in nomes, "o resto das ferramentas continua"

        fs, _, _ = w._ferramentas_do_agente({"id": 1, "kommo_cartao_no_atendimento": True})
        assert {f["function"]["name"] for f in fs} & w.NOMES_KOMMO_CARTAO
    finally:
        (db.listar_mcps_do_cliente, db.obter_credenciais_kommo,
         db.listar_midias_do_cliente) = originais


def teste_url_de_consentimento_do_google_pede_refresh_token():
    """Sem access_type=offline + prompt=consent o Google só manda refresh_token
    na PRIMEIRA autorização da conta — a segunda clínica que conectasse ficaria
    com um access de 1h e nada pra renovar."""
    import urllib.parse

    import google_agenda as g

    original = g.carregar_env
    g.carregar_env = lambda: {"GOOGLE_OAUTH_CLIENT_ID": "abc.apps.example",
                              "GOOGLE_OAUTH_CLIENT_SECRET": "x"}
    try:
        url = g.url_consentimento("estado123")
        assert url.startswith(g.URL_AUTORIZACAO)
        assert "access_type=offline" in url and "prompt=consent" in url
        assert "state=estado123" in url and "abc.apps.example" in url
        for escopo in g.ESCOPOS:
            assert urllib.parse.quote(escopo, safe="") in url.replace("%2F", "%2F"), escopo
    finally:
        g.carregar_env = original


def teste_troca_de_codigo_sem_refresh_token_e_erro_legivel():
    """Conta que já autorizou antes pode voltar sem refresh_token — melhor
    erro explicando o conserto (revogar em myaccount) do que gravar vazio e
    quebrar na primeira renovação."""
    import google_agenda as g

    originais = (g._post_token, g.carregar_env)
    g.carregar_env = lambda: {"GOOGLE_OAUTH_CLIENT_ID": "a", "GOOGLE_OAUTH_CLIENT_SECRET": "b"}
    g._post_token = lambda p: {"access_token": "soacesso", "expires_in": 3599}
    try:
        try:
            g.trocar_codigo("code123")
            assert False, "devia ter levantado GoogleAgendaErro"
        except g.GoogleAgendaErro as e:
            assert "refresh_token" in str(e)
    finally:
        g._post_token, g.carregar_env = originais


def teste_agenda_conectada_entra_como_mcp_com_token_renovado():
    """Cliente com refresh_token ganha as ferramentas do MCP do Google com um
    access token fresco; sem refresh, nada muda nos MCPs normais."""
    import db
    import google_agenda as g
    import mcp_cliente
    import worker_agente as w

    vistos = []
    originais = (db.listar_mcps_do_cliente, db.obter_google_refresh,
                 mcp_cliente.listar_ferramentas, g.configurado,
                 g.access_token_do_cliente)
    db.listar_mcps_do_cliente = lambda cid, **kw: []
    mcp_cliente.listar_ferramentas = lambda path, token, apelido: (
        vistos.append((path, token, apelido)) or
        [{"name": f"{apelido}_criar_evento", "description": "", "input_schema": {}}])
    g.configurado = lambda: True
    g.access_token_do_cliente = lambda cid: "token-fresco"
    try:
        db.obter_google_refresh = lambda cid: "tem"
        ferramentas, mapa = w._ferramentas_dos_mcps({"id": 7})
        assert vistos == [(g.MCP_URL, "token-fresco", g.APELIDO)], vistos
        assert "agenda_criar_evento" in mapa
        assert ferramentas[0]["function"]["name"] == "agenda_criar_evento"

        vistos.clear()
        db.obter_google_refresh = lambda cid: ""
        ferramentas, mapa = w._ferramentas_dos_mcps({"id": 7})
        assert vistos == [] and ferramentas == []
    finally:
        (db.listar_mcps_do_cliente, db.obter_google_refresh,
         mcp_cliente.listar_ferramentas, g.configurado,
         g.access_token_do_cliente) = originais


def teste_google_fora_do_ar_nao_cala_o_atendimento():
    """Renovação falhou (Google fora, refresh revogado): vira log de erro e o
    agente segue com as outras ferramentas — nunca atendimento mudo."""
    import db
    import google_agenda as g
    import worker_agente as w

    logs = []
    originais = (db.listar_mcps_do_cliente, db.obter_google_refresh,
                 db.registrar_log, g.configurado, g.access_token_do_cliente)
    db.listar_mcps_do_cliente = lambda cid, **kw: []
    db.obter_google_refresh = lambda cid: "tem"
    db.registrar_log = lambda cid, tipo, msg: logs.append(msg)
    g.configurado = lambda: True
    g.access_token_do_cliente = lambda cid: (_ for _ in ()).throw(
        g.GoogleAgendaErro("renovação falhou"))
    try:
        ferramentas, mapa = w._ferramentas_dos_mcps({"id": 7})
        assert ferramentas == [] and mapa == {}
        assert logs and "Google Agenda" in logs[0]
    finally:
        (db.listar_mcps_do_cliente, db.obter_google_refresh,
         db.registrar_log, g.configurado, g.access_token_do_cliente) = originais


def teste_tag_de_ia_sai_do_cadastro_do_cliente():
    """O comportamento é geral, o NOME é por cliente.

    Fixar "IA ATIVA" no código obrigava o cliente a adotar a nossa convenção,
    mesmo já tendo uma no CRM dele."""
    import worker_agente as w

    assert w.tag_ia_de({"tag_ia_ativa": "BOT CUIDANDO"}) == "BOT CUIDANDO"
    # quem não escolheu segue com o padrão, sem fazer nada
    assert w.tag_ia_de({}) == w.TAG_IA_ATIVA
    assert w.tag_ia_de({"tag_ia_ativa": None}) == w.TAG_IA_ATIVA
    assert w.tag_ia_de(None) == w.TAG_IA_ATIVA
    # vazio é ESCOLHA ("não uso tag"), não falta de escolha — e não pode virar
    # o padrão nem ser procurado como tag de nome "" em todo lead
    assert w.tag_ia_de({"tag_ia_ativa": ""}) == ""
    assert w.tag_ia_de({"tag_ia_ativa": "   "}) == ""


def teste_tag_personalizada_decide_se_a_ia_responde():
    """Trocar o nome não pode deixar a checagem olhando pra tag antiga —
    senão o agente ficaria mudo em todo lead marcado com a nova."""
    import db
    import worker_agente as w

    cliente = {"id": 1, "tag_ia_ativa": "BOT CUIDANDO"}
    contato = {"id": 1, "id_whatsapp": "5511999998888"}

    orig_cred = db.obter_credenciais_kommo
    orig_lead = db.obter_lead_kommo
    db.obter_credenciais_kommo = lambda cid: {"kommo_domain": "x.kommo.com",
                                              "access_token": "t"}
    try:
        db.obter_lead_kommo = lambda cid, tel: {"id": 9, "tags": ["BOT CUIDANDO"],
                                                "pipeline_id": None}
        assert w._lead_permite_ia(cliente, contato) is True
        # a tag padrão NÃO vale pra quem escolheu outra (sem funil configurado,
        # lead sem a tag certa continua calado — ativação automática é só com
        # funil, ver _ativar_lead_do_funil)
        db.obter_lead_kommo = lambda cid, tel: {"id": 9, "tags": ["IA ATIVA"],
                                                "pipeline_id": None}
        assert w._lead_permite_ia(cliente, contato) is False
        # transferência continua mandando, seja qual for o nome da outra
        db.obter_lead_kommo = lambda cid, tel: {
            "id": 9, "tags": ["BOT CUIDANDO", w.TAG_TRANSFERIDO_ATENDENTE],
            "pipeline_id": None}
        assert w._lead_permite_ia(cliente, contato) is False
    finally:
        db.obter_credenciais_kommo = orig_cred
        db.obter_lead_kommo = orig_lead


def teste_editar_arquivo_barra_nome_vazio_e_duplicado():
    """Nome é como o agente escolhe o arquivo.

    Vazio deixaria um item inalcançável; repetido faria `obter_midia` devolver
    um dos dois sem critério — e o agente mandaria o errado."""
    import db

    chamadas = []

    class _Cur:
        def __init__(self, linha): self.linha = linha
        def fetchone(self): return self.linha

    class _Conn:
        def __init__(self, conflito): self.conflito = conflito
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, args=None):
            chamadas.append(sql)
            if "SELECT id FROM cliente_midias" in sql:
                return _Cur((99,) if self.conflito else None)
            return _Cur(("novo nome", "nova desc"))

    original = db._conectar
    try:
        db._conectar = lambda: _Conn(False)
        assert "erro" in db.atualizar_midia(1, 1, "   ", "x")
        # nome vazio nem chega a consultar o banco
        assert not chamadas

        db._conectar = lambda: _Conn(True)
        r = db.atualizar_midia(1, 1, "promo", "x")
        assert "já existe outro arquivo" in r.get("erro", ""), r
        assert not any("UPDATE" in c for c in chamadas), "gravou mesmo com conflito"

        db._conectar = lambda: _Conn(False)
        r = db.atualizar_midia(1, 1, "novo nome", "nova desc")
        assert r == {"nome": "novo nome", "descricao": "nova desc"}, r
    finally:
        db._conectar = original


def teste_sem_tag_a_ia_responde_qualquer_lead():
    """Cliente que não usa a convenção no CRM: a trava sai do caminho.

    Sem isso, todo lead sem a tag ficava mudo — e não havia como desligar,
    porque campo vazio voltava ao padrão."""
    import db
    import worker_agente as w

    cliente = {"id": 1, "tag_ia_ativa": ""}
    contato = {"id": 1, "id_whatsapp": "5511999998888"}

    chamou = []
    orig_cred = db.obter_credenciais_kommo
    orig_lead = db.obter_lead_kommo
    db.obter_credenciais_kommo = lambda cid: chamou.append("cred") or {
        "kommo_domain": "x.kommo.com", "access_token": "t"}
    # lead marcado com OUTRA tag: com trava ligada isso calaria o agente
    db.obter_lead_kommo = lambda cid, tel: {"tags": ["IA ATIVA"]}
    try:
        assert w._lead_permite_ia(cliente, contato) is True
        # nem chega a consultar credencial: não há o que checar no Kommo
        assert not chamou, chamou

        # e provisionar não mexe em lead nenhum
        w._provisionar_tag_ia_ativa(cliente, contato)
        assert not chamou, chamou
    finally:
        db.obter_credenciais_kommo = orig_cred
        db.obter_lead_kommo = orig_lead


def teste_funil_restringe_onde_o_agente_atua():
    """Lead com a tag certa mas em OUTRO funil não é respondido.

    A conta da performace tem 17 funis e um só é da campanha — sem o filtro,
    lead de teste e de e-mail marketing seria atendido igual."""
    import db
    import worker_agente as w

    cliente = {"id": 1, "tag_ia_ativa": "BN-IA", "kommo_funil_id": 12104615}
    contato = {"id": 1, "id_whatsapp": "5511999998888"}

    orig_cred = db.obter_credenciais_kommo
    orig_lead = db.obter_lead_kommo
    db.obter_credenciais_kommo = lambda cid: {"kommo_domain": "x.kommo.com",
                                              "access_token": "t"}
    try:
        # funil certo + tag certa: responde
        db.obter_lead_kommo = lambda cid, tel: {"tags": ["BN-IA"],
                                                "pipeline_id": 12104615}
        assert w._lead_permite_ia(cliente, contato) is True
        # funil errado, mesmo com a tag: cala
        db.obter_lead_kommo = lambda cid, tel: {"tags": ["BN-IA"],
                                                "pipeline_id": 13873340}
        assert w._lead_permite_ia(cliente, contato) is False
        # funil desconhecido (cache antigo): NÃO cala — falta de informação
        # não pode derrubar lead legítimo em silêncio
        db.obter_lead_kommo = lambda cid, tel: {"tags": ["BN-IA"],
                                                "pipeline_id": None}
        assert w._lead_permite_ia(cliente, contato) is True
        # sem funil configurado (0): tudo como antes
        cliente0 = dict(cliente, kommo_funil_id=0)
        db.obter_lead_kommo = lambda cid, tel: {"tags": ["BN-IA"],
                                                "pipeline_id": 13873340}
        assert w._lead_permite_ia(cliente0, contato) is True
    finally:
        db.obter_credenciais_kommo = orig_cred
        db.obter_lead_kommo = orig_lead


def teste_lead_do_funil_sem_tag_e_ativado_na_hora():
    """Lead NO funil da campanha, sem nenhuma tag: ativa e responde.

    Era o buraco do teste de 12/11: o provisionamento só roda pra contato
    novo, então lead de campanha com contato antigo ficava mudo pra sempre."""
    import json as _json
    import db
    import worker_agente as w
    import kommo_cartao as kc

    cliente = {"id": 1, "tag_ia_ativa": "BN-IA", "kommo_funil_id": 12104615}
    contato = {"id": 1, "id_whatsapp": "5511942029143"}

    aplicadas, espelhos, logs = [], [], []
    orig = (db.obter_credenciais_kommo, db.obter_lead_kommo, db.salvar_lead_kommo,
            db.registrar_log, kc.adicionar_tag)
    db.obter_credenciais_kommo = lambda cid: {"kommo_domain": "x", "access_token": "t"}
    db.salvar_lead_kommo = lambda *a, **kw: espelhos.append(a)
    db.registrar_log = lambda cid, tipo, msg: logs.append((tipo, msg))
    kc.adicionar_tag = lambda dom, tok, lid, tag, atuais: (
        aplicadas.append((lid, tag)) or _json.dumps({"tags_agora": [tag]}))
    try:
        # cache: lead do funil, sem tag nenhuma -> ativa e responde
        db.obter_lead_kommo = lambda cid, tel: {"id": 23361465, "tags": [],
                                                "pipeline_id": 12104615}
        assert w._lead_permite_ia(cliente, contato) is True
        assert aplicadas == [("23361465", "BN-IA")], aplicadas
        assert espelhos, "o espelho local não foi atualizado"

        # sem funil configurado: conservador continua calando
        aplicadas.clear()
        cliente0 = dict(cliente, kommo_funil_id=0)
        assert w._lead_permite_ia(cliente0, contato) is False
        assert not aplicadas

        # escrita no Kommo falhou (conta 402): cala e registra, não responde
        kc.adicionar_tag = lambda *a: "erro: Kommo respondeu 402"
        assert w._lead_permite_ia(cliente, contato) is False
        assert any("não deu" in m for _, m in logs), logs
    finally:
        (db.obter_credenciais_kommo, db.obter_lead_kommo, db.salvar_lead_kommo,
         db.registrar_log, kc.adicionar_tag) = orig


def teste_fromme_distingue_disparo_de_intervencao():
    """A mesma mensagem fromMe significa coisas opostas conforme o momento.

    Follow-up (equipe abre a conversa, agente nunca falou): marcar HUMANO
    mataria o atendimento antes de existir — o lead responderia pro vácuo.
    Intervenção (agente já conversava): o atendente entrou por cima, e o
    agente tem que parar sozinho."""
    import db
    import worker_agente as w

    chamadas = []
    originais = {
        "contato": db.obter_ou_criar_contato,
        "status": db.definir_status_contato,
        "evento": db.registrar_evento_atendimento,
        "log": db.registrar_log,
        "cliente": db.obter_cliente,
        "tem_resposta": db.contato_tem_resposta_do_agente,
        "lead": db.obter_lead_kommo,
        "prov": w._provisionar_tag_ia_ativa,
        "dedup": db.registrar_mensagem_processada,
    }
    # a idempotência grava no banco de verdade e tem FK pra clientes — dublar
    # evita que o teste dependa de um cliente id=1 existir
    db.registrar_mensagem_processada = lambda mid, cid: True
    db.obter_ou_criar_contato = lambda cid, tel, nome="": {
        "id": 9, "cliente_id": cid, "id_whatsapp": tel, "status": "IA",
        "criado_agora": False, "kommo_lead_id": 0}
    db.definir_status_contato = lambda *a: chamadas.append(("status", a))
    db.registrar_evento_atendimento = lambda cid, tipo, det=None: chamadas.append(("evento", tipo))
    db.registrar_log = lambda *a: chamadas.append(("log", a[2][:40]))
    db.obter_cliente = lambda cid: {"id": cid, "cliente_nome": "x",
                                    "tag_ia_ativa": "BN-IA", "kommo_funil_id": 0}
    db.obter_lead_kommo = lambda cid, tel: None
    w._provisionar_tag_ia_ativa = lambda cliente, contato: chamadas.append(("provisionar", contato["id"]))
    try:
        # disparo: agente nunca falou -> segue IA, provisiona a tag
        db.contato_tem_resposta_do_agente = lambda cid: False
        r = w.processar({"cliente_id": 1, "id_whatsapp": "5511", "tipo": "humano_respondeu",
                         "mensagem_id": "M1"})
        assert r is None
        assert ("provisionar", 9) in chamadas, chamadas
        assert not any(c[0] == "status" for c in chamadas), "marcou HUMANO num disparo"
        assert ("evento", "disparo_detectado") in chamadas

        # intervenção: agente já falou -> HUMANO, sem provisionar
        chamadas.clear()
        db.contato_tem_resposta_do_agente = lambda cid: True
        r = w.processar({"cliente_id": 1, "id_whatsapp": "5511", "tipo": "humano_respondeu",
                         "mensagem_id": "M2"})
        assert r is None
        assert ("status", (9, "HUMANO")) in chamadas, chamadas
        assert not any(c[0] == "provisionar" for c in chamadas)
        assert ("evento", "humano_respondeu") in chamadas
    finally:
        db.obter_ou_criar_contato = originais["contato"]
        db.definir_status_contato = originais["status"]
        db.registrar_evento_atendimento = originais["evento"]
        db.registrar_log = originais["log"]
        db.obter_cliente = originais["cliente"]
        db.contato_tem_resposta_do_agente = originais["tem_resposta"]
        db.obter_lead_kommo = originais["lead"]
        w._provisionar_tag_ia_ativa = originais["prov"]
        db.registrar_mensagem_processada = originais["dedup"]


def teste_conector_http_substitui_placeholder_e_resto_vira_query_string():
    """GET/DELETE: argumento que casa com {placeholder} na URL é consumido
    dali; o que sobra vira query string, não corpo."""
    import conector_http as ch

    conector = {"url": "https://api.exemplo.com/estoque/{codigo}", "metodo": "GET"}
    url, metodo, cabecalhos, corpo = ch._montar_requisicao(
        conector, {"codigo": "A 1", "loja": "centro"})
    assert url.startswith("https://api.exemplo.com/estoque/A%201?"), url
    assert "loja=centro" in url, url
    assert metodo == "GET"
    assert corpo is None, "GET não pode mandar corpo"


def teste_conector_http_metodo_de_escrita_manda_resto_como_corpo_json():
    """POST/PUT/PATCH: o que não for consumido pela URL vira corpo JSON, com
    Content-Type aplicado sozinho se o cadastro não definiu um."""
    import conector_http as ch

    conector = {"url": "https://api.exemplo.com/pedidos", "metodo": "POST"}
    url, metodo, cabecalhos, corpo = ch._montar_requisicao(
        conector, {"cliente": "Fulano", "valor": 100})
    assert url == "https://api.exemplo.com/pedidos", "sem placeholder, URL não muda"
    assert metodo == "POST"
    assert json.loads(corpo.decode("utf-8")) == {"cliente": "Fulano", "valor": 100}
    assert cabecalhos["Content-Type"] == "application/json"


def teste_conector_http_injeta_token_no_cabecalho_configurado():
    """Token cifrado não é sempre 'Authorization: Bearer' — a Pandapé usada
    neste mesmo projeto, por exemplo, pede X-API-Key cru (ver
    `HTTP Request1`/`pandape.nexusdevhub.com` no workflow 'agente' do
    n8n.nexusdevhub.com). `token_header_nome`/`token_formato` cobrem os dois
    casos sem precisar de código novo por cliente."""
    import conector_http as ch

    conector = {
        "url": "https://api.exemplo.com/x", "metodo": "GET",
        "token": "abc123", "token_header_nome": "X-API-Key", "token_formato": "{token}",
    }
    _, _, cabecalhos, _ = ch._montar_requisicao(conector, {})
    assert cabecalhos["X-API-Key"] == "abc123"
    assert "Authorization" not in cabecalhos

    conector_padrao = {"url": "https://api.exemplo.com/x", "metodo": "GET", "token": "abc123"}
    _, _, cabecalhos2, _ = ch._montar_requisicao(conector_padrao, {})
    assert cabecalhos2["Authorization"] == "Bearer abc123", "padrão sem configurar nada"


def teste_conector_http_sem_token_nao_manda_cabecalho_de_autenticacao():
    import conector_http as ch

    conector = {"url": "https://api.exemplo.com/x", "metodo": "GET"}
    _, _, cabecalhos, _ = ch._montar_requisicao(conector, {})
    assert "Authorization" not in cabecalhos


def teste_conector_http_ferramenta_schema_marca_obrigatorios():
    """`ferramenta_schema` é o que vira `tools=[...]` pra OpenAI — mesmo
    contrato manual de `_ferramenta_kommo` em worker_agente.py, só que os
    parâmetros vêm do cadastro do cliente em vez de fixos no código."""
    import conector_http as ch

    conector = {
        "nome": "consultar_estoque", "descricao": "Consulta o estoque pelo código.",
        "parametros": [
            {"nome": "codigo", "descricao": "Código da peça", "tipo": "string", "obrigatorio": True},
            {"nome": "loja", "descricao": "Filtra por loja", "tipo": "string", "obrigatorio": False},
        ],
    }
    schema = ch.ferramenta_schema(conector)
    assert schema["type"] == "function"
    f = schema["function"]
    assert f["name"] == "consultar_estoque"
    props = f["parameters"]["properties"]
    assert set(props.keys()) == {"codigo", "loja"}
    assert f["parameters"]["required"] == ["codigo"]


def teste_conector_http_chamar_nunca_levanta_excecao():
    """Quem lê o retorno é o modelo, não um humano (mesma garantia do
    `@_legivel` de kommo_cartao.py) — URL que não resolve vira string
    'erro: ...', nunca um traceback subindo até o worker."""
    import conector_http as ch

    resultado = ch.chamar({"url": "http://host-que-nao-existe.invalido/x", "metodo": "GET"},
                           {}, timeout_segundos=3)
    assert isinstance(resultado, str)
    assert resultado.startswith("erro:"), resultado


def teste_processar_responde_pela_instancia_que_recebeu_nao_pela_principal():
    """Mais de um WhatsApp no mesmo agente (28/11/2026): se o cliente tem a
    instância 'principal' cadastrada mas a mensagem chegou por OUTRA (uma
    segunda linha), a resposta tem que sair pela que recebeu — senão o
    paciente que escreveu pra linha de suporte veria a resposta chegar da
    linha comercial."""
    import db
    import worker_agente as w

    originais = {
        "por_instancia": db.obter_cliente_por_instancia,
        "contato": db.obter_ou_criar_contato,
        "salvar": db.salvar_mensagem_agente,
        "lead": db.obter_lead_kommo,
        "permite_ia": w._lead_permite_ia,
        "responder": w._responder,
        "dedup": db.registrar_mensagem_processada,
    }
    db.registrar_mensagem_processada = lambda mid, cid: True
    db.obter_cliente_por_instancia = lambda inst: {
        "id": 1, "agente_ativo": True, "evolution_instancia": "a5-principal",
        "tag_ia_ativa": "IA ATIVA", "kommo_funil_id": 0}
    db.obter_ou_criar_contato = lambda cid, tel, nome="": {
        "id": 9, "cliente_id": cid, "id_whatsapp": tel, "status": "IA", "criado_agora": False}
    db.salvar_mensagem_agente = lambda *a: None
    db.obter_lead_kommo = lambda cid, tel: None
    w._lead_permite_ia = lambda cliente, contato: True
    w._responder = lambda cliente, contato, texto, lead_kommo=None: "resposta de teste"
    try:
        r = w.processar({"instancia": "a5-suporte", "id_whatsapp": "5511999999999",
                         "texto": "oi", "mensagem_id": "M1"})
        assert r["instancia"] == "a5-suporte", (
            "respondeu pela instância errada: " + repr(r["instancia"]))
    finally:
        db.obter_cliente_por_instancia = originais["por_instancia"]
        db.obter_ou_criar_contato = originais["contato"]
        db.salvar_mensagem_agente = originais["salvar"]
        db.obter_lead_kommo = originais["lead"]
        w._lead_permite_ia = originais["permite_ia"]
        w._responder = originais["responder"]
        db.registrar_mensagem_processada = originais["dedup"]


def teste_enviar_arquivo_usa_a_instancia_da_conversa_atual():
    """Mesmo raciocínio do teste acima, mas pra ferramenta `enviar_arquivo`:
    ela lê `cliente['_instancia_atual']` (a instância desta conversa,
    montada em `processar`), não `evolution_instancia` (a principal do
    cadastro) — senão o arquivo sairia pelo número errado quando o cliente
    tem mais de um WhatsApp."""
    import db
    import evolution_client
    import pocketbase_client
    import worker_agente as w

    originais = {
        "midia": db.obter_midia,
        "log": db.registrar_log,
        "url_midia": pocketbase_client.url_midia,
        "enviar": evolution_client.enviar_midia,
    }
    chamadas = []
    db.obter_midia = lambda cid, nome: {
        "nome": "tabela", "pb_record_id": "r1", "pb_filename": "f1",
        "mimetype": "application/pdf", "nome_original": "tabela.pdf"}
    db.registrar_log = lambda *a: None
    pocketbase_client.url_midia = lambda rid, fname: "https://pb.exemplo/arquivo.pdf"
    evolution_client.enviar_midia = lambda instancia, *a: chamadas.append(instancia)
    try:
        cliente = {"id": 1, "evolution_instancia": "a5-principal", "_instancia_atual": "a5-suporte"}
        contato = {"id_whatsapp": "5511999999999"}
        resultado = w._executar("enviar_arquivo", {"nome": "tabela"}, {}, 1,
                                cliente=cliente, contato=contato)
        assert chamadas == ["a5-suporte"], chamadas
        assert resultado.startswith("ok:"), resultado
    finally:
        db.obter_midia = originais["midia"]
        db.registrar_log = originais["log"]
        pocketbase_client.url_midia = originais["url_midia"]
        evolution_client.enviar_midia = originais["enviar"]


def teste_rodadas_esgotadas_fazem_handoff_de_verdade():
    """O fallback das 8 rodadas dizia 'já pedi ajuda de um atendente' SEM
    pedir: nenhum status mudava, ninguém era avisado, e a IA seguia
    respondendo. Agora o esgotamento chama o mesmo caminho da ferramenta
    chamar_humano — status HUMANO + evento — antes de prometer o atendente."""
    import db
    import worker_agente as w

    registrado = []

    class SempreFerramenta:
        """Modelo que nunca conclui: pede ferramenta em toda rodada."""
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    class Chamada:
                        id = "t1"
                        class function:
                            name = "ferramenta_inexistente"
                            arguments = "{}"
                    class Msg:
                        tool_calls = [Chamada()]
                        content = None
                        @staticmethod
                        def model_dump(exclude_none=True):
                            return {"role": "assistant", "content": ""}
                    class Resp:
                        choices = [type("E", (), {"message": Msg()})()]
                    return Resp()

    originais = {
        "hist": db.listar_mensagens_agente, "resumo": db.obter_resumo_conversa,
        "fora": db.mensagens_fora_da_janela, "kommo": db.obter_credenciais_kommo,
        "log": db.registrar_log, "status": db.definir_status_contato,
        "evento": db.registrar_evento_atendimento,
        "metrica": db.registrar_metrica_ferramenta,
        "mcps": w._ferramentas_dos_mcps,
        "http": w._ferramentas_dos_conectores_http,
        "arq": w._ferramenta_enviar_arquivo, "openai": w._cliente_openai,
    }
    db.listar_mensagens_agente = lambda cid, lim: []
    db.obter_resumo_conversa = lambda cid: {"resumo": "", "ate_id": 0}
    db.mensagens_fora_da_janela = lambda *a: []
    db.obter_credenciais_kommo = lambda cid: {}
    db.registrar_log = lambda *a: None
    db.definir_status_contato = lambda cid, st: registrado.append(("status", cid, st))
    db.registrar_evento_atendimento = lambda cid, tipo, d: registrado.append(("evento", tipo))
    db.registrar_metrica_ferramenta = lambda *a, **k: None
    w._ferramentas_dos_mcps = lambda c: ([], {})
    w._ferramentas_dos_conectores_http = lambda c: ([], {})
    w._ferramenta_enviar_arquivo = lambda c: None
    w._cliente_openai = lambda c: SempreFerramenta()
    try:
        resposta = w._responder(
            {"id": 1, "cliente_nome": "X", "prompt_sugerido": "p"},
            {"id": 7}, "oi")
        assert ("status", 7, "HUMANO") in registrado, registrado
        assert ("evento", "handoff_solicitado") in registrado, registrado
        assert "atendente" in resposta
    finally:
        db.listar_mensagens_agente = originais["hist"]
        db.obter_resumo_conversa = originais["resumo"]
        db.mensagens_fora_da_janela = originais["fora"]
        db.obter_credenciais_kommo = originais["kommo"]
        db.registrar_log = originais["log"]
        db.definir_status_contato = originais["status"]
        db.registrar_evento_atendimento = originais["evento"]
        db.registrar_metrica_ferramenta = originais["metrica"]
        w._ferramentas_dos_mcps = originais["mcps"]
        w._ferramentas_dos_conectores_http = originais["http"]
        w._ferramenta_enviar_arquivo = originais["arq"]
        w._cliente_openai = originais["openai"]


def teste_regras_de_kommo_so_entram_no_prompt_de_quem_tem_kommo():
    """04/12/2026: o bloco 'Ao mexer no Kommo' entrava no prompt de TODO
    cliente — pra quem não tem Kommo era ruído (e token pago) em cada
    mensagem. O resto do prompt (anti-injeção, chamar humano) fica."""
    import worker_agente as w

    cliente = {"id": 1, "cliente_nome": "AlbaCar", "prompt_sugerido": "Venda carros."}
    sem = w._system_prompt(cliente, tem_kommo=False)
    com = w._system_prompt(cliente, tem_kommo=True)
    assert "Kommo" not in sem, "cliente sem Kommo não devia ler regra de Kommo"
    assert "Ao mexer no Kommo" in com
    for obrigatorio in ("chamar_humano", "Venda carros."):
        assert obrigatorio in sem and obrigatorio in com


def teste_prompt_fixo_nao_chama_ninguem_de_paciente():
    """O vocabulário fixo falava 'paciente' pra todo nicho — AlbaCar vende
    carro, e isso empurrava o modelo pro enquadramento de clínica. Os blocos
    fixos agora dizem 'cliente'."""
    import worker_agente as w

    cliente = {"id": 1, "cliente_nome": "AlbaCar", "prompt_sugerido": ""}
    textos = (w._system_prompt(cliente, tem_kommo=True), w.AVISO_INJECAO,
              w.INSTRUCAO_FOLLOW_UP)
    for t in textos:
        assert "paciente" not in t.lower(), f"ainda fala 'paciente': {t[:80]}..."


def teste_temperatura_e_descartada_quando_o_modelo_recusa():
    """Modelos de raciocínio (gpt-5*, o*) devolvem 400 pro parâmetro
    temperature. Com o modelo configurável por cliente, isso não pode derrubar
    o atendimento: a chamada repete sem o parâmetro."""
    import worker_agente as w

    chamadas = []

    class FalsaOpenAI:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    chamadas.append(kw)
                    if "temperature" in kw:
                        raise RuntimeError(
                            "Unsupported value: 'temperature' does not support 0.5")
                    return "ok"

    r = w._criar_conversa(FalsaOpenAI(), model="gpt-5-mini",
                          messages=[], temperature=0.5)
    assert r == "ok"
    assert len(chamadas) == 2 and "temperature" not in chamadas[1]
    # erro que NÃO é de temperature sobe normalmente
    class ExplodeSempre:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    raise RuntimeError("rate limit")
    try:
        w._criar_conversa(ExplodeSempre(), model="x", messages=[], temperature=0.5)
        assert False, "devia ter subido o erro"
    except RuntimeError as e:
        assert "rate limit" in str(e)


def teste_modelo_do_atendimento_cai_no_padrao_e_respeita_o_do_cliente():
    """A/B de modelo (04/12/2026): vazio/ausente usa o padrão do atendimento;
    preenchido vale só pro cliente — com espaços aparados, porque o valor vai
    direto no `model=` da OpenAI e ' gpt-5-mini' seria 404."""
    import worker_agente as w

    assert w.modelo_de({}) == w.MODELO_ATENDIMENTO
    assert w.modelo_de({"modelo_agente": ""}) == w.MODELO_ATENDIMENTO
    assert w.modelo_de({"modelo_agente": " gpt-5-mini "}) == "gpt-5-mini"


def teste_resumo_nao_chama_a_openai_sem_acumulo_suficiente():
    """O resumo rolante só paga uma chamada de LLM quando juntou
    RESUMO_MIN_MENSAGENS fora da janela — antes disso devolve o que já
    existia, sem rede."""
    import db
    import worker_agente as w

    originais = (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
                 w._cliente_openai)
    db.obter_resumo_conversa = lambda cid: {"resumo": "já tinha", "ate_id": 5}
    db.mensagens_fora_da_janela = lambda cid, j, a: [
        {"id": 6, "role": "user", "conteudo": "oi"}]
    w._cliente_openai = lambda c: (_ for _ in ()).throw(
        AssertionError("não era pra falar com a OpenAI"))
    try:
        assert w._resumo_da_conversa({"id": 1}, 99) == "já tinha"
    finally:
        (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
         w._cliente_openai) = originais


def teste_resumo_junta_as_antigas_e_marca_ate_onde_cobriu():
    """Com acúmulo suficiente, o resumo novo substitui o antigo e
    `resumo_ate_id` aponta pra última mensagem coberta — é o que impede
    resumir o mesmo trecho duas vezes."""
    import types

    import db
    import worker_agente as w

    antigas = [{"id": i, "role": "user", "conteudo": f"m{i}"}
               for i in range(1, w.RESUMO_MIN_MENSAGENS + 1)]
    salvos = []

    class FalsaOpenAI:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    return types.SimpleNamespace(choices=[types.SimpleNamespace(
                        message=types.SimpleNamespace(content="resumo novo"))])

    originais = (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
                 db.salvar_resumo_conversa, w._cliente_openai)
    db.obter_resumo_conversa = lambda cid: {"resumo": "", "ate_id": 0}
    db.mensagens_fora_da_janela = lambda cid, j, a: antigas
    db.salvar_resumo_conversa = lambda cid, r, ate: salvos.append((cid, r, ate))
    w._cliente_openai = lambda c: FalsaOpenAI()
    try:
        assert w._resumo_da_conversa({"id": 1}, 99) == "resumo novo"
        assert salvos == [(99, "resumo novo", antigas[-1]["id"])]
    finally:
        (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
         db.salvar_resumo_conversa, w._cliente_openai) = originais


def teste_resumo_quebrado_nao_derruba_o_atendimento():
    """OpenAI fora do ar na hora do resumo: loga e segue com o resumo antigo —
    paciente sem resposta por causa de memória extra seria pagar caro por um
    'nice to have'."""
    import db
    import worker_agente as w

    logs = []
    originais = (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
                 db.registrar_log, w._cliente_openai)
    db.obter_resumo_conversa = lambda cid: {"resumo": "antigo", "ate_id": 0}
    db.mensagens_fora_da_janela = lambda cid, j, a: [
        {"id": i, "role": "user", "conteudo": "x"}
        for i in range(1, w.RESUMO_MIN_MENSAGENS + 1)]
    db.registrar_log = lambda *a: logs.append(a)
    w._cliente_openai = lambda c: (_ for _ in ()).throw(RuntimeError("API fora"))
    try:
        assert w._resumo_da_conversa({"id": 7}, 99) == "antigo"
        assert logs and "resumo" in logs[0][2]
    finally:
        (db.obter_resumo_conversa, db.mensagens_fora_da_janela,
         db.registrar_log, w._cliente_openai) = originais


TESTES = [
    teste_conector_http_substitui_placeholder_e_resto_vira_query_string,
    teste_conector_http_metodo_de_escrita_manda_resto_como_corpo_json,
    teste_conector_http_injeta_token_no_cabecalho_configurado,
    teste_conector_http_sem_token_nao_manda_cabecalho_de_autenticacao,
    teste_conector_http_ferramenta_schema_marca_obrigatorios,
    teste_conector_http_chamar_nunca_levanta_excecao,
    teste_processar_responde_pela_instancia_que_recebeu_nao_pela_principal,
    teste_enviar_arquivo_usa_a_instancia_da_conversa_atual,
    teste_fromme_distingue_disparo_de_intervencao,
    teste_lead_do_funil_sem_tag_e_ativado_na_hora,
    teste_funil_restringe_onde_o_agente_atua,
    teste_sem_tag_a_ia_responde_qualquer_lead,
    teste_editar_arquivo_barra_nome_vazio_e_duplicado,
    teste_tag_de_ia_sai_do_cadastro_do_cliente,
    teste_tag_personalizada_decide_se_a_ia_responde,
    teste_mcp_local_tem_o_mesmo_contrato_do_n8n,
    teste_tags_preservam_as_existentes,
    teste_erro_do_kommo_chega_legivel_no_modelo,
    teste_instancia_nasce_ignorando_grupos,
    teste_delay_das_bolhas_e_crescente_pra_manter_a_ordem,
    teste_delay_respeita_piso_teto_e_total,
    teste_delay_de_uma_bolha_so_e_o_tempo_dela,
    teste_ferramenta_de_arquivo_so_aceita_nome_do_catalogo,
    teste_sem_arquivo_cadastrado_a_ferramenta_nem_aparece,
    teste_envio_busca_o_arquivo_pelo_cliente_e_nao_pelos_argumentos,
    teste_tipo_de_midia_mapeia_o_que_o_whatsapp_espera,
    teste_url_do_arquivo_aponta_pra_colecao_do_painel,
    teste_arquivo_grande_demais_e_barrado_antes_de_subir,
    teste_normalizador_classifica_cada_tipo_de_midia,
    teste_grupo_e_status_continuam_descartados_mesmo_com_fromme,
    teste_fromme_de_conversa_individual_vira_humano_respondeu,
    teste_reacao_com_fromme_nao_vira_humano_respondeu,
    teste_worker_ignora_reacao_vinda_de_trilho_antigo,
    teste_imagem_vira_texto_preservando_a_legenda,
    teste_tipo_que_nao_lemos_tem_resposta_pronta,
    teste_converte_param_json_do_kommo_pra_string,
    teste_catalogo_esconde_o_kommo_completo_sempre_ativo,
    teste_listar_ferramentas_usa_cache_e_nao_vaza_apelido_entre_chamadas,
    teste_cache_de_ferramentas_expira_pelo_ttl,
    teste_cache_de_transporte_e_autocurativo,
    teste_medir_grava_sucesso_e_devolve_o_resultado_intacto,
    teste_medir_reconhece_erro_sem_mudar_o_retorno,
    teste_medir_deixa_excecao_subir_e_ainda_assim_grava,
    teste_medir_nao_derruba_se_a_gravacao_falhar,
    teste_trava_barra_patch_na_etapa_errada,
    teste_trava_deixa_renomear_quando_confirmado,
    teste_trava_barra_etapas_que_o_kommo_nao_edita,
    teste_trava_completa_sort_e_omite_cor_legada,
    teste_trava_preserva_cor_valida,
    teste_trava_avisa_que_dica_existente_nao_muda,
    teste_trava_deixa_criar_dica_de_nivel_vazio,
    teste_trava_rejeita_nivel_de_dica_invalido,
    teste_trava_diz_quais_niveis_sobraram,
    teste_criar_funil_completa_campos_obrigatorios,
    teste_criar_funil_aceita_campos_soltos,
    teste_criar_funil_barra_is_main_e_funil_sem_etapa,
    teste_criar_funil_barra_dica_na_criacao,
    teste_reconhece_corpo_de_erro_do_kommo,
    teste_cria_projeto_e_chave_do_cliente,
    teste_nao_deixa_projeto_orfao_se_a_chave_nao_vier,
    teste_erro_da_openai_carrega_o_corpo,
    teste_reset_so_dispara_em_comando_exato,
    teste_kommo_cartao_nao_depende_de_mcp,
    teste_telefone_e_tags_do_lead_busca_contato_vinculado,
    teste_telefone_e_tags_do_lead_sem_contato_devolve_telefone_vazio,
    teste_processar_lead_kommo_novo_provisiona_e_registra_criado,
    teste_processar_lead_kommo_existente_sem_mudanca_nao_registra_nada,
    teste_processar_lead_kommo_tag_mudou_registra_mudou,
    teste_processar_lead_kommo_etapa_mudou_registra_mudou,
    teste_processar_lead_kommo_sem_telefone_nao_registra_nada,
    teste_processar_lead_kommo_sem_contato_na_base_ignora,
    teste_ferramentas_kommo_cartao_do_worker_batem_com_kommo_cartao,
    teste_executar_kommo_cartao_ignora_credencial_do_modelo,
    teste_executar_kommo_cartao_sem_credencial_nao_chama_o_kommo,
    teste_chamar_humano_grava_evento_e_nao_mexe_no_kommo_sem_lead_id,
    teste_chamar_humano_marca_tag_quando_tem_lead_id_e_credencial,
    teste_chamar_humano_falha_na_tag_nao_derruba_o_handoff,
    teste_responder_injeta_lead_id_quando_ja_resolvido,
    teste_responder_sem_lead_kommo_nao_injeta_nada,
    teste_gerar_follow_up_nao_insere_mensagem_de_user_falsa,
    teste_processar_follow_up_respeita_gating_do_kommo,
    teste_processar_follow_up_envia_salva_e_marca,
    teste_processar_follow_up_sem_texto_nao_manda_nada,
    teste_lead_permite_ia_sem_credencial_kommo,
    teste_lead_permite_ia_quando_lead_nao_encontrado,
    teste_lead_permite_ia_em_erro_do_kommo,
    teste_lead_permite_ia_com_tag_responde,
    teste_lead_permite_ia_com_tag_lqia_barra,
    teste_lead_permite_ia_sem_nenhuma_tag_barra,
    teste_lead_permite_ia_usa_cache_local_sem_chamar_o_kommo,
    teste_provisionar_tag_sem_credencial_nao_chama_kommo,
    teste_provisionar_tag_adiciona_quando_lead_sem_nenhuma_tag,
    teste_provisionar_tag_nao_mexe_se_lead_ja_tem_ia_ativa_ou_lqia,
    teste_provisionar_tag_sem_lead_nao_chama_adicionar_tag,
    teste_provisionar_tag_falha_vira_log_sem_levantar_excecao,
    teste_telefones_na_mensagem_extrai_numeros_plausiveis,
    teste_telefones_na_mensagem_sem_numero_devolve_vazio,
    teste_contexto_leads_usa_cache_local_sem_chamar_kommo,
    teste_contexto_leads_cai_pra_busca_ao_vivo_sem_cache,
    teste_contexto_leads_sem_telefone_na_mensagem_devolve_vazio,
    teste_contexto_leads_sem_lead_encontrado_avisa_nao_achou,
    teste_qa_renderiza_o_prompt_sem_quebrar_no_json_de_exemplo,
    teste_qa_aceita_veredito_valido,
    teste_qa_rejeita_severidade_fora_do_enum,
    teste_qa_ignora_conversa_vazia_sem_chamar_a_openai,
    teste_sugestao_melhoria_renderiza_o_prompt_sem_quebrar_no_json_de_exemplo,
    teste_sugestao_melhoria_aceita_resposta_valida,
    teste_sugestao_melhoria_rejeita_resposta_incompleta,
    teste_sugestao_melhoria_ignora_lista_vazia_sem_chamar_a_openai,
    teste_prompt_montado_segue_a_ordem_das_secoes_e_pula_vazias,
    teste_filtrar_secoes_descarta_chave_desconhecida_e_apara,
    teste_sugestao_de_melhoria_em_secoes_preserva_a_estrutura,
    teste_contexto_do_momento_tem_dia_hora_e_nome,
    teste_interruptor_do_cartao_do_lead_so_vale_pro_atendimento,
    teste_url_de_consentimento_do_google_pede_refresh_token,
    teste_troca_de_codigo_sem_refresh_token_e_erro_legivel,
    teste_agenda_conectada_entra_como_mcp_com_token_renovado,
    teste_google_fora_do_ar_nao_cala_o_atendimento,
    teste_rodadas_esgotadas_fazem_handoff_de_verdade,
    teste_regras_de_kommo_so_entram_no_prompt_de_quem_tem_kommo,
    teste_prompt_fixo_nao_chama_ninguem_de_paciente,
    teste_temperatura_e_descartada_quando_o_modelo_recusa,
    teste_modelo_do_atendimento_cai_no_padrao_e_respeita_o_do_cliente,
    teste_resumo_nao_chama_a_openai_sem_acumulo_suficiente,
    teste_resumo_junta_as_antigas_e_marca_ate_onde_cobriu,
    teste_resumo_quebrado_nao_derruba_o_atendimento,
]


if __name__ == "__main__":
    falhas = 0
    for teste in TESTES:
        try:
            teste()
            print(f"OK   {teste.__name__}")
        except Exception as e:
            falhas += 1
            print(f"FAIL {teste.__name__}: {e}")
    print(f"\n{len(TESTES) - falhas}/{len(TESTES)} passaram")
    raise SystemExit(1 if falhas else 0)
