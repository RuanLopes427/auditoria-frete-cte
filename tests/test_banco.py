from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from sieg_cte import banco
from sieg_cte.parser import ComponenteFrete, CteResumo, EventoCte

CHAVE = "35260812345678000199570010000012341123456789"
CHAVE2 = "35260812345678000199570010000012351123456780"


class CursorFalso:
    """Cursor de mentira.

    `resultado` atende qualquer consulta; `resultados` mapeia um trecho do SQL
    para as linhas daquela consulta. O segundo existe porque a carga faz mais de
    uma pergunta ao banco (arquivos ja processados, CNPJs do grupo), e devolver
    o mesmo formato para todas quebraria o desempacotamento.
    """

    def __init__(self, registro):
        self.registro = registro
        self.resultado: list = []
        self.resultados: dict[str, list] = {}
        self._ultimo_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, parametros=None):
        self.registro.append(("execute", sql, parametros))
        self._ultimo_sql = sql

    def executemany(self, sql, linhas):
        self.registro.append(("executemany", sql, list(linhas)))

    def __iter__(self):
        for trecho, linhas in self.resultados.items():
            if trecho in self._ultimo_sql:
                return iter(linhas)
        return iter(self.resultado)


class ConexaoFalsa:
    """Registra o que seria enviado ao banco, sem banco nenhum."""

    def __init__(self):
        self.registro: list = []
        self.commits = 0
        self.rollbacks = 0
        self._cursor = CursorFalso(self.registro)

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def comandos(self, trecho: str) -> list:
        return [c for c in self.registro if trecho in c[1]]


def resumo(chave: str = CHAVE, **ajustes) -> CteResumo:
    padrao = {
        "chave": chave,
        "numero": "1234",
        "data_emissao": datetime(2026, 8, 12, 14, 35),
        "emitente_cnpj": "11222333000181",
        "tomador_cnpj": "10203040000555",
        "valor_total_prestacao": Decimal("1250.75"),
    }
    return CteResumo(**{**padrao, **ajustes})


# ------------------------------------------------------------------- SQL


def test_sql_de_cte_faz_upsert_por_chave():
    assert "ON CONFLICT (chave) DO UPDATE" in banco.SQL_CTE
    # A chave nao pode estar entre as colunas atualizadas.
    depois = banco.SQL_CTE.split("DO UPDATE SET")[1]
    assert "chave = EXCLUDED.chave" not in depois
    assert "valor_total_prestacao = EXCLUDED.valor_total_prestacao" in depois


def test_numero_de_placeholders_bate_com_as_colunas():
    assert banco.SQL_CTE.count("%s") == len(banco.COLUNAS_CTE)


def test_linha_segue_a_ordem_das_colunas():
    linha = banco._linha_cte(resumo(), "arquivo.xml")

    assert len(linha) == len(banco.COLUNAS_CTE)
    posicao = {nome: i for i, nome in enumerate(banco.COLUNAS_CTE)}
    assert linha[posicao["chave"]] == CHAVE
    assert linha[posicao["valor_total_prestacao"]] == Decimal("1250.75")
    assert linha[posicao["arquivo_origem"]] == "arquivo.xml"
    assert linha[posicao["cancelado"]] is False


# --------------------------------------------------------------- gravacao


def test_gravar_envia_cte_e_componentes():
    conexao = ConexaoFalsa()
    r = resumo(
        componentes=[
            ComponenteFrete("FRETE VALOR", Decimal("800.00")),
            ComponenteFrete("GRIS", Decimal("150.00")),
        ]
    )

    carga = banco.gravar_ctes(conexao, [r], {CHAVE: "a.xml"})

    assert (carga.cte, carga.componentes) == (1, 2)
    assert conexao.commits == 1

    parcelas = conexao.comandos("INSERT INTO cte_componente")[0][2]
    assert parcelas == [
        (CHAVE, 1, "FRETE VALOR", Decimal("800.00")),
        (CHAVE, 2, "GRIS", Decimal("150.00")),
    ]


def test_componentes_sao_substituidos_e_nao_somados():
    # Sem o DELETE, uma segunda carga deixaria parcelas orfas da carga anterior.
    conexao = ConexaoFalsa()
    banco.gravar_ctes(conexao, [resumo(componentes=[ComponenteFrete("GRIS", Decimal(1))])])

    apagados = conexao.comandos("DELETE FROM cte_componente")
    assert apagados and apagados[0][2] == [(CHAVE,)]


def test_cte_sem_componentes_nao_apaga_nada():
    conexao = ConexaoFalsa()
    banco.gravar_ctes(conexao, [resumo()])

    assert conexao.comandos("DELETE FROM cte_componente") == []


