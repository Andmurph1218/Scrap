import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from wago.marketplaces.bling_provider import BlingClient, BlingProvider
from wago.marketplaces.rate_limit import RateLimiter


@pytest.fixture
def smoke():
    caminho = Path(__file__).resolve().parents[1] / "scripts/smoke_bling.py"
    assert caminho.exists(), "Script de smoke test ainda não implementado"
    spec = importlib.util.spec_from_file_location("smoke_bling", caminho)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def candidatos():
    historicos = [{"id": i, "status": "ignorado_variacao_invalida", "categoria_id_alvo": "sensor"} for i in range(1, 12)]
    atuais = [{"id": i, "status": "erro", "http_status": 400, "categoria_id_alvo": "sensor"} for i in range(20, 31)]
    return atuais, historicos


def test_selecao_limitada_exclui_confirmados_e_deduplica(smoke):
    atuais, historicos = candidatos()
    atuais.append({"id": 1, "status": "erro", "http_status": 403, "categoria_id_alvo": "sensor"})
    itens = smoke.selecionar(atuais, historicos + historicos, {"sensor": 42}, {2}, 5)
    assert len(itens) == 10
    assert len({i["produto_id"] for i in itens}) == 10
    assert {i["produto_id"] for i in itens}.isdisjoint({1, 2})
    assert sum(i["bucket"] == "variacao_invalida" for i in itens) == 5
    assert sum(i["bucket"] == "http_400" for i in itens) == 5
    assert all(i["categoria_id"] == 42 for i in itens)


@pytest.mark.parametrize("quantidade", [0, 4, 11, 100])
def test_quantidade_fora_de_5_a_10_e_recusada(smoke, quantidade):
    with pytest.raises(ValueError):
        smoke.selecionar(*candidatos(), {"sensor": 42}, set(), quantidade)


def test_selecao_insuficiente_nao_autoriza_execucao(smoke):
    with pytest.raises(ValueError):
        smoke.selecionar(*candidatos(), {}, set(), 5)


def test_modo_padrao_nao_cria_provider(smoke, monkeypatch, capsys):
    monkeypatch.setattr(smoke, "preparar", lambda n: smoke.selecionar(*candidatos(), {"sensor": 42}, set(), n))
    factory = Mock(side_effect=AssertionError("Não deve instanciar API"))
    monkeypatch.setattr(smoke, "criar_provider", factory)
    assert smoke.main([]) == 0
    factory.assert_not_called()
    assert "sem chamadas" in capsys.readouterr().out


def provider_fake(respostas):
    agora = [0.0]
    esperas = []

    def dormir(n):
        esperas.append(n)
        agora[0] += n

    limiter = RateLimiter(relogio=lambda: agora[0], dormir=dormir)
    session = Mock()
    session.request.side_effect = respostas
    auth = Mock()
    auth.access_token.return_value = "segredo"
    return BlingProvider(BlingClient(auth, limiter=limiter, session=session)), session, esperas


def resposta(status, corpo):
    r = Mock(status_code=status, headers={"Retry-After": "1"})
    r.json.return_value = corpo
    return r


@pytest.mark.parametrize("status", [403, 429])
def test_para_no_primeiro_403_429_sem_retry_ou_item_seguinte(smoke, status):
    provider, session, _ = provider_fake([resposta(status, {"error": {"access_token": "segredo", "message": "parar"}})])
    itens = smoke.selecionar(*candidatos(), {"sensor": 42}, set(), 5)
    eventos = []
    resultado = smoke.executar(itens, provider, eventos.append)
    assert resultado["interrompido"] == status
    assert session.request.call_count == 1
    assert any(e.get("http_status") == status and "corpo_sanitizado" in e for e in eventos)
    assert "segredo" not in json.dumps(eventos)
    assert not any(c.args[0] == "PUT" for c in session.request.call_args_list)


