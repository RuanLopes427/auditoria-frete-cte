from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from sieg_cte.parser import (
    ColetorCte,
    XmlInvalido,
    papeis_do_cnpj,
    parse_cte,
    parse_evento,
    tipo_documento,
)

FIXTURES = Path(__file__).parent / "fixtures"

CHAVE_PROC = "35260812345678000199570010000012341123456789"
CHAVE_TOMA4 = "35260812345678000199570010000012351123456780"


def ler(nome: str) -> str:
    return (FIXTURES / nome).read_text(encoding="utf-8")


@pytest.fixture
def cte_proc() -> str:
    return ler("cte_proc.xml")


@pytest.fixture
def cte_toma4() -> str:
    return ler("cte_toma4.xml")


@pytest.fixture
def evento() -> str:
    return ler("evento_cancelamento.xml")


def test_cte_proc_extrai_campos_principais(cte_proc):
    resumo = parse_cte(cte_proc)

    assert resumo.chave == CHAVE_PROC
    assert resumo.numero == "1234"
    assert resumo.serie == "1"
    assert resumo.data_emissao == datetime(2026, 8, 12, 14, 35)
    assert resumo.cfop == "5353"
    assert resumo.tipo_cte == "Normal"
    assert (resumo.uf_inicio, resumo.uf_fim) == ("SP", "RJ")
    assert resumo.valor_total_prestacao == Decimal("1250.75")
    assert resumo.valor_icms == Decimal("150.09")
    assert resumo.cancelado is False


def test_cte_proc_extrai_participantes_e_protocolo(cte_proc):
    resumo = parse_cte(cte_proc)

    assert resumo.emitente_cnpj == "11222333000181"
    assert resumo.remetente_nome == "INDUSTRIA REMETENTE SA"
    assert resumo.destinatario_cnpj == "12345678000199"
    # toma3/toma = 3 aponta para o grupo <dest>.
    assert resumo.tomador_cnpj == "12345678000199"
    assert resumo.tomador_nome == "COMERCIO DESTINATARIO LTDA"
    assert resumo.protocolo == "135260009988776"


def test_cte_sem_proc_e_com_toma4(cte_toma4):
    resumo = parse_cte(cte_toma4)

    assert resumo.chave == CHAVE_TOMA4
    assert resumo.tipo_cte == "Complemento de valores"
    # Tomador declarado direto no grupo toma4.
    assert resumo.tomador_cnpj == "12345678000199"
    # Remetente pessoa fisica: o CPF entra no lugar do CNPJ.
    assert resumo.remetente_cnpj == "12345678901"
    # ICMS do Simples Nacional nao traz vICMS.
    assert resumo.valor_icms is None
    assert resumo.protocolo is None


def test_classificacao_dos_documentos(cte_proc, cte_toma4, evento):
    assert tipo_documento(cte_proc) == "cte"
    assert tipo_documento(cte_toma4) == "cte"
    assert tipo_documento(evento) == "evento"


def test_evento_de_cancelamento(evento):
    lido = parse_evento(evento)

    assert lido.chave == CHAVE_TOMA4
    assert lido.tipo_evento == "110111"
    assert lido.registrado is True
    assert lido.e_cancelamento is True


def test_coletor_marca_cancelado_mesmo_com_evento_antes(cte_proc, cte_toma4, evento):
    coletor = ColetorCte()

    # O evento chega antes do CT-e a que se refere.
    coletor.adicionar(evento)
    coletor.adicionar(cte_toma4)
    coletor.adicionar(cte_proc)

    resumos = coletor.finalizar()

    assert [r.chave for r in resumos] == [CHAVE_PROC, CHAVE_TOMA4]  # ordenado por emissao
    por_chave = {r.chave: r for r in resumos}
    assert por_chave[CHAVE_TOMA4].cancelado is True
    assert por_chave[CHAVE_PROC].cancelado is False


def test_coletor_ignora_evento_orfao(evento):
    coletor = ColetorCte()
    coletor.adicionar(evento)

    assert coletor.finalizar() == []


