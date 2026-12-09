"""Testes dos exportadores Gavazzi → Nuvemshop CSV + Anunciar-ML.xlsx."""

from __future__ import annotations

import json
import zipfile

import pandas as pd
import pytest
from openpyxl import load_workbook

from wago.gavazzi import exporter_ml, exporter_nuvemshop

PRODUTOS = [
    {
        "codigo": "CA18CBF08BPA2IO",
        "titulo_pt": "Sensor Capacitivo CA18CBF08BPA2IO",
        "descricao_pt": "Sensor de proximidade capacitivo, embutível, IP67",
        "especificacoes": {"Rated operating distance": "8 mm"},
        "specs_pt": {"Rated operating distance": "Distância nominal de operação"},
        "imagens": ["https://www.gavazziautomation.com/img1.png",
                    "https://www.gavazziautomation.com/img2.png"],
        "preco": 123.45,
        "url": "https://www.gavazziautomation.com/en-br/product/CA18CBF08BPA2IO",
    },
    {
        "codigo": "RM1D060D10",
        "titulo_pt": "Relé de estado sólido RM1D060D10",
        "descricao_pt": "SSR de 1 polo, comutação CC",
        "especificacoes": {},
        "specs_pt": {},
        "imagens": [],
        "preco": 89.90,
        "url": "",
    },
]


def test_nuvemshop_colunas_do_template(tmp_path):
    out = exporter_nuvemshop.exportar(PRODUTOS, saida=tmp_path)
    df = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").fillna("")
    esperado = pd.read_csv(
        exporter_nuvemshop.TEMPLATE, sep=";", dtype=str,
        encoding="utf-8-sig", nrows=0).columns.tolist()
    assert df.columns.tolist() == esperado


def test_nuvemshop_linha_preenchida(tmp_path):
    out = exporter_nuvemshop.exportar(PRODUTOS[:1], saida=tmp_path)
    df = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").fillna("")
    row = df.iloc[0]
    assert row["SKU"] == "CA18CBF08BPA2IO"
    # Nome padronizado: descritivo + marca + código no final
    assert row["Nome"] == "Sensor Capacitivo Carlo Gavazzi CA18CBF08BPA2IO"
    assert "ca18cbf08bpa2io" in row["Identificador URL"]
    assert row["Marca"] == "Carlo Gavazzi"
    assert row["Descrição"].startswith("Sensor de proximidade capacitivo")
    assert "Distância nominal de operação: 8 mm" in row["Descrição"]
    # Custo = planilha; Preço = custo * 1.55
    assert float(row["Custo"].replace(",", ".")) == pytest.approx(123.45)
    assert float(row["Preço"].replace(",", ".")) == pytest.approx(round(123.45 * 1.55, 2))
    assert row["MPN (Cód. Exclusivo Modelo Fabricante)"] == "CA18CBF08BPA2IO"


@pytest.mark.parametrize("tags_originais", [None, "", "Sensor, Fotoelétrico",
    "Sensor, sensor, carlo gavazzi, CA18CBF08BPA2IO, ca18cbf08bpa2io, , Gavazzi"])
def test_nuvemshop_tags_preservam_palavras_chave_sem_duplicatas(tmp_path, tags_originais):
    produto = {**PRODUTOS[0], "tags": tags_originais}
    out = exporter_nuvemshop.exportar([produto], saida=tmp_path)
    row = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").iloc[0]
    tags = [tag.strip() for tag in row["Tags"].split(",")]
    normalizadas = [tag.casefold() for tag in tags]
    assert "carlo gavazzi" in normalizadas
    assert produto["codigo"].casefold() in normalizadas
    assert "gavazzi" in normalizadas
    assert "automação industrial" in normalizadas
    assert len(normalizadas) == len(set(normalizadas))
    assert all(tags)
    for tag in (tags_originais or "").split(","):
        if tag.strip():
            assert tag.strip().casefold() in normalizadas


def test_nuvemshop_xlsx_legivel(tmp_path):
    out = exporter_nuvemshop.exportar(PRODUTOS[:1], saida=tmp_path)
    assert out["xlsx"].exists() and out["xlsx"].suffix == ".xlsx"
    wb = load_workbook(out["xlsx"])
    try:
        ws = wb.active
        headers = [c.value for c in ws[1]]
        col_desc = headers.index("Descrição") + 1
        assert ws.cell(2, col_desc).alignment.wrap_text is True
        assert ws.column_dimensions["A"].width <= 82
        assert ws.cell(2, headers.index("Nome") + 1).value == "Sensor Capacitivo Carlo Gavazzi CA18CBF08BPA2IO"
    finally:
        wb.close()