def test_lote_vazio_nao_toca_no_banco():
    conexao = ConexaoFalsa()

    assert banco.gravar_ctes(conexao, []).cte == 0
    assert conexao.registro == []
    assert conexao.commits == 0


def test_eventos_fazem_upsert_pela_pk_composta():
    conexao = ConexaoFalsa()
    eventos = [
        EventoCte(chave=CHAVE, tipo_evento="110111", sequencia="1"),
        EventoCte(chave=CHAVE2, tipo_evento="610130", sequencia="1"),
    ]

    assert banco.gravar_eventos(conexao, eventos) == 2
    assert "ON CONFLICT (chave, tipo_evento, sequencia)" in banco.SQL_EVENTO


def test_falha_no_banco_faz_rollback(monkeypatch):
    import psycopg

    class CursorQuebrado(CursorFalso):
        def executemany(self, sql, linhas):
            raise psycopg.OperationalError("conexao caiu")

    conexao = ConexaoFalsa()
    conexao._cursor = CursorQuebrado(conexao.registro)

    with pytest.raises(banco.BancoError, match="falha ao gravar CT-e"):
        banco.gravar_ctes(conexao, [resumo()])

    assert conexao.rollbacks == 1
    assert conexao.commits == 0


# --------------------------------------------------------------- empresas


def test_le_empresas_do_toml(tmp_path: Path):
    (tmp_path / "empresas.toml").write_text(
        """
[[empresa]]
cnpj = "10.203.040/0005-55"
nome = "Distribuidora Exemplo de Pecas Ltda"
apelido = "Filial PE"
codigo = "900104"
uf = "pe"

[[empresa]]
cnpj = "10203040000121"
nome = "Distribuidora Exemplo Matriz"
""",
        encoding="utf-8",
    )

    empresas = banco.ler_empresas(tmp_path / "empresas.toml")

    # A mascara do CNPJ e limpa; apelido, codigo e uf sao opcionais.
    assert empresas[0] == banco.Empresa(
        cnpj="10203040000555",
        nome="Distribuidora Exemplo de Pecas Ltda",
        apelido="Filial PE",
        codigo="900104",
        uf="PE",
    )
    assert empresas[1] == banco.Empresa(cnpj="10203040000121", nome="Distribuidora Exemplo Matriz")


def test_cnpj_invalido_no_toml_e_descartado(tmp_path: Path):
    (tmp_path / "e.toml").write_text(
        '[[empresa]]\ncnpj = "123"\nnome = "Errada"\n', encoding="utf-8"
    )

    assert banco.ler_empresas(tmp_path / "e.toml") == []


def test_toml_ausente_nao_quebra(tmp_path: Path):
    assert banco.ler_empresas(tmp_path / "nao-existe.toml") == []


# ------------------------------------------------------------ incremental


def test_registrar_arquivos_faz_upsert_por_caminho():
    conexao = ConexaoFalsa()
    agora = datetime(2026, 8, 16, 9, 0)

    assert banco.registrar_arquivos(conexao, [("C:/x/a.xml", 100, agora)]) == 1
    assert "ON CONFLICT (caminho) DO UPDATE" in banco.SQL_ARQUIVO


def test_arquivos_conhecidos_devolve_mapa():
    conexao = ConexaoFalsa()
    agora = datetime(2026, 8, 16, 9, 0)
    conexao._cursor.resultado = [("C:/x/a.xml", 100, agora)]

    assert banco.arquivos_conhecidos(conexao) == {"C:/x/a.xml": (100, agora)}


# ------------------------------------------------------------- sintaxe SQL

sqlglot = pytest.importorskip("sqlglot", reason="validacao de SQL e opcional")


def test_schema_e_sql_postgres_valido():
    # Sem um PostgreSQL no ar, e a unica forma de pegar erro de digitacao no
    # schema antes do usuario rodar --criar-schema.
    comandos = [
        e for e in sqlglot.parse(banco.SCHEMA.read_text(encoding="utf-8"), dialect="postgres")
        if e is not None
    ]

    tipos = [type(c).__name__ for c in comandos]
    assert tipos.count("Create") == 29  # 10 tabelas + 17 indices + 2 views
    assert tipos.count("Comment") == 12
    assert tipos.count("Alter") == 2  # colunas acrescentadas depois
    # A vw_frete_entrada e recriada, nao substituida: CREATE OR REPLACE recusa
    # remover coluna, e ela ainda esta ganhando forma.
    assert tipos.count("Drop") == 1


