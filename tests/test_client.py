from __future__ import annotations

import base64
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
import requests

from sieg_cte.client import (
    Contagem,
    SiegApiError,
    SiegClient,
    _extrair_lote,
    decodificar_xml,
    e_evento,
    raiz_do_xml,
    xmls_do_zip,
    zipar,
)
from sieg_cte.config import CredenciaisEngine

CRED = CredenciaisEngine(
    api_key="chave-do-painel",
    client_id="protheus-123",
    secret_key="segredo",
    base="https://api.sieg.com/api/v1",
)

XML_SIMPLES = '<?xml version="1.0" encoding="UTF-8"?><CTe><infCte/></CTe>'
XML_CTE = '<?xml version="1.0" encoding="UTF-8"?><cteProc><CTe><infCte/></CTe></cteProc>'
XML_EVENTO = '<?xml version="1.0" encoding="UTF-8"?><procEventoCTe><eventoCTe/></procEventoCTe>'


def b64(texto: str, encoding: str = "utf-8") -> str:
    return base64.b64encode(texto.encode(encoding)).decode("ascii")


class RespostaFalsa:
    """Imita o suficiente de requests.Response para o cliente."""

    def __init__(self, dados=None, status_code: int = 200, conteudo: bytes = b""):
        self._dados = dados
        self.status_code = status_code
        self.content = conteudo
        self.text = conteudo.decode("latin-1") if conteudo else str(dados)
        self.headers: dict[str, str] = {}

    def json(self):
        if self._dados is None:
            raise ValueError("sem JSON")
        if isinstance(self._dados, ValueError):
            raise self._dados
        return self._dados


def zip_resposta(*xmls: str) -> RespostaFalsa:
    return RespostaFalsa(conteudo=zipar(list(xmls)))


def envelope(dados) -> RespostaFalsa:
    """Resposta no formato ResultApiGeneralObject da Engine."""
    corpo = {
        "IsSuccess": True,
        "ErrorMessage": "",
        "StatusCode": 200,
        "Data": dados,
        "IsFailure": False,
    }
    return RespostaFalsa(corpo, conteudo=json.dumps(corpo).encode("utf-8"))


def vazio() -> RespostaFalsa:
    """Periodo sem documentos: a API responde 404, e isso nao e falha."""
    corpo = {
        "IsSuccess": False,
        "ErrorMessage": "Nenhum arquivo XML localizado.",
        "StatusCode": 404,
        "Data": None,
        "IsFailure": True,
    }
    return RespostaFalsa(corpo, status_code=404, conteudo=json.dumps(corpo).encode("utf-8"))


class SessaoFalsa:
    """Devolve respostas pre-programadas e registra o que foi enviado."""

    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.chamadas: list[dict] = []

    def post(self, url, headers=None, json=None, timeout=None, **kwargs):
        self.chamadas.append({"url": url, "headers": headers or {}, "corpo": json})
        resposta = self.respostas.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return resposta

    @property
    def corpos(self) -> list:
        return [chamada["corpo"] for chamada in self.chamadas]


@pytest.fixture
def tokens(tmp_path):
    """Cache de JWT valido, para o cliente nao gastar uma chamada emitindo um."""
    caminho = tmp_path / ".tokens.json"
    vencimento = datetime.now(timezone.utc) + timedelta(hours=20)
    caminho.write_text(
        json.dumps({"jwt": {"valor": "a.b.c", "expira_em": vencimento.isoformat()}}),
        encoding="utf-8",
    )
    return caminho


def cliente(sessao, tokens, **kwargs):
    # intervalo_minimo=0 mantem os testes instantaneos.
    return SiegClient(CRED, sessao=sessao, intervalo_minimo=0, caminho_tokens=tokens, **kwargs)


def baixar(sessao, tokens, **kwargs):
    return list(
        cliente(sessao, tokens, **kwargs).baixar(data_inicio="2026-08-01", data_fim="2026-08-01")
    )


def paginar(sessao, tokens, **kwargs):
    take = {"take": kwargs.pop("take")} if "take" in kwargs else {}
    return list(
        cliente(sessao, tokens, **take).paginas(
            data_inicio="2026-08-01", data_fim="2026-08-31", **kwargs
        )
    )


# ------------------------------------------------------------- decodificacao