def test_nuvemshop_imagens_json(tmp_path):
    out = exporter_nuvemshop.exportar(PRODUTOS, saida=tmp_path)
    imagens = json.loads(out["imagens"].read_text(encoding="utf-8"))
    assert imagens["CA18CBF08BPA2IO"] == PRODUTOS[0]["imagens"]
    assert imagens["RM1D060D10"] == []


def test_ml_preenche_template(tmp_path):
    out = exporter_ml.exportar(PRODUTOS, saida=tmp_path)
    assert out["xlsx"].exists()
    wb = load_workbook(out["xlsx"], read_only=True)
    try:
        achou = False
        for aba in wb.sheetnames:
            ws = wb[aba]
            for row in ws.iter_rows(min_row=1, max_row=60, values_only=True):
                if "CA18CBF08BPA2IO" in (str(c) for c in row if c):
                    achou = True
        assert achou, "SKU não encontrado em nenhuma aba"
    finally:
        wb.close()


def test_ml_preserva_validacoes(tmp_path):
    out = exporter_ml.exportar(PRODUTOS[:1], saida=tmp_path)
    with zipfile.ZipFile(out["xlsx"]) as z:
        xmls = [z.read(n) for n in z.namelist() if n.startswith("xl/worksheets/")]
    assert any(b"<dataValidations" in x for x in xmls)


def test_ml_resumo_e_aba_fallback(tmp_path):
    out = exporter_ml.exportar(PRODUTOS, saida=tmp_path)
    resumo = json.loads(out["resumo"].read_text(encoding="utf-8"))
    assert resumo["exportados"] == 2
    assert resumo["abas_preenchidas"]
    assert "avisos" in resumo


def test_nuvemshop_preco_formatado_br(tmp_path):
    out = exporter_nuvemshop.exportar(PRODUTOS[:1], saida=tmp_path)
    df = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").fillna("")
    # template usa "123,45" ou "123.45" — aceitar ambos com 2 casas
    preco = df.iloc[0]["Preço"]
    assert float(preco.replace(",", ".")) == pytest.approx(round(123.45 * 1.55, 2))


def test_ml_preco_com_markup(tmp_path):
    exporter_ml.exportar(PRODUTOS[:1], saida=tmp_path)
    valores = exporter_ml._valores(PRODUTOS[0])
    assert valores["preco"] == pytest.approx(round(123.45 * 1.55, 2))


@pytest.mark.parametrize("titulo", ["Sensor Capacitivo", "Sensor " * 100])
def test_nuvemshop_seo_preserva_codigo(tmp_path, titulo):
    produto = {**PRODUTOS[0], "titulo_pt": titulo, "descricao_pt": "Descrição " * 100}
    out = exporter_nuvemshop.exportar([produto], saida=tmp_path)
    row = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").iloc[0]
    for campo, limite in (("Nome", 254), ("Título para SEO", 70), ("Descrição para SEO", 160)):
        assert isinstance(row[campo], str)
        assert row[campo].endswith(f"Carlo Gavazzi {produto['codigo']}")
        assert len(row[campo]) <= limite


def test_nuvemshop_seo_com_modelo_na_descricao(tmp_path):
    produto = {**PRODUTOS[0], "descricao_pt": "Modelo: sensor capacitivo. " * 30}
    out = exporter_nuvemshop.exportar([produto], saida=tmp_path)
    row = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").iloc[0]
    assert row["Descrição para SEO"].endswith("Carlo Gavazzi CA18CBF08BPA2IO")
    assert len(row["Descrição para SEO"]) <= 160


