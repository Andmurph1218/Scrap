import json

import pytest

from wago.taxonomia import modelo


def snapshots(tmp_path):
    nuvemshop = tmp_path / "snapshot-nuvemshop.json"
    bling = tmp_path / "snapshot-bling.json"
    nuvemshop.write_text(json.dumps({"store_id": "123", "produtos": [{"id": 1}, {"id": 3}]}), encoding="utf-8")
    bling.write_text(json.dumps({"store_id": "bling", "produtos": [{"id": 2}, {"id": 3}]}), encoding="utf-8")
    return nuvemshop, bling


@pytest.mark.parametrize("legado", [[1, 2, 3, 4], {"1": {"motivo": "manual", "em": "ontem"}, "2": {}, "3": {}, "4": {"motivo": "original"}}])
def test_migracao_preserva_decisoes_e_isola_ambiguas_orfas(tmp_path, legado):
    from wago.taxonomia.arquivamentos import migrar, carregar

    caminho = tmp_path / "arquivar.json"
    original = json.dumps(legado).encode("utf-8")
    caminho.write_bytes(original)
    nuvemshop, bling = snapshots(tmp_path)
    analise = migrar(caminho, nuvemshop, bling)
    assert analise["resumo"] == {"nuvemshop": 1, "bling": 1, "orfas": 1, "ambiguas": 1}
    assert caminho.read_bytes() == original
    assert not list(tmp_path.glob("arquivar.backup-*.json"))
    resultado = migrar(caminho, nuvemshop, bling, aplicar=True)
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    assert dados["nuvemshop"] == [1]
    assert dados["bling"] == [2]
    assert "orfas" not in dados
    orfas = json.loads((tmp_path / "arquivar_orfaos.json").read_text(encoding="utf-8"))
    assert orfas["3"]["motivo"] == "ID presente nos dois providers"
    assert orfas["4"]["motivo"] == "ID ausente nos snapshots locais"
    assert orfas["4"]["status"] == "decisao_orfa"
    assert orfas["4"]["decisao_original"] == (legado["4"] if isinstance(legado, dict) else {})
    assert carregar("nuvemshop", caminho)["1"] == (legado["1"] if isinstance(legado, dict) else {})
    assert carregar("bling", caminho) == {"2": {}}
    from pathlib import Path
    assert Path(resultado["backup"]).read_bytes() == original
    migrar(caminho, nuvemshop, bling, aplicar=True)
    assert len(list(tmp_path.glob("arquivar.backup-*.json"))) == 1


def test_legado_nao_pode_ser_usado_sem_migracao(tmp_path):
    from wago.taxonomia.arquivamentos import carregar, salvar

    caminho = tmp_path / "arquivar.json"
    caminho.write_text('{"1": {"motivo": "manual"}}', encoding="utf-8")
    with pytest.raises(ValueError, match="migra"):
        carregar("bling", caminho)
    with pytest.raises(ValueError, match="migra"):
        salvar("nuvemshop", {}, caminho)
    assert json.loads(caminho.read_text(encoding="utf-8")) == {"1": {"motivo": "manual"}}


def test_salvar_provider_preserva_outro_provider_e_orfas(tmp_path):
    from wago.taxonomia.arquivamentos import carregar, salvar

    caminho = tmp_path / "arquivar.json"
    caminho.write_text(json.dumps({"nuvemshop": [1], "bling": [1, 2], "orfas": {"9": {"decisao_original": {}}}}), encoding="utf-8")
    salvar("nuvemshop", {"5": {"motivo": "manual"}}, caminho)
    assert carregar("nuvemshop", caminho) == {"5": {"motivo": "manual"}}
    assert set(carregar("bling", caminho)) == {"1", "2"}
    assert "9" in json.loads(caminho.read_text(encoding="utf-8"))["orfas"]


def test_migracao_recusa_snapshot_provider_errado(tmp_path):
    from wago.taxonomia.arquivamentos import migrar

    caminho = tmp_path / "arquivar.json"
    caminho.write_text('[1,2]', encoding="utf-8")
    nuvemshop, bling = snapshots(tmp_path)
    with pytest.raises(ValueError):
        migrar(caminho, bling, nuvemshop, aplicar=True)
    assert caminho.read_text(encoding="utf-8") == '[1,2]'