def test_decodifica_utf8():
    assert decodificar_xml(b64(XML_SIMPLES)) == XML_SIMPLES


def test_decodifica_iso8859_1_pelo_prologo():
    xml = '<?xml version="1.0" encoding="ISO-8859-1"?><CTe><xNome>SAO JOSE ACUCAR</xNome></CTe>'
    xml = xml.replace("ACUCAR", "AÇÚCAR")

    assert decodificar_xml(b64(xml, "iso-8859-1")) == xml


# -------------------------------------------------------------------- raizes


@pytest.mark.parametrize(
    "xml,raiz",
    [
        (XML_CTE, "cteProc"),
        (XML_EVENTO, "procEventoCTe"),
        ('<?xml version="1.0"?><ns:cteProc xmlns:ns="x"/>', "cteProc"),
        ("sem tag nenhuma", ""),
    ],
)
def test_raiz_ignora_prologo_e_prefixo(xml, raiz):
    assert raiz_do_xml(xml) == raiz


def test_evento_e_documento_sao_distinguidos():
    assert e_evento(XML_EVENTO)
    assert not e_evento(XML_CTE)
    # "cteProc" contem "CTe": a comparacao tem que ser da tag inteira.
    assert not e_evento(XML_SIMPLES)


# ----------------------------------------------------------------------- zip


def test_zipar_e_ler_de_volta():
    lidos = list(xmls_do_zip(zipar([XML_CTE, XML_EVENTO])))

    assert [nome for nome, _ in lidos] == ["xml_1.xml", "xml_2.xml"]
    assert [xml for _, xml in lidos] == [XML_CTE, XML_EVENTO]


def test_zip_ignora_membros_que_nao_sao_xml():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as pacote:
        pacote.writestr("xml_1.xml", XML_CTE)
        pacote.writestr("leia-me.txt", "ignorar")
        pacote.writestr("aninhado.zip", b"PK\x03\x04qualquer")

    assert [nome for nome, _ in xmls_do_zip(buffer.getvalue())] == ["xml_1.xml"]


def test_zip_respeita_o_encoding_declarado_em_cada_membro():
    xml = '<?xml version="1.0" encoding="ISO-8859-1"?><CTe><xNome>AÇÚCAR</xNome></CTe>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as pacote:
        pacote.writestr("xml_1.xml", xml.encode("iso-8859-1"))

    assert next(iter(xmls_do_zip(buffer.getvalue())))[1] == xml


# -------------------------------------------------------- formatos de resposta


def test_pagina_de_zip(tokens):
    assert baixar(SessaoFalsa([zip_resposta(XML_CTE, XML_EVENTO)]), tokens) == [
        XML_CTE,
        XML_EVENTO,
    ]


def test_pagina_no_formato_antigo_de_base64(tokens):
    """O Swagger ainda descreve array de Base64; se voltar, tem que funcionar."""
    assert baixar(SessaoFalsa([RespostaFalsa([b64(XML_CTE)])]), tokens) == [XML_CTE]


def test_zip_corrompido_e_erro(tokens):
    sessao = SessaoFalsa([RespostaFalsa(conteudo=b"PK\x03\x04lixo")])

    with pytest.raises(SiegApiError, match="ZIP ilegivel"):
        baixar(sessao, tokens)


def test_extrai_lista():
    assert _extrair_lote(RespostaFalsa([b64(XML_SIMPLES)])) == [b64(XML_SIMPLES)]


def test_extrai_string_com_documentos_separados_por_virgula():
    conteudo = f"{b64(XML_SIMPLES)},{b64(XML_SIMPLES)}"

    assert _extrair_lote(RespostaFalsa(conteudo)) == [b64(XML_SIMPLES), b64(XML_SIMPLES)]


def test_string_curta_e_tratada_como_erro():
    with pytest.raises(SiegApiError, match="Api Key"):
        _extrair_lote(RespostaFalsa("Api Key Nao Informada"))


def test_envelope_de_falha_da_engine_vira_erro():
    corpo = {"IsSuccess": False, "ErrorMessage": "Chave invalida", "IsFailure": True}

    with pytest.raises(SiegApiError, match="Chave invalida"):
        _extrair_lote(RespostaFalsa(corpo))


def test_resposta_nao_json():
    with pytest.raises(SiegApiError, match="nao e JSON"):
        _extrair_lote(RespostaFalsa(ValueError("nao e json")))


