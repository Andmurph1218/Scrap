"""Testes do scraper Gavazzi contra fixture HTML real (sem rede)."""

from __future__ import annotations

from pathlib import Path

import pytest

from wago.gavazzi import scraper
from wago.gavazzi.scraper import ProdutoNaoEncontrado, extrair_produto

FIXTURE = Path(__file__).parent / "fixtures" / "gavazzi_produto.html"
BASE = "https://www.gavazziautomation.com"


@pytest.fixture
def produto():
    return extrair_produto(
        FIXTURE.read_text(encoding="utf-8"),
        url=f"{BASE}/en-br/product/CA18CBF08BPA2IO",
    )


def test_codigo(produto):
    assert produto["codigo"] == "CA18CBF08BPA2IO"


def test_descricao(produto):
    assert "Capacitive Proximity Sensor" in produto["descricao"]
    assert "IP67" in produto["descricao"]


def test_especificacoes(produto):
    specs = produto["especificacoes"]
    assert specs["Rated operating distance"] == "8 mm"
    assert specs["Housing type"] == "Cylindrical, threaded barrel"
    assert specs["E-Number (NO)"] == "4316091"
    assert len(specs) >= 10


def test_imagens_urls_absolutas(produto):
    imgs = produto["imagens"]
    assert imgs
    assert all(u.startswith("https://") for u in imgs)
    assert any("PIM/WEB" in u for u in imgs)


def test_url_preservada(produto):
    assert produto["url"] == f"{BASE}/en-br/product/CA18CBF08BPA2IO"


GENERICA = (
    "<html><head><title>Carlo Gavazzi Automation Components</title>"
    "<meta property='og:title' content='Carlo Gavazzi Automation Components'/>"
    "</head><body><h1>Carlo Gavazzi Automation Components</h1></body></html>"
)


def test_pagina_generica_aborta_mesmo_com_codigo_na_url():
    # rota /product/AMPF-MB2 existe na URL, mas a página é institucional
    with pytest.raises(ProdutoNaoEncontrado, match="Código não encontrado"):
        extrair_produto(GENERICA, url=f"{BASE}/en-br/product/AMPF-MB2",
                        codigo_esperado="AMPF-MB2")


def test_codigo_ausente_da_pagina_aborta():
    html = ("<html><head><title>Outro produto</title>"
            "<meta property='og:title' content='XYZ123'/></head>"
            "<body><h1>XYZ123</h1></body></html>")
    with pytest.raises(ProdutoNaoEncontrado):
        extrair_produto(html, url=f"{BASE}/en-br/product/XYZ123",
                        codigo_esperado="AMPF-MB2")


def test_codigo_presente_em_qualquer_fonte_valida():
    html = ("<html><head><meta property='og:title' content='AMPF-MB2'/></head>"
            "<body><h1>Mounting accessory</h1></body></html>")
    p = extrair_produto(html, url=f"{BASE}/en-br/product/AMPF-MB2",
                        codigo_esperado="ampf-mb2")
    assert p["codigo"] == "AMPF-MB2"  # código da planilha é autoritativo


EM210 = "EM21072DAV53HOSPFBD"
TITULO_EM210 = f"Gerenciamento de Energia Analisador de Energia Tipo EM210 Carlo Gavazzi {EM210}"


def _html_produto(codigo, conteudo=""):
    return f'<meta property="og:title" content="{codigo}"><h1>{codigo}</h1>{conteudo}'


@pytest.mark.parametrize("elemento", ["h1", 'div class="product-title"', 'span itemprop="name"'])
def test_titulo_descritivo_do_html_tem_prioridade(elemento):
    tag = elemento.split()[0]
    html = _html_produto(EM210, f'<{elemento}>Energy Analyzer Type EM210</{tag}>')
    p = extrair_produto(html, codigo_esperado=EM210)
    assert p["titulo"] == f"Energy Analyzer Type EM210 Carlo Gavazzi {EM210}"
    assert p["titulo_fonte"] == "html"


def test_og_descritivo_nao_vira_codigo():
    html = '<meta property="og:title" content="Energy Analyzer EM21072DAV53HOSPFBD">'
    p = extrair_produto(html, url=f"{BASE}/en-br/product/{EM210}")
    assert p["codigo"] == EM210
    assert p["titulo"] == f"Energy Analyzer Carlo Gavazzi {EM210}"