def test_patch_get_verificacao_e_limiter_ativo(smoke):
    respostas = []
    for _ in range(10):
        respostas.extend([resposta(200, {"data": {"categoria": {"id": 7}}}),
                          resposta(204, {}), resposta(200, {"data": {"categoria": {"id": 42}}})])
    provider, session, esperas = provider_fake(respostas)
    itens = smoke.selecionar(*candidatos(), {"sensor": 42}, set(), 5)
    eventos = []
    resultado = smoke.executar(itens, provider, eventos.append)
    assert resultado["confirmados"] == 10
    assert session.request.call_count == 30
    assert provider.client.limiter.requisicoes_dia == 30
    assert len(esperas) == 29 and all(n >= 0.699 for n in esperas)
    anteriores = [e for e in eventos if e["evento"] == "antes_patch"]
    assert len(anteriores) == 10
    assert all(e["categorias_anteriores"] == [7] and e["categorias_alvo"] == [42] for e in anteriores)
    assert eventos.index(anteriores[0]) < next(n for n, e in enumerate(eventos) if e["evento"] == "request" and e["metodo"] == "PATCH")
    for chamada in session.request.call_args_list[1::3]:
        assert chamada.args[0] == "PATCH"
        assert chamada.kwargs["json"] == {"categoria": {"id": 42}}
    assert "segredo" not in json.dumps(eventos)


def test_sem_alvo_continua_excluido_e_atuais_tem_prioridade(smoke):
    atuais, historicos = candidatos()
    atuais.insert(0, {"id": 999, "status": "erro", "http_status": 400, "categoria_id_alvo": None})
    itens = smoke.selecionar(atuais, historicos, {"sensor": 42}, set(), 5)
    http = [i for i in itens if i["bucket"] == "http_400"]
    assert len(http) == 5
    assert 999 not in {i["produto_id"] for i in itens}
    assert all(i["etapa_pendencia"] == "ultima_execucao" for i in http)


def test_categoria_vazia_e_valida_com_rollback_manual(smoke):
    respostas = []
    for _ in range(10):
        respostas.extend([resposta(200, {"data": {"categorias": []}}), resposta(204, {}),
                          resposta(200, {"data": {"categoria": {"id": 42}}})])
    provider, session, _ = provider_fake(respostas)
    eventos = []
    resultado = smoke.executar(smoke.selecionar(*candidatos(), {"sensor": 42}, set(), 5), provider, eventos.append)
    assert resultado["confirmados"] == 10
    registros = [e for e in eventos if e["evento"] == "antes_patch"]
    assert len(registros) == 10
    assert all(e["categorias_anteriores"] == [] and e["categorias_alvo"] == [42] for e in registros)
    assert all(e["rollback_categoria_vazia"] == "manual; não via PATCH simples" for e in registros)
    assert sum(c.args[0] == "PATCH" for c in session.request.call_args_list) == 10


def test_categoria_anterior_desconhecida_impede_patch(smoke):
    provider, session, _ = provider_fake([resposta(200, {"data": {"id": i}}) for i in range(10)])
    itens = smoke.selecionar(*candidatos(), {"sensor": 42}, set(), 5)
    resultado = smoke.executar(itens, provider, lambda _: None)
    assert resultado["confirmados"] == 0
    assert all(c.args[0] == "GET" for c in session.request.call_args_list)


@pytest.mark.parametrize("categorias", [[], [42, 43]])
def test_bling_rejeita_multiplas_sem_selecionar_primeira(categorias):
    provider, session, _ = provider_fake([])
    from wago.marketplaces.base import ErroMarketplace

    with pytest.raises(ErroMarketplace, match="exige uma categoria"):
        provider.atualizar_produto_parcial(123, {"categorias": categorias})
    session.request.assert_not_called()


def test_triagem_nao_inventa_categoria_anterior_e_separa_code93(smoke):
    itens = [{"id": i, "categoria_id_alvo": "sensor", "etapa_pendencia": "ultima_execucao"} for i in range(1, 6)]
    evidencias = {1: {"produto": {"categorias": [42]}}, 2: {"produto": {"categorias": []}},
                  3: {"produto": {"categorias": [7]}, "code93": True},
                  5: {"produto": {"categorias": [7], "formato": "V", "variacoes": []}}}
    r = smoke.triar_400(itens, {"sensor": 42}, evidencias)
    assert r["grupos"] == {"ja_no_alvo": [1], "candidato_patch": [2],
                            "suspeito_code93": [3, 5], "inconclusivo": [4]}
    assert sum(r["contagens"].values()) == 5


def lote_ids(*ids):
    return [{"produto_id": i, "categoria_id": 42, "bucket": "variacao_invalida"} for i in ids]


