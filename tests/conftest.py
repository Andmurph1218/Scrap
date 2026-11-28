from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


@pytest.fixture(autouse=True)
def _catalogo_isolado(tmp_path_factory, monkeypatch):
    """Nenhum teste lê ou grava o catálogo e os espelhos reais de data/state."""
    base = tmp_path_factory.mktemp("estado")
    monkeypatch.setattr("wago.config.CATALOGO", base / "catalogo.sqlite")
    monkeypatch.setattr("wago.config.OUT", base / "out")
    monkeypatch.setattr("wago.config.TAXONOMIA", base / "taxonomia")
    monkeypatch.setattr("wago.taxonomia.modelo.TAXONOMIA", base / "taxonomia")
    monkeypatch.setattr("wago.taxonomia.classificador.TAXONOMIA", base / "taxonomia")
    monkeypatch.setattr("wago.state.SKUS_PROCESSADOS", base / "skus_processados.txt")
    monkeypatch.setattr("wago.state.SKUS_SEM_PRECO", base / "skus_sem_preco.txt")
    monkeypatch.setattr("wago.state.LINKS_FILE", base / "links.json")
    # Módulos que importam OUT no topo capturam a referência original; sem
    # isso, testes de threading (ex.: worker) varrem o data/out real e ficam
    # lentos/flaky quando ele tem milhares de arquivos.
    monkeypatch.setattr("wago.dashboard.service.OUT", base / "out")
    return base