def test_envelope_de_erro_do_swagger():
    corpo = {"Status": "Erro", "Codigo": 7, "Mensagens": ["Periodo maior que 3 meses"]}

    with pytest.raises(SiegApiError, match="Periodo maior"):
        _extrair_lote(RespostaFalsa(corpo))


# -------------------------------------------------------------------- contagem


def test_contar_desembrulha_o_envelope(tokens):
    sessao = SessaoFalsa([envelope({"NFe": 0, "CTe": 2897, "CountEvent": {"CteCount": 2760}})])

    contagem = cliente(sessao, tokens).contar(
        data_inicio="2026-07-01", data_fim="2026-07-31", cnpj_tom="10203040000555"
    )

    assert contagem == Contagem(cte=2897, eventos=2760)
    assert sessao.corpos[0]["CnpjTom"] == "10203040000555"
    assert sessao.corpos[0]["ContarEventos"] is True


def test_contar_periodo_vazio_devolve_zero(tokens):
    contagem = cliente(SessaoFalsa([vazio()]), tokens).contar(
        data_inicio="2026-08-16", data_fim="2026-08-16", cnpj_tom="10203040000555"
    )

    assert contagem == Contagem(cte=0, eventos=0)


def test_contagem_estima_paginas_e_tempo():
    contagem = Contagem(cte=2897, eventos=2760)

    assert contagem.paginas(50) == 58
    # 2 requisicoes por minuto: 58 paginas sao 29 minutos.
    assert contagem.minutos(50) == pytest.approx(29.0)
    assert Contagem(cte=0, eventos=0).paginas(50) == 0


# ------------------------------------------------------------------ paginacao


def test_paginacao_avanca_por_skip(tokens):
    """A ordenacao do servidor e estavel (a mesma consulta devolve as mesmas
    chaves), entao o deslocamento e confiavel."""
    sessao = SessaoFalsa([zip_resposta(XML_CTE, XML_CTE), zip_resposta(XML_CTE)])

    paginas = paginar(sessao, tokens, take=2)

    assert [p.skip for p in paginas] == [0, 2]
    assert [corpo["Skip"] for corpo in sessao.corpos] == [0, 2]


def test_paginacao_conta_cte_e_nao_arquivos(tokens):
    """Se a paginacao contasse arquivos, uma pagina com 2 CT-e e 2 eventos
    pareceria cheia com Take=2 e a busca nao terminaria no lugar certo."""
    sessao = SessaoFalsa(
        [
            zip_resposta(XML_CTE, XML_EVENTO, XML_CTE, XML_EVENTO),
            zip_resposta(XML_CTE, XML_EVENTO),
        ]
    )

    paginas = paginar(sessao, tokens, take=2)

    assert [p.cte() for p in paginas] == [2, 1]
    assert [p.eventos() for p in paginas] == [2, 1]


def test_documentos_nao_pedem_eventos_por_padrao(tokens):
    """`BaixarEventos: true` quebra a consulta por emissao: num dia real entregou
    168 de 259 documentos, e em outro zero de 55."""
    sessao = SessaoFalsa([zip_resposta(XML_CTE)])

    paginar(sessao, tokens)

    assert sessao.corpos[0]["BaixarEventos"] is False


def test_eventos_vem_pela_rota_propria(tokens):
    sessao = SessaoFalsa([zip_resposta(XML_EVENTO)])

    list(
        cliente(sessao, tokens).paginas_de_eventos(
            data_inicio="2026-08-01", data_fim="2026-08-18", tipo_evento=110111
        )
    )

    corpo = sessao.corpos[0]
    assert sessao.chamadas[0]["url"].endswith("/baixar-eventos")
    assert corpo["DataInicioEvento"] == "2026-08-01T00:00:00"
    assert corpo["DataFimEvento"] == "2026-08-18T23:59:59"
    assert "DataEmissaoInicio" not in corpo


