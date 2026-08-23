"""Geracao da planilha resumo (.xlsx e .csv) a partir dos CT-e lidos."""

from __future__ import annotations

import csv
import logging
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from .parser import CteResumo, papeis_do_cnpj

log = logging.getLogger(__name__)

FORMATO_DATA = "DD/MM/YYYY HH:MM"
FORMATO_MOEDA = "#,##0.00"
FORMATO_TEXTO = "@"

# (cabecalho, atributo do CteResumo, formato no Excel, largura)
COLUNAS: tuple[tuple[str, str, str | None, int], ...] = (
    ("Chave de acesso", "chave", FORMATO_TEXTO, 46),
    ("Numero", "numero", None, 10),
    ("Serie", "serie", None, 7),
    ("Emissao", "data_emissao", FORMATO_DATA, 18),
    ("CFOP", "cfop", FORMATO_TEXTO, 8),
    ("Natureza da operacao", "natureza_operacao", None, 28),
    ("Tipo do CT-e", "tipo_cte", None, 20),
    ("UF origem", "uf_inicio", None, 10),
    ("UF destino", "uf_fim", None, 11),
    ("CNPJ emitente", "emitente_cnpj", FORMATO_TEXTO, 18),
    ("Emitente", "emitente_nome", None, 34),
    ("CNPJ remetente", "remetente_cnpj", FORMATO_TEXTO, 18),
    ("Remetente", "remetente_nome", None, 34),
    ("CNPJ destinatario", "destinatario_cnpj", FORMATO_TEXTO, 18),
    ("Destinatario", "destinatario_nome", None, 34),
    ("CNPJ tomador", "tomador_cnpj", FORMATO_TEXTO, 18),
    ("Tomador", "tomador_nome", None, 34),
    ("Valor do frete", "valor_total_prestacao", FORMATO_MOEDA, 16),
    ("Valor a receber", "valor_receber", FORMATO_MOEDA, 16),
    ("ICMS", "valor_icms", FORMATO_MOEDA, 14),
    ("Grupo ICMS", "icms_grupo", FORMATO_TEXTO, 13),
    ("CST ICMS", "icms_cst", FORMATO_TEXTO, 11),
    ("Soma dos componentes", "soma_componentes", FORMATO_MOEDA, 21),
    ("Diferenca frete-componentes", "diferenca_componentes", FORMATO_MOEDA, 27),
    ("Protocolo", "protocolo", FORMATO_TEXTO, 18),
    ("Cancelado", "cancelado", None, 11),
)

# Aba/arquivo separado: a composicao e 1:N, nao cabe como coluna na linha do CT-e.
COLUNAS_COMPOSICAO: tuple[tuple[str, str | None, int], ...] = (
    ("Chave de acesso", FORMATO_TEXTO, 46),
    ("Emissao", FORMATO_DATA, 18),
    ("CNPJ emitente", FORMATO_TEXTO, 18),
    ("Emitente", None, 34),
    ("Ordem", None, 8),
    ("Componente", None, 26),
    ("Valor", FORMATO_MOEDA, 14),
)

# Coluna derivada: depende do CNPJ de referencia, nao de um atributo do resumo.
COLUNA_PAPEL = ("Papel do CNPJ", FORMATO_TEXTO, 24)


def cabecalhos() -> list[str]:
    return [cabecalho for cabecalho, _, _, _ in COLUNAS] + [COLUNA_PAPEL[0]]


def _valor_planilha(resumo: CteResumo, atributo: str):
    valor = getattr(resumo, atributo)
    if isinstance(valor, bool):
        return "SIM" if valor else "NAO"
    return valor


def _valor_csv(valor) -> str:
    if valor is None:
        return ""
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y %H:%M")
    if isinstance(valor, Decimal):
        # Virgula decimal: e assim que o Excel em pt-BR le o CSV.
        return f"{valor:.2f}".replace(".", ",")
    return str(valor)


def _papel(resumo: CteResumo, cnpj_referencia: str | None) -> str:
    return ", ".join(papeis_do_cnpj(resumo, cnpj_referencia))


def linhas_composicao(resumos: Sequence[CteResumo]) -> list[list]:
    """Formato longo: uma linha por parcela de frete, ligada pela chave."""
    linhas = []
    for resumo in resumos:
        for ordem, componente in enumerate(resumo.componentes, start=1):
            linhas.append(
                [
                    resumo.chave,
                    resumo.data_emissao,
                    resumo.emitente_cnpj,
                    resumo.emitente_nome,
                    ordem,
                    componente.nome,
                    componente.valor,
                ]
            )
    return linhas