def test_xml_invalido():
    with pytest.raises(XmlInvalido):
        parse_cte("<isso nao fecha")

    with pytest.raises(XmlInvalido):
        parse_cte("<cteProc><semInfCte/></cteProc>")


def test_chave_com_tamanho_errado():
    xml = '<CTe xmlns="http://www.portalfiscal.inf.br/cte"><infCte Id="CTe123"/></CTe>'
    with pytest.raises(XmlInvalido, match="chave de acesso"):
        parse_cte(xml)


def test_cancelamento_tambem_pelo_codigo_610601(evento):
    # O SIEG documenta 610601 como "Cancelamento CTe" no filtro TypeEvent.
    variante = evento.replace("<tpEvento>110111</tpEvento>", "<tpEvento>610601</tpEvento>")

    assert parse_evento(variante).e_cancelamento is True

    coletor = ColetorCte()
    coletor.adicionar(variante)
    coletor.adicionar(ler("cte_toma4.xml"))

    assert coletor.finalizar()[0].cancelado is True


# ------------------------------------------------------------ ICMS e papeis

CTE_ICMS45 = """<?xml version="1.0" encoding="UTF-8"?>
<CTe xmlns="http://www.portalfiscal.inf.br/cte">
  <infCte versao="3.00" Id="CTe35260812345678000199570010000012361123456781">
    <ide><nCT>1236</nCT><dhEmi>2026-08-05T08:00:00-03:00</dhEmi></ide>
    <emit><CNPJ>11222333000181</CNPJ></emit>
    <vPrest><vTPrest>100.00</vTPrest></vPrest>
    <imp><ICMS><ICMS45><CST>41</CST></ICMS45></ICMS></imp>
  </infCte>
</CTe>"""


def test_icms_tributado_traz_grupo_cst_e_valor(cte_proc):
    resumo = parse_cte(cte_proc)

    assert (resumo.icms_grupo, resumo.icms_cst) == ("ICMS00", "00")
    assert resumo.valor_icms == Decimal("150.09")


def test_icms_simples_nacional_sem_valor(cte_toma4):
    resumo = parse_cte(cte_toma4)

    assert (resumo.icms_grupo, resumo.icms_cst) == ("ICMSSN", "90")
    assert resumo.valor_icms is None


def test_icms45_isento_explica_o_branco():
    # Sem a CST, um isento parece falha de extracao na planilha.
    resumo = parse_cte(CTE_ICMS45)

    assert (resumo.icms_grupo, resumo.icms_cst) == ("ICMS45", "41")
    assert resumo.valor_icms is None


def test_papeis_acumulam_no_mesmo_cte(cte_toma4):
    # No movimento real a empresa costuma ser tomadora e outra coisa ao mesmo tempo.
    resumo = parse_cte(cte_toma4)

    assert papeis_do_cnpj(resumo, "12345678000199") == ["Tomador", "Destinatario"]


def test_papel_do_emitente(cte_proc):
    assert papeis_do_cnpj(parse_cte(cte_proc), "11222333000181") == ["Emitente"]


def test_cnpj_de_terceiro_nao_tem_papel(cte_proc):
    assert papeis_do_cnpj(parse_cte(cte_proc), "00000000000000") == []


def test_sem_cnpj_de_referencia_nao_ha_papel(cte_proc):
    assert papeis_do_cnpj(parse_cte(cte_proc), None) == []


EVENTO_NFE = """<?xml version="1.0" encoding="UTF-8"?>
<procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.00">
  <evento versao="1.00">
    <infEvento Id="ID2102002626077021056200014555001000005871104640327001">
      <chNFe>26260770210562000145550010000058711046403270</chNFe>
      <tpEvento>210210</tpEvento>
      <nSeqEvento>1</nSeqEvento>
    </infEvento>
  </evento>
</procEventoNFe>"""


def test_evento_de_nfe_nao_e_evento_de_cte():
    # Na pasta do App SIEG convivem eventos de NF-e; tratar como CT-e
    # transformaria centenas deles em "erro" no relatorio.
    assert tipo_documento(EVENTO_NFE) == "desconhecido"


