"""Testes da leitura de NF-e: o que a nota declara sobre a operacao."""

from __future__ import annotations

from decimal import Decimal

import pytest

from sieg_cte.parser import NfeResumo, XmlInvalido, parse_nfe, tipo_documento

CHAVE = "26260810203040000555550070010554041491379964"


def nota(*, itens: str = '<det><prod><CFOP>5102</CFOP></prod></det>', **campos) -> str:
    ide = "".join(
        f"<{tag}>{valor}</{tag}>"
        for tag, valor in {
            "nNF": "123",
            "serie": "1",
            "dhEmi": "2026-08-17T09:20:00-03:00",
            "natOp": "Venda",
            "finNFe": "1",
            "tpNF": "1",
            **campos,
        }.items()
    )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<nfeProc><NFe><infNFe Id="NFe{CHAVE}">'
        f"<ide>{ide}</ide>"
        f"<emit><CNPJ>11222333000181</CNPJ><xNome>FORNECEDOR SA</xNome></emit>"
        f"<dest><CNPJ>10203040000555</CNPJ><xNome>DISTRIBUIDORA EXEMPLO</xNome></dest>"
        f"{itens}"
        f"<total><ICMSTot><vNF>1250.75</vNF></ICMSTot></total>"
        f"</infNFe></NFe></nfeProc>"
    )


def test_reconhece_nfe():
    assert tipo_documento(nota()) == "nfe"


def test_le_o_cabecalho():
    r = parse_nfe(nota())

    assert r.chave == CHAVE
    assert r.numero == "123"
    assert r.emitente_cnpj == "11222333000181"
    assert r.destinatario_cnpj == "10203040000555"
    assert r.valor_total == Decimal("1250.75")
    assert r.data_emissao.hour == 9


def test_chave_invalida_e_recusada():
    with pytest.raises(XmlInvalido, match="chave de acesso"):
        parse_nfe('<nfeProc><NFe><infNFe Id="NFe123"/></NFe></nfeProc>')


def test_sem_grupo_infnfe():
    with pytest.raises(XmlInvalido, match="infNFe"):
        parse_nfe("<nfeProc><NFe/></nfeProc>")


# ------------------------------------------------------------------ natureza


@pytest.mark.parametrize(
    "cfop,esperado",
    [
        ("5102", "VENDA"),
        ("6102", "VENDA"),
        ("5403", "VENDA"),
        ("5409", "TRANSFERENCIA"),  # transferencia com ST - passou por OUTRA na 1a versao
        ("6152", "TRANSFERENCIA"),
        ("6557", "TRANSFERENCIA"),  # vasilhame
        ("1202", "DEVOLUCAO"),
        ("5411", "DEVOLUCAO"),
        ("6949", "OUTRA"),  # guarda-chuva: garantia, estorno, amostra
    ],
)
def test_natureza_vem_dos_tres_ultimos_digitos_do_cfop(cfop, esperado):
    """O primeiro digito e o sentido; a natureza esta nos tres seguintes.

    Classificar pelo codigo inteiro obrigaria a listar cada natureza quatro
    vezes, e foi assim que o 5409 escapou na primeira versao.
    """
    assert NfeResumo(chave=CHAVE, cfop=cfop).natureza == esperado


def test_finalidade_tem_precedencia_sobre_o_cfop():
    """finNFe=4 e declaracao direta do emitente; o CFOP e do item e pode variar
    entre as linhas de uma mesma nota."""
    r = parse_nfe(nota(finNFe="4", itens="<det><prod><CFOP>5102</CFOP></prod></det>"))

    assert r.finalidade == "Devolucao"
    assert r.natureza == "DEVOLUCAO"


def test_cfop_predominante_entre_itens():
    """Nota que mistura CFOP: o mais frequente e menos arbitrario que o primeiro,
    que e so ordem de digitacao."""
    itens = (
        "<det><prod><CFOP>5102</CFOP></prod></det>"
        "<det><prod><CFOP>5409</CFOP></prod></det>"
        "<det><prod><CFOP>5409</CFOP></prod></det>"
    )
    assert parse_nfe(nota(itens=itens)).cfop == "5409"


def test_nota_sem_itens_nao_quebra():
    r = parse_nfe(nota(itens=""))

    assert r.cfop is None
    assert r.natureza == "OUTRA"


def test_finalidade_desconhecida_fica_como_veio():
    assert parse_nfe(nota(finNFe="9")).finalidade == "9"


# ------------------------------------------------------------------- coletor


def test_coletor_separa_nfe_de_cte():
    from sieg_cte.parser import ColetorCte

    coletor = ColetorCte()
    tipo, objeto = coletor.adicionar(nota())

    assert tipo == "nfe"
    assert coletor.notas[CHAVE] is objeto
    assert coletor.resumos == {}
