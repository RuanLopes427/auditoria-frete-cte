"""Cliente HTTP da API Engine do SIEG.

Contrato confirmado contra o servidor real em 18/08/2026 (ver docs/API.md):

    POST /api/v1/baixar-xmls
        Authorization: Bearer <JWT>
        X-Api-Key: <chave do painel>
        {"TipoXml": 2, "Take": 50, "Skip": 0,
         "DataEmissaoInicio": "2026-08-01T00:00:00",
         "DataEmissaoFim": "2026-08-31T23:59:59",
         "CnpjTom": "00000000000000", "BaixarEventos": true}

Tres particularidades pagas com sondagem, nenhuma delas obvia:

1. **A resposta e um ZIP cru** (`application/zip`), com membros ``xml_1.xml``,
   ``xml_2.xml``, ... - nao um array de Base64, como o Swagger ainda descreve.
   Os dois formatos sao aceitos aqui, porque a documentacao se contradiz.
2. **Periodo sem documentos devolve HTTP 404** com "Nenhum arquivo XML
   localizado.". Isso e resultado vazio, nao falha - tratar como erro quebraria a
   rotina diaria em todo dia sem frete.
3. **O limite e de 2 requisicoes por minuto**, com 50 documentos cada. E o
   gargalo do projeto: 100 documentos por minuto e o teto absoluto.

4. **``BaixarEventos: true`` quebra a consulta por emissao.** Num dia real
   devolveu 168 de 259 documentos; em outro, zero de 55. Por isso os eventos vem
   pela rota `/baixar-eventos`, em duas passadas. Ver `SiegClient.paginas`.
5. **O filtro de emissao ignora a hora.** Pedir 08:00-11:59 de um dia com 259
   documentos devolve 404, mesmo havendo 82 emitidos nesse intervalo. So o dia
   inteiro funciona - o que impede recortes menores que um dia nesse eixo.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from . import auth
from .config import CredenciaisEngine

log = logging.getLogger(__name__)

# TipoXml documentado: 1 NF-e, 2 CT-e, 3 NFS-e, 4 NFC-e, 5 CF-e.
TIPO_XML_CTE = 2
TIPO_XML_NFE = 1

MAX_TAKE = 50
REQUISICOES_POR_MINUTO = 2
# 5% de folga sobre o intervalo teorico, para nao raspar o limite do servidor.
INTERVALO_MINIMO = (60.0 / REQUISICOES_POR_MINUTO) * 1.05

ASSINATURA_ZIP = b"PK\x03\x04"

# Codigos de evento que a rota /baixar-eventos aceita, e que interessam ao CT-e.
# `TipoEvento` e OBRIGATORIO ali: sem ele, ou com 0, a resposta e HTTP 400 "Dados
# invalidos" - nao existe "todos os eventos" numa chamada.
#
# Medido em 19/08/2026: o codigo que a rota honra para cancelamento de CT-e e o
# padrao SEFAZ **110111** - devolveu 12 eventos no periodo testado. O 610601, que
# e o que a documentacao do SIEG lista como filtro, devolveu 404 no mesmo periodo.
# Os dois ficam na lista porque a documentacao insiste no 610601, e uma requisicao
# a mais por janela e barata comparada a perder um cancelamento.
TIPOS_EVENTO_CTE = (
    110111,  # cancelamento - PROVADO: e este que traz dado
    610601,  # cancelamento, codigo que a documentacao do SIEG cita (deu 404)
    610130,  # comprovante de entrega
)

# Raizes de XML de evento. O resto (cteProc, CTe) e documento, e e o que a
# paginacao conta.
RAIZES_EVENTO = frozenset({"proceventocte", "eventocte", "reteventocte"})

_PROLOGO_ENCODING = re.compile(rb'<\?xml[^>]*encoding=[\'"]([\w.-]+)[\'"]', re.IGNORECASE)
_PRIMEIRA_TAG = re.compile(r"<\s*(?:[\w.-]+:)?([A-Za-z][\w.-]*)")
# A chave aparece no Id do infCte/infNFe ("CTe"/"NFe" + 44 digitos) e, nos
# eventos, em <chCTe>/<chNFe>. Precisa cobrir os dois: so com CT-e, uma pagina de
# NF-e contava zero chaves distintas e a conferencia acusava perda que nao houve.
_CHAVE = re.compile(r'Id="(?:CTe|NFe)(\d{44})"|<ch(?:CTe|NFe)>(\d{44})</ch(?:CTe|NFe)>')
_SO_BASE64 = re.compile(r'^[A-Za-z0-9+/=,\s]+$')
# Mensagens de erro da API sao curtas; um XML fiscal em Base64 passa de 1 kB.
_TAMANHO_MINIMO_BASE64 = 100


class SiegApiError(RuntimeError):
    """A API respondeu com erro, ou de forma que nao conseguimos interpretar."""


@dataclass(frozen=True)
class Contagem:
    """O que ha no periodo, antes de baixar."""

    cte: int
    eventos: int
    # A mesma resposta do contar-xmls ja traz os dois; ignorar o campo NFe
    # obrigaria uma segunda chamada, e a 2 req/min isso e caro.
    nfe: int = 0

    def de(self, xml_type: int) -> int:
        """Quantos documentos do tipo pedido - CT-e ou NF-e."""
        return self.nfe if xml_type == TIPO_XML_NFE else self.cte

    def paginas(self, take: int = MAX_TAKE, xml_type: int = TIPO_XML_CTE) -> int:
        quantos = self.de(xml_type)
        return -(-quantos // take) if quantos else 0

    def minutos(self, take: int = MAX_TAKE, xml_type: int = TIPO_XML_CTE) -> float:
        """Quanto tempo o download vai levar, dado o limite de 2 req/min."""
        return self.paginas(take, xml_type) / REQUISICOES_POR_MINUTO


@dataclass(frozen=True)
class Pagina:
    """Uma pagina de resultados, com os XMLs e o pacote original.

    ``bruto`` e sempre um ZIP: quando a resposta ja vem compactada, e ela mesma;
    quando vem como array de Base64, e um ZIP montado aqui. Assim quem grava em
    disco lida com um formato so.
    """

    skip: int
    documentos: list[str]
    bruto: bytes

    def cte(self) -> int:
        return sum(1 for xml in self.documentos if not e_evento(xml))

    def eventos(self) -> int:
        return len(self.documentos) - self.cte()


# --------------------------------------------------------------- decodificacao


def decodificar_bytes(bruto: bytes) -> str:
    """Converte os bytes de um XML fiscal em texto.

    Documentos fiscais circulam tanto em UTF-8 quanto em ISO-8859-1, entao o
    encoding e lido do prologo em vez de assumido. Usado tanto pelo retorno da
    API quanto pela leitura de arquivos em disco.
    """
    encontrado = _PROLOGO_ENCODING.search(bruto[:200])
    encoding = encontrado.group(1).decode("ascii") if encontrado else "utf-8"

    try:
        return bruto.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        log.warning("Falha ao decodificar XML como %s; caindo para utf-8 tolerante.", encoding)
        return bruto.decode("utf-8", errors="replace")


def decodificar_xml(conteudo_b64: str) -> str:
    """Converte uma string Base64 da API no texto do XML."""
    return decodificar_bytes(base64.b64decode(conteudo_b64))


def raiz_do_xml(xml: str) -> str:
    """Nome da tag raiz, sem prefixo de namespace. Vazio se nao houver."""
    encontrado = _PRIMEIRA_TAG.search(xml)
    return encontrado.group(1) if encontrado else ""


def e_evento(xml: str) -> bool:
    return raiz_do_xml(xml).lower() in RAIZES_EVENTO


def chave_do_xml(xml: str) -> str | None:
    """Chave de acesso de um CT-e, para contar documentos distintos.

    Leitura rasa de proposito: quem precisa do documento inteiro usa o parser.
    Aqui so interessa saber se duas paginas trouxeram o mesmo CT-e - e trazem:
    numa medicao, 259 registros continham 209 chaves distintas, e so a segunda
    execucao completou o dia.
    """
    encontrado = _CHAVE.search(xml)
    if not encontrado:
        return None
    return encontrado.group(1) or encontrado.group(2)


def xmls_do_zip(fonte: bytes | Path) -> Iterator[tuple[str, str]]:
    """Devolve (nome do membro, conteudo) de cada .xml dentro de um ZIP.

    Aceita bytes (resposta da API) ou um caminho em disco (download do Hub).
    Deixa ``zipfile.BadZipFile`` subir: quem chama decide se e erro ou aviso.
    """
    origem: Any = io.BytesIO(fonte) if isinstance(fonte, bytes) else fonte

    with zipfile.ZipFile(origem) as pacote:
        for membro in pacote.namelist():
            if membro.endswith("/"):
                continue
            if membro.lower().endswith(".xml"):
                yield membro, decodificar_bytes(pacote.read(membro))
            elif membro.lower().endswith(".zip"):
                # O Hub as vezes entrega um zip de zips (um por empresa/mes).
                log.debug("Zip aninhado ignorado: %s", membro)


def zipar(documentos: list[str], *, prefixo: str = "xml") -> bytes:
    """Empacota XMLs num ZIP, no mesmo formato que a API usa (``xml_1.xml``...)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as pacote:
        for indice, xml in enumerate(documentos, 1):
            pacote.writestr(f"{prefixo}_{indice}.xml", xml)
    return buffer.getvalue()


