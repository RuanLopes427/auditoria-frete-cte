"""Testes das decisoes do modo API: filtro, recorte por dia e destino em disco."""

from __future__ import annotations

import argparse
import json
import zipfile
from datetime import date, timedelta

import pytest

from sieg_cte import storage
from sieg_cte.client import Contagem
from sieg_cte.cli import (
    _dia_completo,
    _fechou_o_dia,
    _marcar_dia_completo,
    _paginas_em_disco,
    _conferir,
    _destino_do_dia,
    _dias,
    _filtro_da_api,
    _periodo_valido,
    montar_parser,
)


def argumentos(*extras: str) -> argparse.Namespace:
    return montar_parser().parse_args(list(extras))


# -------------------------------------------------------------------- filtro


def test_sem_cnpj_nao_filtra_nada():
    """O cofre e da conta do grupo: uma consulta so cobre as 16 filiais."""
    filtro, rotulo = _filtro_da_api(argumentos())

    assert filtro == {}
    assert "cofre inteiro" in rotulo


def test_com_cnpj_filtra_por_tomador_por_padrao():
    filtro, rotulo = _filtro_da_api(argumentos("--cnpj", "10203040000555"))

    assert filtro == {"cnpj_tom": "10203040000555"}
    assert "tom" in rotulo


def test_papel_explicito_escolhe_o_campo():
    filtro, _ = _filtro_da_api(argumentos("--cnpj", "10203040000555", "--papel", "dest"))

    assert filtro == {"cnpj_dest": "10203040000555"}


# ------------------------------------------------------------- recorte por dia


def test_dias_inclui_as_duas_pontas():
    dias = _dias(date(2026, 8, 1), date(2026, 8, 13))

    assert len(dias) == 13
    assert dias[0] == date(2026, 8, 1)
    assert dias[-1] == date(2026, 8, 13)


def test_um_dia_so():
    assert _dias(date(2026, 8, 5), date(2026, 8, 5)) == [date(2026, 8, 5)]


def test_dias_atravessa_o_mes():
    dias = _dias(date(2026, 7, 30), date(2026, 8, 2))

    assert [d.isoformat() for d in dias] == [
        "2026-07-30",
        "2026-07-31",
        "2026-08-01",
        "2026-08-02",
    ]


# ------------------------------------------------------------------- destino


def test_destino_por_dia():
    assert _destino_do_dia(argumentos(), date(2026, 8, 5)) == "2026/08/05"


def test_cnpj_entra_na_frente_do_caminho():
    """Uma consulta filtrada nao pode misturar paginas com a do cofre inteiro:
    os numeros de pagina sao diferentes para o mesmo dia."""
    alvo = argumentos("--cnpj", "10203040000555")

    assert _destino_do_dia(alvo, date(2026, 8, 5)) == "10203040000555/2026/08/05"


# ------------------------------------------------------- gravacao do pacote


def test_salvar_pacote_cria_a_arvore_do_dia(tmp_path):
    bruto = b"PK\x03\x04conteudo-de-mentira"

    resultado = storage.salvar_pacote(bruto, tmp_path, "2026/08/05", 0)

    assert resultado.novo
    assert resultado.caminho == tmp_path / "2026" / "08" / "05" / "pagina_000000.zip"
    assert resultado.caminho.read_bytes() == bruto


def test_paginas_ficam_em_ordem_alfabetica():
    """O nome tem zeros a esquerda para que a ordem do disco seja a da API."""
    nomes = [f"pagina_{skip:06d}.zip" for skip in (0, 50, 500, 5000)]

    assert nomes == sorted(nomes)


def test_pacote_identico_nao_e_reescrito(tmp_path):
    """Reescrever mudaria a data de modificacao, e o controle incremental
    releria a pagina inteira sem necessidade."""
    bruto = b"PK\x03\x04igual"
    primeiro = storage.salvar_pacote(bruto, tmp_path, "2026/08/05", 0)
    antes = primeiro.caminho.stat().st_mtime_ns

    segundo = storage.salvar_pacote(bruto, tmp_path, "2026/08/05", 0)

    assert not segundo.novo
    assert segundo.caminho.stat().st_mtime_ns == antes


