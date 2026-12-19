import json

import pytest

from wago.taxonomia import modelo
from wago.dashboard import taxonomia as tx


@pytest.fixture
def ambiente(tmp_path, monkeypatch):
    monkeypatch.setattr(modelo, "TAXONOMIA", tmp_path)
    monkeypatch.setattr(tx, "_itens_bloqueados_bling", lambda: [])
    monkeypatch.setattr(tx, "_itens_revisao_bling", lambda: [{"id": 1, "status": "revisao"}, {"id": 2, "status": "revisao"}])
    return tmp_path


def test_painel_bling_inclui_falhas_do_diario_e_separa_totais(ambiente, monkeypatch):
    from wago.taxonomia.confirmacoes_bling import confirmar

    (ambiente / "planos").mkdir()
    (ambiente / "aplicacoes").mkdir()
    acoes = [{"seq": i, "acao": "mover_produto", "produto": i + 100, "para": [10]} for i in range(1, 4)]
    plano = {"fases": {"mover": acoes}}
    (ambiente / "planos/plano-bling-teste.json").write_text(json.dumps(plano))
    diario = {"provider": "bling", "tipo": "aplicacao", "plano": "plano-bling-teste.json",
              "status": "concluida_com_falhas", "ok": 1, "falhas": 1, "puladas": 0,
              "acoes": [{"seq": 1, "status": "ok"}, {"seq": 2, "status": "ok"},
                        {"seq": 3, "status": "falha", "erro": "HTTP 0: ReadTimeout"}]}
    (ambiente / "aplicacoes/aplicacao-bling-teste.json").write_text(json.dumps(diario))
    confirmar(101, [10])
    confirmar(102, [10])
    dados = tx.pendentes_bling()
    erro = next(i for i in dados["itens"] if i["id"] == 103)
    assert erro["status"] == "erro"
    assert "ReadTimeout" in erro["motivo_bloqueio"]
    assert dados["total"] == dados["aplicacao"]["restantes"] == 3
    resumo = tx.resumo_plano("bling")["aplicacao"]
    assert resumo["finalizada"] is True
    assert resumo["execucao"] == {"sucessos": 1, "falhas": 1, "pulados": 1}
    assert resumo["acumulado"] == {"aplicados": 2, "restantes": 3, "total": 5}
    (ambiente / "planos/plano-bling-novo.json").write_text(json.dumps(plano))
    novo = tx.resumo_plano("bling")["aplicacao"]
    assert novo["finalizada"] is False
    assert novo["pode_aplicar"] is False
    assert novo["produtos_ja_aplicados"] == 2
    novo_plano = {"fases": {"mover": [acoes[-1]]}}
    (ambiente / "planos/plano-bling-pendencias.json").write_text(json.dumps(novo_plano))
    assert tx.resumo_plano("bling")["aplicacao"]["pode_aplicar"] is True


@pytest.mark.parametrize("recente,para,esperado", [
    (None, ["sensor"], "sensor"),
    ({"categoria_id": None}, ["sensor"], "sensor"),
    ({"categoria_id": "rele", "categoria_nome": "Relés"}, ["sensor"], "rele"),
    (None, [], None),
    (None, ["sensor", "rele"], None),
])
def test_alvo_diario_recuperado_sem_classificacao(ambiente, monkeypatch, recente, para, esperado):
    (ambiente / "planos").mkdir()
    (ambiente / "planos/plano.json").write_text(json.dumps({"fases": {"mover": [
        {"seq": 1, "produto": 123, "para": para, "nome": "Sensor teste", "categoria_nome": "Sensores"}]}}))
    monkeypatch.setattr(tx, "_ultima_aplicacao_bling", lambda: {"plano": "plano.json", "acoes": [
        {"seq": 1, "status": "falha", "erro": "HTTP 400: inválido"}]})
    monkeypatch.setattr(tx, "ultima_classificacao", lambda _: {"resultados": [{"produto_id": 123, **recente}]} if recente else None)
    item = tx._itens_diario_bling()[0]
    assert item["categoria_id_alvo"] == esperado
    if esperado == "sensor":
        assert item["nome"] == "Sensor teste"
        assert item["categoria_sugerida"] == "Sensores"


