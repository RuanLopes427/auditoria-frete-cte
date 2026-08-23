from __future__ import annotations

import zipfile
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from sieg_cte import pasta
from sieg_cte.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
CNPJ_DEST = "12345678000199"
CHAVE_PROC = "35260812345678000199570010000012341123456789"
CHAVE_TOMA4 = "35260812345678000199570010000012351123456780"


def montar_pasta(destino: Path, *, compactar: bool = False, iso: bool = False) -> Path:
    """Monta uma pasta de entrada com os tres XMLs de exemplo."""
    destino.mkdir(parents=True, exist_ok=True)
    arquivos = {}

    for nome in ("cte_proc.xml", "cte_toma4.xml", "evento_cancelamento.xml"):
        texto = (FIXTURES / nome).read_text(encoding="utf-8")
        if iso and nome == "cte_toma4.xml":
            texto = texto.replace('encoding="UTF-8"', 'encoding="ISO-8859-1"')
            arquivos[nome] = texto.encode("iso-8859-1")
        else:
            arquivos[nome] = texto.encode("utf-8")

    if compactar:
        with zipfile.ZipFile(destino / "lote.zip", "w") as pacote:
            for nome, conteudo in arquivos.items():
                pacote.writestr(nome, conteudo)
    else:
        for nome, conteudo in arquivos.items():
            (destino / nome).write_bytes(conteudo)

    return destino


# ------------------------------------------------------------------ leitura


def test_le_xmls_soltos(tmp_path: Path):
    origem = montar_pasta(tmp_path / "entrada")

    encontrados = list(pasta.ler_xmls(origem))

    assert len(encontrados) == 3
    assert all(conteudo.lstrip().startswith("<?xml") for _, conteudo in encontrados)


def test_le_xmls_de_dentro_do_zip(tmp_path: Path):
    origem = montar_pasta(tmp_path / "entrada", compactar=True)

    encontrados = list(pasta.ler_xmls(origem))

    assert len(encontrados) == 3
    # A origem identifica o arquivo dentro do pacote.
    assert any("lote.zip!cte_proc.xml" in referencia for referencia, _ in encontrados)


def test_respeita_o_encoding_declarado(tmp_path: Path):
    origem = montar_pasta(tmp_path / "entrada", iso=True)

    conteudos = dict(pasta.ler_xmls(origem))
    combinado = "".join(conteudos.values())

    assert "COMERCIO DESTINATARIO LTDA" in combinado
    assert "�" not in combinado  # nenhum caractere de substituicao


def test_percorre_subpastas(tmp_path: Path):
    montar_pasta(tmp_path / "entrada" / "2026" / "08")

    assert len(list(pasta.ler_xmls(tmp_path / "entrada"))) == 3


def test_arquivo_unico_em_vez_de_pasta(tmp_path: Path):
    origem = montar_pasta(tmp_path / "entrada")

    assert len(list(pasta.ler_xmls(origem / "cte_proc.xml"))) == 1


def test_zip_corrompido_nao_derruba(tmp_path: Path, caplog):
    (tmp_path / "quebrado.zip").write_bytes(b"isso nao e um zip")

    assert list(pasta.ler_xmls(tmp_path)) == []


# ---------------------------------------------------------------- CLI


def executar(*argv: str) -> int:
    return main(list(argv))


def test_cli_pasta_gera_planilha_sem_api(tmp_path: Path, monkeypatch):
    # Sem SIEG_API_KEY: o modo pasta nao pode exigir credencial.
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    codigo = executar("--pasta", str(origem), "--saida", str(saida))

    assert codigo == 0
    planilhas = sorted(saida.glob("resumo_todos_*.xlsx"))
    assert len(planilhas) == 1

    aba = load_workbook(planilhas[0]).active
    cabecalhos = [c.value for c in aba[1]]
    chaves = {aba.cell(row=linha, column=1).value for linha in (2, 3)}
    assert chaves == {CHAVE_PROC, CHAVE_TOMA4}

    # O evento de cancelamento do lote marca o CT-e correspondente.
    coluna_cancelado = cabecalhos.index("Cancelado") + 1
    por_chave = {
        aba.cell(row=linha, column=1).value: aba.cell(row=linha, column=coluna_cancelado).value
        for linha in (2, 3)
    }
    assert por_chave[CHAVE_TOMA4] == "SIM"
    assert por_chave[CHAVE_PROC] == "NAO"


