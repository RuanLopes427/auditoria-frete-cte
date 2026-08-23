from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from sieg_cte import aviso
from sieg_cte.config import ConfigError, configuracao_email

CHAVE = "35260812345678000199570010000012341123456789"
CHAVE2 = "28260855667799000129570010000004101000000004"


def achado(**ajustes) -> aviso.Achado:
    padrao = {
        "chave": CHAVE,
        "numero": "48499",
        "data_emissao": datetime(2026, 8, 3, 10, 15),
        "fornecedor_cnpj": "55667788000104",
        "fornecedor_nome": "INDUSTRIA DE AUTO PECAS LTDA",
        "emitente_nome": "TRANSPORTADORA EXEMPLO LTDA",
        "filial_apelido": "RECIFE",
        "filial_codigo": "900101",
        "valor": Decimal("210.74"),
        "nfe_numero": "1234",
    }
    return aviso.Achado(**{**padrao, **ajustes})


class CursorFalso:
    def __init__(self, registro, linhas):
        self.registro = registro
        self.linhas = linhas

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, parametros=None):
        self.registro.append(("execute", sql, parametros))

    def executemany(self, sql, linhas):
        self.registro.append(("executemany", sql, list(linhas)))

    def fetchall(self):
        return self.linhas


class ConexaoFalsa:
    """Registra o que iria ao banco, sem banco nenhum."""

    def __init__(self, linhas=()):
        self.registro: list = []
        self.commits = 0
        self.linhas = list(linhas)

    def cursor(self):
        return CursorFalso(self.registro, self.linhas)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


# ------------------------------------------------------------------ formatacao


def test_cnpj_sai_pontuado():
    assert aviso._cnpj("55667788000104") == "55.667.788/0001-04"


def test_documento_que_nao_e_cnpj_passa_inteiro():
    # O cadastro do ERP traz CPF de 11 digitos; pontuar como CNPJ deformaria.
    assert aviso._cnpj("12345678901") == "12345678901"
    assert aviso._cnpj(None) == "-"


def test_valor_no_formato_brasileiro():
    assert aviso._reais(Decimal("1234.5")) == "R$ 1.234,50"
    assert aviso._reais(None) == "R$ 0,00"


# -------------------------------------------------------------------- mensagem


def test_assunto_conta_os_achados():
    assert "1 CT-e novo -" in aviso._assunto([achado()], aviso.DIVERGENCIA_ALVO)
    assert "2 CT-e novos -" in aviso._assunto([achado(), achado()], aviso.DIVERGENCIA_ALVO)


def test_assunto_nomeia_a_divergencia():
    assunto = aviso._assunto([achado()], aviso.DIVERGENCIA_ALVO)

    assert "CIF cobrado indevidamente" in assunto


def test_mensagem_tem_texto_e_html():
    """As duas versoes, porque cliente que bloqueia HTML nao pode ficar sem o achado."""
    mensagem = aviso.montar_mensagem([achado()], "de@x.com", ("para@y.com",))

    tipos = {parte.get_content_type() for parte in mensagem.walk()}

    assert "text/plain" in tipos
    assert "text/html" in tipos


def test_mensagem_leva_o_essencial_nas_duas_versoes():
    mensagem = aviso.montar_mensagem([achado()], "de@x.com", ("para@y.com",))

    for subtipo in ("plain", "html"):
        corpo = mensagem.get_body((subtipo,)).get_content()
        assert "INDUSTRIA DE AUTO PECAS LTDA" in corpo
        assert "48499" in corpo          # numero do CT-e
        assert "210,74" in corpo         # valor do frete
        assert CHAVE in corpo            # para achar o documento no SIEG
        assert "03/08/2026" in corpo     # emissao


def test_varios_destinatarios_viram_um_cabecalho_so():
    mensagem = aviso.montar_mensagem([achado()], "de@x.com", ("a@x.com", "b@x.com"))

    assert mensagem["To"] == "a@x.com, b@x.com"


def test_total_soma_os_fretes():
    mensagem = aviso.montar_mensagem(
        [achado(), achado(chave=CHAVE2, valor=Decimal("100.00"))], "de@x.com", ("p@y.com",)
    )

    assert "310,74" in mensagem.get_body(("plain",)).get_content()


def test_frete_sem_valor_nao_quebra_o_total():
    mensagem = aviso.montar_mensagem([achado(valor=None)], "de@x.com", ("p@y.com",))

    assert "R$ 0,00" in mensagem.get_body(("plain",)).get_content()


