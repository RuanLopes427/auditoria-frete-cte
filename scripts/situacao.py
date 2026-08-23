"""Diagnostico do pipeline: um comando, uma tela, sem escrever SQL.

Existe para os dias de avaliacao da API. Responde tres perguntas:

  1. esta chegando CT-e todo dia util?
  2. a ultima execucao rodou, e quando?
  3. algum alarme no log?

E somente leitura: nao toca no banco nem na API.

Uso:
    .venv/Scripts/python.exe scripts/situacao.py
    .venv/Scripts/python.exe scripts/situacao.py --dias 30
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from sieg_cte.auth import CAMINHO_TOKENS, _ler_cache  # noqa: E402
from sieg_cte.config import ConfigError, url_do_banco  # noqa: E402

DIAS_PADRAO = 14
PADRAO_ALARME = re.compile(r"ALARME|ERROR|ERRO:", re.IGNORECASE)


def _linha(rotulo: str, valor: object) -> None:
    print(f"  {rotulo:<26} {valor}")


def _reais(valor: object) -> str:
    return f"R$ {float(valor or 0):,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")


def cabecalho(texto: str) -> None:
    print()
    print(texto)
    print("-" * 72)


# ------------------------------------------------------------------- cobertura


def cobertura(conexao, dias: int) -> None:
    cabecalho(f"CT-e por dia de emissao (ultimos {dias} dias)")

    inicio = date.today() - timedelta(days=dias - 1)
    with conexao.cursor() as cursor:
        cursor.execute(
            """
            SELECT data_emissao::date, count(*), count(*) FILTER (WHERE cancelado)
              FROM cte
             WHERE data_emissao >= %s
             GROUP BY 1
            """,
            (inicio,),
        )
        por_dia = {dia: (total, cancelados) for dia, total, cancelados in cursor}

    vazios_uteis = []
    for n in range(dias):
        dia = inicio + timedelta(days=n)
        total, cancelados = por_dia.get(dia, (0, 0))
        fim_de_semana = dia.weekday() >= 5
        marca = "  (fim de semana)" if fim_de_semana else ""

        if total == 0 and not fim_de_semana:
            vazios_uteis.append(dia)
            marca = "  <== VAZIO em dia util"

        barra = "#" * min(60, total // 40)
        extra = f" ({cancelados} cancelado(s))" if cancelados else ""
        print(f"  {dia}  {total:6}{extra:<20} {barra}{marca}")

    if vazios_uteis:
        print()
        print(f"  ATENCAO: {len(vazios_uteis)} dia(s) util(eis) sem nenhum CT-e.")
        print("  Dia recente pode ser normal - o documento leva um tempo para chegar ao")
        print("  cofre. Dia antigo vazio e sinal de falha: reconstrua com")
        print(f"  --de {vazios_uteis[0]} --ate {vazios_uteis[-1]}")


# --------------------------------------------------------------------- totais


def totais(conexao) -> None:
    cabecalho("Totais no banco")

    with conexao.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*), count(*) FILTER (WHERE cancelado),
                   min(data_emissao)::date, max(data_emissao)::date,
                   coalesce(sum(valor_total_prestacao), 0)
              FROM cte
            """
        )
        total, cancelados, primeiro, ultimo, valor = cursor.fetchone()

        cursor.execute("SELECT count(*) FROM cte_componente")
        (componentes,) = cursor.fetchone()
        cursor.execute("SELECT count(*) FROM cte_evento")
        (eventos,) = cursor.fetchone()
        cursor.execute(
            "SELECT count(DISTINCT e.cnpj) FROM cte c JOIN empresa e ON e.cnpj = c.tomador_cnpj"
        )
        (filiais,) = cursor.fetchone()
        cursor.execute("SELECT count(*) FROM empresa")
        (empresas,) = cursor.fetchone()

    _linha("CT-e", f"{total} ({cancelados} cancelado(s))")
    _linha("Periodo coberto", f"{primeiro} a {ultimo}" if primeiro else "vazio")
    _linha("Valor do frete", f"R$ {valor:,.2f}".replace(",", "@").replace(".", ",").replace("@", "."))
    _linha("Componentes de frete", componentes)
    _linha("Eventos", eventos)
    _linha("Filiais com CT-e", f"{filiais} de {empresas} cadastradas")