def test_coletor_ignora_evento_de_nfe(cte_proc):
    coletor = ColetorCte()

    assert coletor.adicionar(EVENTO_NFE) == ("desconhecido", None)

    coletor.adicionar(cte_proc)
    assert len(coletor.finalizar()) == 1


COMPROVANTE_ENTREGA = """<?xml version="1.0" encoding="UTF-8"?>
<procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.00">
  <evento versao="1.00">
    <infEvento Id="ID610130262607051020300001605500100000240241333208422">
      <chNFe>26260705102030000160550010000240241333208422</chNFe>
      <dhEvento>2026-07-17T15:10:25-03:00</dhEvento>
      <tpEvento>610130</tpEvento>
      <nSeqEvento>1</nSeqEvento>
      <detEvento versao="1.00">
        <descEvento>Comprovante de Entrega do CT-e</descEvento>
        <CTe>
          <chCTe>26260710735143001258570060000003901000598917</chCTe>
          <dhEntrega>2026-07-17T09:00:41-03:00</dhEntrega>
        </CTe>
      </detEvento>
    </infEvento>
  </evento>
</procEventoNFe>"""


def test_comprovante_de_entrega_acha_a_chave_aninhada():
    # O evento 610130 e emitido contra a NF-e; a chave do CT-e fica em
    # detEvento/CTe/chCTe, e nao no nivel do infEvento.
    assert tipo_documento(COMPROVANTE_ENTREGA) == "evento"

    evento = parse_evento(COMPROVANTE_ENTREGA)

    assert evento.chave == "26260710735143001258570060000003901000598917"
    assert evento.tipo_evento == "610130"
    assert evento.e_cancelamento is False


# ------------------------------------------------- composicao do frete

CTE_COMPOSICAO = """<?xml version="1.0" encoding="UTF-8"?>
<CTe xmlns="http://www.portalfiscal.inf.br/cte">
  <infCte versao="3.00" Id="CTe35260812345678000199570010000012371123456782">
    <ide><nCT>1237</nCT><dhEmi>2026-08-06T08:00:00-03:00</dhEmi></ide>
    <emit><CNPJ>11222333000181</CNPJ></emit>
    <vPrest>
      <vTPrest>1000.00</vTPrest>
      <Comp><xNome>FRETE VALOR</xNome><vComp>800.00</vComp></Comp>
      <Comp><xNome>GRIS</xNome><vComp>150.00</vComp></Comp>
      <Comp><xNome>VALOR PEDAGIO</xNome><vComp>50.00</vComp></Comp>
    </vPrest>
  </infCte>
</CTe>"""


def test_le_as_parcelas_na_ordem_declarada():
    resumo = parse_cte(CTE_COMPOSICAO)

    assert [c.nome for c in resumo.componentes] == ["FRETE VALOR", "GRIS", "VALOR PEDAGIO"]
    assert [c.valor for c in resumo.componentes] == [
        Decimal("800.00"), Decimal("150.00"), Decimal("50.00")
    ]


def test_soma_das_parcelas_fecha_com_o_total():
    resumo = parse_cte(CTE_COMPOSICAO)

    assert resumo.soma_componentes == Decimal("1000.00")
    assert resumo.diferenca_componentes == Decimal("0.00")


def test_diferenca_denuncia_composicao_incompleta():
    xml = CTE_COMPOSICAO.replace("<vTPrest>1000.00</vTPrest>", "<vTPrest>1200.00</vTPrest>")

    assert parse_cte(xml).diferenca_componentes == Decimal("200.00")


def test_cte_sem_composicao(cte_toma4):
    resumo = parse_cte(cte_toma4)

    assert resumo.componentes == []
    assert resumo.soma_componentes is None
    assert resumo.diferenca_componentes is None


def test_componente_sem_nome_nao_derruba():
    xml = CTE_COMPOSICAO.replace("<xNome>GRIS</xNome>", "")

    nomes = [c.nome for c in parse_cte(xml).componentes]

    assert nomes == ["FRETE VALOR", "(sem nome)", "VALOR PEDAGIO"]