def test_titulo_serie_em210_sem_descricao():
    p = extrair_produto(_html_produto(EM210), codigo_esperado=EM210)
    assert p["titulo"] == TITULO_EM210
    assert p["titulo_pt"] == TITULO_EM210


def test_h1_de_grupo_no_cache_nao_substitui_titulo_tecnico():
    html = _html_produto(EM210, '<ol class="breadcrumb"><li><a href="/en-br/group/G1">DIN-rail mount</a></li></ol><h1>DIN-rail mount</h1>')
    p = extrair_produto(html, codigo_esperado=EM210)
    assert p["titulo"] == TITULO_EM210
    assert p["titulo_fonte"] == "serie"


def test_cabecalhos_de_secoes_nao_viram_nome_do_produto():
    html = _html_produto(EM210, '<div class="product-details"><h3>Specifications</h3><h3>Downloads</h3></div>')
    p = extrair_produto(html, codigo_esperado=EM210)
    assert p["titulo"] == TITULO_EM210


def test_titulo_serie_em530():
    codigo = "EM530DINAV53XS1X"
    p = extrair_produto(_html_produto(codigo), codigo_esperado=codigo)
    assert p["titulo"] == f"Gerenciamento de Energia Analisador de Energia Tipo EM530 Carlo Gavazzi {codigo}"


def test_ampf_preserva_descricao_comercial():
    html = _html_produto("AMPF-MB1", '<meta property="og:description" content="AMPF-MB1 Mounting bracket for diameter 12 MPFT/R Sensors, ABS, black">')
    p = extrair_produto(html, codigo_esperado="AMPF-MB1")
    assert p["titulo"] == "Mounting bracket for diameter 12 MPFT/R Sensors Carlo Gavazzi AMPF-MB1"


def _pdf_titulo():
    stream = b"BT /F1 12 Tf 40 750 Td (Energy Management) Tj 0 -14 Td (Energy Analyzer) Tj 0 -14 Td (Type EM210 MID) Tj ET"
    objetos = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objetos, 1):
        offsets.append(len(pdf))
        pdf += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    inicio = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n"
    pdf += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    return pdf + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{inicio}\n%%EOF".encode()


@pytest.mark.parametrize("pdf_valido", [True, False])
def test_datasheet_fallback_com_cache_e_falha_segura(tmp_path, monkeypatch, pdf_valido):
    from io import BytesIO
    from types import SimpleNamespace
    import requests

    monkeypatch.setattr(scraper, "CACHE_HTML", tmp_path)
    html = _html_produto(EM210, '<div class="product-document"><div class="title">Data sheet</div><a href="/pdf/em210.pdf">English Data Sheet</a></div>')
    (tmp_path / f"{EM210}.html").write_text(html, encoding="utf-8")
    urls = []

    def get(url, **kwargs):
        urls.append(url)
        r = requests.Response()
        r.status_code = 200
        r.raw = BytesIO(_pdf_titulo() if pdf_valido else b"not a PDF")
        return r

    sessao = SimpleNamespace(get=get)
    p = scraper.scrapear_produto(f"{BASE}/en-br/product/{EM210}", codigo=EM210, session=sessao)
    assert p["titulo"] == TITULO_EM210
    assert p["titulo_fonte"] == ("datasheet" if pdf_valido else "serie")
    assert urls == [f"{BASE}/pdf/em210.pdf"]
    if pdf_valido:
        assert (tmp_path / f"{EM210}.pdf").exists()
        scraper.scrapear_produto(f"{BASE}/en-br/product/{EM210}", codigo=EM210, session=sessao)
        assert len(urls) == 1


def test_datasheet_externo_nao_e_baixado(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(scraper, "CACHE_HTML", tmp_path)
    html = _html_produto(EM210, '<div class="product-document"><div class="title">Data sheet</div><a href="http://127.0.0.1/private.pdf">English Data Sheet</a></div>')
    (tmp_path / f"{EM210}.html").write_text(html, encoding="utf-8")
    sessao = SimpleNamespace(get=lambda *a, **k: pytest.fail("Link externo não permitido"))
    assert scraper.scrapear_produto(f"{BASE}/en-br/product/{EM210}", codigo=EM210, session=sessao)["titulo"] == TITULO_EM210


def test_produto_minimo_sem_specs():
    html = "<html><head><meta property='og:title' content='X1'/></head><body></body></html>"
    p = extrair_produto(html, url=f"{BASE}/en-br/product/X1")
    assert p["codigo"] == "X1"
    assert p["especificacoes"] == {}
    assert p["imagens"] == []