def test_planos_segregados_filtram_ausentes_e_relatorios(tmp_path, monkeypatch):
    from wago.taxonomia import plano
    from wago.taxonomia.arquivamentos import salvar

    monkeypatch.setattr(modelo, "TAXONOMIA", tmp_path)
    monkeypatch.setattr("wago.config.TAXONOMIA", tmp_path)
    monkeypatch.setattr("wago.config.STATE", tmp_path)
    monkeypatch.setattr(modelo, "exigir_taxonomia_aprovada", lambda: {"versao": 1, "nos": []})
    nuvemshop, bling = snapshots(tmp_path)
    nuvemshop.write_text(json.dumps({"store_id": "123", "categorias": [], "produtos": [{"id": 1, "nome": "Um", "publicado": True}]}), encoding="utf-8")
    bling.write_text(json.dumps({"store_id": "bling", "categorias": [], "produtos": [{"id": 2, "nome": "Dois"}]}), encoding="utf-8")
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "normalizados").mkdir()
    (tmp_path / "snapshots" / "snapshot-20260101.json").write_bytes(nuvemshop.read_bytes())
    (tmp_path / "normalizados" / "snapshot-bling-normalizado-20260101.json").write_bytes(bling.read_bytes())
    monkeypatch.setattr("wago.taxonomia.inventario.TAXONOMIA_SNAPSHOTS", tmp_path / "snapshots")
    (tmp_path / "classificacao-20260101.json").write_text(json.dumps({"taxonomia_versao": 1, "resultados": []}), encoding="utf-8")
    (tmp_path / "classificacao-bling-20260102.json").write_text(json.dumps({"taxonomia_versao": 999, "resultados": []}), encoding="utf-8")
    salvar("nuvemshop", {"1": {}, "998": {}})
    salvar("bling", {"2": {}, "999": {}})
    logs = []
    for provider, gerar, esperado, ausente in [("bling", plano.executar_plano_dry_run_bling, 2, 999),
                                              ("nuvemshop", plano.executar_plano_dry_run, 1, 998)]:
        saida = gerar(log=logs.append)
        dados = json.loads(saida["json"].read_text(encoding="utf-8"))
        assert [a["produto"] for a in dados["fases"]["arquivar"]] == [esperado]
        assert dados["provider"] == provider
        assert dados["arquivamentos_ignorados"]["ids_ignorados"] == [ausente]
        assert dados["resumo"]["arquivamentos_ignorados"] == 1
        assert "1 IDs de arquivamento ignorados" in saida["md"].read_text(encoding="utf-8")
    assert any("1 IDs de arquivamento ignorados" in linha for linha in logs)
    assert "Plano Bling: 1 arquivamentos aplicáveis, 2 ignorados (IDs da Nuvemshop), 0 órfãos." in logs
    assert "Plano Nuvemshop: 1 arquivamentos aplicáveis, 2 ignorados (IDs do Bling), 0 órfãos." in logs


def test_migracao_ja_segregada_externaliza_orfas_sem_perder_dados(tmp_path):
    from wago.taxonomia.arquivamentos import migrar

    caminho = tmp_path / "arquivar.json"
    caminho.write_text(json.dumps({"nuvemshop": [1], "bling": [2], "orfas": {"9": {"decisao_original": {"motivo": "manual"}}}}), encoding="utf-8")
    nuvemshop, bling = snapshots(tmp_path)
    migrar(caminho, nuvemshop, bling)
    assert not (tmp_path / "arquivar_orfaos.json").exists()
    migrar(caminho, nuvemshop, bling, aplicar=True)
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    orfas = json.loads((tmp_path / "arquivar_orfaos.json").read_text(encoding="utf-8"))
    assert dados["nuvemshop"] == [1] and dados["bling"] == [2]
    assert "orfas" not in dados
    assert orfas["9"]["decisao_original"] == {"motivo": "manual"}
    migrar(caminho, nuvemshop, bling, aplicar=True)
    assert json.loads((tmp_path / "arquivar_orfaos.json").read_text(encoding="utf-8")) == orfas


def test_aplicacao_bling_nao_escolhe_plano_nuvemshop_mais_novo(tmp_path, monkeypatch):
    import os
    from wago.taxonomia import aplicar

    monkeypatch.setattr(modelo, "TAXONOMIA", tmp_path)
    planos = tmp_path / "planos"
    planos.mkdir()
    for provider, pid, nome, mtime in [("bling", 2, "plano-bling-1.json", 1), ("nuvemshop", 1, "plano-2.json", 2)]:
        fases = {fase: [] for fase in aplicar.ORDEM}
        fases["mover"] = [{"acao": "mover_produto", "produto": pid, "seq": 1}]
        caminho = planos / nome
        caminho.write_text(json.dumps({"provider": provider, "fases": fases}), encoding="utf-8")
        os.utime(caminho, (mtime, mtime))

    def snapshot(provider, ids, **kwargs):
        assert ids == [2]
        return {"requisicoes_api_estimadas": 1, "requisicoes_api_maximas": 6, "ausentes_cache": [],
                "fonte_snapshot": "cache.json", "snapshot_gerado_em": "hoje", "produtos": [], "categorias": []}

    monkeypatch.setattr(aplicar, "gerar_snapshot_parcial", snapshot)
    aplicar.tax_aplicar_provider("bling", dry_run=True, log=lambda _: None)