def test_pacote_diferente_sobrescreve(tmp_path):
    storage.salvar_pacote(b"PK\x03\x04antigo", tmp_path, "2026/08/05", 0)

    resultado = storage.salvar_pacote(b"PK\x03\x04novo-e-maior", tmp_path, "2026/08/05", 0)

    assert resultado.novo
    assert resultado.caminho.read_bytes() == b"PK\x03\x04novo-e-maior"


def test_pacote_do_mesmo_tamanho_mas_diferente_sobrescreve(tmp_path):
    """Comparar so o tamanho deixaria passar uma correcao do mesmo tamanho."""
    storage.salvar_pacote(b"PK\x03\x04aaaa", tmp_path, "2026/08/05", 0)

    resultado = storage.salvar_pacote(b"PK\x03\x04bbbb", tmp_path, "2026/08/05", 0)

    assert resultado.novo
    assert resultado.caminho.read_bytes() == b"PK\x03\x04bbbb"


def test_pacote_gravado_e_lido_de_volta_pelo_modo_pasta(tmp_path):
    """A ponte entre os dois modos: o que a API grava, o leitor de pasta le."""
    from sieg_cte import pasta
    from sieg_cte.client import zipar

    xml = '<?xml version="1.0" encoding="UTF-8"?><cteProc><CTe/></cteProc>'
    resultado = storage.salvar_pacote(zipar([xml]), tmp_path, "2026/08/05", 0)

    lidos = list(pasta.ler_arquivo(resultado.caminho))

    assert [conteudo for _, conteudo in lidos] == [xml]


def test_arquivo_truncado_nao_fica_no_lugar_do_definitivo(tmp_path):
    """Gravar em .tmp e renomear: uma queda no meio nao deixa ZIP quebrado que
    passaria por pagina valida na proxima rodada."""
    storage.salvar_pacote(b"PK\x03\x04ok", tmp_path, "2026/08/05", 0)

    assert list((tmp_path / "2026" / "08" / "05").glob("*.tmp")) == []


def test_zip_ilegivel_em_disco_e_aviso_e_nao_interrupcao(tmp_path, caplog):
    from sieg_cte import pasta

    caminho = tmp_path / "pagina_000000.zip"
    caminho.write_bytes(b"PK\x03\x04nao-abre")

    with caplog.at_level("WARNING"):
        assert list(pasta.ler_arquivo(caminho)) == []

    assert "ilegivel" in caplog.text


@pytest.mark.parametrize("skip", [0, 50, 999950])
def test_nome_da_pagina_cabe_no_padrao(tmp_path, skip):
    resultado = storage.salvar_pacote(b"PK\x03\x04x", tmp_path, "2026/08/05", skip)

    assert resultado.caminho.name == f"pagina_{skip:06d}.zip"


def test_pacote_real_abre_como_zip(tmp_path):
    from sieg_cte.client import zipar

    resultado = storage.salvar_pacote(zipar(["<a/>", "<b/>"]), tmp_path, "2026/08/05", 0)

    with zipfile.ZipFile(resultado.caminho) as pacote:
        assert pacote.namelist() == ["xml_1.xml", "xml_2.xml"]


# ----------------------------------------------------------------- conferencia


def test_conferir_aceita_o_que_bate():
    assert _conferir(259, 259, 259) == 0


def test_conferir_aceita_mais_do_que_o_esperado():
    """Documento pode chegar entre a contagem e o download; a mais nao e falta."""
    assert _conferir(260, 260, 259) == 0


def test_conferir_acusa_o_que_faltou(caplog):
    """Foi esta conta que revelou os 168 de 259 do filtro de emissao sozinho."""
    with caplog.at_level("ERROR"):
        codigo = _conferir(168, 168, 259)

    assert codigo == 1
    assert "faltaram 91" in caplog.text