def test_eventos_paginam_pelo_total_de_itens(tokens):
    """Na rota de eventos todo item e evento, entao `cte()` seria sempre zero e a
    paginacao pararia na primeira pagina."""
    sessao = SessaoFalsa([zip_resposta(XML_EVENTO, XML_EVENTO), zip_resposta(XML_EVENTO)])

    paginas = list(
        cliente(sessao, tokens, take=2).paginas_de_eventos(
            data_inicio="2026-08-01", data_fim="2026-08-18", tipo_evento=110111
        )
    )

    assert len(paginas) == 2
    assert [corpo["Skip"] for corpo in sessao.corpos] == [0, 2]


def test_pagina_incompleta_nao_divide(tokens):
    sessao = SessaoFalsa([zip_resposta(XML_CTE)])

    assert len(paginar(sessao, tokens, take=2)) == 1
    assert len(sessao.chamadas) == 1


def test_404_encerra_a_fatia_sem_erro(tokens):
    """Intervalo vazio devolve 404, e isso e resultado, nao falha."""
    sessao = SessaoFalsa([vazio()])

    assert paginar(sessao, tokens, take=2) == []
    assert len(sessao.chamadas) == 1


def test_404_no_meio_da_paginacao_encerra_sem_erro(tokens):
    """Pagina cheia seguida de 404 acontece quando o total e multiplo do Take."""
    sessao = SessaoFalsa([zip_resposta(XML_CTE, XML_CTE), vazio()])

    paginas = paginar(sessao, tokens, take=2)

    assert [p.cte() for p in paginas] == [2]
    assert len(sessao.chamadas) == 2


def test_pagina_traz_o_zip_original_para_gravar(tokens):
    resposta = zip_resposta(XML_CTE, XML_EVENTO)

    assert paginar(SessaoFalsa([resposta]), tokens)[0].bruto == resposta.content


def test_formato_antigo_tambem_chega_como_zip(tokens):
    """Quem grava em disco lida com um formato so, venha a resposta como vier."""
    pagina = paginar(SessaoFalsa([RespostaFalsa([b64(XML_CTE)])]), tokens)[0]

    assert pagina.bruto.startswith(b"PK\x03\x04")
    assert [xml for _, xml in xmls_do_zip(pagina.bruto)] == [XML_CTE]


def test_filtros_vazios_nao_vao_no_corpo(tokens):
    sessao = SessaoFalsa([vazio()])

    paginar(sessao, tokens, cnpj_tom="123")

    corpo = sessao.corpos[0]
    assert corpo["CnpjTom"] == "123"
    assert "CnpjDest" not in corpo
    assert "CnpjEmit" not in corpo


def test_datas_ganham_hora_para_cobrir_o_dia_inteiro(tokens):
    sessao = SessaoFalsa([vazio()])

    paginar(sessao, tokens)

    corpo = sessao.corpos[0]
    assert corpo["DataEmissaoInicio"] == "2026-08-01T00:00:00"
    assert corpo["DataEmissaoFim"] == "2026-08-31T23:59:59"


def test_hora_informada_e_preservada(tokens):
    sessao = SessaoFalsa([vazio()])

    list(
        cliente(sessao, tokens).paginas(
            data_inicio="2026-08-01T08:00:00", data_fim="2026-08-01T12:00:00"
        )
    )

    assert sessao.corpos[0]["DataEmissaoInicio"] == "2026-08-01T08:00:00"


# ----------------------------------------------------------------- autenticacao


def test_manda_bearer_e_api_key(tokens):
    sessao = SessaoFalsa([vazio()])

    paginar(sessao, tokens)

    enviados = sessao.chamadas[0]["headers"]
    assert enviados["Authorization"] == "Bearer a.b.c"
    assert enviados["X-Api-Key"] == "chave-do-painel"


def test_take_acima_do_maximo_e_recusado(tokens):
    with pytest.raises(ValueError, match="Take maximo"):
        cliente(SessaoFalsa([]), tokens, take=51)


# ------------------------------------------------------------------ erros HTTP


def test_repete_apos_429_e_tem_sucesso(monkeypatch, tokens):
    monkeypatch.setattr("time.sleep", lambda _: None)
    sessao = SessaoFalsa([RespostaFalsa("devagar", status_code=429), zip_resposta(XML_CTE)])

    assert baixar(sessao, tokens) == [XML_CTE]
    assert len(sessao.chamadas) == 2


def test_erro_5xx_e_repetido(monkeypatch, tokens):
    monkeypatch.setattr("time.sleep", lambda _: None)
    sessao = SessaoFalsa([RespostaFalsa("caiu", status_code=502), zip_resposta(XML_CTE)])

    assert baixar(sessao, tokens) == [XML_CTE]