def test_lote_confirma_so_get_coerente_e_preserva_outros_ids(smoke):
    provider, session, _ = provider_fake([resposta(200, {"data": {"categoria": {"id": 7}}}),
                                        resposta(200, {}), resposta(200, {"data": {"categoria": {"id": 42}}})])
    confirmacoes = {999: [10]}
    eventos = []
    r = smoke.executar_lote(lote_ids(1), provider, eventos.append, lambda pid, cats: confirmacoes.update({pid: cats}))
    assert r["sucesso"] == 1 and r["outros_erros"] == 0
    assert confirmacoes == {999: [10], 1: [42]}
    antes = next(i for i, e in enumerate(eventos) if e["evento"] == "antes_patch")
    patch = next(i for i, e in enumerate(eventos) if e["evento"] == "request" and e["metodo"] == "PATCH")
    assert antes < patch
    assert session.request.call_count == 3


def test_lote_ja_no_alvo_confirma_sem_patch_com_get_fresco(smoke):
    provider, session, _ = provider_fake([resposta(200, {"data": {"categoria": {"id": 42}}})])
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar)
    assert r["sucesso"] == r["ja_no_alvo"] == 1
    confirmar.assert_called_once_with(1, [42])
    assert session.request.call_count == 1 and session.request.call_args.args[0] == "GET"


@pytest.mark.parametrize("na_leitura", [True, False])
def test_lote_code93_e_separado_sem_confirmacao(smoke, na_leitura):
    defeito = {"data": {"categorias": [7], "formato": "V", "variacoes": []}}
    erro = {"error": {"fields": [{"code": 93, "element": "formato"}]}}
    respostas = [resposta(200, defeito)] if na_leitura else [resposta(200, {"data": {"categorias": [7]}}), resposta(400, erro)]
    provider, session, _ = provider_fake(respostas)
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar)
    assert r["code93"] == 1 and r["defeito_cadastro_manual"] == [1]
    confirmar.assert_not_called()
    if na_leitura:
        assert session.request.call_count == 1


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("fase", [0, 1, 2])
def test_lote_para_em_403_429_sem_retry_ou_proximo_item(smoke, status, fase):
    respostas = [resposta(200, {"data": {"categorias": [7]}}), resposta(200, {}),
                 resposta(200, {"data": {"categorias": [42]}})]
    respostas[fase] = resposta(status, {})
    provider, session, _ = provider_fake(respostas)
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1, 2), provider, lambda _: None, confirmar)
    assert r["interrompido"] == status and session.request.call_count == fase + 1
    confirmar.assert_not_called()


@pytest.mark.parametrize("respostas", [
    [resposta(200, {"data": {"nome": "sem categoria observável"}})],
    [resposta(200, {"data": {"categorias": [7]}}), resposta(200, {}), resposta(200, {"data": {"categorias": [99]}})],
])
def test_lote_nao_confirma_chave_ausente_ou_verificacao_divergente(smoke, respostas):
    provider, _, _ = provider_fake(respostas)
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar)
    assert r["outros_erros"] == 1 and r["sucesso"] == 0
    confirmar.assert_not_called()


def test_lote_rejeita_lote_completo_ou_bucket_400(smoke):
    provider, session, _ = provider_fake([])
    with pytest.raises(ValueError):
        smoke.executar_lote(lote_ids(*range(1, 2164)), provider, lambda _: None, Mock())
    itens = lote_ids(1)
    itens[0]["bucket"] = "http_400"
    with pytest.raises(ValueError):
        smoke.executar_lote(itens, provider, lambda _: None, Mock())
    session.request.assert_not_called()


def test_preparacao_drenagem_nao_instancia_api_ou_confirma(smoke, monkeypatch, tmp_path):
    factory = Mock(side_effect=AssertionError("API não autorizada"))
    monkeypatch.setattr(smoke, "criar_provider", factory)
    monkeypatch.setattr(smoke, "preparar_drenagem", lambda tamanho: {"itens": lote_ids(1), "total_elegiveis": 1})
    monkeypatch.setattr(smoke, "OUT", tmp_path)
    assert smoke.main(["--drenar-variacoes", "--tamanho-lote", "50"]) == 0
    factory.assert_not_called()


def test_formato_v_sem_chave_variacoes_nao_prova_code93(smoke):
    assert not smoke.indicio_code93({"formato": "V"})
    assert smoke.indicio_code93({"formato": "V", "variacoes": []})


@pytest.mark.parametrize("tamanho", [0, 201, 2163])
def test_preparar_lote_recusa_limites_antes_de_ler_dados(smoke, tamanho):
    with pytest.raises(ValueError):
        smoke.preparar_drenagem(tamanho)