def _parece_base64(texto: str) -> bool:
    return len(texto) >= _TAMANHO_MINIMO_BASE64 and bool(_SO_BASE64.match(texto))


# --------------------------------------------------------------------- cliente


class SiegClient:
    """Acesso as rotas de download da API Engine, com paginacao e vazao."""

    def __init__(
        self,
        cred: CredenciaisEngine,
        *,
        take: int = MAX_TAKE,
        timeout: int = 180,
        tentativas: int = 3,
        intervalo_minimo: float = INTERVALO_MINIMO,
        sessao: Any | None = None,
        caminho_tokens: Path = auth.CAMINHO_TOKENS,
    ) -> None:
        if take > MAX_TAKE:
            raise ValueError(f"Take maximo e {MAX_TAKE} (pedido: {take})")

        self.cred = cred
        self.take = take
        self.timeout = timeout
        self.tentativas = tentativas
        self.intervalo_minimo = intervalo_minimo
        self.sessao = sessao or requests.Session()
        self.caminho_tokens = caminho_tokens
        self._ultima_requisicao = 0.0

    # ------------------------------------------------------------------ HTTP

    def _cabecalhos(self, *, forcar: bool = False) -> dict[str, str]:
        """Renova o JWT quando preciso; o cache evita gastar vazao com isso."""
        token = auth.obter_jwt(
            self.cred, caminho=self.caminho_tokens, sessao=self.sessao, forcar=forcar
        )
        return auth.cabecalhos(self.cred, token)

    def _aguardar_vez(self) -> None:
        """Garante o espacamento minimo entre requisicoes (2/min)."""
        if self._ultima_requisicao:
            espera = self.intervalo_minimo - (time.monotonic() - self._ultima_requisicao)
            if espera > 0:
                log.debug("Aguardando %.0fs para respeitar o limite de vazao.", espera)
                time.sleep(espera)
        self._ultima_requisicao = time.monotonic()

    def _post(self, rota: str, corpo: dict[str, Any]) -> Any | None:
        """POST com repeticao. Devolve None quando a API diz "nada encontrado"."""
        url = f"{self.cred.base}/{rota}"
        ultimo_erro = "sem detalhes"
        # Vira True quando um 401 pede JWT novo; e consumido na tentativa seguinte.
        # So uma vez: se o token recem-emitido tambem levar 401, o problema nao e
        # o token, e insistir so queima vazao.
        renovar_jwt = False
        ja_renovou = False

        for tentativa in range(1, self.tentativas + 1):
            cabecalhos = self._cabecalhos(forcar=renovar_jwt)
            renovar_jwt = False
            self._aguardar_vez()
            try:
                resposta = self.sessao.post(
                    url, headers=cabecalhos, json=corpo, timeout=self.timeout
                )
            except requests.RequestException as erro:
                ultimo_erro = f"falha de rede: {erro}"
                if tentativa == self.tentativas:
                    raise SiegApiError(ultimo_erro) from erro
                self._recuar(tentativa, ultimo_erro)
                continue

            if resposta.status_code == 404:
                # Resultado vazio, nao falha: e assim que a API responde um
                # periodo sem documentos.
                log.info("Nada encontrado (%s).", _mensagem_da_resposta(resposta))
                return None

            if resposta.status_code == 429 or resposta.status_code >= 500:
                ultimo_erro = f"HTTP {resposta.status_code}: {_mensagem_da_resposta(resposta)}"
                if tentativa == self.tentativas:
                    raise SiegApiError(ultimo_erro)
                self._recuar(tentativa, ultimo_erro)
                continue

            if resposta.status_code == 401 and not ja_renovou:
                # Visto em producao com token valido por mais 20 h: o gateway
                # devolveu 401 numa chamada e aceitou a seguinte. Repetir com JWT
                # novo cobre as duas causas - a oscilacao do gateway e o token
                # revogado antes da hora - e custa uma requisicao, contra perder
                # o dia inteiro. Sem isso, um 401 avulso furava o backfill.
                ultimo_erro = f"HTTP 401: {_mensagem_da_resposta(resposta)}"
                renovar_jwt = ja_renovou = True
                if tentativa == self.tentativas:
                    raise SiegApiError(ultimo_erro)
                self._recuar(tentativa, f"{ultimo_erro} - emitindo JWT novo")
                continue

            if resposta.status_code >= 400:
                # 4xx (fora 404, 429 e o primeiro 401) e erro de requisicao:
                # repetir nao adianta.
                raise SiegApiError(
                    f"HTTP {resposta.status_code}: {_mensagem_da_resposta(resposta)}"
                )

            return resposta

        raise SiegApiError(ultimo_erro)  # pragma: no cover - laco sempre retorna antes

    def _recuar(self, tentativa: int, motivo: str) -> None:
        # O recuo parte do intervalo de vazao: com 2 req/min, esperar 2 s depois
        # de um 429 so garante outro 429.
        espera = self.intervalo_minimo * (2**tentativa)
        log.warning("Tentativa %d falhou (%s). Nova tentativa em %.0fs.", tentativa, motivo, espera)
        time.sleep(espera)

    # ----------------------------------------------------------------- rotas

    def contar(
        self,
        *,
        data_inicio: str | None = None,
        data_fim: str | None = None,
        upload_inicio: str | None = None,
        upload_fim: str | None = None,
        cnpj_dest: str | None = None,
        cnpj_emit: str | None = None,
        cnpj_rem: str | None = None,
        cnpj_tom: str | None = None,
    ) -> Contagem:
        """Quantos CT-e e eventos existem no periodo (limite de 3 meses).

        Com 2 requisicoes por minuto, contar antes de paginar deixa de ser
        refinamento: e como se sabe de antemao quanto tempo o download leva.
        """
        corpo = {
            **_filtros(
                data_inicio=data_inicio,
                data_fim=data_fim,
                upload_inicio=upload_inicio,
                upload_fim=upload_fim,
                cnpj_dest=cnpj_dest,
                cnpj_emit=cnpj_emit,
                cnpj_rem=cnpj_rem,
                cnpj_tom=cnpj_tom,
            ),
            "ContarEventos": True,
        }

        resposta = self._post("contar-xmls", corpo)
        if resposta is None:
            return Contagem(cte=0, eventos=0)

        dados = _conteudo_json(resposta)
        if not isinstance(dados, dict):
            raise SiegApiError(f"contar-xmls devolveu {type(dados).__name__}, esperava objeto")

        eventos = dados.get("CountEvent")
        return Contagem(
            cte=int(dados.get("CTe") or 0),
            eventos=int(eventos.get("CteCount") or 0) if isinstance(eventos, dict) else 0,
            nfe=int(dados.get("NFe") or 0),
        )

    def paginas(
        self,
        *,
        data_inicio: str | None = None,
        data_fim: str | None = None,
        upload_inicio: str | None = None,
        upload_fim: str | None = None,
        xml_type: int = TIPO_XML_CTE,
        cnpj_dest: str | None = None,
        cnpj_emit: str | None = None,
        cnpj_rem: str | None = None,
        cnpj_tom: str | None = None,
        com_eventos: bool = False,
        skip_inicial: int = 0,
    ) -> Iterator[Pagina]:
        """Itera os documentos do periodo, pagina por pagina.

        Entregar a pagina inteira - e nao documento por documento - permite a
        quem chama gravar o pacote em disco de uma vez, sem precisar abrir cada
        XML antes de saber onde guardar.

        ``com_eventos`` fica **desligado** por padrao, e isso e a correcao de um
        defeito medido, nao uma preferencia. Com ele ligado, a consulta por data
        de emissao devolve menos do que existe e a paginacao termina cedo:

        - 01/08/2026: 168 documentos entregues de 259 existentes;
        - 16/08/2026: **zero** entregues de 55 existentes.

        Com ele desligado, os mesmos dias devolvem 259 e 55 - e o segundo bate
        exatamente com os 55 que o App SIEG havia baixado por conta propria. Os
        eventos vem pela rota propria, em :meth:`paginas_de_eventos`.
        """
        filtros = _filtros(
            data_inicio=data_inicio,
            data_fim=data_fim,
            upload_inicio=upload_inicio,
            upload_fim=upload_fim,
            cnpj_dest=cnpj_dest,
            cnpj_emit=cnpj_emit,
            cnpj_rem=cnpj_rem,
            cnpj_tom=cnpj_tom,
        )
        filtros["TipoXml"] = xml_type
        filtros["BaixarEventos"] = com_eventos

        # Com eventos no mesmo pacote o numero de arquivos passa do Take, entao
        # quem decide se a pagina veio cheia sao os CT-e.
        yield from self._paginar(
            "baixar-xmls", filtros, skip_inicial=skip_inicial, medir=lambda p: p.cte()
        )

    def paginas_de_eventos(
        self,
        *,
        data_inicio: str,
        data_fim: str,
        tipo_evento: int,
        xml_type: int = TIPO_XML_CTE,
        chave: str | None = None,
        cnpj_dest: str | None = None,
        cnpj_emit: str | None = None,
        cnpj_rem: str | None = None,
        cnpj_tom: str | None = None,
    ) -> Iterator[Pagina]:
        """Itera os eventos de UM tipo, pela rota dedicada.

        ``tipo_evento`` e obrigatorio porque a API exige: omitir, ou mandar 0,
        devolve HTTP 400 "Dados invalidos". Para varrer mais de um tipo, chame uma
        vez por codigo - ver :data:`TIPOS_EVENTO_CTE`.

        Atencao ao eixo de data: aqui e a data **do evento**, nao a da emissao do
        documento. Um CT-e de julho cancelado em agosto aparece na janela de
        agosto - e e esse o caso que mantem a flag de cancelamento em dia.
        """
        filtros: dict[str, Any] = {
            "TipoXml": xml_type,
            "TipoEvento": tipo_evento,
            "DataInicioEvento": _com_hora(data_inicio, "00:00:00"),
            "DataFimEvento": _com_hora(data_fim, "23:59:59"),
        }
        if chave:
            filtros["ChaveXml"] = chave
        for campo, valor in (
            ("CnpjDest", cnpj_dest),
            ("CnpjEmit", cnpj_emit),
            ("CnpjRem", cnpj_rem),
            ("CnpjTom", cnpj_tom),
        ):
            if valor:
                filtros[campo] = valor

        # Aqui todo item e evento, entao o que mede a pagina e o total.
        yield from self._paginar(
            "baixar-eventos", filtros, skip_inicial=0, medir=lambda p: len(p.documentos)
        )

    def baixar(self, **filtros: Any) -> Iterator[str]:
        """Itera os XMLs do periodo, ja decodificados, um a um."""
        for pagina in self.paginas(**filtros):
            yield from pagina.documentos

    def _paginar(
        self,
        rota: str,
        filtros: dict[str, Any],
        *,
        skip_inicial: int,
        medir: Any,
    ) -> Iterator[Pagina]:
        """Percorre as paginas por deslocamento, ate uma vir incompleta.

        A ordenacao do servidor e estavel - a mesma consulta repetida devolve as
        mesmas chaves - entao o deslocamento e confiavel. O cofre pode conter a
        mesma chave em mais de um registro (num dia real, 259 registros para 209
        chaves), e por isso o total baixado pode passar do numero de documentos
        distintos. Quem grava desduplica por chave; nada se perde nem se duplica.
        """
        skip = skip_inicial
        numero = 0

        while True:
            numero += 1
            pagina = self._pagina(rota, {**filtros, "Take": self.take, "Skip": skip}, skip)
            if pagina is None:
                return

            cheia = medir(pagina)
            log.info(
                "%s pagina %d: %d CT-e e %d evento(s) (skip=%d).",
                rota,
                numero,
                pagina.cte(),
                pagina.eventos(),
                skip,
            )

            yield pagina

            if cheia < self.take:
                return
            skip += self.take

    def _pagina(self, rota: str, corpo: dict[str, Any], skip: int) -> Pagina | None:
        resposta = self._post(rota, corpo)
        if resposta is None:
            return None

        bruto = getattr(resposta, "content", b"") or b""
        if bruto.startswith(ASSINATURA_ZIP):
            try:
                documentos = [xml for _, xml in xmls_do_zip(bruto)]
            except zipfile.BadZipFile as erro:
                raise SiegApiError(
                    f"ZIP ilegivel na resposta ({len(bruto)} bytes): {erro}"
                ) from erro
        else:
            # Formato antigo (array de Base64): empacotamos para que o disco
            # receba sempre a mesma coisa.
            documentos = [decodificar_xml(item) for item in _extrair_lote(resposta)]
            bruto = zipar(documentos)

        return Pagina(skip=skip, documentos=documentos, bruto=bruto)