def test_repeticao_entre_paginas_nao_e_falta(caplog):
    """O caso que gerava alarme falso em quase todo dia util.

    Um dia real trouxe 1677 registros contendo 1511 chaves distintas. Os 1677
    batem com o `contar-xmls`, entao nada se perdeu - a diferenca e repeticao
    entre paginas vizinhas, que e o comportamento normal do cofre.
    """
    with caplog.at_level("ERROR"):
        codigo = _conferir(1511, 1677, 1677)

    assert codigo == 0
    assert caplog.text == ""


def test_registros_sem_chave_legivel_acusam(caplog):
    """Vieram bytes, mas nenhuma chave saiu deles: carregar isso nao daria nada."""
    with caplog.at_level("ERROR"):
        codigo = _conferir(0, 50, 50)

    assert codigo == 1
    assert "sem nenhuma chave legivel" in caplog.text


# -------------------------------------------------------- validacao do periodo


def test_periodo_por_emissao_e_valido():
    assert _periodo_valido(argumentos("--de", "2026-08-01", "--ate", "2026-08-13"))


def test_periodo_por_upload_e_valido():
    assert _periodo_valido(argumentos("--upload-de", "2026-08-17", "--upload-ate", "2026-08-18"))


def test_upload_pela_metade_e_recusado(caplog):
    with caplog.at_level("ERROR"):
        assert not _periodo_valido(argumentos("--upload-de", "2026-08-17"))

    assert "andam juntos" in caplog.text


def test_sem_periodo_nenhum_e_recusado():
    assert not _periodo_valido(argumentos())


def test_periodo_pela_metade_e_recusado():
    assert not _periodo_valido(argumentos("--de", "2026-08-01"))


# ------------------------------------------------------- marcador do dia


def test_dia_sem_marcador_nao_esta_completo(tmp_path):
    assert not _dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0))


def test_marcador_com_a_mesma_contagem_pula_o_dia(tmp_path):
    _marcar_dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0), 209)

    assert _dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0))


def test_contagem_maior_invalida_o_marcador(tmp_path):
    """Documento atrasado muda a contagem, e o dia volta a ser baixado."""
    _marcar_dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0), 209)

    assert not _dia_completo(tmp_path, "2026/08/05", Contagem(cte=264, eventos=0))


def test_marcador_ilegivel_e_tratado_como_ausente(tmp_path):
    _marcar_dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0), 209)
    (tmp_path / "2026" / "08" / "05" / "_completo.json").write_text("{ lixo", encoding="utf-8")

    assert not _dia_completo(tmp_path, "2026/08/05", Contagem(cte=259, eventos=0))


def test_marcador_guarda_quantos_registros_vieram(tmp_path):
    """259 registros para 209 chaves distintas e situacao normal do cofre; o
    marcador registra o numero de registros, que e o que a API promete."""
    _marcar_dia_completo(tmp_path, "2026/08/01", Contagem(cte=259, eventos=0), 209)

    dados = json.loads(
        (tmp_path / "2026" / "08" / "01" / "_completo.json").read_text(encoding="utf-8")
    )
    assert dados["cte_no_cofre"] == 259


# ------------------------------------------------- dia fechado x dia rebaixado


def _dia_com_paginas(raiz, destino: str, paginas: list[list[str]]) -> None:
    from sieg_cte.client import zipar

    for indice, xmls in enumerate(paginas):
        storage.salvar_pacote(zipar(xmls), raiz, destino, indice * 50)


def _cte(chave: str) -> str:
    return f'<?xml version="1.0"?><cteProc><CTe><infCte Id="CTe{chave}"/></CTe></cteProc>'


CHAVE_A = "3" * 44
CHAVE_B = "4" * 44


def test_paginas_em_disco_conta_registro_e_chave(tmp_path):
    """Duas paginas repetindo um CT-e: 3 registros, 2 chaves."""
    _dia_com_paginas(tmp_path, "2026/08/05", [[_cte(CHAVE_A), _cte(CHAVE_B)], [_cte(CHAVE_B)]])

    assert _paginas_em_disco(tmp_path, "2026/08/05") == (2, 3, 2)