def por_filial(conexao) -> None:
    cabecalho("Por filial (como tomadora)")

    with conexao.cursor() as cursor:
        cursor.execute(
            """
            SELECT e.codigo, e.apelido, e.uf, count(c.chave), max(c.data_emissao)::date
              FROM empresa e
              LEFT JOIN cte c ON c.tomador_cnpj = e.cnpj
             GROUP BY e.codigo, e.apelido, e.uf
             ORDER BY count(c.chave) DESC
            """
        )
        linhas = cursor.fetchall()

    print(f"  {'codigo':8} {'filial':16} {'uf':4} {'CT-e':>7}  ultimo")
    for codigo, apelido, uf, total, ultimo in linhas:
        alerta = "  <== nenhum CT-e" if not total else ""
        print(f"  {codigo:8} {(apelido or '')[:16]:16} {uf or '':4} {total:7}  {ultimo or '-'}{alerta}")


# ------------------------------------------------------------------- execucao


def fora_da_view(conexao, quantos: int = 8) -> None:
    """CT-e que estao no banco mas o Power BI nao mostra, e por causa de quem.

    A view so alcanca documento em que algum CNPJ cadastrado aparece, entao a
    distancia entre `cte` e `vw_cte` e o medidor de CNPJ nao cadastrado. Foi assim
    que duas filiais do grupo apareceram em 19/08/2026: os 1272 CT-e estavam no
    banco, intactos, e invisiveis no relatorio.

    CNPJ que compartilha a raiz de uma filial cadastrada e marcado - e quase
    sempre estabelecimento do mesmo grupo que ninguem avisou.
    """
    cabecalho("CT-e fora da view do Power BI")

    with conexao.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM cte")
        (total,) = cursor.fetchone()
        cursor.execute("SELECT count(*) FROM vw_cte")
        (na_view,) = cursor.fetchone()

        _linha("No banco", total)
        _linha("Na view", na_view)
        _linha("Fora", f"{total - na_view} ({(total - na_view) / total * 100:.1f}%)" if total else 0)

        if total == na_view:
            return

        cursor.execute("SELECT DISTINCT left(cnpj, 8) FROM empresa")
        raizes = {raiz for (raiz,) in cursor}

        cursor.execute(
            """
            SELECT c.tomador_cnpj, max(c.tomador_nome), count(*)
              FROM cte c
             WHERE NOT EXISTS (
                     SELECT 1 FROM empresa e
                      WHERE e.cnpj IN (c.tomador_cnpj, c.destinatario_cnpj,
                                       c.remetente_cnpj, c.emitente_cnpj))
             GROUP BY 1 ORDER BY 3 DESC LIMIT %s
            """,
            (quantos,),
        )
        linhas = cursor.fetchall()

    print()
    print(f"  {'CNPJ do tomador':17} {'nome':32} {'CT-e':>6}")
    do_grupo = []
    for cnpj, nome, quantidade in linhas:
        marca = ""
        if cnpj and cnpj[:8] in raizes:
            marca = "  <== raiz do grupo"
            do_grupo.append(cnpj)
        print(f"  {cnpj or '(sem)':17} {(nome or '')[:32]:32} {quantidade:6}{marca}")

    if do_grupo:
        print()
        print("  ATENCAO: CNPJ com a raiz do grupo fora do empresas.toml.")
        print("  Provavelmente e estabelecimento novo. Acrescente ao empresas.toml e rode")
        print("  '-m sieg_cte --criar-schema' - nenhum documento precisa ser rebaixado.")


def ultima_carga(conexao) -> None:
    cabecalho("Ultima carga")

    with conexao.cursor() as cursor:
        cursor.execute("SELECT max(processado_em), count(*) FROM arquivo_processado")
        quando, arquivos = cursor.fetchone()

    if quando is None:
        _linha("Nunca carregou", "-")
        return

    idade = datetime.now(quando.tzinfo) - quando
    horas = idade.total_seconds() / 3600
    _linha("Quando", quando.strftime("%d/%m/%Y %H:%M"))
    _linha("Ha", f"{horas:.1f} h")
    _linha("Arquivos processados", arquivos)

    if horas > 24:
        print()
        print("  ATENCAO: mais de 24h sem carregar nada novo. Confira a tarefa agendada:")
        print("    Get-ScheduledTaskInfo -TaskName 'SIEG - Extracao de CT-e'")