# ------------------------------------------------------------------ auxiliares


def _filtros(
    *,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    upload_inicio: str | None = None,
    upload_fim: str | None = None,
    cnpj_dest: str | None = None,
    cnpj_emit: str | None = None,
    cnpj_rem: str | None = None,
    cnpj_tom: str | None = None,
) -> dict[str, Any]:
    """Monta o corpo comum a contar-xmls e baixar-xmls.

    Sao dois eixos de data, e a escolha entre eles importa:

    - **emissao** e o eixo do documento. Serve para reconstruir um periodo
      historico, mas nao para descobrir novidade: um CT-e emitido ontem pode
      chegar ao cofre so amanha.
    - **upload** e o eixo da chegada ao cofre. E o eixo da rotina diaria - traz
      exatamente o que apareceu desde a ultima execucao, sem reler o passado.

    A API exige pelo menos um dos dois pares (limite de 3 meses).

    As datas ganham hora: a API aceita hora/minuto/segundo para CT-e, e cobrir o
    dia inteiro evita perder documento emitido a tarde no ultimo dia do periodo.
    """
    if not (data_inicio and data_fim) and not (upload_inicio and upload_fim):
        raise SiegApiError(
            "informe o periodo por emissao (data_inicio/data_fim) ou por upload "
            "(upload_inicio/upload_fim)"
        )

    filtros: dict[str, Any] = {}
    for campo, valor, hora in (
        ("DataEmissaoInicio", data_inicio, "00:00:00"),
        ("DataEmissaoFim", data_fim, "23:59:59"),
        ("DataUploadInicio", upload_inicio, "00:00:00"),
        ("DataUploadFim", upload_fim, "23:59:59"),
    ):
        if valor:
            filtros[campo] = _com_hora(valor, hora)

    for campo, valor in (
        ("CnpjDest", cnpj_dest),
        ("CnpjEmit", cnpj_emit),
        ("CnpjRem", cnpj_rem),
        ("CnpjTom", cnpj_tom),
    ):
        if valor:
            filtros[campo] = valor
    return filtros