def test_pendencias_separam_causa_etapa_e_filtros(ambiente, monkeypatch):
    monkeypatch.setattr(tx, "_itens_revisao_bling", lambda: [])
    historicos = ([{"id": i, "status": "ignorado_variacao_invalida", "motivo_bloqueio": "Revisão Manual: Variação"} for i in range(2163)]
                  + [{"id": i, "status": "erro", "motivo_bloqueio": "HTTP 400: inválido"} for i in range(2163, 2388)])
    atuais = [{"id": i, "status": "erro", "motivo_bloqueio": "ErroMarketplace: HTTP 400: inválido"} for i in range(2388, 2778)]
    monkeypatch.setattr(tx, "_itens_bloqueados_bling", lambda: historicos)
    monkeypatch.setattr(tx, "_itens_diario_bling", lambda: atuais)
    dados = tx.pendentes_bling()
    assert dados["total"] == 2778
    grupos = {(r["etapa_pendencia"], r["causa"]): r["total"] for r in dados["pendencias_por_causa"]}
    assert grupos == {("historico", "variacao_invalida"): 2163,
                      ("historico", "dados_produto_validacao"): 225,
                      ("ultima_execucao", "dados_produto_validacao"): 390}
    filtrados = tx.pendentes_bling({"status": "erro", "classificacao": "dados_produto_validacao", "etapa_pendencia": "historico"})
    assert filtrados["total"] == 225
    assert len(tx.bling_ids_por_filtro({"etapa_pendencia": "ultima_execucao"})) == 390
    assert tx._resumo_classificacao({}, {}, "bling")["pendencias_por_causa"] == dados["pendencias_por_causa"]


def test_pendencias_deduplicadas_preservam_erro_atual(ambiente, monkeypatch):
    monkeypatch.setattr(tx, "_itens_revisao_bling", lambda: [])
    monkeypatch.setattr(tx, "_itens_bloqueados_bling", lambda: [{"id": 99, "status": "erro", "motivo_bloqueio": "HTTP 400: antigo"}])
    monkeypatch.setattr(tx, "_itens_diario_bling", lambda: [{"id": 99, "status": "erro", "http_status": 403, "motivo_bloqueio": "sem permissão"}])
    dados = tx.pendentes_bling()
    assert dados["total"] == 1
    erro = next(i for i in dados["itens"] if i["id"] == 99)
    assert erro["etapa_pendencia"] == "ultima_execucao"
    assert erro["classificacao"] == "autenticacao_permissao"


def test_confirmacao_persistente_remove_da_revisao_e_deduplica(ambiente):
    from wago.taxonomia.confirmacoes_bling import confirmar, confirmados

    confirmar(1, [10])
    confirmar(1, [10])
    assert set(confirmados()) == {1}
    assert [i["id"] for i in tx.pendentes_bling()["itens"]] == [2]
    assert tx.bling_ids_por_filtro({}) == [2]


def test_reconciliacao_so_reabre_categoria_divergente(ambiente):
    from wago.taxonomia.confirmacoes_bling import confirmar, confirmados, reconciliar

    confirmar(1, [10])
    confirmar(2, [20])
    reconciliar([{"id": 1, "categorias": [10]}, {"id": 2, "categorias": [30]}])
    assert set(confirmados()) == {1}
    assert [i["id"] for i in tx.pendentes_bling()["itens"]] == [2]


def test_inventario_reabre_produto_que_nao_estava_em_revisao(ambiente, monkeypatch):
    from wago.taxonomia.confirmacoes_bling import confirmar, reconciliar

    monkeypatch.setattr(tx, "_itens_revisao_bling", lambda: [])
    confirmar(99, [10])
    reconciliar([{"id": 99, "nome": "Produto automático", "categorias": []}])
    assert [i["id"] for i in tx.pendentes_bling()["itens"]] == [99]
    reconciliar([{"id": 99, "nome": "Produto automático", "categorias": [10]}])
    assert tx.pendentes_bling()["total"] == 0


def test_contador_produtos_independente_do_filtro(ambiente):
    from wago.taxonomia.confirmacoes_bling import confirmar

    confirmar(1, [10])
    dados = tx.pendentes_bling({"busca": "inexistente"})
    assert dados["aplicacao"] == {"aplicados": 1, "restantes": 1, "total": 2}