def test_preparar_lote_exclui_manual_e_erros_anteriores(smoke, monkeypatch, tmp_path):
    monkeypatch.setattr(smoke, "ROOT", tmp_path)
    monkeypatch.setattr(smoke, "OUT", tmp_path / "out")
    planos = tmp_path / "data/taxonomia/planos"
    planos.mkdir(parents=True)
    (planos / "plano-bling-real.json").write_text(json.dumps({"fases": {"mover": [
        {"produto": 1, "para": [42]}, {"produto": 2, "para": [42]}]}}))
    monkeypatch.setattr(smoke, "_carregar_bling_mapping", lambda: {"sensor": 42})
    monkeypatch.setattr(smoke, "carregar_evidencias", lambda: ("snapshot", {2: {"code93": True}}))
    monkeypatch.setattr(smoke, "pendencias_locais", lambda: [
        {"id": 1, "causa": "variacao_invalida", "categoria_id_alvo": "sensor"},
        {"id": 2, "causa": "variacao_invalida", "categoria_id_alvo": "sensor"},
        {"id": 3, "causa": "dados_produto_validacao", "categoria_id_alvo": "sensor"}])
    r = smoke.preparar_drenagem(50)
    assert [i["produto_id"] for i in r["itens"]] == [1]
    pasta = smoke.OUT / "bling-lotes"
    pasta.mkdir(parents=True)
    (pasta / "lote-teste.json").write_text(json.dumps({"resultados": [{"produto_id": 1, "status": "erro"}]}))
    assert smoke.preparar_drenagem(50)["itens"] == []


def test_evidencia_respeita_tempo_e_sucesso_posterior_ao_code93(smoke, monkeypatch, tmp_path):
    monkeypatch.setattr(smoke, "ROOT", tmp_path)
    monkeypatch.setattr(smoke, "OUT", tmp_path / "out")
    normalizados = tmp_path / "data/taxonomia/normalizados"
    normalizados.mkdir(parents=True)
    (normalizados / "snapshot-bling-normalizado-teste.json").write_text(json.dumps({
        "gerado_em": "2026-12-19T17:35:22", "produtos": [{"id": 1, "categorias": [7]}]}))
    pasta = smoke.OUT / "bling-smoke"
    pasta.mkdir(parents=True)
    base = {"evento": "response", "endpoint": "/produtos/1", "metodo": "PATCH"}
    eventos = [
        {**base, "em": "2026-12-19T18:00:00+00:00", "http_status": 200, "corpo_sanitizado": {}},
        {**base, "em": "2026-12-19T23:00:00+00:00", "http_status": 400, "corpo_sanitizado": {"code": 93}},
        {**base, "em": "2026-12-19T23:01:00+00:00", "http_status": 200, "corpo_sanitizado": {}},
        {**base, "em": "2026-12-19T23:02:00+00:00", "metodo": "GET", "http_status": 200,
         "corpo_sanitizado": {"data": {"categoria": {"id": 42}}}},
    ]
    (pasta / "smoke-teste.jsonl").write_text("\n".join(json.dumps(e) for e in eventos))
    _, evidencia = smoke.carregar_evidencias()
    assert evidencia[1]["produto"]["categoria"] == {"id": 42}
    assert evidencia[1]["code93"] is False


def test_triagem_recusa_executar_antes_de_criar_provider(smoke, monkeypatch):
    factory = Mock(side_effect=AssertionError("API não autorizada"))
    monkeypatch.setattr(smoke, "criar_provider", factory)
    with pytest.raises(SystemExit) as erro:
        smoke.main(["--triagem-400", "--executar"])
    assert erro.value.code == 2
    factory.assert_not_called()


def test_forcar_ids_ignora_so_heuristica_dos_ids_explicitos(smoke):
    dados = {"data": {"categorias": [7], "formato": "V", "variacoes": []}}
    provider, session, _ = provider_fake([resposta(200, dados), resposta(200, {}),
                                        resposta(200, {"data": {"categorias": [42]}}), resposta(200, dados)])
    confirmar = Mock()
    eventos = []
    r = smoke.executar_lote(lote_ids(1, 2), provider, eventos.append, confirmar, forcar_ids=(1,))
    assert r["sucesso"] == 1 and r["code93_preventivo"] == 1 and r["code93_http"] == 0
    assert r["manuais_resolvidos"] == [1] and r["defeito_cadastro_manual"] == [2]
    assert r["resultados"][0]["falso_positivo_heuristica"] is True
    assert r["resultados"][0]["evidencia_get"]["variacoes_quantidade"] == 0
    assert r["resultados"][0]["evidencia_get"]["formato"] == "V"
    confirmar.assert_called_once_with(1, [42])
    assert [c.args[0] for c in session.request.call_args_list] == ["GET", "PATCH", "GET", "GET"]
    antes = next(i for i, e in enumerate(eventos) if e["evento"] == "antes_patch")
    patch = next(i for i, e in enumerate(eventos) if e["evento"] == "request" and e["metodo"] == "PATCH")
    assert antes < patch