def _com_hora(data: str, hora: str) -> str:
    return data if "T" in data else f"{data}T{hora}"


def _conteudo_json(resposta: Any) -> object:
    """Desembrulha o envelope ResultApiGeneralObject, quando houver.

    A Engine responde ``{"IsSuccess":..., "ErrorMessage":..., "Data": {...}}``; o
    que interessa esta em ``Data``.
    """
    try:
        dados = resposta.json()
    except ValueError as erro:
        raise SiegApiError(f"resposta nao e JSON: {resposta.text[:200]}") from erro

    if isinstance(dados, dict) and ("IsSuccess" in dados or "IsFailure" in dados):
        if dados.get("IsFailure") or dados.get("IsSuccess") is False:
            raise SiegApiError(_mensagem_de_erro(dados))
        return dados.get("Data")

    return dados


def _mensagem_da_resposta(resposta: Any) -> str:
    try:
        dados = resposta.json()
    except ValueError:
        return str(getattr(resposta, "text", ""))[:300]
    return _mensagem_de_erro(dados) if isinstance(dados, dict) else str(dados)[:300]


def _mensagem_de_erro(dados: dict[str, Any]) -> str:
    """Monta a mensagem a partir dos envelopes de erro conhecidos.

    A Engine usa ``ErrorMessage``; o ``DownloadResponse`` antigo traz ``Status``,
    ``Codigo`` e ``Mensagens`` (lista); o 401 do gateway traz ``Message``.
    """
    partes: list[str] = []

    if dados.get("ErrorMessage"):
        partes.append(str(dados["ErrorMessage"]))

    mensagens = dados.get("Mensagens") or dados.get("mensagens")
    if isinstance(mensagens, list):
        partes.extend(str(item) for item in mensagens if item)
    elif mensagens:
        partes.append(str(mensagens))

    for chave in ("Message", "mensagem", "Mensagem"):
        if dados.get(chave):
            partes.append(str(dados[chave]))
            break

    codigo = dados.get("Codigo") or dados.get("codigo")
    if codigo:
        partes.append(f"(codigo {codigo})")

    return " ".join(partes) if partes else str(dados)[:300]


def _extrair_lote(resposta: Any) -> list[str]:
    """Normaliza o corpo da resposta para uma lista de strings Base64."""
    dados = _conteudo_json(resposta)

    if isinstance(dados, dict):
        for chave in ("xmls", "Xmls", "XMLs", "data"):
            if chave in dados:
                dados = dados[chave]
                break
        else:
            raise SiegApiError(_mensagem_de_erro(dados))

    if isinstance(dados, str):
        # Lote unico pode vir como uma string com os documentos separados por
        # virgula; qualquer outra string e mensagem de erro.
        if _parece_base64(dados):
            return [parte.strip() for parte in dados.split(",") if parte.strip()]
        raise SiegApiError(dados.strip())

    if dados is None:
        return []

    if not isinstance(dados, list):
        raise SiegApiError(f"formato de resposta inesperado: {type(dados).__name__}")

    return [item.strip() for item in dados if isinstance(item, str) and item.strip()]
