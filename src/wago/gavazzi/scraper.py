"""Scraper de página de produto da Gavazzi (requests + BeautifulSoup)."""

from __future__ import annotations

import random
import re
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from PyPDF2 import PdfReader
from PyPDF2.errors import PdfReadError
import requests
from bs4 import BeautifulSoup

from wago.config import DATA

BASE = "https://www.gavazziautomation.com"
CACHE_HTML = DATA / "raw" / "gavazzi"
SERIES = {
    "EM210": "Gerenciamento de Energia Analisador de Energia Tipo EM210",
    "EM530": "Gerenciamento de Energia Analisador de Energia Tipo EM530",
}
_MAX_PDF = 10 * 1024 * 1024
_HOSTS_PDF = {"www.gavazziautomation.com", "gavazziautomation.com",
              "www.gavazzionline.com", "gavazzionline.com"}

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

#: Títulos de páginas genéricas/erro que o site devolve com HTTP 200 quando
#: o produto não existe (ex.: og:title institucional em rotas inválidas).
TITULOS_GENERICOS = {
    "CARLO GAVAZZI AUTOMATION COMPONENTS",
    "PAGE NOT FOUND",
    "PRODUCT NOT FOUND",
    "404",
}

MSG_NAO_ENCONTRADO = "Código não encontrado na página"


class ProdutoNaoEncontrado(Exception):
    """A página baixada não corresponde ao código pedido (erro/404 disfarçado)."""


def nova_sessao() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = _UA
    return s


def baixar_pagina(url: str, session: requests.Session | None = None,
                  tentativas: int = 3, timeout: int = 30) -> str:
    """Baixa o HTML com retry exponencial. Levanta a última exceção."""
    sessao = session or nova_sessao()
    ultimo: Exception | None = None
    for tentativa in range(1, tentativas + 1):
        try:
            resp = sessao.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp.text
            ultimo = RuntimeError(f"HTTP {resp.status_code}")
        except requests.RequestException as exc:
            ultimo = exc
        time.sleep(2 ** tentativa + random.random())
    raise RuntimeError(f"Falha ao baixar {url}: {ultimo}")


def _meta(soup: BeautifulSoup, prop: str) -> str:
    tag = soup.find("meta", property=prop)
    return (tag.get("content") or "").strip() if tag else ""


def _descricao(soup: BeautifulSoup) -> str:
    """og:description, com fallback ao div.heading se for mais completo."""
    og = _meta(soup, "og:description")
    candidato = ""
    for div in soup.select("div.heading"):
        texto = div.get_text(" ", strip=True)
        if texto and not div.select_one("h1, h2, .title"):
            if len(texto) > len(candidato):
                candidato = texto
    return candidato if len(candidato) > len(og) else og


def _especificacoes(soup: BeautifulSoup) -> dict[str, str]:
    specs: dict[str, str] = {}
    for row in soup.select(".detail-row"):
        cols = row.select(".col-6")
        if len(cols) < 2:
            continue
        chave = cols[0].get_text(" ", strip=True)
        valor = cols[-1].get_text(" ", strip=True)
        if chave and valor:
            specs[chave] = valor
    return specs


def _imagens(soup: BeautifulSoup) -> list[str]:
    """URLs absolutas da seção de download 'Images'; fallback og:image."""
    urls: list[str] = []
    for doc in soup.select(".product-document"):
        titulo = doc.select_one(".title")
        if not titulo or "image" not in titulo.get_text(strip=True).lower():
            continue
        for a in doc.select("li.item a[href]"):
            href = urljoin(BASE, a["href"])
            label = a.get_text(strip=True).lower()
            if "high" in label:
                urls.insert(0, href)  # alta resolução primeiro
            else:
                urls.append(href)
    if not urls:
        og = _meta(soup, "og:image")
        if og:
            urls.append(urljoin(BASE, og))
    # dedup preservando ordem, sem .tif (TIF não é aceito pelos marketplaces)
    vistos: set[str] = set()
    finais = []
    for u in urls:
        if u not in vistos and not u.lower().endswith(".tif"):
            vistos.add(u)
            finais.append(u)
    return finais


def _codigo(soup: BeautifulSoup, url: str) -> str:
    m = re.search(r"/product/([^/?&#]+)", url)
    if m:
        return m.group(1).upper()
    og = _meta(soup, "og:title")
    if og:
        return og.strip().upper()
    h3 = soup.select_one(".product-details h3")
    return h3.get_text(strip=True).upper() if h3 else ""


def _titulos_da_pagina(soup: BeautifulSoup) -> list[str]:
    """Fontes de identidade da página: og:title, h1 e <title>."""
    fontes = [_meta(soup, "og:title")]
    h1 = soup.find("h1")
    if h1:
        fontes.append(h1.get_text(" ", strip=True))
    if soup.title and soup.title.string:
        fontes.append(soup.title.string.strip())
    return [f for f in fontes if f]


def _base_titulo(texto: str, codigo: str) -> str:
    texto = re.sub(rf"(?<!\w){re.escape(codigo)}(?!\w)", " ", texto, flags=re.I) if codigo else texto
    texto = re.sub(r"\bCarlo\s+Gavazzi\b", " ", texto, flags=re.I)
    return re.sub(r"\s+", " ", texto).strip(" -–—,|.")


def _titulo_html(soup: BeautifulSoup, codigo: str) -> str:
    navegacao = {a.get_text(" ", strip=True).casefold()
                 for a in soup.select('.breadcrumb a[href*="/group/"], .breadcrumb a[href*="/products"]')}
    candidatos = []
    for tag in soup.select('h1, [class*="product-title"], [itemprop="name"], .product-details .heading h3'):
        if not tag.find_parent(class_=re.compile("breadcrumb", re.I)):
            candidatos.append(tag.get_text(" ", strip=True))
    candidatos.append(_meta(soup, "og:title"))
    candidatos.append(_descricao(soup).split(",")[0].split(". ")[0])
    for candidato in candidatos:
        base = _base_titulo(candidato, codigo)
        if (len(base) > 2 and candidato.upper() not in TITULOS_GENERICOS
                and candidato.casefold() not in navegacao):
            return base
    return ""