def test_nome_com_e_comercial_nao_escapa_do_html():
    """Razao social vem do XML: & e < precisam sair escapados ou quebram a tabela."""
    mensagem = aviso.montar_mensagem(
        [achado(fornecedor_nome="PECAS & CIA <LTDA>")], "de@x.com", ("p@y.com",)
    )
    corpo = mensagem.get_body(("html",)).get_content()

    assert "PECAS &amp; CIA &lt;LTDA&gt;" in corpo
    assert "<LTDA>" not in corpo


def test_campo_ausente_nao_derruba_a_montagem():
    mensagem = aviso.montar_mensagem(
        [achado(numero=None, fornecedor_nome=None, nfe_numero=None, filial_apelido=None)],
        "de@x.com",
        ("p@y.com",),
    )

    assert mensagem.get_body(("html",)).get_content()


# --------------------------------------------------------------------- consulta


def test_pendentes_filtra_pela_divergencia_pedida():
    conexao = ConexaoFalsa()

    aviso.pendentes(conexao, "CIF cobrado indevidamente")

    _, sql, parametros = conexao.registro[0]
    assert parametros == ("CIF cobrado indevidamente",)
    assert "aviso_divergencia" in sql  # o filtro do que ja foi avisado


def test_pendentes_devolve_achados():
    linha = (
        CHAVE, "48499", datetime(2026, 8, 3), "55667788000104", "FORNECEDOR X",
        "TRANSPORTADORA Y", "RECIFE", "900101", Decimal("210.74"), "1234",
    )
    conexao = ConexaoFalsa([linha])

    achados = aviso.pendentes(conexao)

    assert len(achados) == 1
    assert achados[0].chave == CHAVE
    assert achados[0].valor == Decimal("210.74")


def test_marcar_grava_chave_e_divergencia():
    conexao = ConexaoFalsa()

    aviso.marcar_avisados(conexao, [achado()], "CIF cobrado indevidamente")

    tipo, _sql, linhas = conexao.registro[0]
    assert tipo == "executemany"
    assert linhas == [(CHAVE, "CIF cobrado indevidamente")]
    assert conexao.commits == 1


def test_marcar_sem_achado_nao_toca_no_banco():
    conexao = ConexaoFalsa()

    aviso.marcar_avisados(conexao, [])

    assert conexao.registro == []
    assert conexao.commits == 0


# ---------------------------------------------------------------- configuracao


def _limpar(monkeypatch) -> None:
    for nome in ("SMTP_HOST", "SMTP_PORTA", "SMTP_USUARIO", "SMTP_SENHA", "AVISO_DE", "AVISO_PARA"):
        monkeypatch.delenv(nome, raising=False)
    # load_dotenv nao pode trazer de volta o .env real da maquina.
    monkeypatch.setattr("sieg_cte.config.load_dotenv", lambda *a, **k: False)


def test_config_exige_o_que_nao_tem_padrao(monkeypatch):
    _limpar(monkeypatch)

    with pytest.raises(ConfigError) as erro:
        configuracao_email()

    for obrigatorio in ("SMTP_USUARIO", "SMTP_SENHA", "AVISO_PARA"):
        assert obrigatorio in str(erro.value)


def test_config_separa_destinatarios(monkeypatch):
    _limpar(monkeypatch)
    monkeypatch.setenv("SMTP_USUARIO", "robo@x.com")
    monkeypatch.setenv("SMTP_SENHA", "senha")
    monkeypatch.setenv("AVISO_PARA", "a@x.com, b@x.com; c@x.com")

    config = configuracao_email()

    assert config.para == ("a@x.com", "b@x.com", "c@x.com")


def test_remetente_cai_no_usuario_quando_nao_informado(monkeypatch):
    _limpar(monkeypatch)
    monkeypatch.setenv("SMTP_USUARIO", "robo@x.com")
    monkeypatch.setenv("SMTP_SENHA", "senha")
    monkeypatch.setenv("AVISO_PARA", "a@x.com")

    config = configuracao_email()

    assert config.de == "robo@x.com"
    assert config.host == "smtp.gmail.com"
    assert config.porta == 587