def test_erro_4xx_nao_e_repetido(tokens):
    sessao = SessaoFalsa([RespostaFalsa({"ErrorMessage": "CNPJ invalido"}, status_code=400)])

    with pytest.raises(SiegApiError, match="CNPJ invalido"):
        baixar(sessao, tokens)

    assert len(sessao.chamadas) == 1


def test_401_avulso_e_repetido_com_jwt_novo(monkeypatch, tokens):
    """Visto em producao: token valido por mais 20 h e o gateway devolveu 401
    numa chamada, aceitando a seguinte. Antes disso derrubar um dia do backfill,
    vale gastar uma requisicao emitindo JWT novo e repetir."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    sessao = SessaoFalsa(
        [
            RespostaFalsa({"Message": "Erro ao validar token"}, status_code=401),
            RespostaFalsa({"Token": "novo.jwt.aqui"}),  # o create-jwt
            zip_resposta(XML_CTE),
        ]
    )

    assert baixar(sessao, tokens) == [XML_CTE]

    # A do meio tem que ser a emissao de token, e a ultima tem que levar o novo.
    assert "create-jwt" in sessao.chamadas[1]["url"]
    assert sessao.chamadas[2]["headers"]["Authorization"] == "Bearer novo.jwt.aqui"


def test_401_com_token_recem_emitido_desiste(monkeypatch, tokens):
    """Se o token novo tambem leva 401, o problema nao e o token - insistir so
    queima vazao, que a 2 req/min e o recurso mais escasso do projeto."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    sessao = SessaoFalsa(
        [
            RespostaFalsa({"Message": "Erro ao validar token"}, status_code=401),
            RespostaFalsa({"Token": "novo.jwt.aqui"}),
            RespostaFalsa({"Message": "Erro ao validar token"}, status_code=401),
        ]
    )

    with pytest.raises(SiegApiError, match="HTTP 401"):
        baixar(sessao, tokens)

    # Nao houve terceira tentativa de dados nem segunda emissao de token.
    assert len(sessao.chamadas) == 3


def test_401_nao_gasta_o_cache_de_token_das_chamadas_normais(tokens):
    """Sem 401, o JWT do cache e reusado - emitir a cada chamada queimaria
    metade da vazao so em autenticacao."""
    sessao = SessaoFalsa([zip_resposta(XML_CTE)])

    baixar(sessao, tokens)

    assert len(sessao.chamadas) == 1
    assert sessao.chamadas[0]["headers"]["Authorization"] == "Bearer a.b.c"


def test_desiste_apos_esgotar_tentativas(monkeypatch, tokens):
    monkeypatch.setattr("time.sleep", lambda _: None)
    sessao = SessaoFalsa([requests.ConnectionError("caiu")] * 3)

    with pytest.raises(SiegApiError, match="falha de rede"):
        baixar(sessao, tokens)

    assert len(sessao.chamadas) == 3


def test_tipo_de_evento_vai_no_corpo(tokens):
    """A rota exige TipoEvento concreto: sem ele, ou com 0, a resposta e
    HTTP 400 'Dados invalidos'. E o codigo que funciona e o padrao SEFAZ 110111,
    nao o 610601 que a documentacao do SIEG cita."""
    sessao = SessaoFalsa([zip_resposta(XML_EVENTO)])

    list(
        cliente(sessao, tokens).paginas_de_eventos(
            data_inicio="2026-08-01", data_fim="2026-08-18", tipo_evento=110111
        )
    )

    assert sessao.corpos[0]["TipoEvento"] == 110111


def test_tipo_de_evento_e_obrigatorio(tokens):
    with pytest.raises(TypeError):
        list(
            cliente(SessaoFalsa([]), tokens).paginas_de_eventos(
                data_inicio="2026-08-01", data_fim="2026-08-18"
            )
        )


def test_cancelamento_vem_antes_na_lista_de_tipos():
    """110111 e o que traz dado; 610601 fica como rede porque a documentacao
    insiste nele."""
    from sieg_cte.client import TIPOS_EVENTO_CTE

    assert TIPOS_EVENTO_CTE[0] == 110111
    assert 610601 in TIPOS_EVENTO_CTE