def test_sucessos_do_diario_antigo_entram_sem_falhas(ambiente):
    from wago.taxonomia.confirmacoes_bling import confirmados, reconciliar

    (ambiente / "planos").mkdir()
    (ambiente / "aplicacoes").mkdir()
    plano = {"fases": {"mover": [{"seq": 1, "acao": "mover_produto", "produto": 1, "para": [10]}, {"seq": 2, "acao": "mover_produto", "produto": 2, "para": [20]}]}}
    (ambiente / "planos" / "plano.json").write_text(json.dumps(plano))
    diario = {"provider": "bling", "plano": "plano.json", "acoes": [{"seq": 1, "status": "ok"}, {"seq": 2, "status": "falha"}]}
    (ambiente / "aplicacoes" / "aplicacao-bling-teste.json").write_text(json.dumps(diario))
    assert set(confirmados()) == {1}
    reconciliar([{"id": 1, "categorias": []}])
    assert confirmados() == {}
    diario["concluida_em"] = "2026-11-24T20:00:00"
    (ambiente / "aplicacoes" / "aplicacao-bling-teste.json").write_text(json.dumps(diario))
    assert confirmados() == {}


def test_atribuicao_bling_registra_decisao_sem_api(ambiente, monkeypatch):
    """tax-atribuir-bling grava decisoes.json (fluxo do plano), sem chamar a API."""
    from wago.dashboard.service import _acao_tax_atribuir_bling
    from wago.taxonomia.classificador import arq_decisoes, carregar_decisoes
    import wago.marketplaces
    import wago.config
    import wago.taxonomia.classificador as clf

    monkeypatch.setattr(clf, "TAXONOMIA", ambiente)  # decisoes.json em tmp
    monkeypatch.setattr(wago.config, "load_env", lambda: None)
    monkeypatch.chdir(ambiente)
    (ambiente / "data/state").mkdir(parents=True)
    (ambiente / "data/state/bling_mapping.json").write_text(json.dumps({"alvo": 10}))
    # qualquer tentativa de criar provider/API deve quebrar o teste
    monkeypatch.setattr(
        wago.marketplaces, "criar_provider",
        lambda _: (_ for _ in ()).throw(AssertionError("não deveria chamar a API")))

    assert _acao_tax_atribuir_bling({"ids": [1, 2], "id_alvo": "alvo"}, lambda: False) == 2
    decisoes = carregar_decisoes()
    assert decisoes == {"1": "alvo", "2": "alvo"}


def test_atribuicao_bling_rejeita_alvo_sem_mapping(ambiente, monkeypatch):
    from wago.dashboard.service import _acao_tax_atribuir_bling, ErroPainel
    import wago.config
    import wago.taxonomia.classificador as clf

    monkeypatch.setattr(clf, "TAXONOMIA", ambiente)
    monkeypatch.setattr(wago.config, "load_env", lambda: None)
    monkeypatch.chdir(ambiente)
    (ambiente / "data/state").mkdir(parents=True)
    (ambiente / "data/state/bling_mapping.json").write_text(json.dumps({"alvo": 10}))
    with pytest.raises(ErroPainel):
        _acao_tax_atribuir_bling({"ids": [1], "id_alvo": "inexistente"}, lambda: False)


def test_aplicacao_ignora_ausente_snapshot_sem_http(ambiente, monkeypatch):
    from wago.marketplaces.bling_provider import BlingClient, BlingProvider
    from wago.taxonomia.aplicar import aplicar_acoes_universal
    from wago.taxonomia.motor_universal import IDResolver, carregar_diario_agnostico
    from test_bling_provider import Auth, Sessao, Resp, Limiter

    sessao = Sessao([Resp(204)])
    provider = BlingProvider(BlingClient(Auth(), session=sessao, limiter=Limiter()))
    acoes = [{"seq": i, "acao": "mover_produto", "produto": i, "para": [10]} for i in (1, 2)]
    destino = aplicar_acoes_universal(provider, acoes, plano_arquivo="p", snapshot_arquivo="s",
                                      antes_produtos={2: {"categorias": [5]}},
                                      resolver=IDResolver("bling", {"nos": []}, {}, {}),
                                      destino=ambiente / "ausente.json", log=lambda _: None)
    diario = carregar_diario_agnostico(destino)
    assert diario["puladas"] == diario["ok"] == 1
    assert diario["acoes"][0]["produto"] == 1
    assert "snapshot" in diario["acoes"][0]["erro"].lower()
    assert [(c["metodo"], c["url"].rsplit("/", 1)[-1]) for c in sessao.chamadas] == [("PATCH", "2")]