@pytest.mark.parametrize(
    "nome",
    ["SQL_CTE", "SQL_COMPONENTE", "SQL_EVENTO", "SQL_EMPRESA", "SQL_ARQUIVO"],
)
def test_comandos_de_carga_sao_sql_valido(nome):
    # %s e placeholder do psycopg, nao do SQL: troca por ? para o parser.
    sqlglot.parse_one(getattr(banco, nome).replace("%s", "?"), dialect="postgres")


def test_empresas_reais_do_grupo():
    """O empresas.toml do projeto tem que ser legivel e completo.

    O arquivo carrega os CNPJs reais do grupo e por isso fica fora do
    repositorio. Quem clona - inclusive o runner do GitHub Actions - nao o tem,
    e reprovar a suite por isso seria acusar defeito onde ha apenas ausencia de
    dado. Onde o arquivo existe, a verificacao continua valendo inteira.
    """
    caminho = Path("empresas.toml")
    if not caminho.exists():
        pytest.skip("empresas.toml fica fora do repositorio; nada a verificar aqui")

    empresas = banco.ler_empresas(caminho)

    # A quantidade cresce quando aparece estabelecimento novo, entao fixa-la
    # deixaria o teste quebrado a cada cadastro. O que nao pode variar e a
    # integridade: CNPJ e codigo unicos, 14 digitos, UF preenchida.
    assert len(empresas) >= 16
    assert len({e.cnpj for e in empresas}) == len(empresas)
    assert len({e.codigo for e in empresas}) == len(empresas)
    assert all(len(e.cnpj) == 14 and e.cnpj.isdigit() for e in empresas)
    assert all(e.uf and len(e.uf) == 2 for e in empresas)

    por_codigo = {e.codigo: e for e in empresas}
    assert por_codigo["900104"].cnpj == "10203040000555"  # a filial com XMLs
    assert por_codigo["900120"].uf == "PA"
    # Acrescentadas em 19/08/2026, achadas pela distancia entre `cte` e `vw_cte`.
    assert por_codigo["900141"].cnpj == "10203040001870"
    assert por_codigo["900105"].cnpj == "10203040000636"


def test_sincronizar_envia_as_cinco_colunas():
    conexao = ConexaoFalsa()
    empresa = banco.Empresa("10203040000555", "Distribuidora Exemplo", "F-PE", "900104", "PE")

    assert banco.sincronizar_empresas(conexao, [empresa]) == 1

    linhas = conexao.comandos("INSERT INTO empresa")[0][2]
    assert linhas == [("10203040000555", "Distribuidora Exemplo", "F-PE", "900104", "PE")]


# --------------------------------------------------------- filtro de escopo


def test_escopo_aceita_destinatario_do_grupo():
    grupo = frozenset({"10203040000555"})
    dentro, fora = banco.separar_por_escopo(
        [resumo(destinatario_cnpj="10203040000555")], grupo
    )

    assert len(dentro) == 1 and fora == []


def test_escopo_recusa_terceiro():
    dentro, fora = banco.separar_por_escopo(
        [resumo(destinatario_cnpj="99999999000199")], frozenset({"10203040000555"})
    )

    assert dentro == [] and len(fora) == 1


def test_escopo_nao_usa_raiz():
    """A raiz 10203040 tambem esta no cadastro de fornecedores (uma empresa
    irma, la classificada como CLI) - mesmo depois de ela virar filial
    cadastrada, a mesma raiz continua apontando para as duas coisas. Raiz
    igual nao e mesma empresa; o teste usa um CNPJ que nao esta no `grupo`
    passado."""
    dentro, fora = banco.separar_por_escopo(
        [resumo(destinatario_cnpj="10203040002418")], frozenset({"10203040000555"})
    )

    assert dentro == [] and len(fora) == 1


def test_escopo_sem_empresa_cadastrada_nao_descarta_nada(caplog):
    """Descartar a carga inteira por falta de cadastro seria a pior resposta:
    o dado some em silencio e recoletar custa horas."""
    with caplog.at_level("WARNING"):
        dentro, fora = banco.separar_por_escopo([resumo()], frozenset())

    assert len(dentro) == 1 and fora == []
    assert "filtro de escopo fica desligado" in caplog.text


def test_escopo_trata_destinatario_ausente():
    dentro, fora = banco.separar_por_escopo(
        [resumo(destinatario_cnpj=None)], frozenset({"10203040000555"})
    )

    assert dentro == [] and len(fora) == 1


def test_fora_do_escopo_guarda_a_chave():
    conexao = ConexaoFalsa()

    assert banco.registrar_fora_escopo(conexao, [resumo(destinatario_cnpj="999")]) == 1
    linhas = conexao.comandos("INSERT INTO cte_fora_escopo")[0][2]
    assert linhas == [(CHAVE, datetime(2026, 8, 12, 14, 35), "999")]


