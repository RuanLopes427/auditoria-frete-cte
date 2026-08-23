"""Leitura dos XMLs de CT-e e dos eventos vinculados.

O SIEG entrega o CT-e ora como ``<cteProc>`` (documento + protocolo de
autorizacao), ora como ``<CTe>`` puro. Com ``Downloadevent`` ligado, o mesmo
lote traz tambem ``<procEventoCTe>``. A navegacao aqui e feita por nome local
de tag, ignorando o namespace ``http://www.portalfiscal.inf.br/cte``, o que
mantem o parser funcionando nas versoes 2.00 e 3.00 do layout.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

log = logging.getLogger(__name__)

# O XML do evento segue o padrao SEFAZ (110111), mas a documentacao do SIEG
# lista 610601 como "Cancelamento CTe" no filtro TypeEvent. Sem chave valida nao
# da para saber qual deles aparece no <tpEvento> devolvido, entao aceitamos os
# dois - reconhecer um cancelamento a mais e barato; deixar passar, nao.
TP_EVENTO_CANCELAMENTO = frozenset({"110111", "610601"})
# cStat de retorno da SEFAZ que confirmam o registro do evento.
CSTAT_EVENTO_REGISTRADO = {"134", "135", "136"}

TIPOS_CTE = {
    "0": "Normal",
    "1": "Complemento de valores",
    "2": "Anulacao",
    "3": "Substituto",
}

# ide/toma3/toma -> grupo do XML que descreve o tomador do servico.
TOMADOR_POR_CODIGO = {"0": "rem", "1": "exped", "2": "receb", "3": "dest"}


class XmlInvalido(ValueError):
    """O conteudo recebido nao e um XML utilizavel."""


@dataclass(frozen=True)
class ComponenteFrete:
    """Uma parcela da composicao do frete (vPrest/Comp).

    O nome e texto livre definido pelo emitente - "FRETE VALOR", "GRIS",
    "VALOR PEDAGIO" e por ai vai. Guardamos como veio no documento; padronizar
    nomes e assunto de uma tabela de-para, nao da extracao.
    """

    nome: str
    valor: Decimal | None = None


@dataclass
class CteResumo:
    """Campos do CT-e que vao para a planilha."""

    chave: str
    numero: str | None = None
    serie: str | None = None
    data_emissao: datetime | None = None
    cfop: str | None = None
    natureza_operacao: str | None = None
    tipo_cte: str | None = None
    uf_inicio: str | None = None
    uf_fim: str | None = None
    emitente_cnpj: str | None = None
    emitente_nome: str | None = None
    remetente_cnpj: str | None = None
    remetente_nome: str | None = None
    destinatario_cnpj: str | None = None
    destinatario_nome: str | None = None
    tomador_cnpj: str | None = None
    tomador_nome: str | None = None
    valor_total_prestacao: Decimal | None = None
    valor_receber: Decimal | None = None
    valor_icms: Decimal | None = None
    icms_grupo: str | None = None
    icms_cst: str | None = None
    protocolo: str | None = None
    cancelado: bool = False
    componentes: list[ComponenteFrete] = field(default_factory=list)
    # Chaves das NF-e transportadas (infDoc/infNFe/chave). Medido em 150 de
    # 150 CT-e reais: a referencia vem completa, entao o vinculo com a nota e
    # exato - nao precisa casar por emitente e data, que seria aproximado.
    notas: list[str] = field(default_factory=list)

    @property
    def soma_componentes(self) -> Decimal | None:
        """Soma das parcelas; None quando o CT-e nao detalha a composicao."""
        if not self.componentes:
            return None
        return sum((c.valor or Decimal(0) for c in self.componentes), Decimal(0))

    @property
    def diferenca_componentes(self) -> Decimal | None:
        """Total declarado menos a soma das parcelas.

        Deve dar zero. Diferenca aponta CT-e com composicao incompleta - o
        primeiro sinal a olhar antes de conferir valor contra o combinado.
        """
        soma = self.soma_componentes
        if soma is None or self.valor_total_prestacao is None:
            return None
        return self.valor_total_prestacao - soma


@dataclass
class EventoCte:
    """Evento vinculado a um CT-e (cancelamento, CC-e, etc.)."""

    chave: str
    tipo_evento: str
    sequencia: str = "1"
    data_evento: datetime | None = None
    registrado: bool = True

    @property
    def e_cancelamento(self) -> bool:
        return self.tipo_evento in TP_EVENTO_CANCELAMENTO and self.registrado


# --------------------------------------------------------------- navegacao


def _nome_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _filho(elemento, nome: str):
    for candidato in elemento:
        if _nome_local(candidato.tag) == nome:
            return candidato
    return None


def _buscar(elemento, caminho: str):
    """Desce por um caminho de nomes locais separados por ``/``."""
    atual = elemento
    for parte in caminho.split("/"):
        if atual is None:
            return None
        atual = _filho(atual, parte)
    return atual


def _descendente(elemento, nome: str):
    if elemento is None:
        return None
    for candidato in elemento.iter():
        if _nome_local(candidato.tag) == nome:
            return candidato
    return None


def _texto(elemento, caminho: str) -> str | None:
    achado = _buscar(elemento, caminho) if caminho else elemento
    if achado is None or achado.text is None:
        return None
    valor = achado.text.strip()
    return valor or None


def _decimal(elemento, caminho: str) -> Decimal | None:
    bruto = _texto(elemento, caminho)
    if bruto is None:
        return None
    try:
        return Decimal(bruto)
    except InvalidOperation:
        log.warning("Valor numerico invalido em %s: %r", caminho, bruto)
        return None


def _data(bruto: str | None) -> datetime | None:
    """Converte dhEmi (3.00, com fuso) ou dEmi (2.00, so a data)."""
    if not bruto:
        return None
    try:
        # fromisoformat aceita o offset (-03:00) usado nos documentos fiscais.
        convertida = datetime.fromisoformat(bruto)
    except ValueError:
        log.warning("Data em formato inesperado: %r", bruto)
        return None
    # Sem fuso a planilha fica mais simples de ler e comparar.
    return convertida.replace(tzinfo=None)


def _documento(grupo) -> tuple[str | None, str | None]:
    """Devolve (CNPJ ou CPF, nome) de um grupo como emit/rem/dest."""
    if grupo is None:
        return None, None
    return _texto(grupo, "CNPJ") or _texto(grupo, "CPF"), _texto(grupo, "xNome")


# ------------------------------------------------------------------ parsing


def _raiz(xml: str):
    try:
        return ElementTree.fromstring(xml)
    except ElementTree.ParseError as erro:
        raise XmlInvalido(f"XML mal formado: {erro}") from erro


def parse_cte(xml: str) -> CteResumo:
    """Extrai o resumo de um CT-e (aceita ``cteProc`` ou ``CTe``)."""
    raiz = _raiz(xml)

    inf_cte = _descendente(raiz, "infCte")
    if inf_cte is None:
        raise XmlInvalido("nao encontrei o grupo infCte")

    chave = (inf_cte.get("Id") or "").removeprefix("CTe").strip()
    if len(chave) != 44 or not chave.isdigit():
        raise XmlInvalido(f"chave de acesso invalida: {chave!r}")

    ide = _buscar(inf_cte, "ide")
    emitente_cnpj, emitente_nome = _documento(_buscar(inf_cte, "emit"))
    remetente_cnpj, remetente_nome = _documento(_buscar(inf_cte, "rem"))
    destinatario_cnpj, destinatario_nome = _documento(_buscar(inf_cte, "dest"))
    tomador_cnpj, tomador_nome = _tomador(inf_cte, ide)

    codigo_tipo = _texto(ide, "tpCTe") if ide is not None else None
    v_prest = _buscar(inf_cte, "vPrest")
    icms = _descendente(_buscar(inf_cte, "imp"), "vICMS")
    icms_grupo, icms_cst = _situacao_icms(inf_cte)

    return CteResumo(
        chave=chave,
        numero=_texto(ide, "nCT") if ide is not None else None,
        serie=_texto(ide, "serie") if ide is not None else None,
        data_emissao=_data(
            (_texto(ide, "dhEmi") or _texto(ide, "dEmi")) if ide is not None else None
        ),
        cfop=_texto(ide, "CFOP") if ide is not None else None,
        natureza_operacao=_texto(ide, "natOp") if ide is not None else None,
        tipo_cte=TIPOS_CTE.get(codigo_tipo or "", codigo_tipo),
        uf_inicio=_texto(ide, "UFIni") if ide is not None else None,
        uf_fim=_texto(ide, "UFFim") if ide is not None else None,
        emitente_cnpj=emitente_cnpj,
        emitente_nome=emitente_nome,
        remetente_cnpj=remetente_cnpj,
        remetente_nome=remetente_nome,
        destinatario_cnpj=destinatario_cnpj,
        destinatario_nome=destinatario_nome,
        tomador_cnpj=tomador_cnpj,
        tomador_nome=tomador_nome,
        valor_total_prestacao=_decimal(v_prest, "vTPrest") if v_prest is not None else None,
        valor_receber=_decimal(v_prest, "vRec") if v_prest is not None else None,
        valor_icms=_decimal(icms, "") if icms is not None else None,
        icms_grupo=icms_grupo,
        icms_cst=icms_cst,
        protocolo=_texto(_descendente(raiz, "infProt"), "nProt"),
        componentes=_componentes(v_prest),
        notas=_chaves_das_notas(inf_cte),
    )


def _chaves_das_notas(inf_cte) -> list[str]:
    """Chaves das NF-e que o CT-e diz transportar, sem repetir e em ordem."""
    chaves: list[str] = []
    vistas: set[str] = set()
    for elemento in inf_cte.iter():
        if _nome_local(elemento.tag) != "infNFe":
            continue
        chave = _texto(elemento, "chave")
        if chave and len(chave) == 44 and chave.isdigit() and chave not in vistas:
            vistas.add(chave)
            chaves.append(chave)
    return chaves


def _componentes(v_prest) -> list[ComponenteFrete]:
    """Le as parcelas de vPrest/Comp, na ordem em que o emitente declarou."""
    if v_prest is None:
        return []

    parcelas = []
    for filho in v_prest:
        if _nome_local(filho.tag) != "Comp":
            continue
        nome = _texto(filho, "xNome")
        parcelas.append(
            ComponenteFrete(nome=nome or "(sem nome)", valor=_decimal(filho, "vComp"))
        )
    return parcelas


def _situacao_icms(inf_cte) -> tuple[str | None, str | None]:
    """Devolve (grupo, CST) do ICMS - ex.: ("ICMS45", "41").

    O grupo e o proprio nome da tag filha de imp/ICMS: ICMS00 (tributado),
    ICMS45 (isento/nao tributado), ICMSSN (Simples Nacional) e assim por diante.
    Sem isso, um CT-e isento aparece na planilha com ICMS em branco e parece
    falha de extracao, quando na verdade nao ha valor no XML.
    """
    icms = _buscar(inf_cte, "imp/ICMS")
    if icms is None:
        return None, None

    for filho in icms:
        return _nome_local(filho.tag), _texto(filho, "CST")
    return None, None


def _tomador(inf_cte, ide) -> tuple[str | None, str | None]:
    """Resolve o tomador, que pode ser um grupo proprio (toma4) ou um ponteiro (toma3)."""
    if ide is None:
        return None, None

    # Comparar com None: um Element sem filhos e falsy.
    toma4 = _buscar(ide, "toma4")
    if toma4 is None:
        toma4 = _buscar(ide, "toma04")
    if toma4 is not None:
        return _documento(toma4)

    codigo = _texto(ide, "toma3/toma") or _texto(ide, "toma03/toma")
    grupo = TOMADOR_POR_CODIGO.get(codigo or "")
    if grupo:
        return _documento(_buscar(inf_cte, grupo))
    return None, None


# (valor aceito na CLI, rotulo na planilha, atributo do CteResumo)
PAPEIS: tuple[tuple[str, str, str], ...] = (
    ("tom", "Tomador", "tomador_cnpj"),
    ("dest", "Destinatario", "destinatario_cnpj"),
    ("rem", "Remetente", "remetente_cnpj"),
    ("emit", "Emitente", "emitente_cnpj"),
)


def papeis_do_cnpj(resumo: CteResumo, cnpj: str | None) -> list[str]:
    """Papeis que o CNPJ ocupa no CT-e, do mais relevante ao menos.

    Devolve lista porque um mesmo CNPJ costuma acumular papeis: no movimento
    real, a maioria dos CT-e traz a empresa como tomadora e remetente ao mesmo
    tempo (ela despacha a mercadoria e paga o frete).
    """
    if not cnpj:
        return []
    return [rotulo for _, rotulo, atributo in PAPEIS if getattr(resumo, atributo) == cnpj]


def parse_evento(xml: str) -> EventoCte:
    """Extrai chave, tipo e situacao de um evento de CT-e."""
    raiz = _raiz(xml)

    inf_evento = _descendente(raiz, "infEvento")
    if inf_evento is None:
        raise XmlInvalido("nao encontrei o grupo infEvento")

    chave = _texto(inf_evento, "chCTe")
    if not chave:
        # Em alguns retornos a chave so aparece no grupo de resposta da SEFAZ.
        ret = _descendente(raiz, "retEventoCTe")
        chave = _texto(_descendente(ret, "infEvento"), "chCTe") if ret is not None else None
    if not chave:
        # Comprovante de Entrega do CT-e (610130) e emitido contra a NF-e: a
        # chave do CT-e fica aninhada em detEvento/CTe/chCTe.
        aninhada = _descendente(raiz, "chCTe")
        chave = aninhada.text if aninhada is not None and aninhada.text else None
    if not chave:
        raise XmlInvalido("evento sem chave de CT-e")

    c_stat = _texto(_descendente(_descendente(raiz, "retEventoCTe"), "infEvento"), "cStat")

    return EventoCte(
        chave=chave.strip(),
        tipo_evento=_texto(inf_evento, "tpEvento") or "",
        sequencia=_texto(inf_evento, "nSeqEvento") or "1",
        data_evento=_data(_texto(inf_evento, "dhEvento")),
        # Sem retorno da SEFAZ no XML, assumimos registrado: o SIEG so
        # armazena eventos que ja passaram pela autorizadora.
        registrado=c_stat is None or c_stat in CSTAT_EVENTO_REGISTRADO,
    )


def tipo_documento(xml: str) -> str:
    """Classifica o XML em ``cte``, ``nfe``, ``evento`` ou ``desconhecido``.

    Na pasta do App SIEG convivem documentos de NF-e e seus eventos
    (confirmacao e ciencia da operacao). Eles precisam sair como
    ``desconhecido`` para serem ignorados em silencio - tratar evento de NF-e
    como evento de CT-e enche o relatorio de erros que nao sao erros.
    """
    raiz = _raiz(xml)
    nome = _nome_local(raiz.tag)

    if nome in {"cteProc", "CTe", "cteOSProc", "CTeOS", "cteSimpProc", "CTeSimp"}:
        return "cte"
    if nome in {"procEventoCTe", "eventoCTe", "retEventoCTe"}:
        return "evento"
    if nome in {"nfeProc", "NFe"}:
        return "nfe"
    if _descendente(raiz, "infCte") is not None:
        return "cte"
    if _descendente(raiz, "infNFe") is not None:
        return "nfe"
    if _descendente(raiz, "infEvento") is not None:
        # So e evento de CT-e se apontar para uma chave de CT-e.
        return "evento" if _descendente(raiz, "chCTe") is not None else "desconhecido"
    return "desconhecido"


# ----------------------------------------------------------------- coletor


@dataclass
class ColetorCte:
    """Acumula CT-e, NF-e e eventos do lote e casa os cancelamentos pela chave.

    O evento pode chegar antes do proprio CT-e, entao os cancelamentos ficam
    guardados e sao aplicados em :meth:`finalizar`.
    """

    resumos: dict[str, CteResumo] = field(default_factory=dict)
    cancelados: set[str] = field(default_factory=set)
    eventos: list[EventoCte] = field(default_factory=list)
    # As NF-e entram pelo mesmo lote quando a coleta pede TipoXml 1. Ficam num
    # dicionario a parte porque respondem outra pergunta: o CT-e diz quanto
    # custou o frete, a NF-e diz que operacao era aquela.
    notas: dict[str, NfeResumo] = field(default_factory=dict)

    def adicionar(self, xml: str) -> tuple[str, object | None]:
        """Processa um XML do lote e devolve (tipo, objeto)."""
        tipo = tipo_documento(xml)

        if tipo == "cte":
            resumo = parse_cte(xml)
            self.resumos[resumo.chave] = resumo
            return "cte", resumo

        if tipo == "nfe":
            nota = parse_nfe(xml)
            self.notas[nota.chave] = nota
            return "nfe", nota

        if tipo == "evento":
            evento = parse_evento(xml)
            self.eventos.append(evento)
            if evento.e_cancelamento:
                self.cancelados.add(evento.chave)
            return "evento", evento

        return "desconhecido", None

    def finalizar(self) -> list[CteResumo]:
        """Aplica os cancelamentos e devolve os resumos ordenados por emissao."""
        for chave in self.cancelados:
            resumo = self.resumos.get(chave)
            if resumo is not None:
                resumo.cancelado = True
            else:
                log.info("Evento de cancelamento sem CT-e no lote: %s", chave)

        return sorted(
            self.resumos.values(),
            key=lambda r: (r.data_emissao or datetime.min, r.chave),
        )


# --------------------------------------------------------------------- NF-e

# finNFe: e o campo em que a propria nota declara para que serve. O 4 e o unico
# jeito FISCAL de saber que houve devolucao - no CT-e essa informacao nao
# existe (zero ocorrencias de "devolucao" em natOp entre 22.804 documentos).
FINALIDADES_NFE = {
    "1": "Normal",
    "2": "Complementar",
    "3": "Ajuste",
    "4": "Devolucao",
}

# No CFOP, o PRIMEIRO digito diz o sentido (1/2 entrada, 5/6 saida) e os TRES
# ULTIMOS dizem a natureza. Classificar pelo codigo inteiro obrigaria a listar
# cada natureza quatro vezes, e foi assim que o 5409 - transferencia com ST -
# passou por "OUTRA" na primeira versao, contrariando o proprio natOp da nota.
NATUREZAS_VENDA = frozenset(
    {"101", "102", "103", "104", "105", "106", "107", "108", "109", "110",
     "111", "112", "113", "114", "115", "116", "117", "118", "119", "120",
     "122", "123", "401", "402", "403", "404", "405", "655", "656"}
)
NATUREZAS_DEVOLUCAO = frozenset(
    {"201", "202", "203", "204", "208", "209", "210", "410", "411", "412",
     "413", "414", "415", "503", "504", "553", "555", "556", "660", "661", "662"}
)
# O x949 ("outra saida/entrada nao especificada") fica de fora de proposito: e
# o CFOP guarda-chuva, e no dado real cobre coisas incompativeis entre si -
# remessa e retorno de garantia, estorno de nota, amostra gratis. Classifica-lo
# seria inventar uma certeza que o documento nao da.
NATUREZAS_TRANSFERENCIA = frozenset(
    {"151", "152", "153", "155", "156", "408", "409", "552", "554", "557",
     "658", "659"}
)


@dataclass
class NfeResumo:
    """Cabecalho da NF-e - o bastante para dizer que operacao foi aquela.

    Sem itens de proposito: guardar produto multiplicaria a base por dezenas e
    nao responde a pergunta do frete. O CFOP e lido dos itens, mas so para
    escolher um representante; os itens em si nao sao gravados.
    """

    chave: str
    numero: str | None = None
    serie: str | None = None
    data_emissao: datetime | None = None
    natureza_operacao: str | None = None
    finalidade: str | None = None
    tipo_nf: str | None = None
    cfop: str | None = None
    emitente_cnpj: str | None = None
    emitente_nome: str | None = None
    destinatario_cnpj: str | None = None
    destinatario_nome: str | None = None
    valor_total: Decimal | None = None
    cancelada: bool = False

    @property
    def natureza(self) -> str:
        """VENDA, DEVOLUCAO, TRANSFERENCIA ou OUTRA.

        E a natureza do ponto de vista de QUEM EMITIU a nota, que e o que o CFOP
        declara. Traduzir para o nosso lado - a venda de um fornecedor e a nossa
        compra - depende de saber quem e a filial no documento, e isso quem sabe
        e a consulta, nao o parser.

        A finalidade vem antes do CFOP porque e declaracao direta do emitente
        sobre o proposito da nota; o CFOP e classificacao fiscal do item e pode
        variar entre as linhas de uma mesma nota.
        """
        if self.finalidade == "Devolucao":
            return "DEVOLUCAO"
        natureza = (self.cfop or "")[1:]
        if natureza in NATUREZAS_DEVOLUCAO:
            return "DEVOLUCAO"
        if natureza in NATUREZAS_TRANSFERENCIA:
            return "TRANSFERENCIA"
        if natureza in NATUREZAS_VENDA:
            return "VENDA"
        return "OUTRA"


def _cfop_predominante(inf_nfe) -> str | None:
    """O CFOP que mais aparece entre os itens.

    O CFOP e por item, nao do cabecalho. Quase toda nota usa um so, mas quando
    mistura (parte devolucao, parte venda) o mais frequente e a leitura menos
    arbitraria - e melhor que pegar o primeiro item, que e ordem de digitacao.
    """
    contagem: dict[str, int] = {}
    for det in inf_nfe:
        if _nome_local(det.tag) != "det":
            continue
        cfop = _texto(_filho(det, "prod"), "CFOP") if _filho(det, "prod") is not None else None
        if cfop:
            contagem[cfop] = contagem.get(cfop, 0) + 1

    if not contagem:
        return None
    return max(contagem.items(), key=lambda par: (par[1], par[0]))[0]


def parse_nfe(xml: str) -> NfeResumo:
    """Extrai o cabecalho de uma NF-e (aceita ``nfeProc`` ou ``NFe``)."""
    raiz = _raiz(xml)

    inf_nfe = _descendente(raiz, "infNFe")
    if inf_nfe is None:
        raise XmlInvalido("nao encontrei o grupo infNFe")

    chave = (inf_nfe.get("Id") or "").removeprefix("NFe").strip()
    if len(chave) != 44 or not chave.isdigit():
        raise XmlInvalido(f"chave de acesso invalida: {chave!r}")

    ide = _buscar(inf_nfe, "ide")
    emitente_cnpj, emitente_nome = _documento(_buscar(inf_nfe, "emit"))
    destinatario_cnpj, destinatario_nome = _documento(_buscar(inf_nfe, "dest"))
    total = _descendente(_buscar(inf_nfe, "total"), "ICMSTot")
    finalidade = _texto(ide, "finNFe") if ide is not None else None

    return NfeResumo(
        chave=chave,
        numero=_texto(ide, "nNF") if ide is not None else None,
        serie=_texto(ide, "serie") if ide is not None else None,
        data_emissao=_data(
            (_texto(ide, "dhEmi") or _texto(ide, "dEmi")) if ide is not None else None
        ),
        natureza_operacao=_texto(ide, "natOp") if ide is not None else None,
        finalidade=FINALIDADES_NFE.get(finalidade or "", finalidade),
        tipo_nf=_texto(ide, "tpNF") if ide is not None else None,
        cfop=_cfop_predominante(inf_nfe),
        emitente_cnpj=emitente_cnpj,
        emitente_nome=emitente_nome,
        destinatario_cnpj=destinatario_cnpj,
        destinatario_nome=destinatario_nome,
        valor_total=_decimal(total, "vNF") if total is not None else None,
    )