def test_forcado_code93_http_real_permanece_manual_sem_confirmar(smoke):
    provider, session, _ = provider_fake([
        resposta(200, {"data": {"categorias": [7], "formato": "V", "variacoes": []}}),
        resposta(400, {"error": {"fields": [{"code": 93, "element": "formato", "msg": "Obrigatório informar as variações do produto"}]}})])
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar, forcar_ids=(1,))
    assert r["code93_http"] == 1 and r["code93_preventivo"] == 0
    assert r["defeito_cadastro_manual"] == [1] and r["manuais_resolvidos"] == []
    item = r["resultados"][0]
    assert item["code93_confirmado"] is True and item["falso_positivo_heuristica"] is False
    assert item["classificacao"] == "dados_produto_validacao"
    confirmar.assert_not_called()
    assert session.request.call_count == 2


@pytest.mark.parametrize("corpo", [{"produto": {"code": 93}}, {"error": {"formato": "V", "variacoes": []}}])
def test_erro_forcado_nao_confunde_heuristica_com_code93_http(smoke, corpo):
    provider, _, _ = provider_fake([resposta(200, {"data": {"categorias": [7]}}), resposta(400, corpo)])
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar, forcar_ids=(1,))
    assert r["code93_http"] == 0 and r["outros_erros"] == 1
    assert r["resultados"][0]["classificacao"] == "dados_produto_validacao"
    confirmar.assert_not_called()


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("fase", [0, 1, 2])
def test_forcado_respeita_parada_dura_inclusive_verificacao(smoke, status, fase):
    respostas = [resposta(200, {"data": {"categorias": [7], "formato": "V", "variacoes": []}}),
                 resposta(200, {}), resposta(200, {"data": {"categorias": [42]}})]
    respostas[fase] = resposta(status, {})
    provider, session, _ = provider_fake(respostas)
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1, 2), provider, lambda _: None, confirmar, forcar_ids=(1, 2))
    assert r["interrompido"] == status and session.request.call_count == fase + 1
    confirmar.assert_not_called()


def test_forcado_ja_no_alvo_nao_envia_patch_nem_declara_falso_positivo(smoke):
    provider, session, _ = provider_fake([resposta(200, {"data": {"categorias": [42], "formato": "V", "variacoes": []}})])
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar, forcar_ids=(1,))
    assert r["ja_no_alvo"] == 1 and r["manuais_resolvidos"] == [1]
    assert r["resultados"][0]["falso_positivo_heuristica"] is None
    assert session.request.call_count == 1
    confirmar.assert_called_once_with(1, [42])


def test_forcado_nao_burla_chave_ausente_ou_escopo_dos_ids(smoke):
    provider, session, _ = provider_fake([resposta(200, {"data": {"formato": "V", "variacoes": []}})])
    confirmar = Mock()
    r = smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar, forcar_ids=(1,))
    assert r["outros_erros"] == 1 and session.request.call_count == 1
    confirmar.assert_not_called()
    with pytest.raises(ValueError):
        smoke.executar_lote(lote_ids(1), provider, lambda _: None, confirmar, forcar_ids=(2,))
    assert session.request.call_count == 1


def test_preparar_forcados_so_aceita_preventivos_pendentes_com_alvo_unico(smoke, monkeypatch, tmp_path):
    monkeypatch.setattr(smoke, "ROOT", tmp_path)
    monkeypatch.setattr(smoke, "OUT", tmp_path / "out")
    planos = tmp_path / "data/taxonomia/planos"
    planos.mkdir(parents=True)
    (planos / "plano-bling-real.json").write_text(json.dumps({"fases": {"mover": [
        {"produto": 1, "para": [42]}, {"produto": 2, "para": [42]}]}}))
    pasta = smoke.OUT / "bling-lotes"
    pasta.mkdir(parents=True)
    (pasta / "lote-teste.json").write_text(json.dumps({"defeito_cadastro_manual": [1, 2], "resultados": [
        {"produto_id": 1, "status": "defeito_cadastro_manual"},
        {"produto_id": 2, "status": "defeito_cadastro_manual", "http_status": 400}]}))
    monkeypatch.setattr(smoke, "_carregar_bling_mapping", lambda: {"sensor": 42})
    monkeypatch.setattr(smoke, "carregar_evidencias", lambda: ("snapshot", {}))
    pendentes = [{"id": i, "causa": "variacao_invalida", "categoria_id_alvo": "sensor"} for i in (1, 2)]
    monkeypatch.setattr(smoke, "pendencias_locais", lambda: pendentes)
    assert [i["produto_id"] for i in smoke.preparar_drenagem(1, forcar_ids=(1,))["itens"]] == [1]
    for ids in ((2,), (3,), tuple(range(1, 9))):
        with pytest.raises(ValueError):
            smoke.preparar_drenagem(len(ids), forcar_ids=ids)
    pendentes.pop(0)
    with pytest.raises(ValueError):
        smoke.preparar_drenagem(1, forcar_ids=(1,))
    assert 1 not in smoke.preparar_drenagem(50)["adiados_revisao"]


