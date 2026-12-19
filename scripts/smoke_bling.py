from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from wago.config import OUT, ROOT
from wago.dashboard.taxonomia import (
    _carregar_bling_mapping, _itens_bloqueados_bling, _itens_diario_bling, _pendencia_bling,
)
from wago.marketplaces import criar_provider
from wago.marketplaces.base import ErroMarketplace
from wago.marketplaces.bling_provider import _dicionario, _ids_produto
from wago.marketplaces.rate_limit import INTERVALO_MINIMO, RateLimiter
from wago.taxonomia.motor_universal import classificar_erro, detalhar_erro, sanitizar_corpo


def selecionar(atuais, historicos, mapping, confirmados, por_bucket=5):
    if not 5 <= por_bucket <= 10:
        raise ValueError("Use de 5 a 10 itens por bucket.")
    buckets = {"variacao_invalida": [], "http_400": []}
    vistos = set(confirmados)
    for fonte, etapa in ((atuais, "ultima_execucao"), (historicos, "historico")):
        for original in fonte:
            pid = int(original["id"])
            if pid in vistos:
                continue
            vistos.add(pid)
            item = _pendencia_bling(original, etapa)
            bucket = ("variacao_invalida" if etapa == "historico" and item.get("causa") == "variacao_invalida"
                      else "http_400" if item.get("http_status") == 400 else None)
            categoria = mapping.get(item.get("categoria_id_alvo"))
            if bucket and isinstance(categoria, int) and not isinstance(categoria, bool) and categoria > 0:
                buckets[bucket].append({"produto_id": pid, "nome": original.get("nome") or "",
                                        "categoria_id": categoria, "categoria_id_alvo": item.get("categoria_id_alvo"),
                                        "categoria_nome": item.get("categoria_sugerida") or "", "bucket": bucket,
                                        "etapa_pendencia": etapa})
    faltantes = {b: len(itens) for b, itens in buckets.items() if len(itens) < por_bucket}
    if faltantes:
        raise ValueError(f"Candidatos elegíveis insuficientes; nenhuma execução autorizada: {faltantes}")
    return [item for itens in buckets.values() for item in itens[:por_bucket]]


