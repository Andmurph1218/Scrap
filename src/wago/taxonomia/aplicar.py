"""Fase 5 — Aplicação do plano na Nuvemshop (escrita) e reversão.
 
Garantias:
- Snapshot completo da loja antes de qualquer escrita (referência do rollback, inclui `parent_id`).
- Estado "antes" de cada entidade é lido AO VIVO da API e gravado no diário antes da mudança.
- Ordem: criar → renomear → reparentar → mover → arquivar → verificar → excluir.
- `excluir` só depois de confirmar na API: 0 produtos e 0 subcategorias. 404 no DELETE = idempotente.
- `criar` com HTTP 422 reutiliza a categoria existente (e o rollback não a exclui).
- Diário gravado após cada ação: interrupção não perde o rastro; `reverter` restaura a árvore antes dos produtos.

FAÇADE: Este módulo é uma façade que delega para `AplicadorUniversal` de `motor_universal.py`,
mantendo 100% da compatibilidade com o fluxo legado Nuvemshop.

Para NuvemshopAPI (interface legada), usa a implementação original com _executar que produz
o formato de saída esperado pelos testes (handle_preservado, parent, name raw, handle).

Para BaseMarketplaceProvider (providers modernos como Bling), delega para AplicadorUniversal.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from wago.config import TAXONOMIA_SNAPSHOTS
from wago.taxonomia.classificador import TEXTO_REVISAO_CADASTRAL
from wago.taxonomia.nuvemshop_api import ErroNuvemshop, NuvemshopAPI, texto_i18n
from wago.taxonomia.motor_universal import (
    DiarioAgnostico,
    AplicadorUniversal,
    IDResolver,
    validar_plano,
    reverter_universal,
    carregar_diario_agnostico as carregar_diario_universal,
)
from wago.marketplaces.base import BaseMarketplaceProvider

ORDEM = ("criar", "renomear", "reparentar", "mover", "arquivar", "verificar", "excluir")
# A Nuvemshop reinsere, no PUT do produto, os ancestrais da árvore que existe naquele instante.
# A reversão restaura a árvore antes de regravar produtos e só apaga a categoria criada no fim.
ORDEM_REVERSAO = ("excluir", "reparentar", "renomear", "arquivar", "mover", "verificar", "criar")
ACAO_FASE = {"criar": "criar", "renomear": "renomear", "reparentar": "reparentar", "mover_produto": "mover",
             "arquivar_produto": "arquivar", "verificar_vazia": "verificar", "excluir": "excluir"}


def pasta_aplicacoes() -> Path:
    from wago.taxonomia import modelo

    return modelo.TAXONOMIA / "aplicacoes"


def _ids(categorias: list) -> list[int]:
    return sorted(int(c["id"] if isinstance(c, dict) else c) for c in categorias or [])


def _categoria_ausente(exc: ErroNuvemshop) -> bool:
    """GET /products?category_id= de uma categoria já apagada volta 422, não lista vazia."""
    if exc.status == 404:
        return True
    corpo = exc.corpo if isinstance(exc.corpo, dict) else {}
    erros = corpo.get("category_id") or []
    texto = " ".join(str(e) for e in erros) if isinstance(erros, list) else str(erros)
    return exc.status == 422 and "does not exist" in texto.lower()


def _visibilidade(prod: dict) -> dict:
    """Estado de publicação para restaurar. Preferimos `visibility` quando a loja expõe o campo."""
    if prod.get("visibility"):
        return {"visibility": prod["visibility"]}
    return {"published": bool(prod.get("published"))}


class Diario:
    """Cabeçalho em `<nome>.json` + uma linha por ação em `<nome>.acoes.jsonl` (append, à prova de queda)."""

    def __init__(self, caminho: Path, cabecalho: dict) -> None:
        self.caminho = caminho
        self.jsonl = caminho.with_suffix(".acoes.jsonl")
        self.dados = {**cabecalho, "refs": {}, "acoes_arquivo": self.jsonl.name}
        self.acoes: list[dict] = []
        caminho.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl.write_text("", encoding="utf-8")
        self.gravar()

    def registrar(self, item: dict) -> None:
        self.acoes.append(item)
        with self.jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        if len(self.acoes) % 25 == 0 or item.get("acao") == "criar":
            self.gravar()

    def gravar(self) -> None:
        from wago.taxonomia.motor_universal import replace_robusto

        tmp = self.caminho.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self.dados, "registradas": len(self.acoes)}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        replace_robusto(tmp, self.caminho)


def carregar_diario(arquivo: Path) -> dict:
    """Cabeçalho + ações (JSONL atual ou lista `acoes` dos diários antigos do piloto).
    
    Usa a função de carregamento universal de motor_universal.py
    que já lida com compatibilidade de versão.
    """
    return carregar_diario_universal(arquivo)


# ---------------------------------------------------------------- seleção do piloto
def selecionar_piloto(plano: dict, snapshot: dict, *, preferir_criar: str = "canaleta",
                      preferir_arquivar: str = "sulfite") -> list[dict]:
    """1 criar, 2 mover (1 para a categoria criada, se houver), 1 reparentar de subcategoria com produtos,
    1 arquivar (fora do ramo) e 1 excluir de categoria vazia, com a verificação correspondente."""
    fases = plano["fases"]
    contagem = Counter(c for p in snapshot["produtos"] for c in p.get("categorias") or [])
    filhos = {c["parent_id"] for c in snapshot["categorias"] if c["parent_id"]}

    criar = next((a for a in fases["criar"] if preferir_criar in a["nome"].lower()), None) or fases["criar"][0]
    termo = criar["nome"].split()[0].lower()[:6]  # ex.: "canale" — produto coerente com a categoria criada
    para_nova = [a for a in fases["mover"] if criar["ref"] in a["para"]]
    mov_novo = next((a for a in para_nova if termo in (a.get("nome") or "").lower()), None) \
        or (para_nova[0] if para_nova else None)
    mov_outro = next((a for a in fases["mover"] if all(isinstance(x, int) for x in a["para"])
                      and a is not mov_novo), None)
    reparentar = next((a for a in fases["reparentar"] if contagem.get(a["categoria"], 0) > 0
                       and a["categoria"] not in filhos and isinstance(a["para"], int)), None)
    arquivar = next((a for a in fases["arquivar"] if a.get("fora_do_ramo")
                     and preferir_arquivar in (a["nome"] or "").lower()), None) \
        or next((a for a in fases["arquivar"] if a.get("fora_do_ramo")), None)
    excluir = next((a for a in fases["excluir"] if a["motivo"] == "vazia" and not contagem.get(a["categoria"])
                    and a["categoria"] not in filhos), None)
    verificar = next((a for a in fases["verificar"] if excluir and a["categoria"] == excluir["categoria"]), None)
    escolhidas = [a for a in (criar, reparentar, mov_novo, mov_outro, arquivar, verificar, excluir) if a]
    return sorted(escolhidas, key=lambda a: a["seq"])


# ---------------------------------------------------------------- aplicação
def aplicar_acoes(
    api: NuvemshopAPI, acoes: list[dict], *, plano_arquivo: str, snapshot_arquivo: str,
    log: Callable[[str], None] = print, cancelado: Callable[[], bool] | None = None,
    destino: Path | None = None, antes_produtos: dict[int, dict] | None = None,
    retomar: Path | None = None, progresso_cada: int = 0,
) -> Path:
    """Executa ações isoladamente: falha (429/5xx esgotados, 422, verificação) vira registro e segue."""
    import time

    destino = destino or pasta_aplicacoes() / f"aplicacao-{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
    diario = Diario(destino, {"tipo": "aplicacao", "iniciada_em": datetime.now().isoformat(timespec="seconds"),
                              "store_id": api.store_id, "plano": plano_arquivo, "snapshot_antes": snapshot_arquivo,
                              "status": "em_andamento", "total_acoes": len(acoes),
                              "retomada_de": retomar.name if retomar else None})
    refs: dict[str, int] = diario.dados["refs"]
    feitas: set[int] = set()
    if retomar:
        anterior = carregar_diario(retomar)
        refs.update(anterior.get("refs") or {})
        feitas = {a["seq"] for a in anterior["acoes"] if a.get("status") == "ok"}
        log(f"Retomando de {retomar.name}: {len(feitas)} ação(ões) já concluídas serão puladas.")
    verificacoes_falhas: set[int] = set()
    inicio = time.monotonic()

    def resolver(valor: Any) -> Any:
        if isinstance(valor, list):
            return [resolver(v) for v in valor]
        if isinstance(valor, str) and valor.startswith("novo:"):
            if valor not in refs:
                raise ErroNuvemshop(0, f"referência {valor} ainda não criada")
            return refs[valor]
        return valor

    ok = falhas = puladas = 0
    por_fase: Counter = Counter()
    # verificar_vazia roda colada à sua exclusão (filhas antes dos pais): verificar tudo antes de excluir
    # bloqueava os pais, que ainda tinham as filhas (visto na aplicação de 05/11/2026)
    seq_excluir = {a["categoria"]: a["seq"] for a in acoes if a["acao"] == "excluir"}

    def chave(a: dict) -> tuple:
        if a["acao"] == "verificar_vazia" and a["categoria"] in seq_excluir:
            return (ORDEM.index("excluir"), seq_excluir[a["categoria"]], 0)
        return (ORDEM.index(ACAO_FASE[a["acao"]]), a["seq"], 1)

    ordenadas = sorted(acoes, key=chave)
    for n, acao in enumerate(ordenadas, 1):
        if cancelado and cancelado():
            diario.dados["status"] = "cancelada"
            log("Cancelamento pedido: parando após a ação atual (o diário permite retomar).")
            break
        if acao["seq"] in feitas:
            continue
        item: dict[str, Any] = {"seq": acao["seq"], "acao": acao["acao"], "em": datetime.now().isoformat(timespec="seconds")}
        if acao["acao"] == "excluir" and acao["categoria"] in verificacoes_falhas:
            item.update(status="pulada", erro="verificação de categoria vazia falhou: exclusão não executada")
            puladas += 1
        else:
            try:
                item.update(_executar(api, acao, resolver, refs, antes_produtos))
                item["status"] = "ok"
                ok += 1
            except Exception as exc:  # noqa: BLE001 — uma ação nunca derruba o lote
                item.update(status="falha", erro=f"{type(exc).__name__}: {exc}"[:300])
                falhas += 1
                if acao["acao"] == "verificar_vazia":
                    verificacoes_falhas.add(acao["categoria"])
        por_fase[f"{ACAO_FASE[acao['acao']]}:{item['status']}"] += 1
        diario.registrar(item)
        if item["status"] != "ok" or not progresso_cada:
            log(f"  #{acao['seq']} {acao['acao']}: {item['status']}"
                + (f" — {item.get('resumo')}" if item.get("resumo") and item["status"] == "ok" else "")
                + (f" — {item.get('erro')}" if item.get("erro") else ""))
        if progresso_cada and (n % progresso_cada == 0 or n == len(ordenadas)):
            decorrido = time.monotonic() - inicio
            ritmo = n / max(decorrido, 1)
            restante = (len(ordenadas) - n) / max(ritmo, 0.01)
            log(f"Progresso: {n}/{len(ordenadas)} ({100 * n / len(ordenadas):.1f}%) · ok {ok} · falhas {falhas}"
                f" · puladas {puladas} · fase {ACAO_FASE[acao['acao']]} · ~{restante / 60:.0f} min restantes")
            diario.dados["progresso"] = {"feitas": n, "ok": ok, "falhas": falhas, "puladas": puladas}
            diario.gravar()
    diario.dados.update(status=diario.dados["status"] if diario.dados["status"] == "cancelada"
                        else ("concluida" if not falhas and not puladas else "concluida_com_falhas"),
                        concluida_em=datetime.now().isoformat(timespec="seconds"), ok=ok, falhas=falhas,
                        puladas=puladas, por_fase=dict(por_fase))
    diario.gravar()
    return destino


def _executar(api: NuvemshopAPI, acao: dict, resolver: Callable, refs: dict,
              antes_produtos: dict[int, dict] | None = None) -> dict:
    tipo = acao["acao"]
    if tipo == "criar":
        cat, reutilizada = api.criar_categoria(acao["nome"], resolver(acao.get("pai")))
        refs[acao["ref"]] = int(cat["id"])
        return {"categoria": int(cat["id"]), "ref": acao["ref"], "reutilizada": reutilizada,
                "depois": {"nome": texto_i18n(cat.get("name")), "parent": cat.get("parent"),
                           "handle": texto_i18n(cat.get("handle"))},
                "resumo": f"'{acao['nome']}' → id {cat['id']}{' (já existia: reutilizada)' if reutilizada else ''}"}
    if tipo in ("renomear", "reparentar"):
        cid = acao["categoria"]
        antes = api.obter_categoria(cid)
        campos = {"name": {**(antes.get("name") or {}), "pt": acao["nome"]}} if tipo == "renomear" \
            else {"parent": resolver(acao["para"])}
        api.atualizar_categoria(cid, **campos)
        depois = api.obter_categoria(cid)  # a resposta do PUT pode vir defasada: confere por GET
        if tipo == "reparentar" and (depois.get("parent") or None) != campos["parent"]:
            raise ErroNuvemshop(409, f"pai não aplicado (esperado {campos['parent']}, atual {depois.get('parent')})")
        if not texto_i18n(depois.get("name")):
            raise ErroNuvemshop(409, "categoria ficou sem nome após o PUT")
        estado = lambda c: {"nome": texto_i18n(c.get("name")), "name": c.get("name"),  # noqa: E731
                            "parent": c.get("parent") or None, "handle": texto_i18n(c.get("handle"))}
        a, d = estado(antes), estado(depois)
        return {"categoria": cid, "antes": a, "depois": d, "handle_preservado": a["handle"] == d["handle"],
                "resumo": (f"pai {a['parent']} → {d['parent']}" if tipo == "reparentar" else f"{a['nome']} → {d['nome']}")
                + f" · handle {'mantido' if a['handle'] == d['handle'] else 'ALTERADO: ' + str(a['handle']) + ' → ' + str(d['handle'])}"}
    if tipo == "mover_produto":
        pid = acao["produto"]
        # estado anterior: snapshot tirado imediatamente antes da aplicação (evita 1 GET por produto)
        antes = antes_produtos.get(pid) if antes_produtos and pid in antes_produtos else api.obter_produto(pid)
        para = resolver(acao["para"])
        depois = api.atualizar_produto(pid, categories=para)
        if set(para) - set(_ids(depois.get("categories"))):
            depois = api.obter_produto(pid)  # resposta do PUT pode vir defasada: confirma por GET
        faltando = set(para) - set(_ids(depois.get("categories")))
        if faltando:
            raise ErroNuvemshop(409, f"categorias não aplicadas: {sorted(faltando)}")
        return {"produto": pid, "antes": {"categories": _ids(antes.get("categories"))},
                "depois": {"categories": _ids(depois.get("categories"))},
                "resumo": f"{_ids(antes.get('categories'))} → {_ids(depois.get('categories'))}"}
    if tipo == "arquivar_produto":
        pid = acao["produto"]
        antes = antes_produtos.get(pid) if antes_produtos and pid in antes_produtos else api.obter_produto(pid)
        payload = {**acao["payload"]}
        if "categories" in payload:
            payload["categories"] = resolver(payload["categories"])
        try:
            depois = api.atualizar_produto(pid, **payload)
            usado = "visibility"
        except ErroNuvemshop as exc:
            if exc.status != 422:
                raise
            fallback = {**acao["payload_fallback"]}
            if "categories" in fallback:
                fallback["categories"] = resolver(fallback["categories"])
            depois = api.atualizar_produto(pid, **fallback)
            usado = "published"
        if depois.get("published") is not False:
            depois = api.obter_produto(pid)
        if depois.get("published"):
            raise ErroNuvemshop(409, "produto continua publicado após o arquivamento")
        resumo = f"{_visibilidade(antes)} → {_visibilidade(depois)}"
        if acao.get("motivo") == TEXTO_REVISAO_CADASTRAL:
            resumo = f"{TEXTO_REVISAO_CADASTRAL} · {resumo}"
        return {"produto": pid, "campo": usado, "motivo": acao.get("motivo"),
                "antes": {**_visibilidade(antes), "categories": _ids(antes.get("categories"))},
                "depois": {**_visibilidade(depois), "categories": _ids(depois.get("categories"))},
                "resumo": resumo}
    if tipo == "verificar_vazia":
        cid = acao["categoria"]
        try:
            cat = api.obter_categoria(cid)
        except ErroNuvemshop as exc:
            if _categoria_ausente(exc):
                return {"categoria": cid, "produtos": 0, "subcategorias": 0, "ja_ausente": True,
                        "resumo": "categoria já não existe na loja"}
            raise
        try:
            produtos = api.produtos_da_categoria(cid)
        except ErroNuvemshop as exc:
            if _categoria_ausente(exc):
                return {"categoria": cid, "produtos": 0, "subcategorias": 0, "ja_ausente": True,
                        "resumo": "categoria já não existe na loja"}
            raise
        subs = cat.get("subcategories") or []
        if produtos or subs:
            raise ErroNuvemshop(409, f"categoria não está vazia: {len(produtos)} produto(s), {len(subs)} subcategoria(s)")
        return {"categoria": cid, "produtos": 0, "subcategorias": 0, "resumo": "vazia confirmada na API"}
    if tipo == "excluir":
        cid = acao["categoria"]
        try:
            antes = api.obter_categoria(cid)
        except ErroNuvemshop as exc:
            if exc.status == 404:
                return {"categoria": cid, "ja_excluida": True, "resumo": "já não existia (404)"}
            raise
        if api.produtos_da_categoria(cid) or antes.get("subcategories"):
            raise ErroNuvemshop(409, "exclusão bloqueada: a categoria voltou a ter produtos/subcategorias")
        api.excluir_categoria(cid)
        return {"categoria": cid, "antes": antes, "resumo": f"'{texto_i18n(antes.get('name'))}' excluída"}
    raise ErroNuvemshop(0, f"ação desconhecida: {tipo}")


# ---------------------------------------------------------------- reversão
def reverter(arquivo: Path, api: NuvemshopAPI, *, log: Callable[[str], None] = print) -> Path:
    """Desfaz as ações `ok` de um diário.

    A árvore volta antes dos produtos: a Nuvemshop reinsere os ancestrais vigentes no PUT,
    então regravar o produto com a categoria ainda no pai novo cola de volta a categoria criada.
    Categorias excluídas são recriadas (nome, pai, SEO, descrição) e ganham ID novo; o mapa
    `id_antigo → id_novo` religa produtos e subcategorias.
    """
    dados = carregar_diario(Path(arquivo))
    destino = Path(arquivo).with_name(Path(arquivo).stem.replace("aplicacao", "reversao") + ".json")
    diario = Diario(destino, {"tipo": "reversao", "de": Path(arquivo).name, "store_id": api.store_id,
                              "iniciada_em": datetime.now().isoformat(timespec="seconds"), "status": "em_andamento"})
    mapa: dict[int, int] = {}
    diario.dados["mapa_ids"] = mapa
    remap = lambda ids: [mapa.get(i, i) for i in ids]  # noqa: E731
    ok = falhas = 0
    aplicadas = [a for a in dados["acoes"] if a.get("status") == "ok"]
    for acao in sorted(aplicadas, key=lambda a: (ORDEM_REVERSAO.index(ACAO_FASE[a["acao"]]), -a["seq"])):
        item: dict[str, Any] = {"seq": acao["seq"], "acao": f"reverter_{acao['acao']}"}
        try:
            tipo = acao["acao"]
            if tipo == "excluir" and not acao.get("ja_excluida"):
                antes = acao["antes"]
                extra = {}
                for k in ("description", "seo_title", "seo_description", "handle"):
                    v = antes.get(k)
                    v = {i: t for i, t in v.items() if t} if isinstance(v, dict) else v
                    if v:
                        extra[k] = v
                pai = antes.get("parent") or None
                cat, reutilizada = api.criar_categoria(texto_i18n(antes.get("name")), mapa.get(pai, pai), **extra)
                mapa[int(acao["categoria"])] = int(cat["id"])
                item["resumo"] = (f"recriada '{texto_i18n(antes.get('name'))}' id {acao['categoria']} → {cat['id']}"
                                  f" · handle {texto_i18n(cat.get('handle'))}")
                for pid, cats_antes in (acao.get("produtos_antes") or {}).items():  # exclusão de órfã
                    api.atualizar_produto(int(pid), categories=remap(cats_antes))
                if acao.get("produtos_antes"):
                    item["resumo"] += f" · {len(acao['produtos_antes'])} produto(s) religados"
            elif tipo == "arquivar_produto":
                ant = acao["antes"]
                vis = {k: ant[k] for k in ("visibility", "published") if k in ant}
                esperado = sorted(remap(ant["categories"]))
                api.atualizar_produto(acao["produto"], categories=remap(ant["categories"]), **vis)
                depois = api.obter_produto(acao["produto"])
                atual = _ids(depois.get("categories"))
                if atual != esperado:
                    raise ErroNuvemshop(409, f"categorias não restauradas (esperado {esperado}, atual {atual})")
                item["resumo"] = f"restaurado {_visibilidade(depois)} · categorias {atual}"
            elif tipo == "mover_produto":
                esperado = sorted(remap(acao["antes"]["categories"]))
                api.atualizar_produto(acao["produto"], categories=remap(acao["antes"]["categories"]))
                depois = api.obter_produto(acao["produto"])
                atual = _ids(depois.get("categories"))
                if atual != esperado:
                    raise ErroNuvemshop(409, f"categorias não restauradas (esperado {esperado}, atual {atual})")
                item["resumo"] = f"categorias restauradas {atual}"
            elif tipo == "reparentar":
                pai = acao["antes"]["parent"]
                api.atualizar_categoria(acao["categoria"], parent=mapa.get(pai, pai))
                depois = api.obter_categoria(acao["categoria"])
                item["resumo"] = f"pai restaurado → {depois.get('parent')} · nome '{texto_i18n(depois.get('name'))}'"
            elif tipo == "renomear":
                api.atualizar_categoria(acao["categoria"], name=acao["antes"]["name"])
                item["resumo"] = f"nome restaurado → {acao['antes']['nome']}"
            elif tipo == "criar" and not acao.get("reutilizada"):
                cid = acao["categoria"]
                if api.produtos_da_categoria(cid):
                    raise ErroNuvemshop(409, "categoria criada ainda tem produtos; não excluída")
                if api.obter_categoria(cid).get("subcategories"):
                    raise ErroNuvemshop(409, "categoria criada ainda tem subcategorias; não excluída")
                api.excluir_categoria(cid)
                item["resumo"] = f"categoria criada {cid} excluída"
            else:
                item["resumo"] = "nada a desfazer"
            item["status"] = "ok"
            ok += 1
        except ErroNuvemshop as exc:
            item.update(status="falha", erro=str(exc)[:300])
            falhas += 1
        diario.registrar(item)
        log(f"  {item['acao']} #{acao['seq']}: {item['status']} — {item.get('resumo') or item.get('erro')}")
    diario.dados.update(status="concluida" if not falhas else "concluida_com_falhas", ok=ok, falhas=falhas,
                        concluida_em=datetime.now().isoformat(timespec="seconds"))
    diario.gravar()
    return destino


def conferir_reversao(api: NuvemshopAPI, aplicacao: Path, reversao: Path) -> list[dict]:
    """Compara, ao vivo, cada entidade tocada com o estado 'antes' registrado no diário."""
    ap = carregar_diario(Path(aplicacao))
    rv = json.loads(Path(reversao).read_text(encoding="utf-8"))
    mapa = {int(k): v for k, v in (rv.get("mapa_ids") or {}).items()}
    remap = lambda ids: sorted(mapa.get(i, i) for i in ids)  # noqa: E731
    checks = []
    for a in ap["acoes"]:
        if a.get("status") != "ok":
            continue
        tipo = a["acao"]
        if tipo in ("mover_produto", "arquivar_produto"):
            atual = api.obter_produto(a["produto"])
            esperado = remap(a["antes"]["categories"])
            ok = _ids(atual.get("categories")) == esperado
            if tipo == "arquivar_produto":
                ok = ok and _visibilidade(atual) == {k: v for k, v in a["antes"].items() if k in ("visibility", "published")}
            checks.append({"seq": a["seq"], "acao": tipo, "ok": ok, "atual": {**_visibilidade(atual),
                           "categories": _ids(atual.get("categories"))}, "esperado": esperado})
        elif tipo in ("renomear", "reparentar"):
            atual = api.obter_categoria(a["categoria"])
            pai = a["antes"]["parent"]
            ok = (atual.get("parent") or None) == mapa.get(pai, pai) and texto_i18n(atual.get("name")) == a["antes"]["nome"] \
                and texto_i18n(atual.get("handle")) == a["antes"]["handle"]
            checks.append({"seq": a["seq"], "acao": tipo, "ok": ok, "parent": atual.get("parent"),
                           "handle": texto_i18n(atual.get("handle"))})
        elif tipo == "excluir" and not a.get("ja_excluida"):
            novo = mapa.get(int(a["categoria"]))
            atual = api.obter_categoria(novo) if novo else {}
            ok = bool(novo) and texto_i18n(atual.get("name")) == texto_i18n(a["antes"].get("name")) \
                and (atual.get("parent") or None) == (a["antes"].get("parent") or None)
            checks.append({"seq": a["seq"], "acao": tipo, "ok": ok, "id_novo": novo,
                           "handle_antes": texto_i18n(a["antes"].get("handle")), "handle_novo": texto_i18n(atual.get("handle"))})
        elif tipo == "criar" and not a.get("reutilizada"):
            try:
                api.obter_categoria(a["categoria"])
                checks.append({"seq": a["seq"], "acao": tipo, "ok": False, "erro": "categoria criada ainda existe"})
            except ErroNuvemshop as exc:
                checks.append({"seq": a["seq"], "acao": tipo, "ok": exc.status == 404})
    return checks


def executar_piloto(*, log: Callable[[str], None] = print) -> dict[str, Any]:
    from wago.taxonomia import modelo
    from wago.taxonomia.inventario import gerar_snapshot, salvar_snapshot

    planos = sorted((modelo.TAXONOMIA / "planos").glob("plano-*.json"), key=lambda p: p.stat().st_mtime)
    if not planos:
        raise SystemExit("Nenhum plano encontrado. Rode `taxonomia plano` primeiro.")
    plano = json.loads(planos[-1].read_text(encoding="utf-8"))
    api = NuvemshopAPI.do_env()
    log("Snapshot completo da loja antes da escrita (referência do rollback)...")
    snapshot = gerar_snapshot(api, log=lambda m: None)
    caminho_snap = salvar_snapshot(snapshot)
    log(f"  snapshot: {caminho_snap.name} ({len(snapshot['categorias'])} categorias, {len(snapshot['produtos'])} produtos)")
    acoes = selecionar_piloto(plano, snapshot)
    log(f"Piloto: {len(acoes)} ação(ões) do plano {planos[-1].name}: "
        + ", ".join(f"#{a['seq']} {a['acao']}" for a in acoes))
    aplicacao = aplicar_acoes(api, acoes, plano_arquivo=planos[-1].name, snapshot_arquivo=caminho_snap.name, log=log)
    log(f"Diário da aplicação: {aplicacao}")
    return {"aplicacao": aplicacao, "snapshot": caminho_snap, "acoes": acoes}


def excluir_categorias_orfas(api: NuvemshopAPI, categorias: list[int], *, log: Callable[[str], None] = print,
                             destino: Path | None = None) -> Path:
    """Exclui categorias fora da taxonomia cujos produtos só as têm como ancestral órfão.

    Critério (autorizado pelo operador em 05/11/2026): todos os produtos vinculados já estão numa
    categoria final da taxonomia aprovada. O diário guarda as categorias de cada produto para o rollback.
    """
    from wago.taxonomia import modelo

    tax = modelo.carregar_aprovada()
    nos = {n["id_alvo"]: n for n in tax["nos"]}
    com_filhos = {n["pai"] for n in nos.values() if n.get("pai")}
    finais = {n["nuvemshop_id"] for i, n in nos.items() if n.get("nuvemshop_id") and i not in com_filhos}
    aprovadas = {n["nuvemshop_id"] for n in nos.values() if n.get("nuvemshop_id")}
    destino = destino or pasta_aplicacoes() / f"aplicacao-{datetime.now().strftime('%Y%m%dT%H%M%S')}-orfas.json"
    diario = Diario(destino, {"tipo": "aplicacao", "subtipo": "excluir_orfas", "store_id": api.store_id,
                              "iniciada_em": datetime.now().isoformat(timespec="seconds"), "status": "em_andamento"})
    ok = falhas = 0
    for seq, cid in enumerate(categorias, 1):
        item: dict[str, Any] = {"seq": seq, "acao": "excluir", "categoria": cid}
        try:
            if cid in aprovadas:
                raise ErroNuvemshop(409, "categoria pertence à taxonomia aprovada")
            antes = api.obter_categoria(cid)
            if antes.get("subcategories"):
                raise ErroNuvemshop(409, f"tem {len(antes['subcategories'])} subcategoria(s)")
            produtos = api.listar_produtos(campos="id,categories,published", category_id=cid)
            sem_final = [p["id"] for p in produtos if not (set(_ids(p.get("categories"))) & finais)]
            if sem_final:
                raise ErroNuvemshop(409, f"{len(sem_final)} produto(s) sem categoria final aprovada: {sem_final[:5]}")
            api.excluir_categoria(cid)
            try:
                api.obter_categoria(cid)
                raise ErroNuvemshop(409, "categoria ainda existe após o DELETE")
            except ErroNuvemshop as exc:
                if exc.status != 404:
                    raise
            item.update(status="ok", antes=antes, produtos_antes={str(p["id"]): _ids(p.get("categories")) for p in produtos},
                        resumo=f"'{texto_i18n(antes.get('name'))}' excluída ({len(produtos)} vínculo(s) órfão(s))")
            ok += 1
        except ErroNuvemshop as exc:
            item.update(status="falha", erro=str(exc)[:300])
            falhas += 1
        diario.registrar(item)
        log(f"  #{seq} excluir órfã {cid}: {item['status']} — {item.get('resumo') or item.get('erro')}")
    diario.dados.update(status="concluida" if not falhas else "concluida_com_falhas", ok=ok, falhas=falhas,
                        concluida_em=datetime.now().isoformat(timespec="seconds"))
    diario.gravar()
    return destino


def registrar_ids_criados(arquivo: Path) -> int:
    """Grava na taxonomia aprovada o `nuvemshop_id` das categorias criadas (evita recriar no próximo plano)."""
    from wago.taxonomia import modelo

    refs = carregar_diario(Path(arquivo)).get("refs") or {}
    caminho = modelo.arq_aprovada()
    tax = json.loads(caminho.read_text(encoding="utf-8"))
    n = 0
    for no in tax["nos"]:
        cid = refs.get(f"novo:{no['id_alvo']}")
        if cid and not no.get("nuvemshop_id"):
            no["nuvemshop_id"] = int(cid)
            n += 1
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(tax, ensure_ascii=False, indent=1), encoding="utf-8")
    from wago.taxonomia.motor_universal import replace_robusto
    replace_robusto(tmp, caminho)
    return n


def _antes_do_snapshot(snapshot: dict) -> dict[int, dict]:
    return {p["id"]: {"categories": list(p.get("categorias") or []), "published": bool(p.get("publicado")),
                       "categorias": list(p.get("categorias") or []), "publicado": p.get("publicado")}
            for p in snapshot["produtos"]}


def aplicar_plano_atual(*, log: Callable[[str], None] = print, retomar: Path | None = None,
                        cancelado: Callable[[], bool] | None = None) -> Path:
    """Aplica o plano mais recente. Não abre execução no painel: quem chama registra o progresso."""
    from wago.taxonomia import modelo
    from wago.taxonomia.inventario import gerar_snapshot, salvar_snapshot

    planos = sorted((modelo.TAXONOMIA / "planos").glob("plano-*.json"), key=lambda p: p.stat().st_mtime)
    if not planos:
        raise SystemExit("Nenhum plano encontrado. Rode `taxonomia plano` primeiro.")
    plano = json.loads(planos[-1].read_text(encoding="utf-8"))
    acoes = [a for fase in ORDEM for a in plano["fases"][fase]]
    api = NuvemshopAPI.do_env(cancelado=cancelado)
    log(f"Aplicação completa do plano {planos[-1].name}: {len(acoes)} ação(ões). Snapshot de segurança...")
    snapshot = gerar_snapshot(api, log=lambda m: None)
    caminho_snap = salvar_snapshot(snapshot)
    log(f"Snapshot antes da escrita: {caminho_snap.name} ({len(snapshot['produtos'])} produtos)")
    destino = aplicar_acoes(api, acoes, plano_arquivo=planos[-1].name, snapshot_arquivo=caminho_snap.name,
                            log=log, cancelado=cancelado, antes_produtos=_antes_do_snapshot(snapshot),
                            retomar=retomar, progresso_cada=100)
    diario = json.loads(destino.read_text(encoding="utf-8"))
    n_ids = registrar_ids_criados(destino)
    if n_ids:
        log(f"{n_ids} categoria(s) criada(s) registradas na taxonomia (nuvemshop_id).")
    mensagem = (f"ok {diario.get('ok')} · falhas {diario.get('falhas')} · puladas {diario.get('puladas')}"
                f" · diário {destino.name}")
    log(f"Aplicação finalizada: {mensagem}")
    return destino


def executar_aplicacao_completa(*, log: Callable[[str], None] = print, retomar: Path | None = None,
                                cancelado: Callable[[], bool] | None = None) -> Path:
    """Aplica o plano mais recente inteiro. Progresso e falhas também vão para a fila/eventos do dashboard."""
    import uuid

    from wago.config import STATE
    from wago.dashboard.store import Store
    from wago.taxonomia import modelo

    planos = sorted((modelo.TAXONOMIA / "planos").glob("plano-*.json"), key=lambda p: p.stat().st_mtime)
    if not planos:
        raise SystemExit("Nenhum plano encontrado. Rode `taxonomia plano` primeiro.")
    store = Store(STATE / "dashboard.sqlite")
    ident = uuid.uuid4().hex[:12]
    store.criar_execucao(ident, "tax-aplicar", json.dumps({"plano": planos[-1].name}))
    etapa_id = store.iniciar_etapa(ident, "tax-aplicar")

    def log_dash(msg: str) -> None:
        log(msg)
        nivel = "erro" if ": falha" in msg else "aviso" if ": pulada" in msg else "info"
        store.evento(ident, "tax-aplicar", nivel, msg[:900])

    status, mensagem, registros = "falha", "", 0
    try:
        destino = aplicar_plano_atual(log=log_dash, retomar=retomar, cancelado=cancelado)
        diario = json.loads(destino.read_text(encoding="utf-8"))
        registros = diario.get("ok", 0)
        status = {"concluida": "concluida", "cancelada": "cancelada"}.get(diario["status"], "concluida_com_avisos")
        mensagem = (f"ok {diario.get('ok')} · falhas {diario.get('falhas')} · puladas {diario.get('puladas')}"
                    f" · diário {destino.name}")
        return destino
    except BaseException as exc:
        mensagem = f"{type(exc).__name__}: {exc}"[:500]
        store.evento(ident, "tax-aplicar", "erro", mensagem)
        raise
    finally:
        store.fechar_etapa(etapa_id, status=status, registros=registros, mensagem=mensagem)
        store.fechar_execucao(ident, status=status, registros=registros, mensagem=mensagem,
                              codigo=0 if status.startswith("concluida") else 1, arquivos="[]")


# ---------------------------------------------------------------- CLI provider-agnostic
def _registrar_pausa_bling(diario, exc, log):
    tipo = exc.tipo_limite
    if tipo in ("diario", "diario_local"):
        motivo = "Cota diária atingida" if tipo == "diario" else "Limite ou bloqueio diário local atingido"
    elif tipo == "transitorio":
        motivo = "429 transitório persistente após as tentativas do cliente"
    else:
        motivo = "429 indeterminado; cota diária não confirmada"
    mensagem = f"{motivo}. O progresso foi salvo. Retomada depende de confirmação do operador."
    diario.dados.update(status="pausada", tipo_limite=tipo, motivo_pausa=mensagem, erro_pausa=str(exc))
    log(f"AVISO: {mensagem}")


def tax_aplicar_provider(
    provider: str,
    dry_run: bool = False,
    retomar: Path | None = None,
    *,
    log: Callable[[str], None] = print,
    cancelado: Callable[[], bool] | None = None,
    limite_diario: int | None = None,
    tamanho_lote: int = 50,
    pausa_lote: float = 30,
    snapshot_arquivo: Path | None = None,
) -> Path:
    """Aplica o plano mais recente no provider especificado (nuvemshop ou bling).

    Args:
        provider: Nome do provider ('nuvemshop' ou 'bling')
        dry_run: Se True, simula a aplicação sem alterações reais
        retomar: Diário de execução anterior para retomar
        log: Função de logging
    """
    from wago.taxonomia import modelo
    from wago.taxonomia.inventario import gerar_snapshot, salvar_snapshot
    from wago.marketplaces import criar_provider

    if provider not in ("nuvemshop", "bling"):
        raise SystemExit(f"Provider inválido: {provider}. Use 'nuvemshop' ou 'bling'.")

    padrao = "plano-bling-*.json" if provider == "bling" else "plano-[0-9]*.json"
    planos = sorted((modelo.TAXONOMIA / "planos").glob(padrao), key=lambda p: p.stat().st_mtime)
    if not planos:
        raise SystemExit("Nenhum plano encontrado. Rode `taxonomia plano` primeiro.")
    plano = json.loads(planos[-1].read_text(encoding="utf-8"))
    if plano.get("provider", provider) != provider:
        raise ValueError(f"Plano não pertence ao provider {provider}")
    acoes = [a for fase in ORDEM for a in plano["fases"][fase]]

    # Valida plano para o provider (Bling não aceita reparentar)
    from wago.taxonomia.plano_validator import validar_plano
    try:
        validar_plano(plano, provider)
    except ValueError as exc:
        raise SystemExit(f"Plano inválido para {provider}: {exc}") from exc

    if provider == "bling":
        snapshot_arquivo = snapshot_arquivo or plano.get("snapshot_antes")
    if snapshot_arquivo is not None and provider != "bling":
        raise ValueError("--snapshot é exclusivo do Bling")

    if dry_run:
        log(f"[DRY-RUN] Simulação: {len(acoes)} ação(ões) do plano {planos[-1].name}")
        if provider == "bling":
            from wago.marketplaces.bling_provider import BlingProvider

            ids = [a["produto"] for a in acoes if a["acao"] in ("mover_produto", "arquivar_produto")]
            try:
                snapshot = gerar_snapshot_parcial(BlingProvider(None), ids, snapshot_arquivo=snapshot_arquivo,
                                                  ignorar_ausentes=True, dry_run=True)
            except ValueError as exc:
                raise SystemExit(f"Simulação bloqueada antes de qualquer chamada à API: {exc}") from exc
            log(f"[DRY-RUN] Snapshot: {snapshot['requisicoes_api_estimadas']} requisições API estimadas (1 sonda, 0 GETs individuais; {len(snapshot['ausentes_cache'])} ausentes ignorados).")
            produtos_cache = {p["id"] for p in snapshot["produtos"]}
            escritas = sum(a["acao"] in ("mover_produto", "arquivar_produto") and a["produto"] in produtos_cache for a in acoes)
            log(f"[DRY-RUN] Produtos: {escritas} PATCH estimados antes de descontar checkpoints; 0 GETs individuais; sem fallback PUT.")
            log(f"  Máximo API incluindo retries/401: {snapshot['requisicoes_api_maximas']}. Executadas nesta simulação: 0.")
            log(f"  Fonte: {snapshot['fonte_snapshot']} · gerado em: {snapshot['snapshot_gerado_em']}")
            log(f"  {len(snapshot['produtos'])} produto(s) · {len(snapshot['categorias'])} categoria(s). Nenhuma autenticação ou escrita na loja.")
        for acao in acoes[:10] if provider == "bling" else acoes:
            log(f"  #{acao['seq']} {acao['acao']}")
        if provider == "bling" and len(acoes) > 10:
            log(f"  ... mais {len(acoes) - 10} ação(ões), não executadas.")
        return pasta_aplicacoes() / f"dry-run-{planos[-1].name}"

    provider_obj = criar_provider(provider)
    if provider == "bling":
        limiter = provider_obj.client.limiter
        limiter.cancelado = cancelado
        if limite_diario is not None:
            limiter.definir_limite(limite_diario)

    # Carrega taxonomia aprovada e bling_mapping se necessário (resolver antes
    # do snapshot: o snapshot cirúrgico do Bling precisa dos ids resolvidos)
    from wago.taxonomia.motor_universal import IDResolver, DiarioAgnostico

    tax_aprovada = modelo.carregar_aprovada()
    if tax_aprovada is None:
        raise SystemExit("Nenhuma taxonomia aprovada. Aprove-a primeiro.")

    bling_mapping = {}
    if provider == "bling":
        from wago.config import STATE
        # Priorizar o mapping usado pelo plano; manter IDs legados como fallback.
        mapping_real_path = STATE / "bling_mapping_real.json"
        mapping_path = STATE / "bling_mapping.json"
        if mapping_real_path.exists():
            bling_mapping = json.loads(mapping_real_path.read_text(encoding="utf-8"))
        if mapping_path.exists():
            bling_mapping.update(json.loads(mapping_path.read_text(encoding="utf-8")))

    resolver = IDResolver(provider, tax_aprovada, bling_mapping, {})

    # Carrega ou gera snapshot
    from wago.marketplaces.base import ErroRateLimit
    from wago.marketplaces.rate_limit import CanceladoBling

    try:
        if retomar:
            log(f"Retomando de {retomar.name}...")
            anterior = carregar_diario(retomar)
            snapshot_snap = anterior.get("snapshot_antes")
            if snapshot_snap and (TAXONOMIA_SNAPSHOTS / snapshot_snap).exists():
                snapshot = json.loads((TAXONOMIA_SNAPSHOTS / snapshot_snap).read_text(encoding="utf-8"))
                caminho_snap = TAXONOMIA_SNAPSHOTS / snapshot_snap
                log(f"Usando snapshot existente: {caminho_snap.name}")
            else:
                snapshot, caminho_snap = _snapshot_antes(provider_obj, provider, acoes, resolver, log, snapshot_arquivo=snapshot_arquivo)
        else:
            snapshot, caminho_snap = _snapshot_antes(provider_obj, provider, acoes, resolver, log, snapshot_arquivo=snapshot_arquivo)
        log(f"  snapshot: {caminho_snap.name} ({len(snapshot['categorias'])} categorias, {len(snapshot['produtos'])} produtos)")
    except (ErroRateLimit, CanceladoBling) as exc:
        if provider != "bling":
            raise
        from wago.taxonomia.motor_universal import DiarioAgnostico

        diario = DiarioAgnostico(pasta_aplicacoes() / f"aplicacao-bling-{time.time_ns()}.json", {
            "tipo": "aplicacao", "provider": "bling", "plano": planos[-1].name,
            "snapshot_antes": "", "status": "cancelada" if isinstance(exc, CanceladoBling) else "pausada",
            "retomada_de": retomar.name if retomar else None, "ok": 0,
        })
        if isinstance(exc, ErroRateLimit):
            _registrar_pausa_bling(diario, exc, log)
            diario.gravar()
        return diario.caminho

    acoes_do_plano = [a for fase in ORDEM for a in plano["fases"][fase]]

    diario = DiarioAgnostico(
        pasta_aplicacoes() / f"aplicacao-{provider}-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.json",
        {"tipo": "aplicacao", "provider": provider, "iniciada_em": datetime.now().isoformat(timespec="seconds"),
         "plano": planos[-1].name, "snapshot_antes": caminho_snap.name, "status": "em_andamento",
         "total_acoes": len(acoes_do_plano), "retomada_de": retomar.name if retomar else None,
         "produtos_nao_encontrados": snapshot.get("produtos_nao_encontrados", [])},
    )

    destino = aplicar_acoes_universal(
        provider_obj, acoes_do_plano, plano_arquivo=planos[-1].name,
        snapshot_arquivo=caminho_snap.name, log=log, retomar=retomar,
        antes_produtos=_antes_do_snapshot(snapshot), progresso_cada=100, diario=diario,
        cancelado=cancelado, tamanho_lote=tamanho_lote, pausa_lote=pausa_lote, resolver=resolver,
        produtos_ignorados={int(p["produto_id"]) for p in snapshot.get("produtos_nao_encontrados", [])},
    )
    log(f"Diário da aplicação: {destino}")
    return destino


def gerar_snapshot_universal(provider, *, log: Callable[[str], None] = print) -> dict:
    """Gera snapshot de categorias e produtos para qualquer provider."""
    from wago.taxonomia.inventario import normalizar_categoria, normalizar_produto

    log(f"Lendo categorias de {provider.nome}...")
    categorias = [normalizar_categoria(c) for c in provider.listar_categorias()]
    log(f"  {len(categorias)} categoria(s).")
    log(f"Lendo produtos de {provider.nome}...")
    produtos_raw = provider.listar_produtos()
    produtos = [
        normalizar_produto(p)
        for p in produtos_raw
    ]
    return {
        "versao": 1,
        "gerado_em": datetime.now().isoformat(timespec="seconds"),
        "store_id": provider.nome,
        "categorias": categorias,
        "produtos": produtos,
    }


def gerar_snapshot_parcial(
    provider, ids_produtos: list, *, snapshot_arquivo: Path | None = None,
    consultar_ausentes: bool = False, dry_run: bool = False, log: Callable[[str], None] = print,
    ignorar_ausentes: bool = False,
) -> dict:
    """Recorta o cache Bling, com até 50 consultas excepcionais opcionais.

    Cache antigo só é aceito por escolha explícita do operador.
    Dry-run estima a sonda e os GETs faltantes sem consultar a API.
    Marcado `parcial` para não ser confundido com um snapshot de inventário.
    """
    from wago.taxonomia.inventario import normalizar_categoria, normalizar_produto
    from wago.marketplaces.base import NaoEncontrado
    from wago.marketplaces.bling_provider import MAX_TENTATIVAS

    fonte, cache = provider.carregar_snapshot_cache(snapshot_arquivo)
    categorias = [normalizar_categoria({
        "id": c["id"], "name": c.get("nome"),
        "parent": c.get("pai_id", c.get("parent_id")),
    }) for c in cache["categorias"]]
    ids = {int(pid) for pid in ids_produtos}
    encontrados = {int(p["id"]): p for p in provider.listar_produtos(somente_cache=True, snapshot_arquivo=fonte)
                   if int(p["id"]) in ids}
    ausentes = sorted(ids - encontrados.keys())
    if ignorar_ausentes:
        consultar_ausentes = False
    estimadas = 1 if ignorar_ausentes else (1 + len(ausentes) if consultar_ausentes else 0)
    maximas = estimadas * (MAX_TENTATIVAS + 1)
    if ausentes and not consultar_ausentes and not ignorar_ausentes:
        raise ValueError(f"Snapshot local sem {len(ausentes)} produto(s) do plano: {', '.join(map(str, ausentes[:10]))}. Atualize o inventário; nenhuma chamada à API foi feita.")
    if consultar_ausentes and len(ausentes) > 50:
        raise ValueError(f"Snapshot: {len(ausentes)} consultas excepcionais; {estimadas} requisições estimadas ({maximas} com retries). Limite: 50 excepcionais. Revise o plano/cache; nenhuma chamada à API foi feita.")
    falhas = []
    if ignorar_ausentes and not dry_run:
        provider.verificar_conectividade()
    if ignorar_ausentes:
        log(f"Snapshot: {len(ausentes)} produto(s) ausente(s) do cache serão ignorados; 0 GETs individuais.")
    if consultar_ausentes and not dry_run:
        provider.verificar_conectividade()
        for pid in ausentes:
            try:
                encontrados[pid] = provider.obter_produto(pid)
            except NaoEncontrado as exc:
                mensagem = f"Snapshot: GET /produtos/{pid} — Produto não encontrado no Bling — {exc.mensagem}"
                log(mensagem)
                falhas.append({"produto_id": pid, "motivo": "Produto não encontrado no Bling",
                               "erro": str(exc), "em": datetime.now().isoformat(timespec="seconds")})
    produtos = []
    for p in encontrados.values():
        # canônico → formato do normalizador ("categorias" → "categories")
        produtos.append(normalizar_produto({
            "id": p["id"], "name": p.get("nome"),
            "categories": p.get("categorias"), "published": p.get("publicado"),
            "variants": [{"sku": sku} for sku in p.get("skus") or [p.get("sku")] if sku],
        }))
    return {
        "versao": 1,
        "parcial": True,
        "gerado_em": datetime.now().isoformat(timespec="seconds"),
        "store_id": provider.nome,
        "fonte_snapshot": str(fonte),
        "snapshot_gerado_em": cache.get("gerado_em"),
        "requisicoes_api_estimadas": estimadas,
        "requisicoes_api_maximas": maximas,
        "ausentes_cache": ausentes,
        "produtos_nao_encontrados": falhas,
        "categorias": categorias,
        "produtos": produtos,
    }


def _snapshot_antes(provider_obj, provider: str, acoes: list[dict], resolver, log, *, snapshot_arquivo=None):
    """Escolhe o tipo de snapshot pré-escrita: cirúrgico (Bling) ou completo."""
    from wago.taxonomia.inventario import salvar_snapshot

    if provider == "bling":
        ids_afetados = {
            resolver.resolver_acao(a)["produto"]
            for a in acoes
            if a["acao"] in ("mover_produto", "arquivar_produto")
        }
        log(f"Snapshot via cache: {len(ids_afetados)} produto(s) do plano + categorias; 1 sonda, 0 GETs individuais; ausentes serão ignorados.")
        opcoes = {"snapshot_arquivo": snapshot_arquivo} if snapshot_arquivo is not None else {}
        snapshot = gerar_snapshot_parcial(provider_obj, sorted(ids_afetados), ignorar_ausentes=True, log=log, **opcoes)
        log(f"  Snapshot: {snapshot['requisicoes_api_estimadas']} requisição(ões) estimada(s); máximo API com retries: {snapshot['requisicoes_api_maximas']}.")
        log(f"  Fonte: {snapshot['fonte_snapshot']} · gerado em: {snapshot['snapshot_gerado_em']}")
        carimbo = snapshot["gerado_em"].replace(":", "").replace("-", "")
        caminho = salvar_snapshot(snapshot, TAXONOMIA_SNAPSHOTS / f"antes-bling-{carimbo}.json")
        return snapshot, caminho
    log("Snapshot completo da loja antes da escrita (referência do rollback)...")
    snapshot = gerar_snapshot_universal(provider_obj, log=lambda m: None)
    return snapshot, salvar_snapshot(snapshot)


def aplicar_acoes_universal(
    provider,
    acoes: list[dict],
    *,
    plano_arquivo: str,
    snapshot_arquivo: str,
    log: Callable[[str], None] = print,
    cancelado: Callable[[], bool] | None = None,
    destino: Path | None = None,
    antes_produtos: dict[int, dict] | None = None,
    retomar: Path | None = None,
    progresso_cada: int = 0,
    diario: DiarioAgnostico | None = None,
    tamanho_lote: int = 50,
    pausa_lote: float = 30,
    resolver=None,
    produtos_ignorados: set[int] | None = None,
) -> Path:
    """Executa ações isoladamente usando AplicadorUniversal (provider-agnostic).

    Args:
        provider: Provider que executa as ações
        acoes: Lista de ações do plano
        plano_arquivo: Nome do arquivo do plano
        snapshot_arquivo: Nome do arquivo do snapshot
        log: Função de logging
        cancelado: Função que retorna True para cancelar execução
        destino: Caminho do arquivo de saída (padrão: timestamp)
        antes_produtos: Estado anterior dos produtos (do snapshot)
        retomar: Diário anterior para retomar
        progresso_cada: Log de progresso a cada N ações
        diario: Diário agnóstico (criado se não fornecido)
    """
    import time

    from wago.marketplaces.rate_limit import CanceladoBling, esperar_cancelavel
    from wago.taxonomia.motor_universal import AplicadorUniversal, ORDEM as ORDEM_UNIVERSAL

    if diario is None:
        diario = DiarioAgnostico(
            destino or pasta_aplicacoes() / f"aplicacao-{datetime.now().strftime('%Y%m%dT%H%M%S')}.json",
            {"tipo": "aplicacao", "provider": provider.nome, "iniciada_em": datetime.now().isoformat(timespec="seconds"),
             "plano": plano_arquivo, "snapshot_antes": snapshot_arquivo, "status": "em_andamento",
             "total_acoes": len(acoes), "retomada_de": retomar.name if retomar else None},
        )

    # Se retomar, carrega refs e acoes concluídas
    refs: dict[str, int] = diario.dados.get("refs", {})
    feitas: set[int] = set()
    if retomar:
        anterior = carregar_diario(retomar)
        refs.update(anterior.get("refs") or {})
        feitas = {a["seq"] for a in anterior.get("acoes", []) if a.get("status") == "ok"}
        log(f"Retomando de {retomar.name}: {len(feitas)} ação(ões) já concluídas serão puladas.")

    # Carrega resolver do diário via IDResolver (já sincronizado em cada iteração)
    from wago.taxonomia import modelo

    if resolver is None:
        tax_aprovada = modelo.carregar_aprovada()
        if tax_aprovada is None:
            raise SystemExit("Nenhuma taxonomia aprovada. Aprove-a primeiro.")

        from wago.config import STATE
        bling_mapping = {}
        if provider.nome == "bling":
            mapping_path = STATE / "bling_mapping.json"
            if mapping_path.exists():
                bling_mapping = json.loads(mapping_path.read_text(encoding="utf-8"))

        resolver = IDResolver(provider.nome, tax_aprovada, bling_mapping, refs)
    resolver.diario_refs = refs
    bling = provider.nome == "bling"
    if bling:
        import hashlib
        from wago.marketplaces.rate_limit import CanceladoBling, esperar_cancelavel
        from wago.taxonomia.confirmacoes_bling import carregar_progresso, salvar_progresso

        if tamanho_lote < 1 or pausa_lote < 0:
            raise ValueError("Tamanho do lote e pausa inválidos")
        conta = getattr(getattr(getattr(provider, "client", None), "limiter", None), "conta", "principal")
        chave_plano = hashlib.sha256(json.dumps([plano_arquivo, acoes, resolver.bling_mapping], sort_keys=True).encode()).hexdigest()
        anteriores = carregar_progresso(conta, chave_plano)
        if retomar:
            anterior = carregar_diario(retomar)
            if anterior.get("chave_plano", chave_plano) == chave_plano and anterior.get("conta", conta) == conta:
                anteriores = [*anterior.get("acoes", []), *anteriores]
            else:
                refs.clear()
                log("Plano ou conta mudou: os checkpoints anteriores não serão reutilizados.")
        concluidas = {a["seq"]: a for a in anteriores if a.get("status") == "ok" and a.get("acao") != "verificar_vazia"}
        feitas = set(concluidas)
        diario.dados.update(chave_plano=chave_plano, conta=conta)
        for anterior in concluidas.values():
            diario.registrar(anterior)
            salvar_progresso(conta, chave_plano, anterior)
            if anterior.get("ref") and anterior.get("categoria"):
                refs[anterior["ref"]] = anterior["categoria"]
        diario.dados["refs"] = refs
        diario.gravar()
        # Cache de categorias por execução: cada ação de categoria re-listava
        # tudo paginado. Invalidado após criar/renomear/excluir.
        cats_cache: dict[str, Any] = {"v": None}

        def cats_fn():
            if cats_cache["v"] is None:
                cats_cache["v"] = provider.listar_categorias()
            return cats_cache["v"]

        tem_produtos_fn = getattr(provider, "categoria_tem_produtos", None)
    else:
        cats_fn = tem_produtos_fn = None
    ignorados = {str(pid) for pid in produtos_ignorados or ()}
    no_lote = 0

    ok = falhas = puladas = 0
    por_fase: Counter = Counter()
    verificacoes_falhas: set[int] = set()

    # Sequência de exclusão (para pular excluir se verificação falhou)
    seq_excluir = {a["categoria"]: a["seq"] for a in acoes if a.get("acao") == "excluir"}

    def chave(a: dict) -> tuple:
        if a["acao"] == "verificar_vazia" and a.get("categoria") in seq_excluir:
            return (ORDEM_UNIVERSAL.index("excluir"), seq_excluir[a["categoria"]], 0)
        return (ORDEM_UNIVERSAL.index(ACAO_FASE.get(a["acao"], "criar")), a.get("seq", 0), 1)

    ordenadas = sorted(acoes, key=chave)
    inicio = time.monotonic()

    for n, acao in enumerate(ordenadas, 1):
        if cancelado and cancelado():
            diario.dados["status"] = "cancelada"
            log("Cancelamento pedido: parando após a ação atual (o diário permite retomar).")
            break
        if acao["seq"] in feitas:
            continue
        if bling and no_lote >= tamanho_lote:
            diario.dados["progresso"] = {"ok": ok, "falhas": falhas, "puladas": puladas}
            diario.gravar()
            log(f"Lote de {no_lote} produtos concluído. Pausa de {pausa_lote:g}s; cancelamento disponível.")
            try:
                esperar_cancelavel(pausa_lote, cancelado)
            except CanceladoBling:
                diario.dados["status"] = "cancelada"
                break
            no_lote = 0
        item: dict[str, Any] = {"seq": acao["seq"], "acao": acao["acao"], "em": datetime.now().isoformat(timespec="seconds")}
        if bling and str(acao.get("produto")) in ignorados:
            item.update(status="pulada", produto=acao["produto"], erro="Produto não encontrado no Bling (404 no snapshot)")
            puladas += 1
        elif (bling and acao["acao"] in ("mover_produto", "arquivar_produto")
              and acao.get("produto") not in (antes_produtos or {})):
            item.update(status="pulada", produto=acao["produto"], erro="Produto ausente do snapshot; nenhuma consulta individual ou escrita")
            puladas += 1
        elif acao["acao"] == "excluir" and acao.get("categoria") in verificacoes_falhas:
            item.update(status="pulada", erro="verificação de categoria vazia falhou: exclusão não executada")
            puladas += 1
        else:
            from wago.marketplaces.base import ErroRateLimit
            from wago.taxonomia.motor_universal import detalhar_erro

            tentativa_429 = 0
            while True:
                try:
                    # Traduz IDs
                    acao_traduzida = resolver.resolver_acao(acao)
                    # Executa ação via provider
                    resultado = _executar_acao_universal(
                        provider, acao_traduzida, antes_produtos or {},
                        categorias_fn=cats_fn, tem_produtos_fn=tem_produtos_fn)
                    item.update(resultado)
                    item["status"] = "ok"
                    ok += 1
                    if cats_fn and acao["acao"] in ("criar", "renomear", "excluir"):
                        cats_cache["v"] = None
                    # Captura refs de ações 'criar'
                    if acao["acao"] == "criar" and "categoria" in resultado:
                        ref = acao.get("ref")
                        if ref and ref.startswith("novo:"):
                            refs[ref] = resultado["categoria"]
                            diario.dados["refs"][ref] = resultado["categoria"]
                    break
                except CanceladoBling:
                    diario.dados["status"] = "cancelada"
                    break
                except ErroRateLimit as exc:
                    if bling:
                        diario.dados["proxima_seq"] = acao["seq"]
                        item.update(status="pausada", **detalhar_erro(
                            exc, provider.nome, acao, (antes_produtos or {}).get(acao.get("produto"))))
                        diario.registrar(item)
                        _registrar_pausa_bling(diario, exc, log)
                        break
                    tentativa_429 += 1
                    if tentativa_429 > 3 or (cancelado and cancelado()):
                        item.update(status="falha", **detalhar_erro(
                            exc, provider.nome, acao, (antes_produtos or {}).get(acao.get("produto"))))
                        falhas += 1
                        if acao["acao"] == "verificar_vazia":
                            verificacoes_falhas.add(acao["categoria"])
                        # Cota esgotada não resolve no tempo de uma ação: pausa
                        # a aplicação inteira em vez de falhar as próximas ~30 mil.
                        diario.dados["status"] = "pausada"
                        log(f"Cota do Bling esgotada na ação #{acao['seq']} — pausando a aplicação. "
                            "O diário permite retomar quando a cota renovar.")
                        break
                    espera = min(60, 15 * tentativa_429)
                    log(f"  #{acao['seq']} {acao['acao']}: limite do Bling (429) — nova tentativa em {espera}s ({tentativa_429}/3)")
                    time.sleep(espera)
                except Exception as exc:  # noqa: BLE001
                    item.update(status="falha", **detalhar_erro(
                        exc, provider.nome, acao, (antes_produtos or {}).get(acao.get("produto"))))
                    corpo = getattr(exc, "corpo", None)
                    if bling and isinstance(corpo, dict) and corpo.get("tipo") == "falha_rede":
                        item.update(produto=acao.get("produto"), falha_rede=item["corpo_sanitizado"])
                    falhas += 1
                    if acao["acao"] == "verificar_vazia":
                        verificacoes_falhas.add(acao["categoria"])
                    break

        if bling and diario.dados.get("status") in ("pausada", "cancelada"):
            break
        por_fase[f"{ACAO_FASE.get(acao['acao'], 'criar')}:{item['status']}"] += 1
        if bling and item["status"] == "ok":
            salvar_progresso(conta, chave_plano, item)
        diario.registrar(item)
        if bling and acao["acao"] in ("mover_produto", "arquivar_produto"):
            no_lote += 1
        if diario.dados.get("status") == "pausada":
            break
        if item["status"] != "ok" or not progresso_cada:
            log(f"  #{acao['seq']} {acao['acao']}: {item['status']}"
                + (f" — {item.get('resumo')}" if item.get("resumo") and item["status"] == "ok" else "")
                + (f" — {item.get('erro')}" if item.get("erro") else ""))
        if progresso_cada and (n % progresso_cada == 0 or n == len(ordenadas)):
            decorrido = time.monotonic() - inicio
            ritmo = n / max(decorrido, 1)
            restante = (len(ordenadas) - n) / max(ritmo, 0.01)
            log(f"Progresso: {n}/{len(ordenadas)} ({100 * n / len(ordenadas):.1f}%) · ok {ok} · falhas {falhas}"
                f" · puladas {puladas} · fase {ACAO_FASE.get(acao['acao'], 'criar')} · ~{restante / 60:.0f} min restantes")
            diario.dados["progresso"] = {"feitas": n, "ok": ok, "falhas": falhas, "puladas": puladas}
            diario.gravar()

    diario.dados.update(
        status=diario.dados.get("status") if diario.dados.get("status") in ("cancelada", "pausada")
        else ("concluida" if not falhas and not puladas else "concluida_com_falhas"),
        concluida_em=datetime.now().isoformat(timespec="seconds"), ok=ok, falhas=falhas,
        puladas=puladas, por_fase=dict(por_fase)
    )
    if bling:
        from wago.taxonomia.motor_universal import replace_robusto

        diario.gravar()
        falhas_rede = [{"produto": a["produto"], "seq": a["seq"], "erro": a["erro"],
                        **a["falha_rede"]} for a in diario.acoes
                       if a.get("falha_rede") and a.get("produto") is not None]
        relatorio = diario.caminho.parent / diario.caminho.stem / "falhas-rede-bling.json"
        relatorio.parent.mkdir(parents=True, exist_ok=True)
        tmp = relatorio.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "provider": "bling", "plano": plano_arquivo, "diario": diario.caminho.name,
            "status": diario.dados["status"], "gerado_em": datetime.now().isoformat(timespec="seconds"),
            "aviso": "Resultado remoto incerto após falha de rede; conferir antes de reaplicar.",
            "ids": sorted({a["produto"] for a in falhas_rede}), "falhas": falhas_rede,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_robusto(tmp, relatorio)
        diario.dados["falhas_rede_arquivo"] = relatorio.relative_to(diario.caminho.parent).as_posix()
        log(f"Falhas de rede Bling: {len(falhas_rede)} produto(s); relatório: {relatorio}")
    diario.gravar()
    return diario.caminho


def _executar_acao_universal(provider, acao: dict, antes_produtos: dict[int, dict],
                             *, categorias_fn=None, tem_produtos_fn=None) -> dict:
    """Executa uma única ação via provider universal.

    `categorias_fn` (cache de categorias por execução) e `tem_produtos_fn`
    (sonda idCategoria+limite=1) são os caminhos leves do Bling — sem eles
    cada ação refazia listagens paginadas completas (Nuvemshop mantém o
    comportamento original).
    """
    from wago.marketplaces.base import ErroMarketplace

    tipo = acao["acao"]
    cats = categorias_fn or getattr(provider, "listar_categorias", None)

    if tipo == "criar":
        dados = {"nome": acao["nome"], "pai_id": acao.get("pai"), "descricao": acao.get("descricao", "")}
        cat = provider.criar_categoria(dados)
        return {"categoria": int(cat["id"]), "ref": acao.get("ref"), "reutilizada": cat.get("reutilizada", False),
                "depois": {"nome": cat["nome"], "pai": cat.get("pai_id"), "descricao": cat.get("descricao", "")},
                "resumo": f"'{acao['nome']}' → id {cat['id']}{' (reutilizada)' if cat.get('reutilizada') else ''}"}

    if tipo == "renomear":
        cid = acao["categoria"]
        antes = cats()
        antes_cat = next((c for c in antes if c["id"] == cid), {})
        if categorias_fn:
            # Bling: o retorno do PUT já é a categoria canônica atualizada —
            # não precisa re-listar o catálogo de categorias.
            depois_cat = provider.atualizar_categoria(cid, {"nome": acao["nome"]})
        else:
            provider.atualizar_categoria(cid, {"nome": acao["nome"]})
            depois = provider.listar_categorias()
            depois_cat = next((c for c in depois if c["id"] == cid), {})
        return {"categoria": cid, "antes": {"nome": antes_cat.get("nome")}, "depois": {"nome": depois_cat.get("nome")},
                "resumo": f"{antes_cat.get('nome')} → {depois_cat.get('nome')}"}

    if tipo == "reparentar":
        # Bling não suporta reparentar - validado pelo plano_validator
        cid = acao["categoria"]
        antes = provider.listar_categorias()
        antes_cat = next((c for c in antes if c["id"] == cid), {})
        # Tentativa de reparentar - Bling rejeita
        provider.atualizar_categoria(cid, {"pai_id": acao["para"]})
        depois = provider.listar_categorias()
        depois_cat = next((c for c in depois if c["id"] == cid), {})
        return {"categoria": cid, "antes": {"pai_id": antes_cat.get("pai_id")}, "depois": {"pai_id": depois_cat.get("pai_id")},
                "resumo": f"pai {antes_cat.get('pai_id')} → {depois_cat.get('pai_id')}"}

    if tipo == "mover_produto":
        pid = acao["produto"]
        antes = antes_produtos.get(pid, {}) if antes_produtos else {}
        atualizar = provider.atualizar_produto_parcial if provider.nome == "bling" else provider.atualizar_produto
        resultado = atualizar(pid, {"categorias": acao["para"]})
        if provider.nome == "bling":
            from wago.taxonomia.confirmacoes_bling import confirmar

            depois_prod = resultado or {"id": pid, "categorias": acao["para"]}
            confirmar(pid, depois_prod["categorias"])
        else:
            produtos = provider.listar_produtos()
            depois_prod = next((p for p in produtos if p["id"] == pid), {})
        return {"produto": pid, "antes": {"categorias": list(antes.get("categorias", []))},
                "depois": {"categorias": list(depois_prod.get("categorias", []))},
                "resumo": f"{list(antes.get('categorias', []))} → {list(depois_prod.get('categorias', []))}"}

    if tipo == "arquivar_produto":
        pid = acao["produto"]
        antes = antes_produtos.get(pid, {}) if antes_produtos else {}
        payload = {"publicado": False, "categorias": acao.get("categorias", list(antes.get("categorias", [])))}
        atualizar = provider.atualizar_produto_parcial if provider.nome == "bling" else provider.atualizar_produto
        resultado = atualizar(pid, payload)
        if provider.nome == "bling":
            depois_prod = resultado or {"id": pid, **payload}
        else:
            produtos = provider.listar_produtos()
            depois_prod = next((p for p in produtos if p["id"] == pid), {})
        return {"produto": pid, "antes": {"categorias": list(antes.get("categorias", [])), "publicado": antes.get("publicado", True)},
                "depois": {"categorias": list(depois_prod.get("categorias", [])), "publicado": depois_prod.get("publicado")},
                "resumo": f"arquivado: categorias {list(antes.get('categorias', []))} → {list(depois_prod.get('categorias', []))}"}

    if tipo == "verificar_vazia":
        cid = acao["categoria"]
        categorias = cats()
        cat = next((c for c in categorias if c["id"] == cid), None)
        if cat is None:
            return {"categoria": cid, "produtos": 0, "subcategorias": 0, "ja_ausente": True, "resumo": "categoria já não existe"}

        if tem_produtos_fn:
            # Bling: 1 GET idCategoria+limite=1 em vez da varredura do catálogo.
            tem_produtos = tem_produtos_fn(cid)
            produtos_na_cat = [1] if tem_produtos else []
        else:
            produtos = provider.listar_produtos()
            produtos_na_cat = [p for p in produtos if cid in p.get("categorias", [])]
        subcats = [c for c in categorias if c.get("pai_id") == cid]

        if produtos_na_cat or subcats:
            raise ErroMarketplace(409, f"categoria não está vazia: {len(produtos_na_cat)} produto(s), {len(subcats)} subcategoria(s)")

        return {"categoria": cid, "produtos": len(produtos_na_cat), "subcategorias": len(subcats), "resumo": "vazia confirmada"}

    if tipo == "excluir":
        cid = acao["categoria"]
        antes_cats = cats()
        antes_cat = next((c for c in antes_cats if c["id"] == cid), None)
        if antes_cat is None:
            return {"categoria": cid, "ja_excluida": True, "resumo": "já não existia"}

        # Verifica se tem produtos
        if tem_produtos_fn:
            tem_produtos = tem_produtos_fn(cid)
        else:
            produtos = provider.listar_produtos()
            tem_produtos = any(cid in p.get("categorias", []) for p in produtos)
        if tem_produtos:
            raise ErroMarketplace(409, f"exclusão bloqueada: categoria {cid} tem produtos vinculados")

        provider.deletar_categoria(cid)
        return {"categoria": cid, "antes": {"nome": antes_cat.get("nome")}, "resumo": f"'{antes_cat.get('nome')}' excluída"}

    raise ErroMarketplace(0, f"ação desconhecida: {tipo}")
