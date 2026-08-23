"""Linha de comando: baixa os CT-e de um periodo e gera o resumo.

    python -m sieg_cte --cnpj 00000000000000 --de 2026-08-01 --ate 2026-08-31
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from . import banco, pasta, report, storage
from .auth import AuthError
from .client import (
    TIPO_XML_CTE,
    TIPO_XML_NFE,
    TIPOS_EVENTO_CTE,
    Contagem,
    SiegApiError,
    SiegClient,
    chave_do_xml,
    xmls_do_zip,
)
from .config import ConfigError, credenciais_engine, saida_padrao, url_do_banco
from .parser import PAPEIS, ColetorCte, EventoCte, XmlInvalido

log = logging.getLogger("sieg_cte")

FORMATO_DATA = "%Y-%m-%d"

# Subpasta onde o modo API grava o que baixa. Fica separada do que o App SIEG
# escreve, para dar para comparar as duas fontes durante a transicao.
SUBPASTA_API = "api"

# Deixado na pasta do dia quando ele foi baixado inteiro. Existe porque o cofre
# pode guardar a mesma chave mais de uma vez - num dia real, 259 registros para
# 209 chaves. Sem o marcador, comparar a contagem do banco com a do cofre faria
# esse dia parecer incompleto para sempre, e ele seria rebaixado a cada execucao.
MARCADOR_COMPLETO = "_completo.json"

# Papel -> atributo do CteResumo que carrega o CNPJ daquele papel.
CNPJ_POR_PAPEL = {chave: atributo for chave, _, atributo in PAPEIS}
PAPEL_SEM_FILTRO = "todos"


@dataclass
class Contadores:
    baixados: int = 0
    eventos: int = 0
    cancelados: int = 0
    ignorados: int = 0
    outros_documentos: int = 0
    ja_processados: int = 0
    fora_do_escopo: int = 0
    nfe: int = 0
    erros: int = 0


def _cnpj(bruto: str) -> str:
    digitos = re.sub(r"\D", "", bruto)
    if len(digitos) != 14:
        raise argparse.ArgumentTypeError(
            f"CNPJ deve ter 14 digitos (recebi {len(digitos)}): {bruto!r}"
        )
    return digitos


def _data(bruto: str) -> date:
    try:
        return datetime.strptime(bruto, FORMATO_DATA).date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"data deve estar em AAAA-MM-DD: {bruto!r}") from None


def montar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sieg_cte",
        description=(
            "Extrai CT-e e gera planilha resumo. Por padrao baixa do cofre SIEG "
            "pela API; com --pasta, le XMLs que ja estao em disco."
        ),
    )
    parser.add_argument(
        "--pasta",
        type=Path,
        action="append",
        metavar="CAMINHO",
        help=(
            "le XMLs de um diretorio (ou .xml/.zip) em vez de chamar a API. "
            "Pode repetir: o App SIEG grava o download do Cofre e o da consulta "
            "por certificado em arvores diferentes"
        ),
    )
    parser.add_argument(
        "--cnpj",
        type=_cnpj,
        help=(
            "CNPJ da empresa (14 digitos). No modo API e opcional: sem ele, a "
            "consulta traz o cofre inteiro, cobrindo todas as filiais de uma vez"
        ),
    )
    parser.add_argument("--de", type=_data, help="data inicial de emissao (AAAA-MM-DD)")
    parser.add_argument("--ate", type=_data, help="data final de emissao (AAAA-MM-DD)")
    parser.add_argument(
        "--upload-de",
        type=_data,
        help=(
            "no modo API, busca pela data de CHEGADA ao cofre em vez da emissao. "
            "E o eixo da rotina diaria: traz o que apareceu desde a ultima "
            "execucao, sem reler os dias anteriores"
        ),
    )
    parser.add_argument("--upload-ate", type=_data, help="data final de chegada ao cofre")
    parser.add_argument("--saida", type=Path, help="pasta de destino (padrao: ./saida)")
    parser.add_argument(
        "--papel",
        default="todos",
        choices=("todos", "tom", "dest", "rem", "emit"),
        help=(
            "papel do CNPJ no CT-e. 'todos' (padrao) nao filtra: apenas anota na "
            "planilha o papel de --cnpj em cada documento"
        ),
    )
    parser.add_argument(
        "--sem-eventos",
        action="store_true",
        help="nao baixar eventos; sem eles nao ha como marcar CT-e cancelado",
    )
    parser.add_argument(
        "--organizar",
        action="store_true",
        help="com --pasta: alem da planilha, copia os XMLs para CNPJ/ano/mes",
    )
    parser.add_argument(
        "--banco",
        action="store_true",
        help="carrega no PostgreSQL indicado por DATABASE_URL no .env",
    )
    parser.add_argument(
        "--sem-planilha",
        action="store_true",
        help="nao gera .xlsx/.csv (util na execucao agendada, que so alimenta o banco)",
    )
    parser.add_argument(
        "--reprocessar",
        action="store_true",
        help="ignora o controle incremental e rele todos os arquivos",
    )
    parser.add_argument(
        "--criar-schema",
        action="store_true",
        help="cria tabelas, indices e a view no banco, e sincroniza empresas.toml",
    )
    parser.add_argument(
        "--xml-type",
        type=int,
        default=TIPO_XML_CTE,
        help=f"codigo do tipo de documento na API (padrao: {TIPO_XML_CTE} = CT-e)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log detalhado")
    return parser


def executar(argumentos: argparse.Namespace) -> int:
    if argumentos.de and argumentos.ate and argumentos.de > argumentos.ate:
        log.error("--de (%s) e posterior a --ate (%s).", argumentos.de, argumentos.ate)
        return 2

    if argumentos.criar_schema:
        return executar_criar_schema()

    if argumentos.pasta:
        return executar_pasta(argumentos)
    return executar_api(argumentos)


def executar_criar_schema() -> int:
    """Prepara o banco: cria o esquema e carrega as empresas do grupo."""
    try:
        url = url_do_banco()
    except ConfigError as erro:
        log.error("%s", erro)
        return 2

    try:
        with banco.conectar(url) as conexao:
            banco.aplicar_schema(conexao)
            empresas = banco.ler_empresas(Path("empresas.toml"))
            if empresas:
                banco.sincronizar_empresas(conexao, empresas)
            else:
                log.warning(
                    "empresas.toml ausente ou vazio: a view vw_cte nao tera filiais "
                    "para resolver o papel."
                )
    except banco.BancoError as erro:
        log.error("%s", erro)
        return 1

    return 0


def executar_api(argumentos: argparse.Namespace) -> int:
    """Baixa do Cofre pela API e carrega no banco.

    A API entra so como fonte de bytes: cada pagina e gravada em disco como o
    ZIP que ela e, e dali em diante o fluxo e o mesmo do --pasta - ja provado
    contra 8045 arquivos reais. Nao ha um segundo caminho de carga para manter.

    Sao dois modos, por eixo de data:

    - **chegada ao cofre** (--upload-de/--upload-ate): uma passada na janela.
      E o modo da rotina diaria - traz o que apareceu desde a ultima execucao.
    - **emissao** (--de/--ate): dia por dia, para reconstruir historico.
    """
    if not _periodo_valido(argumentos):
        return 2

    try:
        cred = credenciais_engine()
    except ConfigError as erro:
        log.error("%s", erro)
        return 2

    raiz = saida_padrao(argumentos.saida) / SUBPASTA_API
    filtro, rotulo = _filtro_da_api(argumentos)

    conexao = None
    if argumentos.banco:
        try:
            conexao = banco.conectar(url_do_banco())
        except (ConfigError, banco.BancoError) as erro:
            log.error("%s", erro)
            return 2

    cliente = SiegClient(cred)

    try:
        if argumentos.upload_de:
            codigo = _por_upload(cliente, argumentos, raiz, conexao, filtro, rotulo)
        else:
            codigo = _por_emissao(cliente, argumentos, raiz, conexao, filtro, rotulo)
    except KeyboardInterrupt:
        log.warning("Interrompido. O que foi gravado fica; rodar de novo continua de onde parou.")
        return 130
    except (SiegApiError, AuthError, banco.BancoError) as erro:
        # Falha de API ou de banco tem que sair como uma linha de log legivel. Um
        # traceback numa execucao agendada e ruido que ninguem le - e, pior, some
        # do log se quem chama tratar stderr como erro terminante.
        log.error("%s: %s", type(erro).__name__, erro)
        return 1
    finally:
        if conexao is not None:
            conexao.close()

    log.info("Pasta de saida: %s", raiz.resolve())
    return codigo


def _periodo_valido(argumentos: argparse.Namespace) -> bool:
    if argumentos.upload_de or argumentos.upload_ate:
        if not (argumentos.upload_de and argumentos.upload_ate):
            log.error("--upload-de e --upload-ate andam juntos.")
            return False
        return True

    if argumentos.de and argumentos.ate:
        return True

    log.error(
        "No modo API informe --de/--ate (emissao) ou --upload-de/--upload-ate "
        "(chegada ao cofre). Para ler XMLs do disco, use --pasta."
    )
    return False


def _filtro_da_api(argumentos: argparse.Namespace) -> tuple[dict[str, str], str]:
    """Decide se filtramos por CNPJ ou trazemos o cofre inteiro.

    Sem --cnpj nao vai filtro nenhum, e isso e de proposito: o cofre e da conta
    do grupo, entao uma consulta so cobre as 16 filiais - e nao ha risco de
    perder documento por causa do papel da filial nele.
    """
    if not argumentos.cnpj:
        return {}, "cofre inteiro"

    papel = "tom" if argumentos.papel == PAPEL_SEM_FILTRO else argumentos.papel
    return {f"cnpj_{papel}": argumentos.cnpj}, f"{argumentos.cnpj} como {papel}"


# --------------------------------------------------- eixo da chegada ao cofre


def _por_upload(
    cliente: SiegClient,
    argumentos: argparse.Namespace,
    raiz: Path,
    conexao,
    filtro: dict[str, str],
    rotulo: str,
) -> int:
    """Uma janela de chegada ao cofre, numa passada so."""
    de = argumentos.upload_de.strftime(FORMATO_DATA)
    ate = argumentos.upload_ate.strftime(FORMATO_DATA)
    log.info("Chegada ao cofre de %s a %s (%s).", de, ate, rotulo)

    contagem = cliente.contar(upload_inicio=de, upload_fim=ate, **filtro)
    esperado = contagem.de(argumentos.xml_type)
    if esperado == 0:
        return _alarme_de_silencio(argumentos.upload_de, argumentos.upload_ate)

    log.info(
        "%d documento(s) chegaram: ~%d pagina(s), ~%.0f min.",
        esperado,
        contagem.paginas(cliente.take, argumentos.xml_type),
        contagem.minutos(cliente.take, argumentos.xml_type),
    )

    destino = f"{_prefixo_do_tipo(argumentos)}upload/{de}_{ate}"
    paginas, chaves, registros = _gravar_paginas(
        cliente, argumentos, raiz, destino, upload_inicio=de, upload_fim=ate, **filtro
    )
    codigo = _conferir(chaves, registros, esperado)

    paginas += _gravar_eventos(
        cliente,
        argumentos,
        raiz,
        f"{destino}/eventos",
        argumentos.upload_de,
        argumentos.upload_ate,
        filtro,
    )

    if paginas:
        arvore = raiz.joinpath(*destino.split("/"))
        codigo = max(codigo, _carregar_arvore(argumentos, arvore, conexao))
    return codigo


def _alarme_de_silencio(de: date, ate: date) -> int:
    """Grava ERRO quando um intervalo que inclui dia util nao trouxe nada.

    Com a API como fonte unica, nao existe mais uma segunda origem para acusar
    falha por divergencia. Uma interrupcao silenciosa - credencial revogada,
    certificado vencido, mudanca na API - passaria semanas sem ninguem notar. Fim
    de semana sem CT-e e normal; dia util inteiro sem nenhum, nao e.
    """
    uteis = [dia for dia in _dias(de, ate) if dia.weekday() < 5]

    if not uteis:
        log.info("Nada chegou ao cofre de %s a %s - so fim de semana, e normal.", de, ate)
        return 0

    log.error(
        "ALARME: nada chegou ao cofre de %s a %s, e o intervalo tem %d dia(s) util(eis). "
        "Confira no painel do SIEG se a chave de API e os certificados continuam validos.",
        de,
        ate,
        len(uteis),
    )
    return 1

# ----------------------------------------------------------- eixo da emissao


def _por_emissao(
    cliente: SiegClient,
    argumentos: argparse.Namespace,
    raiz: Path,
    conexao,
    filtro: dict[str, str],
    rotulo: str,
) -> int:
    """Dia por dia, que e o recorte que da retomada a um historico longo."""
    # Um intervalo longo ja completo no banco custa uma requisicao para
    # descobrir, em vez de uma por dia.
    if argumentos.de != argumentos.ate:
        contagem, ja = _situacao(cliente, conexao, argumentos, filtro, argumentos.de, argumentos.ate)
        no_cofre = contagem.de(argumentos.xml_type)
        if no_cofre == 0:
            log.info("Cofre nao tem documento desse tipo de %s a %s.", argumentos.de, argumentos.ate)
            return 0
        if ja >= no_cofre:
            log.info("Banco ja tem %d de %d do intervalo; nada a fazer.", ja, no_cofre)
            return 0
        log.info("Intervalo tem %d no cofre e %d no banco.", no_cofre, ja)

    dias = _dias(argumentos.de, argumentos.ate)
    codigo = 0

    for indice, dia in enumerate(dias, 1):
        log.info("--- [%d/%d] %s (%s) ---", indice, len(dias), dia, rotulo)
        try:
            paginas, faltou, contagem, entregues = _baixar_dia(
                cliente, argumentos, raiz, conexao, filtro, dia
            )
        except (SiegApiError, AuthError) as erro:
            # Um dia que falha nao pode levar o resto do periodo com ele.
            log.error("%s: %s", dia, erro)
            codigo = 1
            continue

        if faltou:
            codigo = 1
        if paginas:
            destino = _destino_do_dia(argumentos, dia)
            arvore = raiz.joinpath(*destino.split("/"))
            codigo = max(codigo, _carregar_arvore(argumentos, arvore, conexao))
            # So depois de carregar da para saber se o dia fechou: o banco e o
            # unico lugar que ve a uniao de todas as execucoes.
            if _fechou_o_dia(conexao, argumentos, filtro, dia, entregues):
                _marcar_dia_completo(raiz, destino, contagem, entregues, argumentos)

    # Uma passada de eventos para o periodo inteiro, e nao uma por dia: o
    # conjunto de eventos e o mesmo, e repeti-lo 13 vezes num backfill de 13 dias
    # seria gastar 13 vezes a vazao pelo mesmo dado.
    hoje = date.today()
    destino = f"eventos/{argumentos.de}_{hoje}"
    if _gravar_eventos(cliente, argumentos, raiz, destino, argumentos.de, hoje, filtro):
        arvore = raiz / "eventos" / f"{argumentos.de}_{hoje}"
        codigo = max(codigo, _carregar_arvore(argumentos, arvore, conexao))

    return codigo


def _baixar_dia(
    cliente: SiegClient,
    argumentos: argparse.Namespace,
    raiz: Path,
    conexao,
    filtro: dict[str, str],
    dia: date,
) -> tuple[int, bool, Contagem, int]:
    """Baixa um dia.

    Devolve (paginas a carregar, faltou documento, contagem do cofre, chaves
    distintas). ``paginas`` conta tambem as que ja estavam em disco: quem chama
    usa isso para decidir se carrega a arvore, e recarregar o que ja foi
    carregado nao custa nada - o controle incremental pula arquivo conhecido.
    """
    contagem, ja = _situacao(cliente, conexao, argumentos, filtro, dia, dia)

    esperado = contagem.de(argumentos.xml_type)
    if esperado == 0:
        log.info("Cofre nao tem documento desse tipo nesse dia.")
        return 0, False, contagem, 0

    destino = _destino_do_dia(argumentos, dia)

    if not argumentos.reprocessar:
        if _dia_completo(raiz, destino, contagem, argumentos):
            log.info("Dia ja baixado por inteiro (%d no cofre); pulando.", esperado)
            return 0, False, contagem, 0
        if ja >= esperado:
            log.info("Banco ja tem %d de %d documento(s); pulando.", ja, esperado)
            return 0, False, contagem, 0

        # Terceira chance antes de gastar vazao: as paginas podem estar todas em
        # disco, de uma execucao que baixou o dia e parou antes de gravar o
        # marcador. Ler o disco custa segundos; rebaixar custa 31 s por pagina.
        paginas, registros, chaves = _paginas_em_disco(raiz, destino)
        if chaves and registros >= esperado:
            log.info(
                "Dia ja esta em disco: %d pagina(s), %d registro(s), %d chave(s) - "
                "carregando sem baixar de novo.",
                paginas,
                registros,
                chaves,
            )
            return paginas, False, contagem, chaves

    log.info(
        "Cofre tem %d e o banco %d: ~%d pagina(s), ~%.0f min.",
        esperado,
        ja,
        contagem.paginas(cliente.take, argumentos.xml_type),
        contagem.minutos(cliente.take, argumentos.xml_type),
    )

    data = dia.strftime(FORMATO_DATA)
    paginas, chaves, registros = _gravar_paginas(
        cliente, argumentos, raiz, destino, data_inicio=data, data_fim=data, **filtro
    )

    return (
        paginas,
        bool(_conferir(chaves, registros, contagem.de(argumentos.xml_type))),
        contagem,
        chaves,
    )


def _paginas_em_disco(raiz: Path, destino: str) -> tuple[int, int, int]:
    """(paginas, registros, chaves distintas) das paginas ja gravadas do dia.

    Uma pagina ilegivel derruba a contagem para zero de proposito: com o disco
    duvidoso, o certo e rebaixar o dia, nao tentar adivinhar o que falta.
    """
    pasta_do_dia = raiz.joinpath(*destino.split("/"))
    registros = paginas = 0
    chaves: set[str] = set()

    for caminho in sorted(pasta_do_dia.glob("pagina_*.zip")):
        paginas += 1
        try:
            for _nome, conteudo in xmls_do_zip(caminho):
                registros += 1
                chave = chave_do_xml(conteudo)
                if chave:
                    chaves.add(chave)
        except (zipfile.BadZipFile, OSError) as erro:
            log.warning("Pagina ilegivel (%s): %s - vou rebaixar o dia.", caminho.name, erro)
            return paginas, 0, 0

    return paginas, registros, len(chaves)


def _fechou_o_dia(
    conexao,
    argumentos: argparse.Namespace,
    filtro: dict[str, str],
    dia: date,
    entregues: int,
) -> bool:
    """O banco alcancou as chaves distintas que a API entregou nesse dia?

    A comparacao e chave contra chave, e nao chave contra registro. O
    ``contar-xmls`` do SIEG conta registros, e paginas vizinhas repetem CT-e: um
    dia real trouxe 1677 registros para 1511 chaves. Cobrar do banco os 1677
    seria cobrar uma coisa que nao existe - o banco guarda uma linha por chave,
    como deve. Era esse o erro que fazia o dia nunca fechar e ser rebaixado em
    toda execucao seguinte, gastando a vazao inteira em dado ja gravado.

    Quem detecta perda de verdade e o `_conferir`, que compara registro com
    registro. Aqui a pergunta e so "o que veio ja esta gravado?".

    Reconsulta depois da carga porque a resposta muda com ela - e porque uma
    execucao anterior pode ter trazido parte dos documentos. Sem banco nao ha como
    afirmar, e o dia fica sem marcador.
    """
    if conexao is None or entregues == 0:
        return False

    ja = banco.contar_ctes(conexao, de=dia, ate=dia, **_alvo_no_banco(argumentos, filtro))
    if ja >= entregues:
        log.info("Dia %s fechado: %d CT-e no banco, %d entregues.", dia, ja, entregues)
        return True

    log.warning(
        "Dia %s: banco tem %d das %d chaves entregues - fica sem marcador, "
        "para a proxima execucao tentar de novo.",
        dia,
        ja,
        entregues,
    )
    return False


def _dia_completo(
    raiz: Path, destino: str, contagem: Contagem, argumentos: argparse.Namespace | None = None
) -> bool:
    """O marcador do dia cobre o que o cofre tem agora?

    Comparar com a contagem atual, em vez de so checar se o marcador existe, e o
    que faz um documento atrasado ser percebido: a contagem muda, o marcador
    deixa de valer e o dia e rebaixado.
    """
    caminho = raiz.joinpath(*destino.split("/")) / MARCADOR_COMPLETO
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False

    xml_type = argumentos.xml_type if argumentos is not None else TIPO_XML_CTE
    return dados.get("cte_no_cofre") == contagem.de(xml_type)


def _marcar_dia_completo(
    raiz: Path,
    destino: str,
    contagem: Contagem,
    entregues: int,
    argumentos: argparse.Namespace | None = None,
) -> None:
    caminho = raiz.joinpath(*destino.split("/")) / MARCADOR_COMPLETO
    conteudo = {
        # `cte_no_cofre` guarda o numero de REGISTROS, que e o que o `contar-xmls`
        # devolve: e ele que muda quando chega documento atrasado, e e essa
        # mudanca que invalida o marcador. `chaves` fica ao lado so para conferir
        # depois quantos CT-e distintos o dia tinha.
        "cte_no_cofre": contagem.de(
            argumentos.xml_type if argumentos is not None else TIPO_XML_CTE
        ),
        "chaves": entregues,
        "quando": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        caminho.write_text(json.dumps(conteudo, indent=2), encoding="utf-8")
    except OSError as erro:
        # Sem o marcador o dia so sera rebaixado na proxima vez; nao e fatal.
        log.warning("Nao consegui marcar %s como completo: %s", destino, erro)



# ------------------------------------------------------------------ comuns


def _situacao(
    cliente: SiegClient,
    conexao,
    argumentos: argparse.Namespace,
    filtro: dict[str, str],
    de: date,
    ate: date,
) -> tuple[Contagem, int]:
    """(o que o cofre tem, o que o banco ja tem) num intervalo de emissao.

    Comparar os dois e a retomada do projeto, e nao precisa de arquivo de
    controle: a resposta vem do estado real do banco, entao se corrige sozinha.
    O que nao da e retomar no meio de um dia - a API nao tem filtro de "o que
    falta", e deduzir pelo Skip perderia documento se a ordem mudasse.
    """
    contagem = cliente.contar(
        data_inicio=de.strftime(FORMATO_DATA), data_fim=ate.strftime(FORMATO_DATA), **filtro
    )

    if conexao is None:
        return contagem, 0

    ja = banco.contar_ctes(conexao, de=de, ate=ate, **_alvo_no_banco(argumentos, filtro))
    return contagem, ja


def _alvo_no_banco(argumentos: argparse.Namespace, filtro: dict[str, str]) -> dict[str, str]:
    """Traduz o filtro da API para a coluna e a tabela equivalentes no banco.

    A tabela acompanha o tipo pedido: contar CT-e para decidir se um dia de NF-e
    ja veio compararia numeros de documentos diferentes, e o dia nunca fecharia.
    """
    tabela = {"tabela": "nfe" if argumentos.xml_type == TIPO_XML_NFE else "cte"}
    if not filtro:
        return tabela

    papel = "tom" if argumentos.papel == PAPEL_SEM_FILTRO else argumentos.papel
    return {**tabela, "cnpj": argumentos.cnpj, "campo": CNPJ_POR_PAPEL[papel]}


def _gravar_paginas(
    cliente: SiegClient,
    argumentos: argparse.Namespace,
    raiz: Path,
    destino: str,
    **filtros,
) -> tuple[int, int, int]:
    """Grava cada pagina como o ZIP que veio. Devolve (paginas, chaves, registros).

    Os dois numeros servem a perguntas diferentes, e confundi-los foi um bug
    real. **Chaves distintas** e quantos CT-e o dia tem de fato, e e o que o
    banco pode alcancar - paginas vizinhas repetem documento. **Registros** e o
    que a API entregou na soma das paginas, e e o unico numero comparavel com o
    `contar-xmls`, que tambem conta registros.
    """
    paginas = registros = 0
    chaves: set[str] = set()

    for pagina in cliente.paginas(xml_type=argumentos.xml_type, **filtros):
        resultado = storage.salvar_pacote(pagina.bruto, raiz, destino, pagina.skip)
        paginas += 1
        registros += pagina.cte()
        for xml in pagina.documentos:
            chave = chave_do_xml(xml)
            if chave:
                chaves.add(chave)
        log.debug("%s (%d documentos)", resultado.caminho.name, len(pagina.documentos))

    repetidos = registros - len(chaves)
    log.info(
        "%d pagina(s) gravada(s), %d registro(s), %d chave(s) distinta(s)%s.",
        paginas,
        registros,
        len(chaves),
        f" - {repetidos} repetido(s)" if repetidos > 0 else "",
    )
    return paginas, len(chaves), registros


def _gravar_eventos(
    cliente: SiegClient,
    argumentos: argparse.Namespace,
    raiz: Path,
    destino: str,
    de: date,
    ate: date,
    filtro: dict[str, str],
) -> int:
    """Segunda passada, so de eventos, pela rota /baixar-eventos.

    Sao chamadas separadas porque pedir os eventos junto com os documentos
    corrompe a paginacao (ver `client.paginas`), e porque a rota exige um
    ``TipoEvento`` concreto - nao existe "todos os eventos" numa chamada. Varremos
    um codigo por vez, de `TIPOS_EVENTO_CTE`.

    O custo em vazao vale o dado inteiro: sem os eventos nao ha como marcar CT-e
    cancelado.

    O eixo aqui e a data **do evento**: um CT-e de julho cancelado hoje aparece
    na janela de hoje, e e isso que mantem a flag de cancelamento em dia.
    """
    if argumentos.sem_eventos:
        return 0

    paginas = 0
    for tipo in TIPOS_EVENTO_CTE:
        try:
            for pagina in cliente.paginas_de_eventos(
                data_inicio=de.strftime(FORMATO_DATA),
                data_fim=ate.strftime(FORMATO_DATA),
                tipo_evento=tipo,
                xml_type=argumentos.xml_type,
                **filtro,
            ):
                # Sub-pasta por tipo: paginas de tipos diferentes reusam os mesmos
                # numeros de skip e se sobrescreveriam.
                storage.salvar_pacote(pagina.bruto, raiz, f"{destino}/{tipo}", pagina.skip)
                paginas += 1
        except SiegApiError as erro:
            # Um tipo que a API recusa nao pode levar os outros com ele: e assim
            # que o 610601 (que a documentacao cita, mas a rota nao honra) deixa
            # de atrapalhar a coleta do 110111, que e o que funciona.
            log.warning("Eventos tipo %s: %s", tipo, erro)

    log.info("%d pagina(s) de eventos.", paginas)
    return paginas

def _eventos_no_escopo(conexao, eventos: Sequence[EventoCte]) -> list[EventoCte]:
    """Descarta so o evento que se sabe ser de CT-e fora do escopo.

    O criterio e deliberadamente conservador. Um evento pode chegar antes do seu
    CT-e - a rota de eventos varre por data de evento, nao de emissao -, entao
    exigir que a chave ja esteja em `cte` perderia cancelamento legitimo. Aqui so
    cai fora o que esta registrado como recusado; na duvida, grava.
    """
    if not eventos:
        return []

    fora = banco.chaves_fora_escopo(conexao, [e.chave for e in eventos])
    return [e for e in eventos if e.chave not in fora] if fora else list(eventos)


def _conferir(chaves: int, registros: int, esperado: int) -> int:
    """Confere o que veio contra o que o cofre disse ter.

    Vale o alarme: foi por esta conta que se descobriu que o filtro de emissao
    sozinho entregava 168 de 259 documentos. Sem conferir, a perda e silenciosa.

    A comparacao e **registro contra registro**. Comparar as chaves distintas com
    a contagem do cofre - que conta registros - acusava falta em quase todo dia
    util, porque a repeticao entre paginas e normal: 1677 registros para 1511
    chaves nao e um dia com 166 documentos perdidos. Um alarme que grita sempre
    e um alarme que se aprende a ignorar, e era isso que estava sendo construido.
    """
    if registros >= esperado:
        if chaves == 0 and esperado > 0:
            # Registros vieram mas nenhuma chave saiu deles: o conteudo nao e o
            # que se espera de um CT-e, e carregar isso no banco nao daria nada.
            log.error("Vieram %d registro(s) sem nenhuma chave legivel.", registros)
            return 1
        return 0

    log.error(
        "A API entregou %d registro(s) mas o cofre diz ter %d - faltaram %d "
        "(chaves distintas: %d).",
        registros,
        esperado,
        esperado - registros,
        chaves,
    )
    return 1


def _dias(de: date, ate: date) -> list[date]:
    return [de + timedelta(days=n) for n in range((ate - de).days + 1)]


def _prefixo_do_tipo(argumentos: argparse.Namespace) -> str:
    """Subpasta por tipo de documento.

    Sem isso, uma pagina de NF-e sobrescreveria a pagina de mesmo numero dos
    CT-e: os dois comecam em skip=0 no mesmo dia.
    """
    return "nfe/" if argumentos.xml_type == TIPO_XML_NFE else ""


def _destino_do_dia(argumentos: argparse.Namespace, dia: date) -> str:
    """Subpasta do dia dentro da raiz da API: ano/mes/dia.

    Com --cnpj o CNPJ entra na frente, para que uma consulta filtrada nao misture
    suas paginas com as do cofre inteiro - os numeros de pagina sao diferentes.
    """
    dentro = f"{_prefixo_do_tipo(argumentos)}{dia:%Y}/{dia:%m}/{dia:%d}"
    return f"{argumentos.cnpj}/{dentro}" if argumentos.cnpj else dentro


def _carregar_arvore(argumentos: argparse.Namespace, arvore: Path, conexao) -> int:
    """Passa o que foi baixado pelo mesmo processamento do modo --pasta."""
    if not arvore.exists():
        return 0

    proprios = argparse.Namespace(**vars(argumentos))
    proprios.pasta = [arvore]
    return _processar_pasta(proprios, [arvore], conexao)


def executar_pasta(argumentos: argparse.Namespace) -> int:
    """Le XMLs ja gravados em disco (App SIEG, Robocopy ou download manual)."""
    origens_pasta = list(argumentos.pasta)

    # Uma pasta ausente e erro de digitacao; varias, com alguma faltando, e
    # situacao normal: o App SIEG so cria a arvore da consulta por certificado
    # depois que ela captura o primeiro documento.
    existentes = [caminho for caminho in origens_pasta if caminho.exists()]
    for ausente in (c for c in origens_pasta if not c.exists()):
        if len(origens_pasta) == 1:
            log.error("Nao encontrei: %s", ausente)
            return 2
        log.info("Pasta ainda nao existe, ignorando: %s", ausente)

    if not existentes:
        log.error("Nenhuma das pastas informadas existe.")
        return 2

    conexao = None
    if argumentos.banco:
        try:
            conexao = banco.conectar(url_do_banco())
        except (ConfigError, banco.BancoError) as erro:
            log.error("%s", erro)
            return 2

    try:
        return _processar_pasta(argumentos, existentes, conexao)
    finally:
        if conexao is not None:
            conexao.close()


def _processar_pasta(argumentos: argparse.Namespace, origens_pasta: list[Path], conexao) -> int:
    saida = saida_padrao(argumentos.saida)
    coletor = ColetorCte()
    contadores = Contadores()
    origens: dict[str, str] = {}
    lidos = 0

    arquivos: list[Path] = []
    for origem in origens_pasta:
        encontrados = pasta.listar_arquivos(origem)
        log.info("%s: %d arquivo(s)", origem.resolve(), len(encontrados))
        arquivos.extend(encontrados)

    if not arquivos:
        alvos = ", ".join(str(o) for o in origens_pasta)
        log.error("Nenhum arquivo .xml ou .zip encontrado em %s", alvos)
        return 2

    novos = _somente_novos(arquivos, conexao, argumentos.reprocessar, contadores)
    log.info("Lendo %d de %d arquivo(s).", len(novos), len(arquivos))

    for caminho in novos:
        for referencia, xml in pasta.ler_arquivo(caminho):
            lidos += 1
            try:
                tipo, objeto = coletor.adicionar(xml)
            except XmlInvalido as erro:
                contadores.erros += 1
                log.warning("%s: %s", referencia, erro)
                continue

            if tipo == "cte":
                if not _passa_filtro(objeto, argumentos):
                    contadores.ignorados += 1
                    continue
                contadores.baixados += 1
                origens[objeto.chave] = referencia
                if argumentos.organizar:
                    storage.salvar_cte(
                        xml, objeto, saida, _cnpj_do_resumo(objeto, argumentos)
                    )
            elif tipo == "evento":
                contadores.eventos += 1
            elif tipo == "nfe":
                contadores.nfe += 1
                origens[objeto.chave] = referencia
            else:
                # Eventos de NF-e convivem na mesma arvore: ignorar em silencio.
                contadores.outros_documentos += 1

    resumos = [r for r in coletor.finalizar() if _passa_filtro(r, argumentos)]
    contadores.cancelados = sum(1 for r in resumos if r.cancelado)

    if conexao is not None:
        try:
            # Filtro de escopo: a auditoria olha so o que chega para o grupo. O
            # download nao consegue recortar isso - filtrar na API custaria uma
            # consulta por filial, e a 2 req/min isso e inviavel -, entao o
            # recorte acontece aqui, na carga.
            dentro, fora = banco.separar_por_escopo(
                resumos, banco.cnpjs_do_grupo(conexao)
            )
            if fora:
                banco.registrar_fora_escopo(conexao, fora)
                contadores.fora_do_escopo = len(fora)

            banco.gravar_ctes(conexao, dentro, origens)

            if coletor.notas:
                notas, _fora_nfe = banco.separar_nfes_por_escopo(
                    list(coletor.notas.values()), banco.cnpjs_do_grupo(conexao)
                )
                banco.gravar_nfes(conexao, notas, origens)
            banco.gravar_eventos(
                conexao, _eventos_no_escopo(conexao, coletor.eventos)
            )
            # So marca os arquivos depois que o conteudo deles esta gravado.
            banco.registrar_arquivos(conexao, [_ficha(c) for c in novos])
        except banco.BancoError as erro:
            log.error("%s", erro)
            return 1

    if argumentos.sem_planilha:
        pass
    elif resumos:
        report.gerar(resumos, saida, _nome_do_resumo(resumos, argumentos), argumentos.cnpj)
    else:
        log.warning("Nenhum CT-e correspondeu aos filtros; planilha nao gerada.")

    log.info("--------------------------------------------")
    log.info("Arquivos lidos      : %d", lidos)
    if contadores.ja_processados:
        log.info("Ja processados      : %d (pulados)", contadores.ja_processados)
    log.info("CT-e no resumo      : %d", len(resumos))
    log.info("  cancelados        : %d", contadores.cancelados)
    log.info("Eventos de CT-e     : %d", contadores.eventos)
    if contadores.nfe:
        log.info("NF-e                : %d", contadores.nfe)
    if contadores.outros_documentos:
        log.info("Outros documentos   : %d (NF-e e afins, ignorados)", contadores.outros_documentos)
    if contadores.ignorados:
        log.info("Fora do filtro      : %d", contadores.ignorados)
    if contadores.fora_do_escopo:
        log.info(
            "Fora do escopo      : %d (grupo nao e destinatario; chave guardada)",
            contadores.fora_do_escopo,
        )
    if contadores.erros:
        log.info("Com erro            : %d", contadores.erros)
    log.info("Pasta de saida   : %s", saida.resolve())

    return 1 if contadores.erros else 0


def _ficha(caminho: Path) -> tuple[str, int, datetime]:
    """Identidade do arquivo para o controle incremental."""
    info = caminho.stat()
    return str(caminho), info.st_size, datetime.fromtimestamp(info.st_mtime)


def _somente_novos(
    arquivos: list[Path],
    conexao,
    reprocessar: bool,
    contadores: Contadores,
) -> list[Path]:
    """Descarta o que ja foi processado e nao mudou desde entao.

    Sem banco nao ha onde guardar o controle, entao le tudo. Tamanho e data de
    modificacao juntos bastam: o App SIEG regrava o arquivo inteiro quando ha
    correcao, o que muda pelo menos um dos dois.
    """
    if conexao is None or reprocessar:
        return arquivos

    conhecidos = banco.arquivos_conhecidos(conexao)
    if not conhecidos:
        return arquivos

    novos = []
    for caminho in arquivos:
        caminho_str, tamanho, modificado = _ficha(caminho)
        anterior = conhecidos.get(caminho_str)
        if anterior and anterior[0] == tamanho and anterior[1] == modificado:
            contadores.ja_processados += 1
            continue
        novos.append(caminho)
    return novos


def _passa_filtro(resumo, argumentos: argparse.Namespace) -> bool:
    """Aplica CNPJ/papel e intervalo de datas, quando informados.

    Com --papel todos o CNPJ deixa de ser filtro e passa a ser apenas a
    referencia para a coluna de papel da planilha.
    """
    if argumentos.cnpj and argumentos.papel != PAPEL_SEM_FILTRO:
        if getattr(resumo, CNPJ_POR_PAPEL[argumentos.papel]) != argumentos.cnpj:
            return False

    if resumo.data_emissao is not None:
        emissao = resumo.data_emissao.date()
        if argumentos.de and emissao < argumentos.de:
            return False
        if argumentos.ate and emissao > argumentos.ate:
            return False

    return True


def _cnpj_do_resumo(resumo, argumentos: argparse.Namespace) -> str:
    """Pasta de destino: o CNPJ informado ou, na falta dele, o do tomador."""
    if argumentos.cnpj:
        return argumentos.cnpj
    papel = "tom" if argumentos.papel == PAPEL_SEM_FILTRO else argumentos.papel
    return getattr(resumo, CNPJ_POR_PAPEL[papel]) or "sem-cnpj"


def _nome_do_resumo(resumos, argumentos: argparse.Namespace) -> str:
    datas = [r.data_emissao.date() for r in resumos if r.data_emissao]
    inicio = argumentos.de or (min(datas) if datas else None)
    fim = argumentos.ate or (max(datas) if datas else None)
    periodo = f"{inicio}_{fim}" if inicio and fim else "periodo-indefinido"
    return f"resumo_{argumentos.cnpj or 'todos'}_{periodo}"


def main(argv: list[str] | None = None) -> int:
    argumentos = montar_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if argumentos.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stdout,
    )
    return executar(argumentos)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