def test_cli_pasta_filtra_por_data(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    # Só o CT-e de 12/08 entra; o de 20/08 fica de fora.
    codigo = executar(
        "--pasta", str(origem), "--saida", str(saida),
        "--de", "2026-08-01", "--ate", "2026-08-15",
    )

    assert codigo == 0
    aba = load_workbook(saida / "resumo_todos_2026-08-01_2026-08-15.xlsx").active
    assert aba.max_row == 2
    assert aba.cell(row=2, column=1).value == CHAVE_PROC


def test_cli_pasta_organiza_em_arvore(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    codigo = executar(
        "--pasta", str(origem), "--saida", str(saida),
        "--cnpj", CNPJ_DEST, "--organizar",
    )

    assert codigo == 0
    assert (saida / CNPJ_DEST / "2026" / "08" / f"{CHAVE_PROC}.xml").exists()
    assert (saida / CNPJ_DEST / "2026" / "08" / f"{CHAVE_TOMA4}.xml").exists()


def test_cli_pasta_inexistente(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert executar("--pasta", str(tmp_path / "nao-existe")) == 2


def test_cli_pasta_vazia(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "vazia").mkdir()

    assert executar("--pasta", str(tmp_path / "vazia")) == 2


def test_cli_modo_api_ainda_exige_argumentos(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert executar("--cnpj", CNPJ_DEST) == 2


# ------------------------------------------------------- coluna de papel


def test_cli_anota_papel_sem_filtrar(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    # --papel todos e o padrao: o CNPJ vira referencia, nao filtro.
    codigo = executar("--pasta", str(origem), "--saida", str(saida), "--cnpj", CNPJ_DEST)

    assert codigo == 0
    aba = load_workbook(next(saida.glob("*.xlsx"))).active
    cabecalhos = [c.value for c in aba[1]]
    coluna = cabecalhos.index("Papel do CNPJ") + 1

    # Os dois CT-e continuam na planilha, cada um com seus papeis.
    assert aba.max_row == 3
    papeis = {aba.cell(row=l, column=1).value: aba.cell(row=l, column=coluna).value
              for l in (2, 3)}
    assert papeis[CHAVE_PROC] == "Tomador, Destinatario"
    assert papeis[CHAVE_TOMA4] == "Tomador, Destinatario"


def test_cli_papel_explicito_volta_a_filtrar(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    # Emitente e a transportadora, nao o CNPJ_DEST: nenhum CT-e passa.
    codigo = executar(
        "--pasta", str(origem), "--saida", str(saida),
        "--cnpj", CNPJ_DEST, "--papel", "emit",
    )

    assert codigo == 0
    assert list(saida.glob("*.xlsx")) == []


def test_cli_planilha_tem_colunas_de_icms(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    executar("--pasta", str(origem), "--saida", str(saida))

    aba = load_workbook(next(saida.glob("*.xlsx"))).active
    cabecalhos = [c.value for c in aba[1]]
    grupo = cabecalhos.index("Grupo ICMS") + 1
    valores = {aba.cell(row=l, column=1).value: aba.cell(row=l, column=grupo).value
               for l in (2, 3)}

    assert valores[CHAVE_PROC] == "ICMS00"
    assert valores[CHAVE_TOMA4] == "ICMSSN"


# --------------------------------------------------- carga no banco (dublê)


def preparar_banco(monkeypatch, conexao):
    """Faz a CLI usar uma conexao dublê em vez de um PostgreSQL real."""
    from sieg_cte import cli

    monkeypatch.setattr(cli, "url_do_banco", lambda: "postgresql://dublê")
    monkeypatch.setattr(cli.banco, "conectar", lambda _: conexao)


def test_cli_carrega_no_banco_e_registra_arquivos(tmp_path: Path, monkeypatch):
    from test_banco import ConexaoFalsa

    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    conexao = ConexaoFalsa()
    preparar_banco(monkeypatch, conexao)
    origem = montar_pasta(tmp_path / "entrada")

    codigo = executar("--pasta", str(origem), "--banco", "--sem-planilha")

    assert codigo == 0
    assert len(conexao.comandos("INSERT INTO cte ")[0][2]) == 2
    assert conexao.comandos("INSERT INTO cte_evento")
    # Os 3 arquivos (2 CT-e + 1 evento) entram no controle incremental.
    assert len(conexao.comandos("INSERT INTO arquivo_processado")[0][2]) == 3


def test_cli_sem_planilha_nao_gera_arquivo(tmp_path: Path, monkeypatch):
    from test_banco import ConexaoFalsa

    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    preparar_banco(monkeypatch, ConexaoFalsa())
    origem = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    executar("--pasta", str(origem), "--banco", "--sem-planilha", "--saida", str(saida))

    assert not saida.exists() or list(saida.glob("*.xlsx")) == []


def test_cli_pula_arquivos_ja_processados(tmp_path: Path, monkeypatch):
    from test_banco import ConexaoFalsa

    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")

    # O banco ja conhece todos os arquivos, com tamanho e data atuais.
    conexao = ConexaoFalsa()
    conexao._cursor.resultado = [
        (str(c), c.stat().st_size, datetime.fromtimestamp(c.stat().st_mtime))
        for c in sorted(origem.glob("*.xml"))
    ]
    # Sem empresa cadastrada o filtro de escopo fica desligado, que e o que
    # estes testes querem: o assunto aqui e o controle incremental.
    conexao._cursor.resultados = {"FROM empresa": [], "cte_fora_escopo": []}
    preparar_banco(monkeypatch, conexao)

    codigo = executar("--pasta", str(origem), "--banco", "--sem-planilha")

    assert codigo == 0
    # Nada novo para gravar.
    assert conexao.comandos("INSERT INTO cte ") == []


def test_reprocessar_ignora_o_controle(tmp_path: Path, monkeypatch):
    from test_banco import ConexaoFalsa

    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")

    conexao = ConexaoFalsa()
    conexao._cursor.resultado = [
        (str(c), c.stat().st_size, datetime.fromtimestamp(c.stat().st_mtime))
        for c in sorted(origem.glob("*.xml"))
    ]
    # Sem empresa cadastrada o filtro de escopo fica desligado, que e o que
    # estes testes querem: o assunto aqui e o controle incremental.
    conexao._cursor.resultados = {"FROM empresa": [], "cte_fora_escopo": []}
    preparar_banco(monkeypatch, conexao)

    executar("--pasta", str(origem), "--banco", "--sem-planilha", "--reprocessar")

    assert len(conexao.comandos("INSERT INTO cte ")[0][2]) == 2


def test_arquivo_alterado_volta_a_ser_lido(tmp_path: Path, monkeypatch):
    from test_banco import ConexaoFalsa

    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    origem = montar_pasta(tmp_path / "entrada")

    # Tamanho registrado diferente do atual: o arquivo mudou desde a carga.
    conexao = ConexaoFalsa()
    conexao._cursor.resultado = [
        (str(c), 1, datetime.fromtimestamp(c.stat().st_mtime))
        for c in sorted(origem.glob("*.xml"))
    ]
    # Sem empresa cadastrada o filtro de escopo fica desligado, que e o que
    # estes testes querem: o assunto aqui e o controle incremental.
    conexao._cursor.resultados = {"FROM empresa": [], "cte_fora_escopo": []}
    preparar_banco(monkeypatch, conexao)

    executar("--pasta", str(origem), "--banco", "--sem-planilha")

    assert len(conexao.comandos("INSERT INTO cte ")[0][2]) == 2


# ------------------------------------------------- multiplas pastas de origem


def test_cli_le_duas_arvores_de_uma_vez(tmp_path: Path, monkeypatch):
    """O App SIEG grava o Cofre e a consulta por certificado em raizes diferentes."""
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    cofre = montar_pasta(tmp_path / "HUB SIEG" / "XML")
    certificado = tmp_path / "NFE SIEG" / "XML"
    certificado.mkdir(parents=True)
    # Um CT-e diferente, so na segunda arvore.
    (certificado / "outro.xml").write_bytes(
        (FIXTURES / "cte_proc.xml").read_text(encoding="utf-8")
        .replace(CHAVE_PROC, "35260812345678000199570010000012381123456783")
        .encode("utf-8")
    )
    saida = tmp_path / "saida"

    codigo = executar("--pasta", str(cofre), "--pasta", str(certificado), "--saida", str(saida))

    assert codigo == 0
    aba = load_workbook(next(saida.glob("*.xlsx"))).active
    chaves = {aba.cell(row=l, column=1).value for l in range(2, aba.max_row + 1)}
    assert chaves == {
        CHAVE_PROC, CHAVE_TOMA4, "35260812345678000199570010000012381123456783",
    }


def test_pasta_ausente_e_ignorada_quando_ha_outras(tmp_path: Path, monkeypatch):
    # A arvore da consulta por certificado so nasce no primeiro documento
    # capturado; ate la, sua ausencia nao pode derrubar a execucao agendada.
    monkeypatch.delenv("SIEG_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    existente = montar_pasta(tmp_path / "entrada")
    saida = tmp_path / "saida"

    codigo = executar(
        "--pasta", str(existente),
        "--pasta", str(tmp_path / "ainda-nao-existe"),
        "--saida", str(saida),
    )

    assert codigo == 0
    assert list(saida.glob("*.xlsx"))


def test_pasta_unica_ausente_continua_sendo_erro(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert executar("--pasta", str(tmp_path / "nao-existe")) == 2
