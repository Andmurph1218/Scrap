import pytest

from wago.marketplaces.base import ErroRateLimit
from wago.marketplaces.rate_limit import RateLimiter


class Relogio:
    def __init__(self, agora=100.0):
        self.agora = agora

    def __call__(self):
        return self.agora


class RelogioAvancando:
    def __init__(self, agora=100.0):
        self.agora = agora

    def __call__(self):
        return self.agora


def _limiter(por_dia=120_000):
    relogio, dormidas = Relogio(), []
    limiter = RateLimiter(por_dia=por_dia, relogio=relogio, dormir=lambda s: dormidas.append(s))
    return limiter, relogio, dormidas


def test_espaca_no_minimo_de_1s_entre_requisicoes():
    limiter, _relogio, dormidas = _limiter()
    limiter.adquirir()
    limiter.adquirir()
    assert limiter.intervalo == 1.0
    assert dormidas == [1.0]


def test_reserva_sqlite_lenta_nao_comprime_o_intervalo(tmp_path, monkeypatch):
    relogio = RelogioAvancando(0.0)
    limiter = RateLimiter(banco=tmp_path / "bling.sqlite", relogio=relogio,
                          dormir=lambda s: setattr(relogio, "agora", relogio.agora + s))
    limiter.intervalo = 1.0
    reservar = limiter._reservar
    atrasos = iter([0.04, 0.0, 0.2, 0.0, 1.4, 0.0])

    def reserva_lenta(metodo, repeticao):
        relogio.agora += next(atrasos)
        reservar(metodo, repeticao)

    monkeypatch.setattr(limiter, "_reservar", reserva_lenta)
    envios, registros = [], []
    for _ in range(6):
        registros.append(limiter.adquirir())
        envios.append(relogio.agora)
    assert all(b - a >= limiter.intervalo for a, b in zip(envios, envios[1:])), envios
    assert registros[0]["reserva_duracao_s"] == pytest.approx(0.04)
    assert registros[0]["monotonico_liberacao"] == envios[0]
    assert limiter.consumo()["total"] == 6


def test_espacamento_se_sustenta_com_latencia_entre_requisicoes():
    relogio = RelogioAvancando()
    limiter = RateLimiter(relogio=relogio, dormir=lambda s: setattr(relogio, "agora", relogio.agora + s))
    inicios = []
    for _ in range(6):
        limiter.adquirir()
        inicios.append(relogio.agora)
        relogio.agora += 0.10  # latência simulada da requisição
    lacunas = [b - a for a, b in zip(inicios, inicios[1:])]
    assert all(gap >= 0.7 - 1e-9 for gap in lacunas), lacunas


def test_cota_diaria_esgotada_levanta_erro_rate_limit():
    limiter, _relogio, _dormidas = _limiter(por_dia=2)
    limiter.adquirir()
    limiter.adquirir()
    with pytest.raises(ErroRateLimit) as exc:
        limiter.adquirir()
    assert exc.value.status == 429


def test_janela_diaria_reinicia_apos_24h():
    limiter, relogio, _dormidas = _limiter(por_dia=2)
    limiter.adquirir()
    limiter.adquirir()
    relogio.agora += 24 * 60 * 60
    limiter.adquirir()
    assert limiter.requisicoes_dia == 1


def test_cota_persiste_entre_instancias_e_conta_leituras_escritas_retries(tmp_path):
    banco = tmp_path / "bling.sqlite"
    primeiro = RateLimiter(banco=banco, conta="loja", por_dia=3, dormir=lambda _: None)
    primeiro.adquirir(metodo="GET")
    segundo = RateLimiter(banco=banco, conta="loja", dormir=lambda _: None)
    assert segundo.requisicoes_dia == 1
    segundo.adquirir(metodo="PUT")
    primeiro.adquirir(metodo="PUT", repeticao=True)
    with pytest.raises(ErroRateLimit):
        segundo.adquirir()
    assert segundo.consumo() == {"dia": segundo.dia(), "total": 3, "leituras": 1, "escritas": 2, "retries": 1, "limite": 3, "bloqueada": False}


def test_cota_separa_contas_e_renova_no_dia_seguinte(tmp_path):
    hoje = ["2026-11-25"]
    kwargs = {"banco": tmp_path / "bling.sqlite", "dia": lambda: hoje[0], "dormir": lambda _: None}
    limiter = RateLimiter(conta="a", por_dia=1, **kwargs)
    limiter.adquirir()
    with pytest.raises(ErroRateLimit):
        limiter.adquirir()
    RateLimiter(conta="b", por_dia=1, **kwargs).adquirir()
    hoje[0] = "2026-11-26"
    limiter.adquirir()
    assert limiter.consumo()["total"] == 1


def test_limite_persistente_nao_e_resetado_por_novo_provider(tmp_path):
    banco = tmp_path / "bling.sqlite"
    RateLimiter(banco=banco, por_dia=100_000)
    assert RateLimiter(banco=banco).consumo()["limite"] == 100_000


def test_reservas_concorrentes_nao_ultrapassam_orcamento(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    banco = tmp_path / "bling.sqlite"
    RateLimiter(banco=banco, por_dia=5)

    def tentar(_):
        try:
            RateLimiter(banco=banco, dormir=lambda _: None).adquirir()
            return 1
        except ErroRateLimit:
            return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(tentar, range(12))) == 5
    assert RateLimiter(banco=banco).consumo()["total"] == 5


def test_retry_after_valido_define_o_atraso():
    limiter, _relogio, dormidas = _limiter()
    assert limiter.aguardar_429({"Retry-After": "2"}, 1) == 2.0
    assert dormidas == [2.0]


def test_retry_after_invalido_cai_no_backoff_exponencial():
    limiter, _relogio, dormidas = _limiter()
    assert limiter.aguardar_429({"Retry-After": "amanhã"}, 0) == 0.7
    assert limiter.aguardar_429({}, 2) == 2.8
    assert dormidas == [0.7, 2.8]


def test_desbloquear_preserva_cota_e_outros_dias_contas(tmp_path):
    hoje = ["2026-11-28"]
    kwargs = {"banco": tmp_path / "bling.sqlite", "dia": lambda: hoje[0], "dormir": lambda _: None}
    limiter = RateLimiter(conta="a", por_dia=2, **kwargs)
    limiter.adquirir()
    limiter.adquirir(repeticao=True)
    limiter.bloquear_dia()
    outra = RateLimiter(conta="b", **kwargs)
    outra.bloquear_dia()
    antes = limiter.consumo()
    limiter.desbloquear_dia()
    assert limiter.consumo() == {**antes, "bloqueada": False}
    assert outra.consumo()["bloqueada"] is True
    with pytest.raises(ErroRateLimit):
        limiter.adquirir()
    hoje[0] = "2026-11-29"
    assert limiter.consumo()["total"] == 0