def test_pausa_transitoria_nao_anuncia_cota_diaria(ambiente, monkeypatch):
    from wago.marketplaces.bling_provider import BlingClient, BlingProvider
    from wago.taxonomia.aplicar import aplicar_acoes_universal
    from wago.taxonomia.motor_universal import IDResolver, carregar_diario_agnostico
    from test_bling_provider import Auth, Sessao, Resp, Limiter

    sessao = Sessao([Resp(429, {"error": "rate limit exceeded"}) for _ in range(4)])
    provider = BlingProvider(BlingClient(Auth(), session=sessao, limiter=Limiter()))
    logs = []
    destino = aplicar_acoes_universal(provider, [{"seq": 1, "acao": "mover_produto", "produto": 1, "para": [10]}],
                                      plano_arquivo="p", snapshot_arquivo="s", antes_produtos={1: {"categorias": [5]}},
                                      resolver=IDResolver("bling", {"nos": []}, {}, {}),
                                      destino=ambiente / "pausa.json", log=logs.append)
    diario = carregar_diario_agnostico(destino)
    assert diario["status"] == "pausada" and diario["proxima_seq"] == 1
    assert diario["tipo_limite"] == "transitorio"
    assert "diária atingida" not in " ".join(logs)
    assert "transitório" in diario["motivo_pausa"]
    assert len(sessao.chamadas) == 3


def test_dashboard_preserva_motivo_de_pausa_transitoria(ambiente, monkeypatch):
    from wago.dashboard.service import _acao_tax_aplicar_bling, Pausado

    diario = ambiente / "pausa.json"
    diario.write_text(json.dumps({"status": "pausada", "ok": 12,
                                  "motivo_pausa": "429 transitório persistente; progresso salvo."}), encoding="utf-8")
    monkeypatch.setattr("wago.config.load_env", lambda: None)
    monkeypatch.setattr("wago.taxonomia.aplicar.tax_aplicar_provider", lambda *args, **kwargs: diario)
    with pytest.raises(Pausado) as pausa:
        _acao_tax_aplicar_bling({}, lambda: False)
    assert "429 transitório" in str(pausa.value)
    assert "Cota diária" not in str(pausa.value)
    assert pausa.value.registros == 12


def test_diario_parcial_nao_quebra_contador(ambiente):
    (ambiente / "aplicacoes").mkdir()
    (ambiente / "aplicacoes/aplicacao-bling-parcial.json").write_text('{"provider":')
    assert tx.pendentes_bling()["aplicacao"]["restantes"] == 2


