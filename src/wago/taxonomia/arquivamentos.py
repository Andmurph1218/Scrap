from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from wago.taxonomia import modelo

PROVIDERS = ("nuvemshop", "bling")


def _caminho(caminho: Path | None) -> Path:
    return Path(caminho) if caminho is not None else modelo.TAXONOMIA / "arquivar.json"


def _vazio() -> dict:
    return {"versao": 2, "nuvemshop": [], "bling": [], "detalhes": {p: {} for p in PROVIDERS}}


def _ler(caminho: Path) -> dict:
    if not caminho.exists():
        return _vazio()
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    if dados == {}:
        return _vazio()
    if not isinstance(dados, dict) or any(not isinstance(dados.get(p), list) for p in PROVIDERS):
        raise ValueError("arquivar.json legado: execute a migração por provider antes de continuar.")
    for p in PROVIDERS:
        for pid in dados[p]:
            int(pid)
    return dados


def _gravar(caminho: Path, dados: dict) -> None:
    from wago.taxonomia.motor_universal import replace_robusto

    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_robusto(tmp, caminho)


def carregar(provider: str = "nuvemshop", caminho: Path | None = None) -> dict:
    if provider not in PROVIDERS:
        raise ValueError(f"Provider inválido: {provider}")
    dados = _ler(_caminho(caminho))
    detalhes = dados.get("detalhes", {}).get(provider, {})
    return {str(pid): detalhes.get(str(pid), {}) for pid in dados[provider]}


def salvar(provider: str, decisoes: dict, caminho: Path | None = None) -> None:
    if provider not in PROVIDERS:
        raise ValueError(f"Provider inválido: {provider}")
    caminho = _caminho(caminho)
    dados = _ler(caminho)
    dados[provider] = sorted({int(pid) for pid in decisoes})
    dados.setdefault("detalhes", {})[provider] = {str(pid): info for pid, info in decisoes.items()}
    _gravar(caminho, dados)


def snapshot_local(provider: str, caminho: Path | None = None) -> tuple[Path, dict]:
    if provider not in PROVIDERS:
        raise ValueError(f"Provider inválido: {provider}")
    if caminho is None:
        pasta = modelo.TAXONOMIA
        arquivos = ([*(pasta / "normalizados").glob("snapshot-bling-normalizado-*.json"),
                     *(pasta / "snapshots").glob("snapshot-bling-*.json")] if provider == "bling"
                    else list((pasta / "snapshots").glob("snapshot-[0-9]*.json")))
        if not arquivos:
            raise ValueError(f"Nenhum snapshot local de {provider}; atualize o inventário.")
        caminho = max(arquivos, key=lambda p: p.stat().st_mtime)
    caminho = Path(caminho)
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    if not isinstance(dados, dict) or dados.get("parcial") or not isinstance(dados.get("produtos"), list):
        raise ValueError(f"Snapshot incompleto: {caminho}")
    origem = dados.get("provider") or dados.get("store_id")
    bling = origem == "bling" or (origem is None and caminho.name.startswith("snapshot-bling-normalizado-"))
    if (provider == "bling") != bling:
        raise ValueError(f"Snapshot não pertence a {provider}: {caminho}")
    return caminho, dados


def _separar_orfas(caminho: Path, dados: dict) -> tuple[dict, dict]:
    arquivo = caminho.with_name("arquivar_orfaos.json")
    orfas = json.loads(arquivo.read_text(encoding="utf-8")) if arquivo.exists() else {}
    if not isinstance(orfas, dict):
        raise ValueError(f"Formato de órfãos inválido: {arquivo}")
    for pid, info in dados.get("orfas", {}).items():
        registro = {**info, "status": "decisao_ambigua" if len(info.get("providers_encontrados", [])) > 1 else "decisao_orfa"}
        if pid in orfas and orfas[pid] != registro:
            raise ValueError(f"Decisão órfã conflitante: {pid}; revisão manual necessária.")
        orfas[pid] = registro
    return {k: v for k, v in dados.items() if k != "orfas"}, orfas