def test_porta_invalida_e_erro_de_configuracao(monkeypatch):
    _limpar(monkeypatch)
    monkeypatch.setenv("SMTP_USUARIO", "robo@x.com")
    monkeypatch.setenv("SMTP_SENHA", "senha")
    monkeypatch.setenv("AVISO_PARA", "a@x.com")
    monkeypatch.setenv("SMTP_PORTA", "quinhentos")

    with pytest.raises(ConfigError):
        configuracao_email()


# --------------------------------------------------------------------- execucao


class PsycopgFalso:
    """Substitui o modulo inteiro: `executar` conecta e trata psycopg.Error."""

    Error = Exception

    def __init__(self, conexao):
        self._conexao = conexao

    def connect(self, _url):
        return self._conexao


def _preparar(monkeypatch, conexao, config=None):
    monkeypatch.setattr(aviso, "url_do_banco", lambda: "postgresql://x")
    monkeypatch.setattr(aviso, "psycopg", PsycopgFalso(conexao))
    if config is not None:
        monkeypatch.setattr(aviso, "configuracao_email", lambda: config)


def _config():
    from sieg_cte.config import ConfigEmail

    return ConfigEmail("smtp.x.com", 587, "robo@x.com", "senha", "robo@x.com", ("p@y.com",))


def _argumentos(*flags: str):
    return aviso.montar_parser().parse_args(list(flags))


def test_sem_achado_nao_envia_nada(monkeypatch):
    conexao = ConexaoFalsa()
    _preparar(monkeypatch, conexao, _config())
    enviados = []
    monkeypatch.setattr(aviso, "enviar", lambda *a: enviados.append(a))

    assert aviso.executar(_argumentos()) == 0
    assert enviados == []
    assert conexao.commits == 0


def test_envia_e_so_entao_marca(monkeypatch):
    """A ordem e a garantia de nao perder achado: marcar antes esconderia o CT-e."""
    linha = (
        CHAVE, "48499", datetime(2026, 8, 3), "55667788000104", "FORNECEDOR X",
        "TRANSPORTADORA Y", "RECIFE", "900101", Decimal("210.74"), None,
    )
    conexao = ConexaoFalsa([linha])
    _preparar(monkeypatch, conexao, _config())
    ordem = []
    monkeypatch.setattr(aviso, "enviar", lambda *a: ordem.append("enviou"))
    marcar = aviso.marcar_avisados
    monkeypatch.setattr(
        aviso, "marcar_avisados", lambda *a: (ordem.append("marcou"), marcar(*a))[1]
    )

    assert aviso.executar(_argumentos()) == 0
    assert ordem == ["enviou", "marcou"]


def test_falha_no_envio_nao_marca_nada(monkeypatch):
    """Sem isso, um SMTP fora do ar apagaria o achado para sempre."""
    linha = (
        CHAVE, "48499", datetime(2026, 8, 3), "55667788000104", "FORNECEDOR X",
        "TRANSPORTADORA Y", "RECIFE", "900101", Decimal("210.74"), None,
    )
    conexao = ConexaoFalsa([linha])
    _preparar(monkeypatch, conexao, _config())

    def explode(*_):
        raise aviso.EnvioError("servidor fora do ar")

    monkeypatch.setattr(aviso, "enviar", explode)

    assert aviso.executar(_argumentos()) == 1
    assert conexao.registro[1:] == []  # so a consulta; nada foi marcado
    assert conexao.commits == 0


def test_simular_nao_envia_nem_marca(monkeypatch, capsys):
    linha = (
        CHAVE, "48499", datetime(2026, 8, 3), "55667788000104", "FORNECEDOR X",
        "TRANSPORTADORA Y", "RECIFE", "900101", Decimal("210.74"), None,
    )
    conexao = ConexaoFalsa([linha])
    _preparar(monkeypatch, conexao)
    monkeypatch.setattr(aviso, "configuracao_email", lambda: pytest.fail("nao devia exigir SMTP"))
    monkeypatch.setattr(aviso, "enviar", lambda *a: pytest.fail("nao devia enviar"))

    assert aviso.executar(_argumentos("--simular")) == 0
    assert conexao.commits == 0
    assert "FORNECEDOR X" in capsys.readouterr().out


# -------------------------------------------------------------------- sintaxe SQL

sqlglot = pytest.importorskip("sqlglot", reason="validacao de SQL e opcional")


@pytest.mark.parametrize("nome", ["SQL_PENDENTES", "SQL_MARCAR"])
def test_sql_do_aviso_e_postgres_valido(nome):
    sqlglot.parse_one(getattr(aviso, nome).replace("%s", "?"), dialect="postgres")