def test_forcar_ids_cli_offline_nao_instancia_provider(smoke, monkeypatch, tmp_path):
    factory = Mock(side_effect=AssertionError("Sem API"))
    preparar = Mock(return_value={"itens": lote_ids(1, 2), "total_elegiveis": 2})
    monkeypatch.setattr(smoke, "criar_provider", factory)
    monkeypatch.setattr(smoke, "preparar_drenagem", preparar)
    monkeypatch.setattr(smoke, "OUT", tmp_path)
    assert smoke.main(["--forcar-ids", "1,2"]) == 0
    preparar.assert_called_once_with(2, forcar_ids=(1, 2))
    factory.assert_not_called()


@pytest.mark.parametrize("ids", ["", "1,1", "0", "-1", "1,,2", "1,2,3,4,5,6,7,8"])
def test_forcar_ids_cli_recusa_lista_invalida_sem_api(smoke, ids, monkeypatch):
    factory = Mock(side_effect=AssertionError("Sem API"))
    monkeypatch.setattr(smoke, "criar_provider", factory)
    with pytest.raises(SystemExit) as exc:
        smoke.main(["--forcar-ids", ids])
    assert exc.value.code == 2
    factory.assert_not_called()


def test_limiter_nao_comprime_transporte_com_logging_lento_e_registra_monotonico(smoke):
    respostas = [resposta(200, {"data": {"categorias": [7]}}), resposta(200, {}),
                 resposta(200, {"data": {"categorias": [42]}})]
    provider, session, _ = provider_fake([])
    limiter = provider.client.limiter
    limiter.intervalo = 1.0
    envios, eventos = [], []

    def transporte(*args, **kwargs):
        envios.append(limiter.relogio())
        limiter.dormir(0.2)
        return respostas.pop(0)

    def log(evento):
        eventos.append(evento)
        if evento.get("evento") == "request" and not envios:
            limiter.dormir(0.4)

    session.request.side_effect = transporte
    r = smoke.executar_lote(lote_ids(1), provider, log, Mock())
    assert r["sucesso"] == 1
    assert all(b - a >= limiter.intervalo for a, b in zip(envios, envios[1:])), envios
    tentativas = [e for e in eventos if e["evento"] == "tentativa_http"]
    assert len(tentativas) == 3
    assert all(e["tentativa"] == 1 and e["reserva_duracao_s"] >= 0 for e in tentativas)
    assert all(e["monotonico_envio"] >= e["monotonico_liberacao"] for e in tentativas)
    assert [e["monotonico_envio"] for e in tentativas] == sorted(e["monotonico_envio"] for e in tentativas)
    assert provider.client.observador_http is None


def test_telemetria_conta_cada_tentativa_de_retry_sem_alterar_retry_after(smoke):
    provider, session, esperas = provider_fake([resposta(500, {}), resposta(200, {"data": {"id": 1}})])
    eventos = []
    provider.client.observador_http = eventos.append
    provider.client.requisitar("GET", "/produtos/1")
    assert [e["tentativa"] for e in eventos] == [1, 2]
    assert [e["repeticao"] for e in eventos] == [False, True]
    assert eventos[1]["monotonico_envio"] - eventos[0]["monotonico_envio"] >= 1.0
    assert esperas == [1.0]
    assert session.request.call_count == 2


def test_payloads_e_quantidades_externas_nao_burlam_limite(smoke):
    provider, session, _ = provider_fake([])
    with pytest.raises(ValueError):
        smoke.executar([{"produto_id": 1, "categoria_id": 42}] * 100, provider, lambda _: None)
    session.request.assert_not_called()
