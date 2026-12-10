"""Testes do exportador compartilhado para o modelo de importação do Bling."""

from __future__ import annotations

import pandas as pd

from wago import exporter_bling

NOS = [
    {"id_alvo": "automacao", "nome": "Automação e Controle", "pai": None},
    {"id_alvo": "sensores", "nome": "Sensores", "pai": "automacao"},
    {"id_alvo": "indutivo", "nome": "Sensor Indutivo", "pai": "sensores"},
]


def _exportar(itens, tmp_path, marca="Carlo Gavazzi"):
    resultado = exporter_bling.exportar(
        itens, saida=tmp_path, marca=marca, prefixo="teste",
        taxonomia_nos=NOS)
    return pd.read_csv(resultado["csv"], sep=";", dtype=str,
                       encoding="utf-8-sig").fillna("")


def test_colunas_batem_com_o_modelo(tmp_path):
    df = _exportar([{"codigo": "X1", "titulo": "Produto X1"}], tmp_path)
    assert list(df.columns) == exporter_bling.COLUNAS
    assert len(df.columns) == 59


def test_preco_calculado_com_margem_155(tmp_path):
    df = _exportar([{"codigo": "X1", "titulo": "Produto X1", "custo": 100.0}],
                   tmp_path)
    assert float(df.loc[0, "Preço"]) == 155.0
    assert float(df.loc[0, "Preço de custo"]) == 100.0


def test_valores_monetarios_com_duas_casas(tmp_path):
    df = _exportar([{"codigo": "AMPF-MB1", "titulo": "Suporte AMPF-MB1",
                     "custo": 20.02962962962963, "ipi_aliquota": 0.0975}],
                   tmp_path)
    assert float(df.loc[0, "Preço de custo"]) == 20.03
    assert float(df.loc[0, "Preço de compra"]) == 20.03
    assert float(df.loc[0, "Preço"]) == 31.05
    assert float(df.loc[0, "Valor IPI fixo"]) == 1.95


def test_preco_de_venda_informado_prevalece(tmp_path):
    item = exporter_bling.de_wago(
        {"SKU": "855-8001", "Nome": "Derivador 855-8001 Wago", "Custo": "1074.65",
         "Preço": "1965.72", "IPI": "104.78", "NCM": "8536.69.90",
         "Estoque": "2", "Categorias": "Energy Measurement Technology"})
    df = _exportar([item], tmp_path, marca="Wago")
    assert float(df.loc[0, "Preço"]) == 1965.72
    assert float(df.loc[0, "Valor IPI fixo"]) == 104.78
    assert df.loc[0, "NCM"] == "8536.69.90"
    assert df.loc[0, "Marca"] == "Wago"


def test_categoria_caminho_com_separador_duplo(tmp_path):
    por_id = exporter_bling._por_id(NOS)
    assert exporter_bling.caminho_categoria("indutivo", por_id) == (
        "Automação e Controle>>Sensores>>Sensor Indutivo")
    df = _exportar([{"codigo": "X1", "titulo": "Sensor X1",
                     "categoria_ref": "indutivo"}], tmp_path)
    assert df.loc[0, "Categoria do produto"] == (
        "Automação e Controle>>Sensores>>Sensor Indutivo")


def test_categoria_resolvida_por_nome(tmp_path):
    df = _exportar([{"codigo": "X1", "titulo": "Sensor X1",
                     "categoria_ref": "Sensor Indutivo"}], tmp_path)
    assert df.loc[0, "Categoria do produto"] == (
        "Automação e Controle>>Sensores>>Sensor Indutivo")


def test_gavazzi_titulo_com_marca_e_codigo(tmp_path):
    item = exporter_bling.de_gavazzi(
        {"codigo": "AMPF-MB1", "preco": 20.03, "ncm": "8536.50.90",
         "ipi": 0.0975,
         "titulo_pt": "Suporte de fixação para sensores MPFT/R de diâmetro 12",
         "descricao_pt": "Suporte de fixação", "imagens": ["https://img/1.jpg"]})
    df = _exportar([item], tmp_path)
    row = df.loc[0]
    assert row["Código"] == "AMPF-MB1"
    assert row["Descrição"].endswith("Carlo Gavazzi AMPF-MB1")
    assert row["Marca"] == "Carlo Gavazzi"
    assert row["Unidade"] == "UN"
    assert row["Situação"] == "Ativo"
    assert row["NCM"] == "8536.50.90"
    assert float(row["Preço"]) == round(20.03 * 1.55, 2)
    assert float(row["Valor IPI fixo"]) == round(20.03 * 0.0975, 2)
    assert row["URL Imagens Externas"] == "https://img/1.jpg"


def test_descricao_curta_limitada(tmp_path):
    item = exporter_bling.de_gavazzi(
        {"codigo": "EM210X",
         "titulo_pt": "Gerenciamento de Energia Analisador de Energia Tipo EM210 "
                      "com descrição adicional longa"})
    df = _exportar([item], tmp_path)
    assert len(df.loc[0, "Descrição Curta"]) <= 80
    assert len(df.loc[0, "Descrição"]) > 80