def preparar(por_bucket):
    if Path.cwd().resolve() != ROOT.resolve():
        raise ValueError(f"Execute a partir da raiz do checkout: {ROOT}")
    banco = ROOT / "data/taxonomia/confirmacoes-bling.sqlite"
    with closing(sqlite3.connect(banco.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        confirmados = {int(pid) for pid, in con.execute("SELECT produto FROM confirmacoes")}
    return selecionar(_itens_diario_bling(), _itens_bloqueados_bling(),
                      _carregar_bling_mapping(), confirmados, por_bucket)


class PararSmoke(ErroMarketplace):
    pass


class SessaoSmoke:
    def __init__(self, session, permitidos, log):
        self.session = session
        self.permitidos = permitidos
        self.log = log

    def request(self, metodo, url, **kwargs):
        if metodo not in ("PATCH", "GET") or url not in self.permitidos:
            raise ValueError("Request fora do escopo do smoke test")
        endpoint = "/produtos/" + url.rsplit("/", 1)[-1]
        self.log({"evento": "request", "metodo": metodo, "endpoint": endpoint,
                  "payload": sanitizar_corpo(kwargs.get("json"))})
        kwargs["allow_redirects"] = False
        try:
            resposta = self.session.request(metodo, url, **kwargs)
        except Exception as exc:
            self.log({"evento": "erro_transporte", **detalhar_erro(exc, "bling", {"acao": metodo})})
            raise
        try:
            corpo = resposta.json()
        except ValueError:
            corpo = resposta.text
        status = resposta.status_code
        self.log({"evento": "response", "metodo": metodo, "endpoint": endpoint,
                  "http_status": status, "corpo_sanitizado": sanitizar_corpo(corpo),
                  "classificacao": classificar_erro(status) if status >= 400 else None,
                  "headers": {k: v for k, v in resposta.headers.items()
                              if k.lower() in ("retry-after", "x-ratelimit-remaining", "x-ratelimit-limit")}})
        if status in (403, 429):
            raise PararSmoke(status, "Smoke interrompido na primeira resposta 403/429", corpo)
        if 300 <= status < 400:
            raise PararSmoke(status, "Redirecionamento recusado no smoke test")
        return resposta


def executar(itens, provider, log):
    contagem = Counter(i.get("bucket") for i in itens)
    if set(contagem) != {"variacao_invalida", "http_400"} or any(not 5 <= n <= 10 for n in contagem.values()):
        raise ValueError("O smoke exige de 5 a 10 itens de cada bucket, sem lote completo.")
    ids = [i["produto_id"] for i in itens]
    if len(ids) != len(set(ids)) or any(not isinstance(i[k], int) or isinstance(i[k], bool) or i[k] <= 0
                                      for i in itens for k in ("produto_id", "categoria_id")):
        raise ValueError("IDs de produto/categoria inválidos ou produtos repetidos.")
    client = provider.client
    if provider.nome != "bling" or not isinstance(client.limiter, RateLimiter) or client.limiter.intervalo < INTERVALO_MINIMO:
        raise ValueError("Smoke exige o limiter Bling ativo com intervalo mínimo de 0,7s.")
    permitidos = {f"{client.url_base}/produtos/{pid}" for pid in ids}
    session = client.session
    client.session = SessaoSmoke(session, permitidos, log)
    resumo = {"confirmados": 0, "falhas": 0, "interrompido": None}
    try:
        for item in itens:
            pid, categoria = item["produto_id"], item["categoria_id"]
            log({"evento": "item", **item})
            try:
                antes = _dicionario(client.requisitar("GET", f"/produtos/{pid}"))
                if not any(chave in antes for chave in ("categoria", "categorias")):
                    raise ErroMarketplace(0, "Categoria anterior desconhecida; PATCH não executado")
                anteriores = _ids_produto(antes)
                log({"evento": "antes_patch", "produto_id": pid, "bucket": item["bucket"],
                     "categorias_anteriores": anteriores, "categorias_alvo": [categoria],
                     "rollback_categoria_vazia": "manual; não via PATCH simples" if not anteriores else None,
                     "capturado_em": datetime.now(timezone.utc).isoformat()})
                provider.atualizar_produto_parcial(pid, {"categorias": [categoria]})
                atual = _dicionario(client.requisitar("GET", f"/produtos/{pid}"))
                if _ids_produto(atual) != [categoria]:
                    raise ErroMarketplace(0, "Categoria divergente após PATCH", {"esperado": categoria, "atual": _ids_produto(atual)})
                resumo["confirmados"] += 1
                log({"evento": "resultado", "produto_id": pid, "status": "confirmado", "bucket": item["bucket"]})
            except ErroMarketplace as exc:
                resumo["falhas"] += 1
                log({"evento": "resultado", "bucket": item["bucket"], "status": "falha",
                     **detalhar_erro(exc, "bling", {"produto": pid, "acao": "smoke_categoria"})})
                if isinstance(exc, PararSmoke) or exc.status in (403, 429):
                    resumo["interrompido"] = exc.status
                    break
    finally:
        client.session = session
        log({"evento": "resumo", **resumo})
    return resumo


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepara smoke Bling de 5–10 itens por bucket; sem chamadas por padrão. "
                                     "Bling exige exatamente uma categoria alvo: listas vazias ou múltiplas são rejeitadas, nunca reduzidas à primeira.")
    parser.add_argument("--por-bucket", type=int, choices=range(5, 11), default=5)
    parser.add_argument("--executar", action="store_true", help="Efetua PATCH reais e GET de verificação, limitado aos candidatos selecionados.")
    args = parser.parse_args(argv)
    itens = preparar(args.por_bucket)
    print(json.dumps({"modo": "execução real" if args.executar else "preparação sem chamadas",
                      "regra_categorias": "Exatamente uma categoria alvo no Bling; rejeitar zero ou múltiplas, sem escolher a primeira.",
                      "rollback": "GET fresco e registro de categorias_anteriores/categorias_alvo antes de cada PATCH; não consultados no modo offline.",
                      "politica_categoria_vazia": "categorias: [] é estado válido (sem categoria) e permite PATCH; rollback para [] é manual, não via PATCH simples. Ausência das duas chaves categoria/categorias aborta o item.",
                      "total": len(itens), "itens": itens}, ensure_ascii=False, indent=2))
    if not args.executar:
        return 0
    pasta = OUT / "bling-smoke"
    pasta.mkdir(parents=True, exist_ok=True)
    destino = pasta / f"smoke-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.jsonl"
    with destino.open("x", encoding="utf-8") as arquivo:
        def log(evento):
            arquivo.write(json.dumps({"em": datetime.now(timezone.utc).isoformat(), **evento}, ensure_ascii=False) + "\n")
            arquivo.flush()
        resultado = executar(itens, criar_provider("bling"), log)
    print(f"Log sanitizado: {destino}")
    return 1 if resultado["falhas"] or resultado["interrompido"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