def filtrar_para_plano(provider: str, ids_snapshot: set[int], caminho: Path | None = None) -> tuple[dict, dict]:
    caminho = _caminho(caminho)
    decisoes = carregar(provider, caminho)
    ids = {int(pid) for pid in ids_snapshot}
    ignorados = sorted(int(pid) for pid in decisoes if int(pid) not in ids)
    validos = {pid: info for pid, info in decisoes.items() if int(pid) in ids}
    dados, orfas = _separar_orfas(caminho, _ler(caminho))
    outro = "nuvemshop" if provider == "bling" else "bling"
    titulo = "Bling" if provider == "bling" else "Nuvemshop"
    origem = "da Nuvemshop" if outro == "nuvemshop" else "do Bling"
    resumo = f"Plano {titulo}: {len(validos)} arquivamentos aplicáveis, {len(dados[outro])} ignorados (IDs {origem}), {len(orfas)} órfãos."
    return validos, {"total": len(ignorados), "ids_ignorados": ignorados,
                     "ids_outro_provider": len(dados[outro]), "orfaos": len(orfas), "resumo_provider": resumo,
                     "mensagem": f"{len(ignorados)} IDs de arquivamento ignorados porque o produto não existe mais no provider (ausente no snapshot local)."}


def migrar(caminho: Path, snapshot_nuvemshop: Path, snapshot_bling: Path, *, aplicar: bool = False) -> dict:
    caminho = Path(caminho)
    original = caminho.read_bytes()
    bruto = json.loads(original)
    if isinstance(bruto, dict) and all(isinstance(bruto.get(p), list) for p in PROVIDERS):
        dados, orfas = _separar_orfas(caminho, bruto)
        if aplicar:
            if caminho.read_bytes() != original:
                raise ValueError("arquivar.json mudou durante a análise; repita a migração.")
            _gravar(caminho.with_name("arquivar_orfaos.json"), orfas)
            if "orfas" in bruto:
                _gravar(caminho, dados)
        return {"status": "já migrado", "resumo": {**{p: len(bruto[p]) for p in PROVIDERS}, "orfas": len(orfas)},
                "backup": bruto.get("migracao", {}).get("backup"), "arquivo_orfaos": str(caminho.with_name("arquivar_orfaos.json"))}
    decisoes = ({str(int(pid)): {} for pid in bruto} if isinstance(bruto, list) else bruto)
    if not isinstance(decisoes, dict):
        raise ValueError("Formato legado inválido")
    fontes, ids = {}, {}
    for p, arquivo in zip(PROVIDERS, (snapshot_nuvemshop, snapshot_bling)):
        fonte, snapshot = snapshot_local(p, arquivo)
        fontes[p] = str(fonte)
        ids[p] = {int(prod["id"]) for prod in snapshot["produtos"]}
    dados = _vazio()
    dados["orfas"] = {}
    resumo = {"nuvemshop": 0, "bling": 0, "orfas": 0, "ambiguas": 0}
    for pid, info in decisoes.items():
        presentes = [p for p in PROVIDERS if int(pid) in ids[p]]
        if len(presentes) == 1:
            p = presentes[0]
            dados[p].append(int(pid))
            dados["detalhes"][p][str(pid)] = info
            resumo[p] += 1
        else:
            tipo = "ambiguas" if presentes else "orfas"
            resumo[tipo] += 1
            dados["orfas"][str(pid)] = {"decisao_original": info, "providers_encontrados": presentes,
                                      "motivo": "ID presente nos dois providers" if presentes else "ID ausente nos snapshots locais"}
    for p in PROVIDERS:
        dados[p].sort()
    backup = caminho.with_name(f"arquivar.backup-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.json")
    dados["migracao"] = {"em": datetime.now().isoformat(timespec="seconds"), "snapshots": fontes, "backup": str(backup)}
    dados, orfas = _separar_orfas(caminho, dados)
    if aplicar:
        if caminho.read_bytes() != original:
            raise ValueError("arquivar.json mudou durante a análise; repita a migração.")
        with backup.open("xb") as fh:
            fh.write(original)
        _gravar(caminho.with_name("arquivar_orfaos.json"), orfas)
        _gravar(caminho, dados)
    return {"status": "migrado" if aplicar else "simulação", "resumo": resumo,
            "backup": str(backup) if aplicar else None, "snapshots": fontes,
            "arquivo_orfaos": str(caminho.with_name("arquivar_orfaos.json"))}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Migra arquivamentos por provider usando apenas snapshots locais.")
    parser.add_argument("--arquivo", type=Path, default=modelo.TAXONOMIA / "arquivar.json")
    parser.add_argument("--snapshot-nuvemshop", type=Path, required=True)
    parser.add_argument("--snapshot-bling", type=Path, required=True)
    parser.add_argument("--aplicar", action="store_true", help="Grava a migração local com backup; sem esta flag só analisa.")
    args = parser.parse_args(argv)
    print(json.dumps(migrar(args.arquivo, args.snapshot_nuvemshop, args.snapshot_bling, aplicar=args.aplicar), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
