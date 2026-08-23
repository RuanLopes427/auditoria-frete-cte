from __future__ import annotations

import csv
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from sieg_cte import report, storage
from sieg_cte.parser import ComponenteFrete, CteResumo, EventoCte

CNPJ = "12345678000199"
CHAVE = "35260812345678000199570010000012341123456789"


def resumo(**ajustes) -> CteResumo:
    padrao = {
        "chave": CHAVE,
        "numero": "1234",
        "serie": "1",
        "data_emissao": datetime(2026, 8, 12, 14, 35),
        "cfop": "5353",
        "emitente_cnpj": "11222333000181",
        "emitente_nome": "TRANSPORTADORA EXEMPLO LTDA",
        "valor_total_prestacao": Decimal("1250.75"),
        "valor_icms": Decimal("150.09"),
    }
    return CteResumo(**{**padrao, **ajustes})


# ---------------------------------------------------------------- gravacao


def test_salva_no_layout_cnpj_ano_mes(tmp_path: Path):
    resultado = storage.salvar_cte("<CTe/>", resumo(), tmp_path, CNPJ)

    assert resultado.novo is True
    assert resultado.caminho == tmp_path / CNPJ / "2026" / "08" / f"{CHAVE}.xml"
    assert resultado.caminho.read_text(encoding="utf-8") == "<CTe/>"


def test_segunda_gravacao_nao_reescreve(tmp_path: Path):
    storage.salvar_cte("<CTe>original</CTe>", resumo(), tmp_path, CNPJ)
    segunda = storage.salvar_cte("<CTe>outro</CTe>", resumo(), tmp_path, CNPJ)

    assert segunda.novo is False
    assert segunda.caminho.read_text(encoding="utf-8") == "<CTe>original</CTe>"


def test_nao_deixa_arquivo_temporario(tmp_path: Path):
    storage.salvar_cte("<CTe/>", resumo(), tmp_path, CNPJ)

    assert list(tmp_path.rglob("*.tmp")) == []


def test_cte_sem_data_vai_para_pasta_propria(tmp_path: Path):
    resultado = storage.salvar_cte("<CTe/>", resumo(data_emissao=None), tmp_path, CNPJ)

    assert resultado.caminho.parent == tmp_path / CNPJ / storage.SEM_DATA


def test_prologo_iso_e_reescrito_para_utf8(tmp_path: Path):
    xml = '<?xml version="1.0" encoding="ISO-8859-1"?><CTe/>'

    resultado = storage.salvar_cte(xml, resumo(), tmp_path, CNPJ)

    gravado = resultado.caminho.read_text(encoding="utf-8")
    assert 'encoding="UTF-8"' in gravado
    assert "ISO-8859-1" not in gravado


def test_evento_vai_para_subpasta_eventos(tmp_path: Path):
    evento = EventoCte(
        chave=CHAVE,
        tipo_evento="110111",
        sequencia="1",
        data_evento=datetime(2026, 8, 21, 10, 15),
    )

    resultado = storage.salvar_evento("<procEventoCTe/>", evento, tmp_path, CNPJ)

    assert resultado.caminho == (
        tmp_path / CNPJ / "2026" / "08" / "eventos" / f"{CHAVE}-110111-1.xml"
    )


# ---------------------------------------------------------------- planilha


def test_xlsx_tem_cabecalho_e_valores(tmp_path: Path):
    destino = report.gerar_xlsx([resumo(), resumo(cancelado=True)], tmp_path / "r.xlsx")

    aba = load_workbook(destino).active
    cabecalhos = [celula.value for celula in aba[1]]

    assert cabecalhos[0] == "Chave de acesso"
    assert aba.freeze_panes == "A2"
    assert aba.cell(row=2, column=1).value == CHAVE
    # Chave como texto, senao o Excel exibe em notacao cientifica.
    assert aba.cell(row=2, column=1).number_format == "@"
    assert aba.cell(row=2, column=cabecalhos.index("Valor do frete") + 1).value == Decimal("1250.75")
    assert aba.cell(row=2, column=cabecalhos.index("Cancelado") + 1).value == "NAO"
    assert aba.cell(row=3, column=cabecalhos.index("Cancelado") + 1).value == "SIM"


def test_csv_usa_ponto_e_virgula_e_virgula_decimal(tmp_path: Path):
    destino = report.gerar_csv([resumo()], tmp_path / "r.csv")

    with destino.open(encoding="utf-8-sig", newline="") as arquivo:
        linhas = list(csv.reader(arquivo, delimiter=";"))

    cabecalho, primeira = linhas[0], linhas[1]
    assert primeira[cabecalho.index("Valor do frete")] == "1250,75"
    assert primeira[cabecalho.index("Emissao")] == "12/08/2026 14:35"


def test_gerar_produz_os_tres_arquivos(tmp_path: Path):
    caminhos = report.gerar([resumo()], tmp_path, "resumo_teste")

    assert [caminho.name for caminho in caminhos] == [
        "resumo_teste.xlsx",
        "resumo_teste.csv",
        "resumo_teste_composicao.csv",
    ]
    assert all(caminho.exists() for caminho in caminhos)


# ------------------------------------------------- composicao do frete


def resumo_com_componentes() -> CteResumo:
    return resumo(
        componentes=[
            ComponenteFrete(nome="FRETE VALOR", valor=Decimal("800.00")),
            ComponenteFrete(nome="GRIS", valor=Decimal("150.00")),
        ]
    )


def test_aba_composicao_uma_linha_por_parcela(tmp_path: Path):
    destino = report.gerar_xlsx([resumo_com_componentes()], tmp_path / "r.xlsx")

    planilha = load_workbook(destino)
    assert planilha.sheetnames == ["CT-e", "Composicao"]

    aba = planilha["Composicao"]
    assert [c.value for c in aba[1]][:6] == [
        "Chave de acesso", "Emissao", "CNPJ emitente", "Emitente", "Ordem", "Componente",
    ]
    assert aba.max_row == 3
    assert [aba.cell(row=l, column=6).value for l in (2, 3)] == ["FRETE VALOR", "GRIS"]
    assert [aba.cell(row=l, column=5).value for l in (2, 3)] == [1, 2]
    assert aba.cell(row=2, column=1).value == CHAVE


def test_soma_e_diferenca_na_aba_principal(tmp_path: Path):
    destino = report.gerar_xlsx([resumo_com_componentes()], tmp_path / "r.xlsx")

    aba = load_workbook(destino)["CT-e"]
    cabecalhos = [c.value for c in aba[1]]
    soma = aba.cell(row=2, column=cabecalhos.index("Soma dos componentes") + 1).value
    dif = aba.cell(row=2, column=cabecalhos.index("Diferenca frete-componentes") + 1).value

    assert soma == Decimal("950.00")
    # Frete de 1250,75 com parcelas somando 950,00.
    assert dif == Decimal("300.75")


def test_cte_sem_composicao_nao_gera_linha(tmp_path: Path):
    destino = report.gerar_xlsx([resumo()], tmp_path / "r.xlsx")

    assert load_workbook(destino)["Composicao"].max_row == 1


def test_csv_de_composicao(tmp_path: Path):
    destino = report.gerar_csv_composicao([resumo_com_componentes()], tmp_path / "c.csv")

    with destino.open(encoding="utf-8-sig", newline="") as arquivo:
        linhas = list(csv.reader(arquivo, delimiter=";"))

    assert len(linhas) == 3
    assert linhas[1][5:] == ["FRETE VALOR", "800,00"]