def token() -> None:
    cabecalho("Credencial da API")

    guardado = _ler_cache(RAIZ / CAMINHO_TOKENS)
    if guardado is None:
        _linha("JWT em cache", "nenhum (sera emitido na proxima execucao)")
        return

    restante = guardado.restante()
    if restante.total_seconds() <= 0:
        _linha("JWT em cache", "vencido (sera reemitido)")
    else:
        _linha("JWT valido por", f"{restante.total_seconds() / 3600:.1f} h")


def alarmes(quantos: int = 12) -> None:
    cabecalho("Alarmes e erros no log do mes")

    logs = sorted((RAIZ / "logs").glob("extracao-*.log"))
    if not logs:
        _linha("Nenhum log ainda", "-")
        return

    atual = logs[-1]
    linhas = [
        linha.rstrip()
        for linha in atual.read_text(encoding="utf-8", errors="replace").splitlines()
        if PADRAO_ALARME.search(linha)
    ]

    _linha("Arquivo", atual.name)
    if not linhas:
        _linha("Alarmes", "nenhum")
        return

    _linha("Alarmes", f"{len(linhas)} (mostrando os {min(quantos, len(linhas))} ultimos)")
    print()
    for linha in linhas[-quantos:]:
        print(f"    {linha[:160]}")


# ------------------------------------------------------------------ auditoria


def _existe(conexao, objeto: str) -> bool:
    with conexao.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{objeto}",))
        return bool(cursor.fetchone()[0])


def auditoria(conexao) -> None:
    """A tela da auditoria: o que o frete de entrada revelou."""
    if not _existe(conexao, "vw_frete_entrada"):
        return

    with conexao.cursor() as cursor:
        cursor.execute(
            """SELECT operacao, fornecedor_tipo, count(*), coalesce(sum(valor_total_prestacao), 0)
               FROM vw_frete_entrada GROUP BY 1, 2 ORDER BY 3 DESC"""
        )
        linhas = cursor.fetchall()

    cabecalho("Frete de entrada por operacao")
    if not linhas:
        print("  (nenhum CT-e de entrada no banco)")
        return

    print(f"  {'operacao':22} {'fornecedor':16} {'CT-e':>6}  {'frete':>15}")
    for operacao, tipo, quantos, valor in linhas:
        print(f"  {operacao:22} {tipo:16} {quantos:6d}  {_reais(valor):>15}")

    with conexao.cursor() as cursor:
        cursor.execute(
            """SELECT divergencia, count(*), coalesce(sum(valor_total_prestacao), 0)
               FROM vw_frete_entrada WHERE divergencia IS NOT NULL
               GROUP BY 1 ORDER BY 3 DESC"""
        )
        divergencias = cursor.fetchall()

    cabecalho("Divergencias")
    if not divergencias:
        print("  Nenhuma: todo frete de entrada bate com o combinado no cadastro.")
    else:
        for nome, quantos, valor in divergencias:
            print(f"  {nome:34} {quantos:5d}  {_reais(valor):>15}")

    # O alvo do projeto merece lista nominal, e nao so um total.
    with conexao.cursor() as cursor:
        cursor.execute(
            """SELECT fornecedor_cnpj, max(fornecedor_nome), count(*),
                      coalesce(sum(valor_total_prestacao), 0)
               FROM vw_frete_entrada
               WHERE divergencia = 'CIF cobrado indevidamente'
               GROUP BY 1 ORDER BY 4 DESC LIMIT 15"""
        )
        cobrados = cursor.fetchall()

    if cobrados:
        cabecalho("CIF cobrado indevidamente - por fornecedor")
        print("  Combinou CIF, com o frete por conta dele, e mesmo assim emitiu o")
        print("  CT-e cobrando de nos. E o que este projeto existe para achar.")
        print()
        for cnpj, nome, quantos, valor in cobrados:
            print(f"  {cnpj:16} {quantos:4d} CT-e  {_reais(valor):>14}  {(nome or '')[:28]}")