def test_dia_sem_paginas_em_disco(tmp_path):
    assert _paginas_em_disco(tmp_path, "2026/08/05") == (0, 0, 0)


def test_pagina_ilegivel_derruba_a_contagem_do_disco(tmp_path, caplog):
    """Com o disco duvidoso, o certo e rebaixar o dia - nao adivinhar o que falta."""
    _dia_com_paginas(tmp_path, "2026/08/05", [[_cte(CHAVE_A)]])
    (tmp_path / "2026" / "08" / "05" / "pagina_000050.zip").write_bytes(b"PK\x03\x04quebrado")

    with caplog.at_level("WARNING"):
        paginas, registros, chaves = _paginas_em_disco(tmp_path, "2026/08/05")

    assert (registros, chaves) == (0, 0)
    assert paginas == 2
    assert "rebaixar o dia" in caplog.text


class ConexaoContando:
    """Devolve um numero fixo para o `contar_ctes`, sem banco nenhum."""

    def __init__(self, quantos: int):
        self.quantos = quantos

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, *_):
        pass

    def fetchone(self):
        return (self.quantos,)


def test_dia_fecha_quando_o_banco_alcanca_as_chaves_entregues():
    """O bug: 1677 registros para 1511 chaves. O banco guarda 1511 e esta completo.

    Cobrar dele os 1677 registros era cobrar linha que nao existe - e o dia
    ficava sem marcador para sempre, sendo rebaixado a cada execucao.
    """
    assert _fechou_o_dia(
        ConexaoContando(1511), argumentos(), {}, date(2026, 8, 11), 1511
    )


def test_dia_nao_fecha_com_o_banco_atras_das_chaves(caplog):
    with caplog.at_level("WARNING"):
        fechou = _fechou_o_dia(ConexaoContando(1400), argumentos(), {}, date(2026, 8, 11), 1511)

    assert not fechou
    assert "1400 das 1511" in caplog.text


def test_sem_banco_o_dia_nao_pode_ser_declarado_fechado():
    assert not _fechou_o_dia(None, argumentos(), {}, date(2026, 8, 11), 1511)


def test_dia_sem_entrega_nao_fecha():
    """Zero chaves entregues nao e dia completo - e dia que nao veio."""
    assert not _fechou_o_dia(ConexaoContando(99), argumentos(), {}, date(2026, 8, 11), 0)


def test_marcador_guarda_registros_e_chaves(tmp_path):
    _marcar_dia_completo(tmp_path, "2026/08/11", Contagem(cte=1677, eventos=0), 1511)

    dados = json.loads(
        (tmp_path / "2026" / "08" / "11" / "_completo.json").read_text(encoding="utf-8")
    )
    assert dados["cte_no_cofre"] == 1677  # registros: e o que muda e invalida
    assert dados["chaves"] == 1511


# ------------------------------------------------- contrato entre as funcoes

def test_gravar_paginas_e_conferir_tem_o_mesmo_contrato():
    """Pega desencontro de assinatura entre quem produz e quem consome.

    `_gravar_paginas` devolve (paginas, chaves, registros) e `_conferir` recebe
    (chaves, registros, contagem). Quando o retorno passou de dois para tres
    valores, `_por_upload` - que e a rotina diaria de producao - ficou
    desempacotando dois e teria quebrado na primeira execucao com dado. Nenhum
    teste via essa rota, porque todos exercitavam o backfill.
    """
    import inspect

    from sieg_cte.cli import _conferir, _gravar_paginas, _por_upload

    produz = inspect.signature(_gravar_paginas).return_annotation
    assert produz == "tuple[int, int, int]"

    consome = [p for p in inspect.signature(_conferir).parameters]
    assert consome == ["chaves", "registros", "esperado"]

    # E o codigo da rotina diaria tem que desempacotar os tres.
    fonte = inspect.getsource(_por_upload)
    assert "paginas, chaves, registros = _gravar_paginas(" in fonte
    assert "_conferir(chaves, registros, esperado)" in fonte