def _escrever_aba_composicao(planilha: Workbook, resumos: Sequence[CteResumo]) -> int:
    aba = planilha.create_sheet("Composicao")
    negrito = Font(bold=True)

    for indice, (cabecalho, _, largura) in enumerate(COLUNAS_COMPOSICAO, start=1):
        celula = aba.cell(row=1, column=indice, value=cabecalho)
        celula.font = negrito
        aba.column_dimensions[get_column_letter(indice)].width = largura

    linhas = linhas_composicao(resumos)
    for numero, valores in enumerate(linhas, start=2):
        for indice, ((_, formato, _), valor) in enumerate(
            zip(COLUNAS_COMPOSICAO, valores), start=1
        ):
            celula = aba.cell(row=numero, column=indice, value=valor)
            if formato:
                celula.number_format = formato

    aba.freeze_panes = "A2"
    aba.auto_filter.ref = (
        f"A1:{get_column_letter(len(COLUNAS_COMPOSICAO))}{max(len(linhas) + 1, 1)}"
    )
    return len(linhas)


def gerar_xlsx(
    resumos: Sequence[CteResumo], destino: Path, cnpj_referencia: str | None = None
) -> Path:
    planilha = Workbook()
    aba = planilha.active
    aba.title = "CT-e"

    negrito = Font(bold=True)
    colunas = [*COLUNAS, (COLUNA_PAPEL[0], None, COLUNA_PAPEL[1], COLUNA_PAPEL[2])]
    for indice, (cabecalho, _, _, largura) in enumerate(colunas, start=1):
        celula = aba.cell(row=1, column=indice, value=cabecalho)
        celula.font = negrito
        celula.alignment = Alignment(vertical="center")
        aba.column_dimensions[get_column_letter(indice)].width = largura

    for linha, resumo in enumerate(resumos, start=2):
        for indice, (_, atributo, formato, _) in enumerate(colunas, start=1):
            valor = (
                _papel(resumo, cnpj_referencia)
                if atributo is None
                else _valor_planilha(resumo, atributo)
            )
            celula = aba.cell(row=linha, column=indice, value=valor)
            if formato:
                celula.number_format = formato

    aba.freeze_panes = "A2"
    aba.auto_filter.ref = f"A1:{get_column_letter(len(colunas))}{max(len(resumos) + 1, 1)}"

    parcelas = _escrever_aba_composicao(planilha, resumos)
    log.info("Aba Composicao: %d parcela(s) de frete.", parcelas)

    destino.parent.mkdir(parents=True, exist_ok=True)
    planilha.save(destino)
    return destino


def gerar_csv(
    resumos: Sequence[CteResumo], destino: Path, cnpj_referencia: str | None = None
) -> Path:
    destino.parent.mkdir(parents=True, exist_ok=True)

    # utf-8-sig + ';' para o Excel em pt-BR abrir com acentos e colunas certas.
    with destino.open("w", encoding="utf-8-sig", newline="") as arquivo:
        escritor = csv.writer(arquivo, delimiter=";")
        escritor.writerow(cabecalhos())
        for resumo in resumos:
            linha = [
                _valor_csv(_valor_planilha(resumo, atributo)) for _, atributo, _, _ in COLUNAS
            ]
            linha.append(_papel(resumo, cnpj_referencia))
            escritor.writerow(linha)

    return destino


def gerar_csv_composicao(resumos: Sequence[CteResumo], destino: Path) -> Path:
    """Versao CSV do formato longo - o .csv nao comporta duas abas."""
    destino.parent.mkdir(parents=True, exist_ok=True)

    with destino.open("w", encoding="utf-8-sig", newline="") as arquivo:
        escritor = csv.writer(arquivo, delimiter=";")
        escritor.writerow([cabecalho for cabecalho, _, _ in COLUNAS_COMPOSICAO])
        for linha in linhas_composicao(resumos):
            escritor.writerow([_valor_csv(valor) for valor in linha])

    return destino


def gerar(
    resumos: Sequence[CteResumo],
    pasta: Path,
    nome_base: str,
    cnpj_referencia: str | None = None,
) -> list[Path]:
    """Escreve as duas versoes do resumo e devolve os caminhos gerados."""
    caminhos = [
        gerar_xlsx(resumos, pasta / f"{nome_base}.xlsx", cnpj_referencia),
        gerar_csv(resumos, pasta / f"{nome_base}.csv", cnpj_referencia),
        gerar_csv_composicao(resumos, pasta / f"{nome_base}_composicao.csv"),
    ]
    log.info("Planilha resumo: %s", " e ".join(str(caminho) for caminho in caminhos))
    return caminhos