def _titulo_pdf(texto: str, codigo: str) -> str:
    linhas = [linha.strip() for linha in texto[:1500].splitlines() if linha.strip()]
    for i, linha in enumerate(linhas[:8]):
        tipo = re.match(r"Type\s+([A-Z0-9-]+)\b", linha)
        if not tipo or not codigo.startswith(tipo[1]) or i < 1:
            continue
        partes = linhas[max(0, i - 2):i + 1]
        partes[0] = re.sub(r"^.*?\d{6,}\s*", "", partes[0])
        titulo = " ".join(partes)
        if tipo[1] in SERIES and "energy analyzer" in titulo.lower():
            return SERIES[tipo[1]]
        return _base_titulo(titulo, codigo)
    return ""


def _datasheet_url(soup: BeautifulSoup) -> str:
    for doc in soup.select(".product-document"):
        titulo = doc.select_one(".title")
        if not titulo or "data sheet" not in titulo.get_text(" ", strip=True).lower():
            continue
        for a in doc.select("a[href]"):
            url = urljoin(BASE, a["href"])
            partes = urlsplit(url)
            if (partes.scheme == "https" and partes.hostname in _HOSTS_PDF
                    and partes.path.lower().endswith(".pdf")
                    and ("english" in a.get_text().lower() or "/ENG/" in partes.path)):
                return url
    return ""


def _ler_datasheet(url: str, cache: Path, session: requests.Session | None = None) -> str:
    if cache.exists():
        conteudo = cache.read_bytes() if cache.stat().st_size <= _MAX_PDF else b""
    else:
        sessao = session or nova_sessao()
        with sessao.get(url, timeout=30, stream=True) as resp:
            resp.raise_for_status()
            blocos = []
            tamanho = 0
            for bloco in resp.iter_content(65536):
                tamanho += len(bloco)
                if tamanho > _MAX_PDF:
                    raise ValueError("Datasheet excede 10 MB")
                blocos.append(bloco)
            conteudo = b"".join(blocos)
    if not conteudo.startswith(b"%PDF-"):
        raise ValueError("Datasheet não é um PDF")
    leitor = PdfReader(BytesIO(conteudo))
    texto = leitor.pages[0].extract_text() if leitor.pages else ""
    if texto and not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(conteudo)
    return texto or ""


def extrair_produto(html: str, url: str = "", codigo_esperado: str = "", *,
                    texto_datasheet: str = "") -> dict:
    """Extrai {codigo, titulo, descricao, especificacoes, imagens, url} do HTML.

    Com `codigo_esperado`, aborta quando o código não aparece em og:title,
    h1 ou <title> — a URL não serve de prova porque o site devolve a página
    institucional com 200 mesmo em rotas /product/<codigo> inexistentes.
    """
    soup = BeautifulSoup(html, "lxml")
    fontes = _titulos_da_pagina(soup)
    if any(f.strip().upper() in TITULOS_GENERICOS for f in fontes):
        raise ProdutoNaoEncontrado(MSG_NAO_ENCONTRADO)
    if codigo_esperado:
        alvo = codigo_esperado.strip().upper()
        if not fontes or not any(alvo in f.upper() for f in fontes):
            raise ProdutoNaoEncontrado(MSG_NAO_ENCONTRADO)
    codigo = codigo_esperado.strip().upper() if codigo_esperado else _codigo(soup, url)
    descricao = _descricao(soup)
    titulo = _titulo_html(soup, codigo)
    fonte = "html"
    if not titulo:
        titulo = _titulo_pdf(texto_datasheet, codigo)
        fonte = "datasheet"
    if not titulo:
        titulo = next((nome for serie, nome in SERIES.items() if codigo.startswith(serie)), "")
        fonte = "serie" if titulo else "codigo"
    nome = f"{titulo} Carlo Gavazzi {codigo}" if titulo else codigo
    produto = {
        "codigo": codigo,
        "titulo": nome,
        "titulo_fonte": fonte,
        "datasheet_url": _datasheet_url(soup),
        "descricao": descricao,
        "especificacoes": _especificacoes(soup),
        "imagens": _imagens(soup),
        "url": url,
    }
    if titulo in SERIES.values():
        produto["titulo_pt"] = nome
    return produto


def scrapear_produto(url: str, codigo: str = "", session: requests.Session | None = None,
                     usar_cache: bool = True) -> dict:
    """Baixa e extrai um produto, com cache do HTML em data/raw/gavazzi/."""
    cache = CACHE_HTML / f"{codigo or Path(url).name}.html"
    if usar_cache and cache.exists():
        html = cache.read_text(encoding="utf-8")
    else:
        html = baixar_pagina(url, session=session)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(html, encoding="utf-8")
        time.sleep(0.5 + random.random())
    produto = extrair_produto(html, url=url, codigo_esperado=codigo)
    if produto["titulo_fonte"] in {"serie", "codigo"} and produto["datasheet_url"]:
        try:
            texto = _ler_datasheet(produto["datasheet_url"], cache.with_suffix(".pdf"), session)
            produto = extrair_produto(html, url=url, codigo_esperado=codigo, texto_datasheet=texto)
        except (requests.RequestException, OSError, ValueError, PdfReadError):
            print(f"  {produto['codigo']}: datasheet indisponível; mantendo título alternativo")
    return produto