def test_dashboard_e_classificador_preservam_decisoes_do_outro_provider(tmp_path, monkeypatch):
    from wago.dashboard import taxonomia as tx
    from wago.taxonomia import classificador as cl
    from wago.taxonomia.arquivamentos import carregar, salvar

    monkeypatch.setattr(modelo, "TAXONOMIA", tmp_path)
    monkeypatch.setattr(cl, "TAXONOMIA", tmp_path)
    monkeypatch.setattr(tx, "ultima_classificacao", lambda provider="nuvemshop": {"resultados": []})
    salvar("bling", {"1": {"motivo": "falta_informacao"}})
    tx.acao_arquivar({"ids": [1], "provider": "nuvemshop"}, log=lambda _: None)
    assert carregar("bling")["1"]["motivo"] == "falta_informacao"
    assert cl.ids_falta_informacao("nuvemshop") == set()
    assert cl.ids_falta_informacao("bling") == {"1"}
    cl.sincronizar_arquivar([{"produto_id": 2, "fora_do_ramo": True}])
    assert set(carregar("nuvemshop")) == {"1", "2"}
    assert carregar("bling")["1"]["motivo"] == "falta_informacao"
    tx.acao_arquivar({"ids": [1], "provider": "nuvemshop", "marcar": False}, log=lambda _: None)
    assert "1" not in carregar("nuvemshop")
    assert "1" in carregar("bling")


def test_plano_bling_go_live_so_inclui_revisados_presentes(tmp_path, monkeypatch):
    from wago.taxonomia import plano

    monkeypatch.setattr("wago.taxonomia.classificador.TAXONOMIA", tmp_path)

    monkeypatch.setattr(modelo, "TAXONOMIA", tmp_path)
    monkeypatch.setattr("wago.config.TAXONOMIA", tmp_path)
    monkeypatch.setattr("wago.config.STATE", tmp_path)
    monkeypatch.setattr(modelo, "exigir_taxonomia_aprovada", lambda: {"versao": 1, "nos": [{"id_alvo": "reles", "nome": "Relés"}]})
    (tmp_path / "normalizados").mkdir()
    (tmp_path / "normalizados" / "snapshot-bling-normalizado-teste.json").write_text(json.dumps({"store_id": "bling", "categorias": [{"id": 7}], "produtos": [{"id": i} for i in (2, 3, 4)]}), encoding="utf-8")
    (tmp_path / "bling_mapping.json").write_text('{"reles":7}', encoding="utf-8")
    (tmp_path / "decisoes.json").write_text('{"4":"reles"}', encoding="utf-8")
    resultados = [{"produto_id": i, "categoria_id": "reles", "status": "categorizado_auto" if i in (2, 5) else "revisao", "confianca": 0.9 if i in (2, 5) else 0.5} for i in (2, 3, 4, 5)]
    (tmp_path / "classificacao-bling-teste.json").write_text(json.dumps({"resultados": resultados, "snapshot": "snapshot-bling-normalizado-teste.json"}), encoding="utf-8")
    saida = plano.executar_plano_dry_run_bling(log=lambda _: None)
    dados = json.loads(saida["json"].read_text(encoding="utf-8"))
    assert [a["produto"] for a in dados["fases"]["mover"]] == [2, 4]
    assert dados["resumo"]["chamadas_api_estimadas"] == 3
    assert dados["revisao"]["concluida"] is True
    assert dados["revisao"]["pendentes_fora_plano"] == 1
    assert dados["revisao"]["produtos_ausentes"] == [5]
    assert dados["classificacao"] == "classificacao-bling-teste.json"
    (tmp_path / "lotes").mkdir()
    (tmp_path / "lotes" / "lote-1.json").write_text(json.dumps({"produtos": {"erro": [{"produto": 2}]}}), encoding="utf-8")
    saida = plano.executar_plano_dry_run_bling(log=lambda _: None)
    dados = json.loads(saida["json"].read_text(encoding="utf-8"))
    assert [a["produto"] for a in dados["fases"]["mover"]] == [4]
    assert dados["revisao"]["bloqueados_fora_plano"] == [2]
    from wago.dashboard.taxonomia import resumo_plano
    assert resumo_plano("bling")["revisao"]["concluida"] is True
    monkeypatch.setattr("wago.taxonomia.classificador._ultimo_snapshot_bling", lambda: tmp_path / "outro.json")
    assert resumo_plano("bling")["revisao"]["concluida"] is False


def test_filtro_ignora_ids_ausentes_e_preserva_decisao(tmp_path):
    from wago.taxonomia.arquivamentos import salvar, filtrar_para_plano, carregar

    caminho = tmp_path / "arquivar.json"
    salvar("bling", {"2": {"motivo": "manual"}, "999": {}}, caminho)
    salvar("nuvemshop", {"1": {}}, caminho)
    validos, relatorio = filtrar_para_plano("bling", {2}, caminho)
    assert set(validos) == {"2"}
    assert relatorio["ids_ignorados"] == [999]
    assert relatorio["total"] == 1
    assert "1 IDs de arquivamento ignorados" in relatorio["mensagem"]
    assert set(carregar("bling", caminho)) == {"2", "999"}
