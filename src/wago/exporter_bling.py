"""Exportador compartilhado → CSV de importação de produtos do Bling.

Gera a planilha com as colunas exatas do modelo oficial `produtos.xls`
(separador ``;``, encoding ``utf-8-sig``). Usado pelo pipeline da Wago
(linhas do master CSV) e pelo da Gavazzi (produtos do master JSON).

Cada produto é normalizado por `de_wago`/`de_gavazzi` num dict com as
chaves: codigo, titulo, ncm, origem, estoque, custo, preco_venda,
ipi_fixo, ipi_aliquota, peso, largura, altura, profundidade, gtin,
categoria_ref (id_alvo ou nome), descricao, descricao_curta, imagens, tags.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from wago.config import OUT
from wago.taxonomia.modelo import ajustar_nome, arq_aprovada, cadeia_ate_raiz
from wago.taxonomia.texto import normalizar_nome

COLUNAS = [
    "ID", "Código", "Descrição", "Unidade", "NCM", "Origem", "Preço",
    "Valor IPI fixo", "Observações", "Situação", "Estoque", "Preço de custo",
    "Cód no fornecedor", "Fornecedor", "Localização", "Estoque maximo",
    "Estoque minimo", "Peso líquido (Kg)", "Peso bruto (Kg)", "GTIN/EAN",
    "GTIN/EAN da embalagem", "Largura do Produto", "Altura do Produto",
    "Profundidade do produto", "Data Validade",
    "Descrição do Produto no Fornecedor", "Descrição Complementar",
    "Itens p/ caixa", "Produto Variação", "Tipo Produção",
    "Classe de enquadramento do IPI", "Código da lista de serviços",
    "Tipo do item", "Grupo de Tags/Tags", "Tributos", "Código Pai",
    "Código Integração", "Grupo de produtos", "Marca", "CEST", "Volumes",
    "Descrição Curta", "Cross-Docking", "URL Imagens Externas",
    "Link Externo", "Meses Garantia no Fornecedor", "Clonar dados do pai",
    "Condição do produto", "Frete Grátis", "Número FCI", "Vídeo",
    "Departamento", "Unidade de medida", "Preço de compra",
    "Valor base ICMS ST para retenção", "Valor ICMS ST para retenção",
    "Valor ICMS próprio do substituto", "Categoria do produto",
    "Informações Adicionais",
]

MARGEM_PADRAO = 1.55
_SEP_CATEGORIA = ">>"


def _num(valor: Any) -> float | None:
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto or texto.lower() in ("nan", "none"):
        return None
    texto = re.sub(r"[^\d.,-]", "", texto)
    if "," in texto and "." in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return None


def _por_id(taxonomia_nos: list[dict] | None = None) -> dict[str, dict]:
    """id_alvo → nó. Sem argumento, lê a taxonomia aprovada (taxonomia.json)."""
    if taxonomia_nos is None:
        arq = arq_aprovada()
        if not arq.exists():
            return {}
        import json

        taxonomia_nos = json.loads(arq.read_text(encoding="utf-8")).get("nos") or []
    return {n["id_alvo"]: n for n in taxonomia_nos if n.get("id_alvo")}


def _por_nome(por_id: dict[str, dict]) -> dict[str, str]:
    """nome normalizado (e sinônimos) → id_alvo."""
    indice: dict[str, str] = {}
    for ident, no in por_id.items():
        for nome in [no.get("nome"), *(no.get("sinonimos") or [])]:
            if nome:
                indice.setdefault(normalizar_nome(nome), ident)
    return indice


def caminho_categoria(ident: str, por_id: dict[str, dict]) -> str:
    """Caminho 'Raiz>>...>>Folha' a partir do id_alvo."""
    ids = list(reversed(cadeia_ate_raiz(por_id, ident)))
    return _SEP_CATEGORIA.join(por_id[i]["nome"] for i in ids if i in por_id)


def _resolver_categoria(ref: Any, por_id: dict[str, dict],
                        por_nome: dict[str, str]) -> str:
    """Aceita id_alvo ou nome de categoria e devolve o caminho com ``>>``."""
    texto = str(ref or "").strip()
    if not texto or texto.lower() == "nan":
        return ""
    if texto in por_id:
        return caminho_categoria(texto, por_id)
    ident = por_nome.get(normalizar_nome(ajustar_nome(texto)))
    return caminho_categoria(ident, por_id) if ident else ""


def _curta(titulo: str, limite: int = 80) -> str:
    titulo = re.sub(r"\s+", " ", str(titulo or "")).strip()
    if len(titulo) <= limite:
        return titulo
    corte = titulo[:limite - 1]
    corte = (corte.rsplit(" ", 1)[0] or corte).rstrip(" -–—,")
    return f"{corte}…"


def _monetario(valor: float | None) -> float | str:
    """Duas casas decimais, sem separador de milhar."""
    return round(valor, 2) if valor is not None else ""


def _linha(item: dict[str, Any], marca: str,
           por_id: dict[str, dict], por_nome: dict[str, str]) -> dict[str, Any]:
    custo = _num(item.get("custo"))
    preco = _num(item.get("preco_venda"))
    if preco is None and custo is not None:
        preco = round(custo * MARGEM_PADRAO, 2)
    ipi = _num(item.get("ipi_fixo"))
    if ipi is None and custo is not None:
        aliquota = _num(item.get("ipi_aliquota"))
        if aliquota:
            ipi = round(custo * aliquota, 2)
    peso = _num(item.get("peso"))
    row = {c: "" for c in COLUNAS}
    row.update({
        "Código": str(item.get("codigo") or "").strip(),
        "Descrição": str(item.get("titulo") or "").strip(),
        "Unidade": "UN",
        "NCM": str(item.get("ncm") or "").strip(),
        "Origem": item.get("origem", 0),
        "Preço": _monetario(preco),
        "Valor IPI fixo": _monetario(ipi),
        "Situação": "Ativo",
        "Estoque": item.get("estoque", 0),
        "Preço de custo": _monetario(custo),
        "Preço de compra": _monetario(custo),
        "Peso líquido (Kg)": peso if peso is not None else "",
        "Peso bruto (Kg)": peso if peso is not None else "",
        "GTIN/EAN": str(item.get("gtin") or "").strip(),
        "Largura do Produto": _num(item.get("largura")) or "",
        "Altura do Produto": _num(item.get("altura")) or "",
        "Profundidade do produto": _num(item.get("profundidade")) or "",
        "Descrição Complementar": str(item.get("descricao") or "").strip(),
        "Grupo de Tags/Tags": str(item.get("tags") or "").strip(),
        "Marca": marca,
        "Descrição Curta": _curta(item.get("descricao_curta") or item.get("titulo")),
        "URL Imagens Externas": ",".join(item.get("imagens") or []),
        "Condição do produto": "NOVO",
        "Frete Grátis": "Não",
        "Categoria do produto": _resolver_categoria(
            item.get("categoria_ref"), por_id, por_nome),
    })
    return row


def exportar(itens: list[dict[str, Any]], saida: Path | str | None = None, *,
             marca: str, prefixo: str,
             taxonomia_nos: list[dict] | None = None) -> dict[str, Any]:
    """Grava `{prefixo}-bling_{stamp}.csv` no formato do modelo oficial.

    `itens` são dicts normalizados (ver `de_wago`/`de_gavazzi`).
    """
    saida = Path(saida) if saida else OUT
    saida.mkdir(parents=True, exist_ok=True)
    por_id = _por_id(taxonomia_nos)
    por_nome = _por_nome(por_id)
    df = pd.DataFrame([_linha(i, marca, por_id, por_nome) for i in itens],
                      columns=COLUNAS)
    stamp = datetime.now().strftime("%d-%m_%H%M%S")
    out = saida / f"{prefixo}-bling_{stamp}.csv"
    df.to_csv(out, sep=";", index=False, encoding="utf-8-sig")
    return {"csv": out, "total": len(df)}


def de_gavazzi(produto: dict[str, Any]) -> dict[str, Any]:
    """Normaliza um produto do master JSON da Gavazzi."""
    from wago.gavazzi.exporter_nuvemshop import _nome_limpo

    codigo = str(produto.get("codigo") or "").strip()
    titulo = _nome_limpo(
        str(produto.get("titulo_pt") or produto.get("titulo") or codigo),
        codigo, limite=254)
    especs = produto.get("especificacoes") or {}
    peso = None
    for chave, valor in especs.items():
        if "weight" in str(chave).lower() or "peso" in str(chave).lower():
            peso = _num(valor)
            if peso and peso > 20:  # datasheet em gramas
                peso = round(peso / 1000, 4)
            break
    imagens = [u for u in (produto.get("imagens") or []) if u]
    return {
        "codigo": codigo,
        "titulo": titulo,
        "ncm": produto.get("ncm"),
        "ipi_aliquota": produto.get("ipi"),
        "estoque": 0,
        "custo": produto.get("preco"),
        "categoria_ref": produto.get("id_alvo") or produto.get("categoria"),
        "descricao": str(
            produto.get("descricao_pt") or produto.get("descricao") or ""),
        "imagens": imagens,
        "tags": str(produto.get("tags") or ""),
        "origem": 0,
    }


def de_wago(row: dict[str, Any]) -> dict[str, Any]:
    """Normaliza uma linha do master CSV da Wago."""
    fotos = [u.strip() for u in re.split(r"[;,]", str(row.get("Fotos") or ""))
             if u.strip().startswith("http")]
    categoria = str(row.get("Categorias") or "").split(">")[0].split(",")[0]
    return {
        "codigo": str(row.get("SKU") or "").strip(),
        "titulo": str(row.get("Nome") or "").strip(),
        "ncm": row.get("NCM"),
        "ipi_fixo": row.get("IPI"),
        "estoque": row.get("Estoque") or 0,
        "custo": row.get("Custo"),
        "preco_venda": row.get("Preço"),
        "peso": row.get("Peso (kg)"),
        "largura": row.get("Largura (cm)"),
        "altura": row.get("Altura (cm)"),
        "profundidade": row.get("Comprimento (cm)"),
        "gtin": row.get("Código de barras"),
        "categoria_ref": categoria,
        "descricao": row.get("Descrição"),
        "imagens": fotos,
        "tags": row.get("Tags"),
        "origem": 0,
    }