def test_inventario_incompleto_nao_reabre_confirmacoes(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.dashboard.service import ACOES_REAIS
    from wago.taxonomia.confirmacoes_bling import confirmar, confirmados
    from wago.marketplaces.base import ErroRateLimit
    import wago.marketplaces
    import wago.config

    confirmar(1, [10])
    monkeypatch.setattr(wago.config, "load_env", lambda: None)

    def produtos():
        yield {"id": 1, "categorias": []}
        raise ErroRateLimit(429, "limite")

    monkeypatch.setattr(wago.marketplaces, "criar_provider", lambda _: SimpleNamespace(listar_categorias=lambda: [], listar_produtos=produtos))
    with pytest.raises(ErroRateLimit):
        ACOES_REAIS["tax-inventario-bling"]({}, lambda: False)
    assert confirmados() == {1: [10]}
    assert not (ambiente / "normalizados").exists()


def test_inventario_explicito_reconcilia_e_salva_snapshot(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.dashboard.service import ACOES_REAIS
    from wago.taxonomia.confirmacoes_bling import confirmar, confirmados
    import wago.marketplaces
    import wago.config

    confirmar(1, [10])
    monkeypatch.setattr(wago.config, "load_env", lambda: None)
    provider = SimpleNamespace(listar_categorias=lambda: [], listar_produtos=lambda: [{"id": 1, "nome": "Teste", "categorias": []}])
    monkeypatch.setattr(wago.marketplaces, "criar_provider", lambda _: provider)
    assert ACOES_REAIS["tax-inventario-bling"]({}, lambda: False) == 1
    assert confirmados() == {}
    assert len(list((ambiente / "normalizados").glob("snapshot-bling-normalizado-*.json"))) == 1


def test_movimento_usa_apenas_patch_sem_reler_catalogo(ambiente):
    from wago.marketplaces.bling_provider import BlingProvider, BlingClient
    from wago.marketplaces.rate_limit import RateLimiter
    from wago.taxonomia.aplicar import _executar_acao_universal
    from test_bling_provider import Auth, Sessao, Resp

    sessao = Sessao([Resp(204)])
    provider = BlingProvider(BlingClient(Auth(), session=sessao, limiter=RateLimiter(dormir=lambda _: None)))
    resultado = _executar_acao_universal(provider, {"acao": "mover_produto", "produto": 1, "para": [10]}, {1: {"categorias": [5]}})
    assert resultado["depois"]["categorias"] == [10]
    assert [(c["metodo"], c["url"].rsplit("/", 2)[-2:]) for c in sessao.chamadas] == [("PATCH", ["produtos", "1"])]
    assert sessao.chamadas[0]["json"] == {"categoria": {"id": 10}}
    assert resultado["antes"]["categorias"] == [5]


def _aplicar_teste(ambiente, monkeypatch, provider, nome, **kwargs):
    from wago.taxonomia.aplicar import aplicar_acoes_universal

    monkeypatch.setattr(modelo, "carregar_aprovada", lambda: {"nos": []})
    acoes = [{"seq": i, "acao": "mover_produto", "produto": i, "para": [10]} for i in range(1, 5)]
    return aplicar_acoes_universal(provider, acoes, plano_arquivo="plano.json", snapshot_arquivo="snapshot.json",
                                    destino=ambiente / nome, tamanho_lote=2, pausa_lote=30, log=lambda _: None,
                                    antes_produtos={i: {"categorias": [5]} for i in range(1, 5)}, **kwargs)


def test_snapshot_e_aplicacao_ignoram_ausentes_sem_get_individual(ambiente, monkeypatch):
    from wago.marketplaces.bling_provider import BlingClient, BlingProvider
    from wago.taxonomia import aplicar
    from test_bling_provider import Auth, Sessao, Resp, Limiter

    snapshot = ambiente / "bling_snapshot.json"
    snapshot.write_text(json.dumps({"store_id": "bling", "categorias": [],
                                   "produtos": [{"id": 1, "nome": "Um", "categorias": [5]},
                                                {"id": 3, "nome": "Três", "categorias": [5]}]}), encoding="utf-8")
    fases = {fase: [] for fase in aplicar.ORDEM}
    fases["mover"] = [{"seq": i, "acao": "mover_produto", "produto": i, "para": [10]} for i in (1, 2, 3)]
    planos = ambiente / "planos"
    planos.mkdir()
    (planos / "plano-bling-teste.json").write_text(json.dumps({"fases": fases}), encoding="utf-8")
    sessao = Sessao([Resp(200, {"data": [{"id": 1}]}), Resp(204), Resp(204)])
    provider = BlingProvider(BlingClient(Auth(), session=sessao, limiter=Limiter()))
    monkeypatch.setattr("wago.marketplaces.criar_provider", lambda _: provider)
    monkeypatch.setattr(modelo, "carregar_aprovada", lambda: {"nos": []})
    monkeypatch.setattr(aplicar, "TAXONOMIA_SNAPSHOTS", ambiente / "snapshots")
    logs = []
    destino = aplicar.tax_aplicar_provider("bling", snapshot_arquivo=snapshot, log=logs.append)
    diario = json.loads(destino.read_text(encoding="utf-8"))
    antes = json.loads((ambiente / "snapshots" / diario["snapshot_antes"]).read_text(encoding="utf-8"))
    assert diario["ok"] == 2 and diario["puladas"] == 1
    assert antes["ausentes_cache"] == [2]
    assert diario["produtos_nao_encontrados"] == []
    assert [c["url"].rsplit("/", 1)[-1] for c in sessao.chamadas if c["metodo"] == "PATCH"] == ["1", "3"]
    assert len(sessao.chamadas) == 3
    assert any("0 GETs individuais" in linha for linha in logs)


def test_produto_404_no_snapshot_nao_recebe_put_e_lote_continua(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.taxonomia.motor_universal import carregar_diario_agnostico

    chamadas = []

    def atualizar(pid, dados):
        chamadas.append(pid)
        return {"id": pid, "categorias": [10]}

    monkeypatch.setattr("wago.marketplaces.rate_limit.esperar_cancelavel", lambda *a: None)
    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=atualizar)
    destino = _aplicar_teste(ambiente, monkeypatch, provider, "404.json", produtos_ignorados={2})
    diario = carregar_diario_agnostico(destino)
    assert chamadas == [1, 3, 4]
    item = next(a for a in diario["acoes"] if a["seq"] == 2)
    assert item["status"] == "pulada"
    assert "Produto não encontrado no Bling" in item["erro"]
    assert diario["puladas"] == 1


def test_micro_lotes_e_retomadas_sucessivas_nao_repetem_sucessos(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.marketplaces.base import ErroRateLimit
    from wago.taxonomia.motor_universal import carregar_diario_agnostico
    import wago.marketplaces.rate_limit as rate

    chamadas, pausas = [], []
    rodada = [1]

    def atualizar(pid, dados):
        chamadas.append(pid)
        if (rodada[0], pid) in ((1, 2), (2, 3)):
            raise ErroRateLimit(429, "cota")
        return {"id": pid, "categorias": [10]}

    monkeypatch.setattr(rate.time, "sleep", lambda s: pausas.append(s))
    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=atualizar)
    a = _aplicar_teste(ambiente, monkeypatch, provider, "a.json")
    assert chamadas == [1, 2]
    assert carregar_diario_agnostico(a)["status"] == "pausada"
    rodada[0] = 2
    b = _aplicar_teste(ambiente, monkeypatch, provider, "b.json", retomar=a)
    assert chamadas == [1, 2, 2, 3]
    rodada[0] = 3
    c = _aplicar_teste(ambiente, monkeypatch, provider, "c.json", retomar=b)
    dados = carregar_diario_agnostico(c)
    assert chamadas == [1, 2, 2, 3, 3, 4]
    assert dados["status"] == "concluida"
    assert {a["seq"] for a in dados["acoes"] if a["status"] == "ok"} == {1, 2, 3, 4}


def test_cancelar_durante_pausa_salva_checkpoint_e_reiniciar_pula_sucessos(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.taxonomia.motor_universal import carregar_diario_agnostico
    import wago.marketplaces.rate_limit as rate

    chamadas, pausas = [], []
    cancelado = [False]

    def dormir(s):
        pausas.append(s)
        cancelado[0] = True

    def atualizar(pid, dados):
        chamadas.append(pid)
        return {"id": pid, "categorias": [10]}

    monkeypatch.setattr(rate.time, "sleep", dormir)
    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=atualizar)
    a = _aplicar_teste(ambiente, monkeypatch, provider, "a.json", cancelado=lambda: cancelado[0])
    assert carregar_diario_agnostico(a)["status"] == "cancelada"
    assert chamadas == [1, 2]
    assert sum(pausas) <= 0.2
    cancelado[0] = False
    monkeypatch.setattr(rate.time, "sleep", lambda _: None)
    b = _aplicar_teste(ambiente, monkeypatch, provider, "b.json")
    assert chamadas == [1, 2, 3, 4]
    assert carregar_diario_agnostico(b)["status"] == "concluida"


@pytest.mark.parametrize("estado", ["concluida_com_falhas", "pausada", "cancelada"])
def test_relatorio_rede_bling_usa_id_real_e_preserva_diario(ambiente, monkeypatch, estado):
    from types import SimpleNamespace
    from wago.marketplaces.base import ErroMarketplace, ErroRateLimit
    from wago.marketplaces.rate_limit import CanceladoBling
    from wago.taxonomia.motor_universal import carregar_diario_agnostico

    monkeypatch.setattr("wago.marketplaces.rate_limit.esperar_cancelavel", lambda *a: None)

    def atualizar(pid, dados):
        if pid == 2:
            raise ErroMarketplace(0, "falha de rede: ReadTimeout", {
                "tipo": "falha_rede", "excecao": "ReadTimeout", "tentativas": 3})
        if pid == 3:
            raise ErroMarketplace(400, "inválido")
        if pid == 4 and estado == "pausada":
            raise ErroRateLimit(429, "temporário", tipo_limite="transitorio")
        if pid == 4 and estado == "cancelada":
            raise CanceladoBling()
        return {"id": pid, "categorias": [10]}

    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=atualizar)
    destino = _aplicar_teste(ambiente, monkeypatch, provider, "rede.json")
    diario = carregar_diario_agnostico(destino)
    relatorio = destino.parent / diario["falhas_rede_arquivo"]
    dados = json.loads(relatorio.read_text(encoding="utf-8"))
    assert relatorio.name == "falhas-rede-bling.json"
    assert dados["ids"] == [2]
    assert dados["plano"] == "plano.json"
    assert dados["falhas"][0]["produto"] == 2
    assert dados["falhas"][0]["tentativas"] == 3
    assert dados["status"] == estado
    assert diario["ok"] == (2 if estado == "concluida_com_falhas" else 1)
    assert diario["falhas"] == 2
    assert next(a for a in diario["acoes"] if a["seq"] == 2)["produto"] == 2


def test_lote_espera_30s_somente_entre_lotes(ambiente, monkeypatch):
    from types import SimpleNamespace
    import wago.marketplaces.rate_limit as rate

    pausas = []
    monkeypatch.setattr(rate.time, "sleep", lambda s: pausas.append(s))
    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=lambda pid, dados: {"id": pid, "categorias": [10]})
    _aplicar_teste(ambiente, monkeypatch, provider, "a.json")
    assert sum(pausas) == pytest.approx(30)