def test_em210_titulo_enriquecido_no_csv_e_ml(tmp_path):
    from wago.gavazzi.scraper import extrair_produto

    codigo = "EM21072DAV53HOSPFBD"
    titulo = f"Gerenciamento de Energia Analisador de Energia Tipo EM210 Carlo Gavazzi {codigo}"
    produto = extrair_produto(f'<meta property="og:title" content="{codigo}"><meta property="og:description" content="{codigo}">', codigo_esperado=codigo)
    produto["especificacoes"] = {"Voltage inputs": "230 V"}
    produto["specs_pt"] = {"Voltage inputs": "Entradas de tensão"}
    out = exporter_nuvemshop.exportar([produto], saida=tmp_path)
    row = pd.read_csv(out["csv"], sep=";", dtype=str, encoding="utf-8-sig").iloc[0]
    assert row["Nome"] == titulo
    assert row["Descrição para SEO"] == titulo
    assert row["Título para SEO"].startswith("Gerenciamento de Energia")
    assert row["Título para SEO"].endswith(f"Carlo Gavazzi {codigo}")
    valores = exporter_ml._valores(produto)
    assert valores["titulo"].startswith("Gerenciamento de Energia")
    assert valores["titulo"].endswith(f"Carlo Gavazzi {codigo}")
    assert len(valores["titulo"]) <= 60
    assert valores["modelo"] == codigo


def test_nome_normaliza_espacos_e_codigo():
    nome = exporter_nuvemshop._nome_limpo("Sensor\n Carlo   Gavazzi ca18cbf08bpa2io", " ca18cbf08bpa2io ")
    assert nome == "Sensor Carlo Gavazzi CA18CBF08BPA2IO"


def test_ml_xlsx_titulo_e_modelo(tmp_path):
    out = exporter_ml.exportar([{**PRODUTOS[0], "titulo_pt": "Sensor " * 100}], saida=tmp_path)
    wb = load_workbook(out["xlsx"])
    encontrados = 0
    try:
        for ws in wb:
            if ws.title in exporter_ml._ABAS_IGNORAR:
                continue
            header = exporter_ml._find_header_row(ws)
            colmap = exporter_ml._map_headers(tuple(c.value for c in ws[header]))
            if "sku" not in colmap:
                continue
            for row in ws.iter_rows(min_row=header + 1, values_only=True):
                if row[colmap["sku"]] != PRODUTOS[0]["codigo"]:
                    continue
                encontrados += 1
                assert row[colmap["titulo"]].endswith("Carlo Gavazzi CA18CBF08BPA2IO")
                assert len(row[colmap["titulo"]]) <= 60
                if "modelo" in colmap:
                    assert row[colmap["modelo"]] == PRODUTOS[0]["codigo"]
        assert encontrados == 1
    finally:
        wb.close()


def test_nome_padrao_seo_curto():
    nome = exporter_nuvemshop._nome_limpo("Sensor Indutivo", "CA18CBF08BPA2IO")
    assert nome == "Sensor Indutivo Carlo Gavazzi CA18CBF08BPA2IO"


def test_nome_nao_duplica_marca_nem_codigo():
    codigo = "PH18CND10PAM1SA"
    for titulo in (
        "Sensor Óptico Difuso 1000mm Carlo Gavazzi PH18CND10PAM1SA",
        "Carlo Gavazzi Sensor Óptico PH18CND10PAM1SA 1000mm",
        "Sensor PH18CND10PAM1SA Óptico Carlo Gavazzi PH18CND10PAM1SA",
    ):
        nome = exporter_nuvemshop._nome_limpo(titulo, codigo)
        assert nome.lower().count(codigo.lower()) == 1
        assert nome.lower().count("carlo gavazzi") == 1
        assert nome.endswith(f"Carlo Gavazzi {codigo}")


def test_nome_sem_titulo_cai_na_marca_e_codigo():
    assert exporter_nuvemshop._nome_limpo("", "RM1D060D10") == "Carlo Gavazzi RM1D060D10"


def test_ml_titulo_longo_respeita_60_chars():
    codigo = "PH18CND10PAM1SA"
    titulo_longo = "Sensor Óptico Difuso de Longo Alcance para Detecção de Objetos Escuros"
    nome = exporter_nuvemshop._nome_limpo(titulo_longo, codigo, limite=60)
    assert len(nome) <= 60
    assert nome.endswith(f" Carlo Gavazzi {codigo}")
    assert "…" in nome
    # integração: o valor que vai para o template ML também respeita o limite
    valores = exporter_ml._valores({"codigo": codigo, "titulo_pt": titulo_longo})
    assert len(valores["titulo"]) <= 60
    assert valores["titulo"].endswith(f"Carlo Gavazzi {codigo}")
