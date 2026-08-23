"""Leitura de XMLs ja baixados em disco.

Caminho alternativo a API: os XMLs chegam ao computador por outro meio (App
SIEG / Robocopy, ou o download manual em lote pelo Hub, que vem em .zip) e daqui
para frente o fluxo e o mesmo - parser, planilha e, opcionalmente, organizacao
na arvore CNPJ/ano/mes.
"""

from __future__ import annotations

import logging
import zipfile
from collections.abc import Iterator
from pathlib import Path

from .client import decodificar_bytes, xmls_do_zip

log = logging.getLogger(__name__)

EXTENSOES_XML = (".xml",)
EXTENSOES_COMPACTADAS = (".zip",)


def _ler_zip(caminho: Path) -> Iterator[tuple[str, str]]:
    """Devolve (origem, conteudo) de cada XML dentro do .zip.

    Um .zip corrompido em disco e aviso, nao interrupcao: o resto da pasta ainda
    tem valor. Na resposta da API o mesmo erro e fatal - ver `client.py`.
    """
    try:
        for membro, conteudo in xmls_do_zip(caminho):
            yield f"{caminho.name}!{membro}", conteudo
    except zipfile.BadZipFile as erro:
        log.warning("Arquivo .zip ilegivel (%s): %s", caminho.name, erro)


def listar_arquivos(raiz: Path) -> list[Path]:
    """Arquivos fisicos a processar (.xml e .zip), em ordem estavel.

    E a unidade do controle incremental: um .zip conta como um arquivo, nao
    como os N membros que carrega dentro.
    """
    if raiz.is_file():
        return [raiz]

    return sorted(
        caminho
        for caminho in raiz.rglob("*")
        if caminho.is_file()
        and caminho.name.lower().endswith(EXTENSOES_XML + EXTENSOES_COMPACTADAS)
    )


def ler_arquivo(caminho: Path) -> Iterator[tuple[str, str]]:
    """Devolve (origem, conteudo) de um arquivo - varios, se for .zip."""
    if caminho.name.lower().endswith(EXTENSOES_COMPACTADAS):
        yield from _ler_zip(caminho)
    else:
        yield str(caminho), decodificar_bytes(caminho.read_bytes())


def ler_xmls(raiz: Path) -> Iterator[tuple[str, str]]:
    """Percorre a pasta e devolve (origem, conteudo) de cada XML encontrado.

    Aceita ``raiz`` sendo um arquivo unico (.xml ou .zip) ou um diretorio, que e
    percorrido recursivamente. ``origem`` serve so para mensagens de erro.
    """
    for caminho in listar_arquivos(raiz):
        yield from ler_arquivo(caminho)