def test_retomada_revalida_categoria_antes_de_excluir(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.taxonomia.aplicar import aplicar_acoes_universal
    from wago.taxonomia.motor_universal import DiarioAgnostico, carregar_diario_agnostico

    monkeypatch.setattr(modelo, "carregar_aprovada", lambda: {"nos": []})
    acoes = [{"seq": 1, "acao": "verificar_vazia", "categoria": 10}, {"seq": 2, "acao": "excluir", "categoria": 10}]
    diario = DiarioAgnostico(ambiente / "antes.json", {"provider": "bling", "plano": "p.json"})
    diario.registrar({"seq": 1, "acao": "verificar_vazia", "status": "ok"})
    diario.gravar()
    provider = SimpleNamespace(nome="bling", listar_categorias=lambda: [{"id": 10}], listar_produtos=lambda: [{"id": 1, "categorias": [10]}])
    destino = aplicar_acoes_universal(provider, acoes, plano_arquivo="p.json", snapshot_arquivo="s.json", retomar=diario.caminho, destino=ambiente / "depois.json", log=lambda _: None)
    resultado = carregar_diario_agnostico(destino)
    assert resultado["falhas"] == 1
    assert resultado["puladas"] == 1


def test_plano_alterado_nao_herda_checkpoint_por_seq(ambiente, monkeypatch):
    from types import SimpleNamespace
    from wago.taxonomia.aplicar import aplicar_acoes_universal

    monkeypatch.setattr(modelo, "carregar_aprovada", lambda: {"nos": []})
    aplicados = []

    def atualizar(pid, dados):
        aplicados.append((pid, dados["categorias"]))
        return {"id": pid, **dados}

    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=atualizar)
    a = aplicar_acoes_universal(provider, [{"seq": 1, "acao": "mover_produto", "produto": 1, "para": [10]}], plano_arquivo="p.json", snapshot_arquivo="s.json", destino=ambiente / "a.json", antes_produtos={1: {"categorias": []}})
    aplicar_acoes_universal(provider, [{"seq": 1, "acao": "mover_produto", "produto": 1, "para": [20]}], plano_arquivo="p.json", snapshot_arquivo="s.json", destino=ambiente / "b.json", retomar=a, antes_produtos={1: {"categorias": [10]}})
    assert aplicados == [(1, [10]), (1, [20])]


def test_aplicacao_do_plano_confirma_produto(ambiente):
    from types import SimpleNamespace
    from wago.taxonomia.aplicar import _executar_acao_universal
    from wago.taxonomia.confirmacoes_bling import confirmados

    provider = SimpleNamespace(nome="bling", atualizar_produto_parcial=lambda *args: None,
                               listar_produtos=lambda: [{"id": 1, "categorias": [10]}])
    _executar_acao_universal(provider, {"acao": "mover_produto", "produto": 1, "para": [10]}, {})
    assert confirmados() == {1: [10]}
