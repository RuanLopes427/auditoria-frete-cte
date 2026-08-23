"""Gravacao dos XMLs em disco, de forma idempotente.

Layout: ``<saida>/<CNPJ>/<ano>/<mes>/<chave>.xml``, com os eventos em um
subdiretorio ``eventos/``. O nome do arquivo e a chave de acesso, entao rodar
a mesma extracao duas vezes nao duplica nada.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .parser import CteResumo, EventoCte

log = logging.getLogger(__name__)

_PROLOGO_ENCODING = re.compile(r'(<\?xml[^>]*encoding=)([\'"])([\w.-]+)\2', re.IGNORECASE)
SEM_DATA = "sem-data"


@dataclass(frozen=True)
class ResultadoGravacao:
    caminho: Path
    novo: bool


def normalizar_prologo(xml: str) -> str:
    """Ajusta o encoding declarado para UTF-8, que e como o arquivo e gravado.

    Sem isso, um CT-e que chega declarando ISO-8859-1 viraria um arquivo UTF-8
    com prologo mentindo o encoding - e parsers estritos recusariam o arquivo.
    """
    return _PROLOGO_ENCODING.sub(r'\g<1>\g<2>UTF-8\g<2>', xml, count=1)


def _pasta_periodo(raiz: Path, cnpj: str, data: datetime | None) -> Path:
    if data is None:
        return raiz / cnpj / SEM_DATA
    return raiz / cnpj / f"{data.year:04d}" / f"{data.month:02d}"


def _gravar(destino: Path, xml: str) -> ResultadoGravacao:
    if destino.exists():
        return ResultadoGravacao(destino, novo=False)

    destino.parent.mkdir(parents=True, exist_ok=True)

    # Grava em arquivo temporario e renomeia: uma execucao interrompida nao
    # deixa XML truncado, que na proxima rodada passaria por "ja baixado".
    temporario = destino.parent / f"{destino.name}.tmp"
    temporario.write_text(normalizar_prologo(xml), encoding="utf-8")
    os.replace(temporario, destino)

    return ResultadoGravacao(destino, novo=True)


def salvar_cte(xml: str, resumo: CteResumo, raiz: Path, cnpj: str) -> ResultadoGravacao:
    destino = _pasta_periodo(raiz, cnpj, resumo.data_emissao) / f"{resumo.chave}.xml"
    return _gravar(destino, xml)


def salvar_evento(xml: str, evento: EventoCte, raiz: Path, cnpj: str) -> ResultadoGravacao:
    nome = f"{evento.chave}-{evento.tipo_evento}-{evento.sequencia}.xml"
    destino = _pasta_periodo(raiz, cnpj, evento.data_evento) / "eventos" / nome
    return _gravar(destino, xml)


def salvar_pacote(bruto: bytes, raiz: Path, subpasta: str, skip: int) -> ResultadoGravacao:
    """Grava o ZIP de uma pagina da API, como ele veio.

    Guardar o pacote inteiro em vez de abrir cada XML tem tres vantagens: o
    download nao precisa entender o conteudo, o controle incremental trata a
    pagina como uma unidade so, e a pasta fica com dezenas de arquivos em vez de
    milhares.

    Reescrever a mesma pagina com conteudo identico e evitado de proposito: a
    data de modificacao e o que diz ao controle incremental que algo mudou.
    """
    destino = raiz.joinpath(*subpasta.split("/")) / f"pagina_{skip:06d}.zip"

    if destino.exists() and destino.stat().st_size == len(bruto):
        if destino.read_bytes() == bruto:
            return ResultadoGravacao(destino, novo=False)

    destino.parent.mkdir(parents=True, exist_ok=True)

    temporario = destino.parent / f"{destino.name}.tmp"
    temporario.write_bytes(bruto)
    os.replace(temporario, destino)

    return ResultadoGravacao(destino, novo=True)