def remetentes_sem_cadastro(conexao, quantos: int = 15) -> None:
    """Quem manda mercadoria para o grupo e nao esta no cadastro do ERP.

    Sem cadastro nao da para saber se o frete era CIF ou FOB, entao esses CT-e
    ficam fora da auditoria. A lista mostra onde cadastrar rende mais.
    """
    if not _existe(conexao, "vw_frete_entrada"):
        return

    with conexao.cursor() as cursor:
        cursor.execute(
            # Agrupa so por CNPJ: o nome varia entre CT-e porque cada
            # transportadora grafa a razao social de um jeito, e agrupar pelos
            # dois repetiria o mesmo fornecedor em varias linhas.
            """SELECT fornecedor_cnpj, max(fornecedor_nome), count(*),
                      coalesce(sum(valor_total_prestacao), 0)
               FROM vw_frete_entrada
               WHERE divergencia = 'Remetente fora do cadastro'
               GROUP BY 1 ORDER BY 4 DESC"""
        )
        linhas = cursor.fetchall()

    if not linhas:
        return

    cabecalho("Remetentes fora do cadastro de fornecedores")
    total = sum(v for *_, v in linhas)
    ctes = sum(n for *_, n, _ in linhas)
    print(f"  {len(linhas)} CNPJ(s), {ctes} CT-e, {_reais(total)} de frete.")
    print("  Cadastre no ERP e reimporte para que entrem na auditoria.")
    print()
    for cnpj, nome, quantidade, valor in linhas[:quantos]:
        print(f"  {cnpj:16} {quantidade:4d} CT-e  {_reais(valor):>14}  {(nome or '')[:28]}")
    if len(linhas) > quantos:
        print(f"  ... e mais {len(linhas) - quantos}.")


def fora_do_escopo(conexao) -> None:
    """O que o filtro recusou - e, entre isso, o que talvez nao devesse."""
    if not _existe(conexao, "cte_fora_escopo"):
        return

    with conexao.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM cte_fora_escopo")
        (total,) = cursor.fetchone()
        if not total:
            return
        # O caso que nao pode passar batido: estabelecimento do grupo deixado de
        # fora por nao estar no empresas.toml.
        cursor.execute(
            """SELECT destinatario_cnpj, count(*) FROM cte_fora_escopo
               WHERE left(destinatario_cnpj, 8) IN (SELECT DISTINCT left(cnpj, 8) FROM empresa)
               GROUP BY 1 ORDER BY 2 DESC"""
        )
        parecidos = cursor.fetchall()

    cabecalho("Fora do escopo (o grupo nao e destinatario)")
    _linha("CT-e recusados", total)
    if parecidos:
        print()
        print("  CNPJ com a raiz do grupo entre os recusados:")
        for cnpj, quantos in parecidos:
            print(f"    {cnpj}  {quantos} CT-e")
        print("  Se algum for filial nossa, cadastre no empresas.toml e recolete.")


# ---------------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description="Situacao do pipeline de CT-e.")
    parser.add_argument("--dias", type=int, default=DIAS_PADRAO, help="dias de cobertura a listar")
    argumentos = parser.parse_args()

    print("=" * 72)
    print(f"SITUACAO DO PIPELINE  -  {datetime.now():%d/%m/%Y %H:%M}")
    print("=" * 72)

    try:
        url = url_do_banco()
    except ConfigError as erro:
        print(f"ERRO: {erro}")
        return 2

    try:
        with psycopg.connect(url) as conexao:
            totais(conexao)
            cobertura(conexao, argumentos.dias)
            por_filial(conexao)
            auditoria(conexao)
            remetentes_sem_cadastro(conexao)
            fora_do_escopo(conexao)
            fora_da_view(conexao)
            ultima_carga(conexao)
    except psycopg.Error as erro:
        print(f"ERRO ao falar com o banco: {erro}")
        return 1

    token()
    alarmes()

    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
