"""Provider do Bling v3: cliente HTTP e mapeamento canônico no mesmo módulo.

`BlingClient` concentra as chamadas HTTP, o envelope `{"data": ...}`, a
paginação por `pagina`/`limite` e o retry de 401 (renovação de token), 429
(limite de requisições) e 5xx (instabilidade). `BlingProvider` traduz o
contrato de `base.py` para os caminhos e campos do Bling.

Nenhuma mensagem de erro inclui access token ou refresh token.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
import json
import unicodedata

import requests

from wago.marketplaces.base import (
    AlteracaoCategoria,
    AlteracaoProduto,
    BaseMarketplaceProvider,
    Categoria,
    CategoriaComProdutos,
    ErroAutenticacao,
    ErroMarketplace,
    ErroRateLimit,
    Id,
    NaoEncontrado,
    NovaCategoria,
    Produto,
)
from wago.marketplaces.bling_auth import BlingAuth
from wago.marketplaces.rate_limit import RateLimiter, limiter_bling

#: Tentativas totais de uma requisição antes de desistir (429 e 5xx).
MAX_TENTATIVAS = 5
MAX_TENTATIVAS_429 = 3
MAX_ESPERA_429 = 60

#: Tamanho de página usado na paginação (padrão da API do Bling).
LIMITE_PAGINA = 100

#: Base da API v3 do Bling. O host `www` passou a ser bloqueado para chamadas
#: de API (HTTP 403); o endpoint oficial é `api`.
URL_BASE = "https://api.bling.com.br/Api/v3"

MSG_LIMITE_ESGOTADO = "limite de requisições do Bling esgotado"
MSG_INSTABILIDADE = "instabilidade do Bling"

#: Campos de produto que só o Bling escreve: ficam fora do corpo do PUT.
CAMPOS_PRODUTO_SO_LEITURA = frozenset({"id", "dataCriacao", "dataAlteracao", "dataExclusao"})


def _desembrulhar(corpo: Any) -> Any:
    """Aceita `{"data": ...}` ou o objeto direto, devolvendo o conteúdo útil."""
    if isinstance(corpo, dict) and "data" in corpo:
        return corpo["data"]
    return corpo


def _lista(corpo: Any) -> list:
    """Conteúdo do corpo como lista; `data: null` e formatos inesperados viram `[]`."""
    desembrulhado = _desembrulhar(corpo)
    return desembrulhado if isinstance(desembrulhado, list) else []


def _corpo_json(resposta: Any) -> Any:
    """JSON do corpo da resposta; `None` sem corpo e texto puro quando não é JSON."""
    if not resposta.content:
        return None
    try:
        return resposta.json()
    except ValueError:
        return resposta.text


def _dicionario(corpo: Any) -> dict:
    """Corpo desembrulhado como dict; `None` e formatos inesperados viram `{}`."""
    desembrulhado = _desembrulhar(corpo)
    return desembrulhado if isinstance(desembrulhado, dict) else {}


def _id_categoria(bruto: Any) -> Id | None:
    """Id de uma categoria bruta (dict com `id` ou o próprio id)."""
    return bruto.get("id") if isinstance(bruto, dict) else bruto


def _mesmo_id(a: Any, b: Any) -> bool:
    """Compara ids que podem vir como `str` ou `int`."""
    if a is None or b is None:
        return a is None and b is None
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _ids_produto(prod: dict) -> list[Id]:
    """Ids de categoria de um produto bruto: `categoria` primeiro, depois `categorias`.

    Aceita dicts (`{"id": ...}`) ou ids diretos, preserva a ordem e remove
    duplicados.
    """
    brutos = [prod.get("categoria"), *(prod.get("categorias") or [])]
    ids: list[Id] = []
    for bruto in brutos:
        valor = _id_categoria(bruto)
        if valor is not None and valor not in ids:
            ids.append(valor)
    return ids


def _categoria_canonica(cat: dict) -> Categoria:
    """Categoria do Bling no contrato canônico; `descricao` nunca é enviada de volta.

    A API real (v3) devolve o pai como objeto (`categoriaPai: {"id": N}`), com
    `id: 0` na raiz; o formato plano `categoriaPaiId` segue aceito por
    compatibilidade. Em ambos, id 0 vira `None`.
    """
    pai = cat.get("categoriaPai", cat.get("categoriaPaiId"))
    pai_id = _id_categoria(pai) or None
    return {
        "id": cat.get("id"),
        "nome": str(cat.get("descricao") or ""),
        "pai_id": pai_id,
        "descricao": "",
    }


def _produto_canonico(prod: dict) -> Produto:
    """Produto do Bling no contrato canônico.
    
    Mapeia `situacao` (A=ativo, I=inativo) para `publicado` (True/False).
    """
    situacao = prod.get("situacao")
    return {
        "id": prod.get("id"),
        "nome": str(prod.get("nome") or ""),
        "sku": str(prod.get("codigo") or ""),
        "categorias": _ids_produto(prod),
        "publicado": situacao == "A" if isinstance(situacao, str) else None,
    }


class BlingClient:
    """Requisições autenticadas ao Bling v3, com paginação e retry."""

    #: Mesmo helper exposto na classe para uso dos mapeamentos.
    _desembrulhar = staticmethod(_desembrulhar)

    def __init__(
        self,
        auth: BlingAuth,
        *,
        session: Any = None,
        limiter: RateLimiter | None = None,
        timeout: int = 60,
        url_base: str = URL_BASE,
    ) -> None:
        self.auth = auth
        self.session = requests if session is None else session
        self.limiter = limiter if limiter is not None else limiter_bling(auth)
        self.timeout = timeout
        self.url_base = url_base.rstrip("/")
        self.chamadas_http = 0
        self.chamadas_por_endpoint: dict[str, int] = {}
        self.respostas_http: dict[int, int] = {}
        self.observador_http = None
        self.ultima_tentativa = None

    def _enviar(self, metodo, url, **kwargs):
        try:
            return self.session.request(metodo, url, **kwargs)
        finally:
            if isinstance(self.limiter, RateLimiter):
                self.limiter.finalizar_tentativa()

    # ---- HTTP -----------------------------------------------------------
    def requisitar(
        self,
        metodo: str,
        caminho: str,
        *,
        params: dict | None = None,
        json: Any = None,
    ) -> Any:
        """Executa a requisição e devolve o corpo desembrulhado.

        O rate limiter é consultado antes de cada tentativa, inclusive nas
        repetições. Um 401 renova o token uma única vez e repete sem consumir
        tentativa; um segundo 401 vira `ErroAutenticacao`.
        """
        url = f"{self.url_base}{caminho}"
        renovou = False
        tentativa = 1
        erros_429 = 0
        erros_rede = 0
        numero_envio = 0
        repetivel = metodo.upper() in ("GET", "HEAD", "PUT", "DELETE") or (
            metodo.upper() == "PATCH" and caminho.startswith("/produtos/"))
        while tentativa <= MAX_TENTATIVAS:
            headers = self._headers()
            repeticao = tentativa > 1 or renovou
            telemetria = self.limiter.adquirir(metodo=metodo, repeticao=repeticao)
            self.chamadas_http += 1
            numero_envio += 1
            chave = f"{metodo.upper()} {caminho}"
            self.chamadas_por_endpoint[chave] = self.chamadas_por_endpoint.get(chave, 0) + 1
            if isinstance(telemetria, dict):
                self.ultima_tentativa = {"evento": "tentativa_http", "metodo": metodo, "endpoint": caminho,
                                         "tentativa": numero_envio, "tentativa_retry": tentativa, "repeticao": repeticao,
                                         **telemetria, "monotonico_envio": self.limiter.relogio()}
                if self.observador_http:
                    self.observador_http(self.ultima_tentativa.copy())
            try:
                resposta = self._enviar(
                    metodo,
                    url,
                    headers=headers,
                    params=params,
                    json=json,
                    timeout=self.timeout,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                erros_rede += 1
                if repetivel and erros_rede < 3 and tentativa < MAX_TENTATIVAS:
                    print(f"Falha de rede {type(exc).__name__}, aguardando 2s "
                          f"(tentativa {erros_rede}/3): {metodo} {caminho}")
                    self.limiter.aguardar_429({"Retry-After": "2"}, erros_rede - 1)
                    tentativa += 1
                    continue
                raise ErroMarketplace(0, f"falha de rede: {type(exc).__name__}", {
                    "tipo": "falha_rede", "excecao": type(exc).__name__, "tentativas": erros_rede,
                }) from exc
            except requests.RequestException as exc:
                raise ErroMarketplace(0, f"falha de rede: {exc.__class__.__name__}") from exc
            status = resposta.status_code
            self.respostas_http[status] = self.respostas_http.get(status, 0) + 1

            if status == 401 and not renovou:
                # Token expirado: renova e repete sem gastar tentativa.
                self.auth.renovar()
                renovou = True
                continue

            if status >= 400:
                corpo = _corpo_json(resposta)
                if status == 429:
                    erros_429 += 1
                    tipo = self._classificar_429(resposta.headers, corpo)
                    h = {k.lower(): v for k, v in resposta.headers.items()}
                    consulta = {k: v for k, v in (params or {}).items() if k in ("pagina", "limite", "idCategoria")}
                    contexto = (f"{metodo} {caminho} {consulta}; Retry-After={h.get('retry-after')}; "
                                f"Remaining={h.get('x-ratelimit-remaining')}; {self._mensagem(corpo)}")
                    if tipo == "diario":
                        if isinstance(self.limiter, RateLimiter):
                            self.limiter.bloquear_dia()
                        print(f"429 diário: {contexto}")
                        raise ErroRateLimit(429, f"429 diário: {metodo} {caminho}", corpo, tipo_limite=tipo)
                    if tipo != "transitorio":
                        print(f"429 indeterminado: {contexto}; interrompido sem bloquear o dia.")
                        raise ErroRateLimit(429, f"429 indeterminado: {metodo} {caminho}; sem bloqueio diário", corpo, tipo_limite=tipo)
                    if erros_429 >= MAX_TENTATIVAS_429 or tentativa >= MAX_TENTATIVAS:
                        raise ErroRateLimit(429, f"429 transitório persistente: {metodo} {caminho}; tentativas esgotadas", corpo, tipo_limite=tipo)
                    atraso = RateLimiter._atraso_retry_after(resposta.headers)
                    if atraso is None:
                        atraso = 2
                    print(f"429 transitório, aguardando {atraso:g}s (tentativa {erros_429}/{MAX_TENTATIVAS_429}): {contexto}")
                    self.limiter.aguardar_429({"Retry-After": str(atraso)}, erros_429 - 1)
                    tentativa += 1
                    continue
                if 500 <= status < 600:
                    if tentativa >= MAX_TENTATIVAS:
                        raise ErroMarketplace(status, MSG_INSTABILIDADE, corpo)
                    self.limiter.aguardar_429(resposta.headers, tentativa)
                    tentativa += 1
                    continue
                if status == 404:
                    raise NaoEncontrado(status, f"{metodo} {url} — {self._mensagem(corpo)}", corpo)
                raise self._erro(status, corpo)

            return _desembrulhar(_corpo_json(resposta))

        # Inalcançável: o laço só sai por retorno ou exceção.
        raise ErroMarketplace(500, MSG_INSTABILIDADE)

    @staticmethod
    def _classificar_429(headers, corpo):
        texto = unicodedata.normalize("NFKD", json.dumps(corpo, ensure_ascii=False)).encode("ascii", "ignore").decode().lower()
        if any(t in texto for t in ("daily limit", "daily quota", "diario", "por dia", "per day", "quota exceeded", '"period": "day"')):
            return "diario"
        atraso = RateLimiter._atraso_retry_after(headers)
        if atraso is not None and atraso <= MAX_ESPERA_429:
            return "transitorio"
        if any(t in texto for t in ("por segundo", "per second", '"period": "second"',
                                    "rate limit exceeded", "limite de requisicoes atingido")):
            return "transitorio" if atraso is None else "indeterminado"
        return "indeterminado"

    def paginar(self, caminho: str, params: dict | None = None) -> Iterator[dict]:
        """Percorre todas as páginas, parando em página vazia ou incompleta."""
        pagina = 1
        while True:
            itens = _lista(
                self.requisitar(
                    "GET",
                    caminho,
                    params={**(params or {}), "pagina": pagina, "limite": LIMITE_PAGINA},
                )
            )
            if not itens:
                return
            yield from itens
            if len(itens) < LIMITE_PAGINA:
                return
            pagina += 1

    # ---- erros ----------------------------------------------------------
    @staticmethod
    def _erro(status: int, corpo: Any) -> ErroMarketplace:
        """Traduz status/corpo do Bling para o erro canônico correspondente."""
        mensagem = BlingClient._mensagem(corpo)
        if status in (401, 403):
            return ErroAutenticacao(status, mensagem, corpo)
        if status == 404:
            return NaoEncontrado(status, mensagem, corpo)
        if status == 429:
            return ErroRateLimit(status, mensagem, corpo)
        return ErroMarketplace(status, mensagem, corpo)

    @staticmethod
    def _mensagem(corpo: Any) -> str:
        """Mensagem do corpo na ordem de campos da API do Bling."""
        if isinstance(corpo, dict):
            erro = corpo.get("error")
            if isinstance(erro, dict):
                for chave in ("message", "description"):
                    valor = erro.get(chave)
                    if valor:
                        return str(valor)
            elif isinstance(erro, str) and erro.strip():
                return erro
            mensagem = corpo.get("message")
            if mensagem:
                return str(mensagem)
        return str(corpo)

    # ---- headers --------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        """Headers de toda requisição, com o token válido no momento da chamada."""
        return {
            "Authorization": f"Bearer {self.auth.access_token()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }


class BlingProvider(BaseMarketplaceProvider):
    """`BaseMarketplaceProvider` que mapeia o contrato canônico para o Bling v3.

    No Bling a `descricao` da categoria **é** o nome; por isso a leitura devolve
    `descricao` vazia e o envio de `descricao` de categoria levanta erro em vez
    de renomear por acidente. `publicado` não tem equivalente confiável e
    também é recusado na escrita.
    """

    nome = "bling"

    def __init__(self, client: BlingClient) -> None:
        self.client = client

    # ---- categorias -----------------------------------------------------
    def listar_categorias(self) -> list[Categoria]:
        return [_categoria_canonica(c) for c in self.client.paginar("/categorias/produtos")]

    def criar_categoria(self, dados: NovaCategoria) -> Categoria:
        nome = dados["nome"]
        descricao = dados.get("descricao")
        if descricao and descricao != nome:
            raise ErroMarketplace(400, "Bling não separa descrição do nome da categoria")
        corpo: dict[str, Any] = {"descricao": nome}
        if dados.get("pai_id") is not None:
            # A API real ignora `categoriaPaiId` e só aplica o objeto `categoriaPai`.
            corpo["categoriaPai"] = {"id": dados["pai_id"]}
        resposta = _dicionario(self.client.requisitar("POST", "/categorias/produtos", json=corpo))
        novo_id = resposta.get("id")
        if novo_id is None:
            raise ErroMarketplace(500, "Bling não devolveu o id da categoria criada", resposta)
        # A resposta do POST é esparsa (`{"id": ...}`): confere o estado real por GET.
        real = _dicionario(self.client.requisitar("GET", f"/categorias/produtos/{novo_id}"))
        cat = _categoria_canonica({**corpo, **resposta, **real})
        if dados.get("pai_id") is not None and not _mesmo_id(cat["pai_id"], dados["pai_id"]):
            raise ErroMarketplace(409, f"pai não aplicado (esperado {dados['pai_id']}, atual {cat['pai_id']})")
        return {**cat, "reutilizada": False}

    def atualizar_categoria(self, id: Id, dados: AlteracaoCategoria) -> Categoria:
        if "descricao" in dados:
            raise ErroMarketplace(400, "descricao de categoria não é suportada no Bling: use nome")
        if not dados:
            raise ErroMarketplace(400, "nenhum campo para atualizar")
        atual = _dicionario(self.client.requisitar("GET", f"/categorias/produtos/{id}"))
        if not atual:
            raise NaoEncontrado(404, f"categoria {id} não encontrada")
        pai_atual = _id_categoria(atual.get("categoriaPai", atual.get("categoriaPaiId"))) or None
        if "pai_id" in dados and not _mesmo_id(dados["pai_id"], pai_atual):
            # Verificado contra a API real: o PUT aceita o corpo, responde 204 e
            # ignora o pai. Falhar explícito é melhor que um no-op silencioso.
            raise ErroMarketplace(400, "Bling não permite mover categoria pela API v3")
        # O PUT exige `descricao`; sem alteração de nome, reenvia a atual.
        corpo = {"descricao": str(atual.get("descricao") or "")}
        if "nome" in dados:
            corpo["descricao"] = dados["nome"]
        self.client.requisitar("PUT", f"/categorias/produtos/{id}", json=corpo)
        real = _dicionario(self.client.requisitar("GET", f"/categorias/produtos/{id}"))
        return _categoria_canonica({**atual, **corpo, **real})

    def categoria_tem_produtos(self, id: Id) -> bool:
        """Sonda barata: 1 GET `idCategoria=<id>&limite=1` em vez da listagem
        completa do catálogo. `None`/`400` tratado como 'sem produtos'."""
        try:
            resposta = self.client.requisitar(
                "GET", "/produtos", params={"idCategoria": id, "pagina": 1, "limite": 1}
            )
        except NaoEncontrado:
            return False
        except ErroMarketplace as exc:
            if exc.status != 400:
                raise
            return False
        return bool(_lista(resposta))

    def deletar_categoria(self, id: Id) -> None:
        if self.categoria_tem_produtos(id):
            raise CategoriaComProdutos(409, f"categoria {id} tem produtos vinculados")
        try:
            self.client.requisitar("DELETE", f"/categorias/produtos/{id}")
        except NaoEncontrado:
            return  # já não existe: idempotente
        except ErroMarketplace as exc:
            if exc.status != 400:
                raise
            # 400 do Bling costuma ser vínculo com produtos, mas pode ser
            # validação; preservar a mensagem original evita diagnóstico errado.
            raise CategoriaComProdutos(409, f"Bling recusou a exclusão: {exc.mensagem}", exc.corpo) from exc

    # ---- produtos -------------------------------------------------------
    def obter_produto(self, id: Id) -> Produto:
        """1 produto por GET — usado no snapshot cirúrgico antes da aplicação."""
        return _produto_canonico(
            _dicionario(self.client.requisitar("GET", f"/produtos/{id}"))
        )

    def verificar_conectividade(self) -> None:
        try:
            self.client.requisitar("GET", "/produtos", params={"limite": 1, "pagina": 1})
        except (ErroAutenticacao, NaoEncontrado) as exc:
            url = f"{self.client.url_base}/produtos?limite=1&pagina=1"
            raise type(exc)(exc.status, f"Conectividade Bling: GET {url} — {exc.mensagem}", exc.corpo) from exc

    @staticmethod
    def carregar_snapshot_cache(caminho=None):
        from datetime import datetime
        from pathlib import Path
        import json
        from wago.config import TAXONOMIA, TAXONOMIA_SNAPSHOTS

        explicito = caminho is not None
        if not explicito:
            arquivos = [*TAXONOMIA_SNAPSHOTS.glob("snapshot-bling-*.json"),
                        *(TAXONOMIA / "normalizados").glob("snapshot-bling-normalizado-*.json")]
            if not arquivos:
                raise ValueError("Nenhum snapshot Bling local. Atualize o inventário ou informe --snapshot; nenhuma chamada à API foi feita.")
            caminho = max(arquivos, key=lambda p: p.stat().st_mtime)
            if datetime.now().timestamp() - caminho.stat().st_mtime >= 3600:
                raise ValueError(f"Cache Bling antigo: {caminho}. Atualize o inventário ou selecione explicitamente com --snapshot; sem fallback para API.")
        caminho = Path(caminho)
        try:
            dados = json.loads(caminho.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Não foi possível ler snapshot Bling {caminho}: {type(exc).__name__}") from exc
        if not isinstance(dados, dict):
            raise ValueError(f"Formato de snapshot inválido: {caminho}")
        plataforma = dados.get("provider") or dados.get("store_id")
        legado_bling = caminho.name.startswith("snapshot-bling-normalizado-") and plataforma is None
        if plataforma != "bling" and not legado_bling:
            raise ValueError(f"Snapshot não identificado como Bling: {caminho}")
        if dados.get("parcial") or any(not isinstance(dados.get(k), list) for k in ("produtos", "categorias")):
            raise ValueError(f"Snapshot incompleto ou inválido: {caminho}")
        for campo in ("produtos", "categorias"):
            if any(not isinstance(item, dict) or item.get("id") is None for item in dados[campo]):
                raise ValueError(f"IDs inválidos em {campo} do snapshot {caminho}")
        return caminho, dados

    def listar_produtos(self, *, somente_cache: bool = False, snapshot_arquivo=None) -> list[Produto]:
        """Produtos do catálogo com as categorias de cada um.

        A listagem do Bling v3 não inclui `categoria`/`categorias`. O mapa é
        montado paginando `/produtos?idCategoria=<id>` para cada categoria,
        além da paginação geral; o custo depende do tamanho de cada listagem.
        Não faz GET por produto. Produtos sem categoria ficam com `categorias: []`.

        A "Categoria padrão" do Bling (id variável por conta) **não** aparece
        em `/categorias/produtos`; produtos nela ficam com `categorias: []`,
        que é o equivalente prático de "não classificado".

        Estratégia otimizada:
        1. Listar produtos geral (sem categoria) - apenas IDs e dados básicos
        2. Mapeamento por categoria em lote usando paginação otimizada
        """
        # Primeiro, tenta carregar de snapshot se disponível (mais rápido)
        try:
            # Verifica se o snapshot é recente (menos de 1 hora)
            _, snapshot = self.carregar_snapshot_cache(snapshot_arquivo)
            return snapshot["produtos"]
        except ValueError:
            if somente_cache or snapshot_arquivo is not None:
                raise

        # Estratégia alternativa: listagem geral + mapeamento por categoria.
        # A listagem geral captura também produtos sem categoria, que ficam
        # com `categorias: []` (o equivalente prático de "não classificado").
        brutos: dict[Id, dict] = {}
        ordem: list[Id] = []
        for prod in self.client.paginar("/produtos"):
            pid = prod.get("id")
            if pid is None:
                continue
            if pid not in brutos:
                brutos[pid] = dict(prod)
                ordem.append(pid)

        categorias_por_produto: dict[Id, list[Id]] = {}
        for cat in self.listar_categorias():
            cid = cat["id"]
            for prod in self.client.paginar("/produtos", {"idCategoria": cid}):
                pid = prod.get("id")
                if pid is None:
                    continue
                if pid not in brutos:  # produto que a listagem geral não devolveu
                    brutos[pid] = dict(prod)
                    ordem.append(pid)
                ids = categorias_por_produto.setdefault(pid, [])
                if cid not in ids:
                    ids.append(cid)

        return [
            _produto_canonico(
                {**brutos[pid], "categorias": [{"id": c} for c in categorias_por_produto.get(pid, [])]}
            )
            for pid in ordem
        ]

    def atualizar_produto_parcial(self, id: Id, dados: AlteracaoProduto) -> Produto:
        corpo: dict[str, Any] = {}
        if "nome" in dados:
            corpo["nome"] = dados["nome"]
        if "publicado" in dados:
            corpo["situacao"] = "A" if dados["publicado"] else "I"
        if "categorias" in dados:
            ids = [_id_categoria(c) for c in dados["categorias"]]
            if len(ids) != 1 or ids[0] is None:
                raise ErroMarketplace(400, "PATCH Bling exige uma categoria; nenhuma consulta ou escrita foi feita")
            corpo["categoria"] = {"id": ids[0]}
        if not corpo:
            raise ErroMarketplace(400, "nenhum campo para atualizar")
        resposta = self.client.requisitar("PATCH", f"/produtos/{id}", json=corpo)
        return _produto_canonico({"id": id, **corpo, **_dicionario(resposta)})

    def atualizar_produto(self, id: Id, dados: AlteracaoProduto) -> Produto:
        atual = _dicionario(self.client.requisitar("GET", f"/produtos/{id}"))
        # O PUT sobrescreve o produto: parte do atual para não apagar campos omitidos.
        corpo = {k: v for k, v in atual.items() if k not in CAMPOS_PRODUTO_SO_LEITURA}
        
        # O campo 'formato' é obrigatório no PUT/POST do Bling v3
        if "formato" not in corpo:
            corpo["formato"] = "S"  # Simples por padrão

        # O campo 'situacao' é obrigatório no PUT do Bling v3
        # Tratar 'publicado' (canônico) como alias para 'situacao'
        if "publicado" in dados:
            # publicado=False = arquivado = "I" (inativo)
            corpo["situacao"] = "I" if dados["publicado"] is False else "A"
        elif "situacao" not in corpo:
            corpo["situacao"] = "A"  # Ativo por padrão

        if "nome" in dados:
            corpo["nome"] = dados["nome"]
        if "categorias" in dados:
            ids = [_id_categoria(c) for c in dados["categorias"]]
            ids = [i for i in ids if i is not None]
            # O merge final parte do produto original: sem limpar `atual`, as chaves
            # antigas voltariam e os ids obsoletos apareceriam no retorno.
            atual = {k: v for k, v in atual.items() if k not in ("categoria", "categorias")}
            corpo.pop("categoria", None)
            corpo.pop("categorias", None)
            if len(ids) == 1:
                corpo["categoria"] = {"id": ids[0]}
            else:
                corpo["categorias"] = [{"id": cat} for cat in ids]
        # Validar: produtos com formato="V" precisam de variações
        # Se o produto tem formato="V" (Variedura) mas não tem variações,
        # o Bling API rejeita o PUT com erro de validação.
        if corpo.get("formato") == "V" and not corpo.get("variações"):
            raise ErroMarketplace(
                400,
                "Não é possível atribuir categoria a produtos de Variedura sem variações: "
                "o Bling exige que variações sejam informadas para produtos com formato='V'",
                {"product_id": id, "formato": "V", "variações": []}
            )
        resposta = self.client.requisitar("PUT", f"/produtos/{id}", json=corpo)
        return _produto_canonico({**atual, **corpo, **_dicionario(resposta)})