# ----------------------------------------------------------- fornecedores


def test_so_digitos_tira_a_mascara():
    assert banco.so_digitos("10.203.040/0005-55") == "10203040000555"
    assert banco.so_digitos(None) == ""


def test_raiz_so_para_cnpj():
    assert banco.raiz_do_cnpj("10203040000555") == "10203040"
    assert banco.raiz_do_cnpj("12345678901") is None  # CPF


def test_fornecedor_sincroniza_as_quatro_colunas():
    conexao = ConexaoFalsa()
    forn = banco.Fornecedor("11222333000181", "CIF", "MEGA MIX INDUST", "MEGA MIX")

    assert banco.sincronizar_fornecedores(conexao, [forn]) == 1
    linhas = conexao.comandos("INSERT INTO fornecedor")[0][2]
    assert linhas == [("11222333000181", "CIF", "MEGA MIX INDUST", "MEGA MIX")]


def test_fornecedor_faz_upsert_por_documento():
    assert "ON CONFLICT (documento) DO UPDATE" in banco.SQL_FORNECEDOR
    depois = banco.SQL_FORNECEDOR.split("DO UPDATE SET")[1]
    assert "documento = EXCLUDED.documento" not in depois
    assert "tipo = EXCLUDED.tipo" in depois


def test_cadastro_real_de_fornecedores():
    """O fornecedores.xlsx fica fora do repositorio: quando nao esta, nao ha o
    que verificar - ausencia de dado nao e defeito."""
    caminho = Path("fornecedores.xlsx")
    if not caminho.exists():
        pytest.skip("fornecedores.xlsx fica fora do repositorio")

    fornecedores = banco.ler_fornecedores(caminho)
    tipos = {t: sum(1 for f in fornecedores if f.tipo == t) for t in ("CIF", "FOB", "CLI")}

    assert len(fornecedores) >= 5000
    assert len({f.documento for f in fornecedores}) == len(fornecedores)
    assert all(len(f.documento) in (11, 14) for f in fornecedores)
    assert tipos["CIF"] and tipos["FOB"] and tipos["CLI"]


# ---------------------------------------------------------------------- NF-e


def _nota(chave: str = CHAVE, **ajustes):
    from sieg_cte.parser import NfeResumo

    padrao = {
        "chave": chave,
        "numero": "123",
        "data_emissao": datetime(2026, 8, 17, 9, 20),
        "cfop": "5102",
        "emitente_cnpj": "11222333000181",
        "destinatario_cnpj": "10203040000555",
        "valor_total": Decimal("1250.75"),
    }
    return NfeResumo(**{**padrao, **ajustes})


def test_nfe_faz_upsert_por_chave():
    assert "ON CONFLICT (chave) DO UPDATE" in banco.SQL_NFE
    assert banco.SQL_NFE.count("%s") == len(banco.COLUNAS_NFE)
    assert "chave = EXCLUDED.chave" not in banco.SQL_NFE.split("DO UPDATE SET")[1]


def test_nfe_grava_a_natureza_calculada():
    conexao = ConexaoFalsa()

    assert banco.gravar_nfes(conexao, [_nota()]) == 1
    linha = conexao.comandos("INSERT INTO nfe")[0][2][0]
    posicao = {nome: i for i, nome in enumerate(banco.COLUNAS_NFE)}
    assert linha[posicao["natureza"]] == "VENDA"
    assert linha[posicao["valor_total"]] == Decimal("1250.75")


def test_nfe_fora_do_escopo_e_separada():
    dentro, fora = banco.separar_nfes_por_escopo(
        [_nota(), _nota(chave=CHAVE2, destinatario_cnpj="99999999000199")],
        frozenset({"10203040000555"}),
    )

    assert [n.chave for n in dentro] == [CHAVE]
    assert [n.chave for n in fora] == [CHAVE2]


def test_vinculo_cte_nfe_e_gravado_com_o_cte():
    conexao = ConexaoFalsa()
    banco.gravar_ctes(conexao, [resumo(notas=[CHAVE2])])

    vinculos = conexao.comandos("INSERT INTO cte_nfe")[0][2]
    assert vinculos == [(CHAVE, CHAVE2)]


def test_contar_recusa_tabela_fora_da_lista():
    """A tabela entra por interpolacao na consulta; a lista fechada e o que
    impede que um valor vindo de fora vire SQL."""
    with pytest.raises(banco.BancoError, match="tabela invalida"):
        banco.contar_ctes(
            ConexaoFalsa(), de=datetime(2026, 8, 1).date(), ate=datetime(2026, 8, 2).date(),
            tabela="cte; DROP TABLE cte",
        )
