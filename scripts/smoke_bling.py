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
        raise ValueError("Smoke exige o limiter Bling ativo com intervalo mínimo de 1s.")
    permitidos = {f"{client.url_base}/produtos/{pid}" for pid in ids}
    session = client.session
    observador = client.observador_http
    client.observador_http = log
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
        client.observador_http = observador
        log({"evento": "resumo", **resumo})
    return resumo


def pendencias_locais():
    if Path.cwd().resolve() != ROOT.resolve():
        raise ValueError(f"Execute a partir da raiz do checkout: {ROOT}")
    banco = ROOT / "data/taxonomia/confirmacoes-bling.sqlite"
    with closing(sqlite3.connect(banco.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        confirmados = {int(pid) for pid, in con.execute("SELECT produto FROM confirmacoes")}
    itens = {}
    for fonte, etapa in ((_itens_diario_bling(), "ultima_execucao"), (_itens_bloqueados_bling(), "historico")):
        for item in fonte:
            pid = int(item["id"])
            if pid not in confirmados:
                itens.setdefault(pid, _pendencia_bling(item, etapa))
    return list(itens.values())


def indicio_code93(valor):
    if isinstance(valor, dict):
        if str(valor.get("code")) == "93":
            return True
        if valor.get("formato") == "V" and "variacoes" in valor and not valor["variacoes"]:
            return True
        return any(indicio_code93(v) for v in valor.values())
    return isinstance(valor, list) and any(indicio_code93(v) for v in valor)


def carregar_evidencias():
    arquivos = list((ROOT / "data/taxonomia/normalizados").glob("snapshot-bling-normalizado-*.json"))
    snapshot = max(arquivos, key=lambda p: p.stat().st_mtime_ns)
    dados = json.loads(snapshot.read_text(encoding="utf-8"))
    evidencias = {int(p["id"]): {"produto": p, "fonte": str(snapshot), "em": dados.get("gerado_em"), "code93": False}
                  for p in dados["produtos"]}
    logs = [*(OUT / "bling-smoke").glob("*.jsonl"), *(OUT / "bling-lotes").glob("lote-*.jsonl")]
    eventos = []
    for caminho in logs:
        for linha in caminho.read_text(encoding="utf-8").splitlines():
            if linha.strip():
                evento = json.loads(linha)
                if evento.get("evento") == "response":
                    eventos.append((evento.get("em", ""), caminho, evento))
    for em, caminho, evento in sorted(eventos, key=lambda x: x[0]):
        pid = int(evento["endpoint"].rsplit("/", 1)[-1])
        anterior = evidencias.get(pid, {})
        instante = datetime.fromisoformat(em)
        observado = datetime.fromisoformat(anterior["em"]) if anterior.get("em") else None
        if observado and observado.tzinfo is None:
            from datetime import timedelta
            observado = observado.replace(tzinfo=timezone(timedelta(hours=-3)))
        if observado and instante < observado:
            continue
        corpo = evento.get("corpo_sanitizado")
        if evento["metodo"] == "GET" and evento["http_status"] == 200 and isinstance(corpo, dict):
            produto = corpo.get("data", corpo)
            evidencias[pid] = {"produto": produto, "fonte": str(caminho), "em": em, "code93": anterior.get("code93", False)}
        elif evento["metodo"] == "PATCH":
            if indicio_code93(corpo) or 200 <= evento["http_status"] < 300:
                evidencias[pid] = {**anterior, "fonte": str(caminho), "em": em, "code93": indicio_code93(corpo)}
    return str(snapshot), evidencias


def triar_400(itens, mapping, evidencias):
    grupos = {k: [] for k in ("ja_no_alvo", "candidato_patch", "suspeito_code93", "inconclusivo")}
    detalhes = []
    for item in itens:
        pid = int(item["id"])
        evidencia = evidencias.get(pid, {})
        produto = evidencia.get("produto") or {}
        alvo = mapping.get(item.get("categoria_id_alvo"))
        anteriores = _ids_produto(produto) if any(k in produto for k in ("categoria", "categorias")) else None
        suspeito = evidencia.get("code93") or indicio_code93(produto) or indicio_code93(item.get("corpo_sanitizado"))
        if suspeito:
            grupo = "suspeito_code93"
        elif not isinstance(alvo, int) or isinstance(alvo, bool) or alvo <= 0 or anteriores is None:
            grupo = "inconclusivo"
        else:
            grupo = "ja_no_alvo" if anteriores == [alvo] else "candidato_patch"
        grupos[grupo].append(pid)
        detalhes.append({"produto_id": pid, "grupo": grupo, "etapa_pendencia": item.get("etapa_pendencia"),
                         "categorias_anteriores": anteriores, "categorias_alvo": [alvo] if alvo else None,
                         "fonte": evidencia.get("fonte"), "observado_em": evidencia.get("em"),
                         "motivo_inconclusivo": "alvo ausente ou categoria anterior não observada" if grupo == "inconclusivo" else None})
    return {"total": len(itens), "contagens": {k: len(v) for k, v in grupos.items()}, "grupos": grupos, "itens": detalhes,
            "politica": "Triagem local não confirma produtos. Exigir GET fresco antes de confirmação ou PATCH; inconclusivos não são candidatos a PATCH sem essa leitura."}


def ids_forcados(texto):
    try:
        ids = tuple(int(v.strip()) for v in texto.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Informe de 1 a 7 IDs positivos separados por vírgula.") from exc
    if not 1 <= len(ids) <= 7 or len(set(ids)) != len(ids) or any(pid <= 0 for pid in ids):
        raise argparse.ArgumentTypeError("Informe de 1 a 7 IDs positivos únicos.")
    return ids


def code93_http(status, corpo):
    if status != 400 or not isinstance(corpo, dict) or not isinstance(corpo.get("error"), dict):
        return False
    erro = corpo["error"]
    campos = erro.get("fields")
    return any(isinstance(c, dict) and str(c.get("code")) == "93"
               for c in [erro, *(campos if isinstance(campos, list) else [])])


def preparar_drenagem(tamanho, *, forcar_ids=()):
    if not 1 <= tamanho <= 200:
        raise ValueError("Tamanho de lote deve estar entre 1 e 200; padrão 50, um lote por invocação.")
    forcados = set(forcar_ids)
    if len(forcados) != len(forcar_ids) or len(forcados) > 7 or any(not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 for pid in forcados):
        raise ValueError("O micro-lote aceita no máximo sete IDs positivos únicos.")
    if forcados and tamanho != len(forcados):
        raise ValueError("O tamanho do micro-lote deve coincidir com a lista explícita.")
    mapping = _carregar_bling_mapping()
    _, evidencias = carregar_evidencias()
    adiados = {pid for pid, e in evidencias.items() if e.get("code93")}
    ultimos = {}
    arquivos = sorted((OUT / "bling-lotes").glob("lote-*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name))
    for caminho in arquivos:
        anterior = json.loads(caminho.read_text(encoding="utf-8"))
        adiados.update(anterior.get("defeito_cadastro_manual", []))
        adiados.update(i["produto_id"] for i in anterior.get("resultados", []) if i.get("status") == "erro")
        ultimos.update({i["produto_id"]: i for i in anterior.get("resultados", [])})
    pendentes = pendencias_locais()
    ids_pendentes = {i["id"] for i in pendentes}
    preventivos = {pid for pid, i in ultimos.items() if i.get("status") == "defeito_cadastro_manual" and not i.get("http_status")}
    if forcados - (preventivos & ids_pendentes):
        raise ValueError("Forçar exige IDs ainda pendentes cujo último resultado foi preventivo, não erro HTTP ou confirmado.")
    plano = json.loads((ROOT / "data/taxonomia/planos/plano-bling-real.json").read_text(encoding="utf-8"))
    acoes = {int(a["produto"]): a for a in plano.get("fases", {}).get("mover", [])}
    elegiveis, sem_alvo = [], []
    for item in pendentes:
        if item.get("causa") != "variacao_invalida" or (forcados and item["id"] not in forcados) or (not forcados and item["id"] in adiados):
            continue
        alvo = mapping.get(item.get("categoria_id_alvo"))
        para = acoes.get(item["id"], {}).get("para")
        if not isinstance(para, list) or len(para) != 1 or para != [alvo] or not isinstance(alvo, int) or isinstance(alvo, bool) or alvo <= 0:
            sem_alvo.append(item["id"])
            continue
        elegiveis.append({"produto_id": item["id"], "categoria_id": alvo, "bucket": "variacao_invalida", "nome": item.get("nome")})
    if forcados and {i["produto_id"] for i in elegiveis} != forcados:
        raise ValueError("Todos os IDs forçados devem ser variações pendentes com alvo único validado no plano original.")
    return {"itens": elegiveis[:tamanho], "total_elegiveis": len(elegiveis), "adiados_revisao": sorted((adiados & ids_pendentes) - forcados),
            "sem_alvo_unico": sem_alvo, "forcar_ids": sorted(forcados),
            "politica": "Um único lote por execução; sem retry automático de erros. Forçar ignora somente a heurística dos IDs explícitos. Confirmações após GET coerente; manuais resolvidos saem da revisão ativa, preservando o histórico."}


def executar_lote(itens, provider, log, confirmar, *, forcar_ids=()):
    if not 1 <= len(itens) <= 200 or any(i.get("bucket") != "variacao_invalida" for i in itens):
        raise ValueError("A drenagem aceita somente variações históricas, de 1 a 200 itens por invocação.")
    ids = [i["produto_id"] for i in itens]
    if len(ids) != len(set(ids)) or any(not isinstance(i[k], int) or isinstance(i[k], bool) or i[k] <= 0
                                      for i in itens for k in ("produto_id", "categoria_id")):
        raise ValueError("IDs inválidos ou repetidos.")
    forcados = set(forcar_ids)
    if len(forcados) != len(forcar_ids) or len(forcados) > 7 or not forcados <= set(ids) or any(not isinstance(pid, int) or isinstance(pid, bool) for pid in forcados):
        raise ValueError("Forçar aceita até sete IDs positivos únicos pertencentes ao lote.")
    client = provider.client
    if provider.nome != "bling" or not isinstance(client.limiter, RateLimiter) or client.limiter.intervalo < INTERVALO_MINIMO:
        raise ValueError("Limiter Bling de 1s obrigatório.")
    session = client.session
    observador = client.observador_http
    client.observador_http = log
    client.session = SessaoSmoke(session, {f"{client.url_base}/produtos/{pid}" for pid in ids}, log)
    resumo = {"total": len(itens), "processados": 0, "sucesso": 0, "ja_no_alvo": 0, "code93": 0,
              "code93_preventivo": 0, "code93_http": 0, "manuais_resolvidos": [], "forcar_ids": sorted(forcados),
              "outros_erros": 0, "interrompido": None, "defeito_cadastro_manual": [], "resultados": []}
    try:
        for item in itens:
            pid, alvo = item["produto_id"], item["categoria_id"]
            log({"evento": "item", **item})
            resultado = {"produto_id": pid, "categorias_alvo": [alvo], "forcado": pid in forcados,
                         "patch_enviado": False, "get_verificado": False, "falso_positivo_heuristica": None}
            fase = "GET_antes"
            try:
                antes = _dicionario(client.requisitar("GET", f"/produtos/{pid}"))
                if not any(k in antes for k in ("categoria", "categorias")):
                    raise ErroMarketplace(0, "Categoria anterior desconhecida; PATCH não executado")
                anteriores = _ids_produto(antes)
                indicio = indicio_code93(antes)
                variacoes = antes.get("variacoes")
                resultado["categorias_anteriores"] = anteriores
                resultado["evidencia_get"] = {"formato": antes.get("formato"), "variacoes_presente": "variacoes" in antes,
                                              "variacoes_tipo": type(variacoes).__name__ if "variacoes" in antes else None,
                                              "variacoes_quantidade": len(variacoes) if isinstance(variacoes, (list, dict, str)) else None,
                                              "variacoes_falsa": not variacoes if "variacoes" in antes else None,
                                              "indicio_code93": indicio}
                if anteriores == [alvo]:
                    resultado.update(status="ja_no_alvo", get_verificado=True)
                elif indicio and pid not in forcados:
                    resultado.update(status="defeito_cadastro_manual", origem_indicio="get_preventivo",
                                     code93_confirmado=False, classificacao="dados_produto_validacao")
                else:
                    fase = "PATCH"
                    log({"evento": "antes_patch", "produto_id": pid, "bucket": item["bucket"],
                         "categorias_anteriores": anteriores, "categorias_alvo": [alvo],
                         "forcado": pid in forcados, "evidencia_get": resultado["evidencia_get"],
                         "rollback_categoria_vazia": "manual; não via PATCH simples" if not anteriores else None,
                         "capturado_em": datetime.now(timezone.utc).isoformat()})
                    resultado["patch_enviado"] = True
                    provider.atualizar_produto_parcial(pid, {"categorias": [alvo]})
                    fase = "GET_verificacao"
                    depois = _dicionario(client.requisitar("GET", f"/produtos/{pid}"))
                    if not any(k in depois for k in ("categoria", "categorias")) or _ids_produto(depois) != [alvo]:
                        raise ErroMarketplace(0, "GET de verificação divergente; não confirmar")
                    resultado.update(status="sucesso", get_verificado=True,
                                     falso_positivo_heuristica=True if pid in forcados and indicio else None)
                if resultado["status"] in ("sucesso", "ja_no_alvo"):
                    log({"evento": "verificado", **resultado})
                    confirmar(pid, [alvo])
                    resumo["sucesso"] += 1
                    resumo["ja_no_alvo"] += resultado["status"] == "ja_no_alvo"
                    if pid in forcados:
                        resumo["manuais_resolvidos"].append(pid)
            except ErroMarketplace as exc:
                real = fase == "PATCH" and code93_http(exc.status, exc.corpo)
                resultado.update(status="defeito_cadastro_manual" if real else "erro", fase_erro=fase,
                                 origem_indicio="patch_http_400_code93" if real else None, code93_confirmado=real,
                                 falso_positivo_heuristica=False if real and pid in forcados and resultado.get("evidencia_get", {}).get("indicio_code93") else None,
                                 **detalhar_erro(exc, "bling", {"produto": pid, "acao": "drenar_categoria"}))
                if isinstance(exc, PararSmoke) or exc.status in (403, 429):
                    resumo["interrompido"] = exc.status
            except Exception as exc:
                resultado.update(status="erro", **detalhar_erro(exc, "bling", {"produto": pid, "acao": "drenar_categoria"}))
                resumo["interrompido"] = "erro_inesperado_ou_confirmacao_local"
            if resultado["status"] == "defeito_cadastro_manual":
                resumo["code93"] += 1
                resumo["code93_preventivo"] += resultado.get("origem_indicio") == "get_preventivo"
                resumo["code93_http"] += resultado.get("code93_confirmado") is True
                resumo["defeito_cadastro_manual"].append(pid)
            elif resultado["status"] == "erro":
                resumo["outros_erros"] += 1
            resumo["processados"] += 1
            resumo["resultados"].append(resultado)
            log({"evento": "resultado", "bucket": item["bucket"], **resultado})
            if resumo["interrompido"] is not None:
                break
    finally:
        client.session = session
        client.observador_http = observador
        log({"evento": "resumo_lote", **resumo})
    return resumo


def gravar_relatorio(dados, prefixo):
    pasta = OUT / "bling-lotes"
    pasta.mkdir(parents=True, exist_ok=True)
    destino = pasta / f"{prefixo}-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.json"
    with destino.open("x", encoding="utf-8") as arquivo:
        json.dump(dados, arquivo, ensure_ascii=False, indent=2)
    return destino


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepara smoke Bling de 5–10 itens por bucket; sem chamadas por padrão. "
                                     "Bling exige exatamente uma categoria alvo: listas vazias ou múltiplas são rejeitadas, nunca reduzidas à primeira.")
    parser.add_argument("--por-bucket", type=int, choices=range(5, 11), default=5)
    parser.add_argument("--executar", action="store_true", help="Autoriza chamadas reais somente no smoke ou em um lote de variações.")
    modos = parser.add_mutually_exclusive_group()
    modos.add_argument("--triagem-400", action="store_true", help="Gera grupos e IDs com dados locais; nunca confirma nem chama API.")
    modos.add_argument("--drenar-variacoes", action="store_true", help="Prepara um lote de variações; sem API por padrão. Uma invocação por lote, uma instância por vez.")
    modos.add_argument("--forcar-ids", type=ids_forcados, metavar="ID1,ID2,...", help="Micro-lote de até sete preventivos explícitos; ignora só a heurística, nunca 429/403. Prévia offline por padrão.")
    parser.add_argument("--tamanho-lote", type=int, choices=range(1, 201), default=50)
    args = parser.parse_args(argv)
    if args.triagem_400:
        if args.executar:
            parser.error("Triagem é estritamente offline; --executar não é permitido.")
        snapshot, evidencias = carregar_evidencias()
        itens = [i for i in pendencias_locais() if i.get("http_status") == 400]
        relatorio = triar_400(itens, _carregar_bling_mapping(), evidencias)
        relatorio["snapshot"] = snapshot
        destino = gravar_relatorio(relatorio, "triagem-400")
        print(json.dumps({"total": relatorio["total"], "contagens": relatorio["contagens"], "relatorio": str(destino)}, ensure_ascii=False, indent=2))
        return 0
    if args.drenar_variacoes or args.forcar_ids:
        preparacao = (preparar_drenagem(len(args.forcar_ids), forcar_ids=args.forcar_ids)
                      if args.forcar_ids else preparar_drenagem(args.tamanho_lote))
        destino = gravar_relatorio(preparacao, "preparacao-lote")
        print(json.dumps({"modo": "execução real" if args.executar else "preparação sem chamadas",
                          "selecionados": len(preparacao["itens"]), "total_elegiveis": preparacao["total_elegiveis"],
                          "preparacao": str(destino)}, ensure_ascii=False, indent=2))
        if not args.executar or not preparacao["itens"]:
            return 0
        from wago.taxonomia.confirmacoes_bling import confirmar
        from wago.dashboard.taxonomia import _pendencias_por_causa

        jsonl = destino.with_name(destino.name.replace("preparacao-lote-", "lote-")).with_suffix(".jsonl")
        with jsonl.open("x", encoding="utf-8") as arquivo:
            def log_lote(evento):
                arquivo.write(json.dumps({"em": datetime.now(timezone.utc).isoformat(), **evento}, ensure_ascii=False) + "\n")
                arquivo.flush()
            log_lote({"evento": "preparacao", **preparacao})
            resultado = executar_lote(preparacao["itens"], criar_provider("bling"), log_lote, confirmar,
                                      forcar_ids=args.forcar_ids or ())
            banco = ROOT / "data/taxonomia/confirmacoes-bling.sqlite"
            with closing(sqlite3.connect(banco.resolve().as_uri() + "?mode=ro", uri=True)) as con:
                atuais = {int(pid): json.loads(cats) for pid, cats in con.execute("SELECT produto, categorias FROM confirmacoes")}
            sucessos = [r for r in resultado["resultados"] if r["status"] in ("sucesso", "ja_no_alvo")]
            divergentes = [r["produto_id"] for r in sucessos if atuais.get(r["produto_id"]) != r["categorias_alvo"]]
            resultado["reconciliacao_lote"] = {"confirmados": len(sucessos) - len(divergentes), "divergentes": divergentes,
                                               "escopo": [r["produto_id"] for r in sucessos]}
            resultado["pendencias_por_causa"] = _pendencias_por_causa(pendencias_locais())
            log_lote({"evento": "reconciliacao_lote", **resultado["reconciliacao_lote"],
                      "pendencias_por_causa": resultado["pendencias_por_causa"]})
        relatorio = jsonl.with_suffix(".json")
        with relatorio.open("x", encoding="utf-8") as arquivo:
            json.dump(resultado, arquivo, ensure_ascii=False, indent=2)
        print(json.dumps({"relatorio": str(relatorio), "jsonl": str(jsonl),
                          **{k: resultado[k] for k in ("total", "processados", "sucesso", "ja_no_alvo", "code93", "code93_preventivo", "code93_http", "manuais_resolvidos", "outros_erros", "interrompido")}}, ensure_ascii=False, indent=2))
        return 1 if resultado["interrompido"] or resultado["code93"] or resultado["outros_erros"] or divergentes else 0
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
