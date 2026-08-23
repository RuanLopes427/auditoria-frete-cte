"""Copia o banco local para um PostgreSQL na nuvem, e confere se chegou inteiro.

Serve para duas coisas:

    --somente-backup   gera o .sql e para. E o backup que a camada gratuita da
                       nuvem geralmente NAO garante.
    (sem argumento)    gera o .sql e restaura no destino, conferindo as contagens
                       tabela por tabela antes de dar por feito.

Le as duas conexoes do .env, e nao da linha de comando, para que a senha da nuvem
nao fique no historico do terminal:

    DATABASE_URL        = de onde copiar   (o banco local)
    DATABASE_URL_NUVEM  = para onde copiar (o Supabase)

O dump sai com --no-owner --no-privileges de proposito: os papeis `sieg_app` e
`sieg_leitura` existem so na maquina local, e um dump que os referencia falha na
restauracao. Na nuvem, o papel de leitura para o Power BI e criado a parte.

Uso:
    .venv/Scripts/python.exe scripts/migrar_nuvem.py --somente-backup
    .venv/Scripts/python.exe scripts/migrar_nuvem.py
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

DESTINO_BACKUP = RAIZ / "backup"

# Onde o instalador do PostgreSQL 18 no Windows deixa as ferramentas de linha de
# comando. Se nao estiver aqui, procuramos no PATH.
BIN_PADRAO = Path(r"C:\Program Files\PostgreSQL\18\bin")

TABELAS = ("empresa", "cte", "cte_componente", "cte_evento", "arquivo_processado")


def mascarar(url: str) -> str:
    """Mostra o destino sem a senha - o suficiente para conferir, nada mais."""
    partes = urlsplit(url)
    usuario = (partes.username or "?") + ":***"
    return f"{partes.scheme}://{usuario}@{partes.hostname}:{partes.port or 5432}{partes.path}"


def ferramenta(nome: str) -> str:
    candidato = BIN_PADRAO / f"{nome}.exe"
    return str(candidato) if candidato.exists() else nome


def contar(url: str) -> dict[str, int]:
    """Contagem de cada tabela. Tabela ausente conta como -1."""
    contagens: dict[str, int] = {}
    with psycopg.connect(url) as conexao, conexao.cursor() as cursor:
        for tabela in TABELAS:
            try:
                cursor.execute(f"SELECT count(*) FROM {tabela}")  # noqa: S608 - lista fechada
                contagens[tabela] = cursor.fetchone()[0]
            except psycopg.Error:
                conexao.rollback()
                contagens[tabela] = -1
    return contagens


def gerar_dump(origem: str) -> Path:
    DESTINO_BACKUP.mkdir(parents=True, exist_ok=True)
    arquivo = DESTINO_BACKUP / f"sieg-{datetime.now():%Y-%m-%d-%H%M}.sql"

    comando = [
        ferramenta("pg_dump"),
        "--schema=public",
        "--no-owner",
        "--no-privileges",
        # Repetivel: derruba o que existe antes de recriar. Sem isso, a segunda
        # restauracao morre em chave duplicada no meio do COPY.
        "--clean",
        "--if-exists",
        "--file",
        str(arquivo),
        origem,
    ]

    print(f"Gerando dump em {arquivo.name} ...")
    resultado = subprocess.run(comando, capture_output=True, text=True)
    if resultado.returncode != 0:
        print(resultado.stderr.strip()[:1000])
        raise SystemExit(f"pg_dump falhou (codigo {resultado.returncode}).")

    tamanho = arquivo.stat().st_size
    print(f"  {tamanho / 1024 / 1024:.1f} MB")
    return arquivo


def adaptar_para_nuvem(arquivo: Path) -> Path:
    """Escreve uma versao do dump que um Postgres gerenciado aceita.

    Duas coisas atravessam o caminho, e ambas abortariam a restauracao inteira,
    porque o psql roda com ON_ERROR_STOP:

    - **statements de schema.** ``CREATE SCHEMA public`` falha porque o schema ja
      existe no destino; ``COMMENT ON SCHEMA`` falha porque la ele nao pertence
      ao nosso usuario; e ``DROP SCHEMA public``, que o ``--clean`` emite,
      levaria embora o que a propria plataforma mantem dentro dele.
    - ``\\restrict`` / ``\\unrestrict``: meta-comandos que o psql 18 passou a
      emitir. O psql local entende, mas tirar deixa o arquivo restauravel por
      qualquer cliente - inclusive pela interface web do Supabase.

    Os DROP de tabela do ``--clean`` ficam: sao eles que tornam a migracao
    repetivel. O dump original nao e alterado - ele e o backup.
    """
    descartar = (
        "CREATE SCHEMA public;",
        "DROP SCHEMA IF EXISTS public;",
        "DROP SCHEMA public;",
        "COMMENT ON SCHEMA public",
        "ALTER SCHEMA public",
        "\\restrict",
        "\\unrestrict",
    )

    destino = arquivo.with_name(f"{arquivo.stem}-nuvem.sql")
    removidas = 0
    with arquivo.open(encoding="utf-8") as entrada, destino.open("w", encoding="utf-8") as saida:
        for linha in entrada:
            if linha.startswith(descartar):
                removidas += 1
                saida.write(f"-- (removido para a nuvem) {linha}")
                continue
            saida.write(linha)

    print(f"  adaptado para a nuvem: {removidas} linha(s) neutralizada(s) -> {destino.name}")
    return destino


def restaurar(destino: str, arquivo: Path) -> None:
    comando = [
        ferramenta("psql"),
        "--quiet",
        # Sem isso, um erro no meio passa batido e o banco fica pela metade.
        "--set=ON_ERROR_STOP=1",
        "--file",
        str(arquivo),
        destino,
    ]

    print(f"Restaurando em {mascarar(destino)} ...")
    resultado = subprocess.run(comando, capture_output=True, text=True)

    # O psql escreve avisos benignos no stderr (extensao ja existe, por exemplo);
    # o que decide e o codigo de saida.
    if resultado.stderr.strip():
        for linha in resultado.stderr.strip().splitlines()[:15]:
            print(f"  {linha}")

    if resultado.returncode != 0:
        raise SystemExit(f"psql falhou (codigo {resultado.returncode}).")


def conferir(origem: str, destino: str) -> bool:
    print()
    print("Conferindo tabela por tabela:")
    print(f"  {'tabela':22} {'local':>10} {'nuvem':>10}")

    de_ca, de_la = contar(origem), contar(destino)
    tudo_certo = True

    for tabela in TABELAS:
        aqui, la = de_ca[tabela], de_la[tabela]
        if la == -1:
            marca, tudo_certo = "  <== NAO EXISTE na nuvem", False
        elif la < aqui:
            marca, tudo_certo = f"  <== FALTAM {aqui - la}", False
        elif la > aqui:
            marca = "  (nuvem tem mais)"
        else:
            marca = "  ok"
        print(f"  {tabela:22} {aqui:10} {la if la >= 0 else '-':>10}{marca}")

    return tudo_certo


def conferir_view(destino: str) -> None:
    with psycopg.connect(destino) as conexao, conexao.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM vw_cte")
        print(f"  {'vw_cte':22} {'':10} {cursor.fetchone()[0]:10}  (a view do Power BI)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Copia o banco local para a nuvem.")
    parser.add_argument(
        "--somente-backup",
        action="store_true",
        help="gera o .sql e para, sem tocar em nenhum destino",
    )
    parser.add_argument(
        "--forcar",
        action="store_true",
        help="restaura mesmo que o destino ja tenha dados",
    )
    argumentos = parser.parse_args()

    load_dotenv(RAIZ / ".env")
    origem = os.getenv("DATABASE_URL", "").strip()
    destino = os.getenv("DATABASE_URL_NUVEM", "").strip()

    if not origem:
        print("ERRO: DATABASE_URL nao esta no .env.")
        return 2

    print("=" * 72)
    print("MIGRACAO PARA A NUVEM")
    print("=" * 72)
    print(f"  origem : {mascarar(origem)}")

    if argumentos.somente_backup:
        arquivo = gerar_dump(origem)
        print()
        print(f"Backup pronto: {arquivo}")
        print("Guarde uma copia fora desta maquina - e o ponto do backup.")
        return 0

    if not destino:
        print()
        print("ERRO: DATABASE_URL_NUVEM nao esta no .env.")
        print("Acrescente a linha com a string de conexao do Supabase, por exemplo:")
        print("  DATABASE_URL_NUVEM=postgresql://postgres.xxxx:SENHA@host:5432/postgres")
        return 2

    if origem == destino:
        # Situacao real depois que a producao passou para a nuvem: as duas
        # variaveis apontam para o mesmo lugar. Sem esta trava, --forcar
        # dumparia a nuvem e restauraria por cima dela mesma, apagando o banco
        # com o dump dele proprio - e qualquer falha no meio deixaria o unico
        # banco de producao pela metade.
        print()
        print("ERRO: origem e destino sao o mesmo banco.")
        print("A producao ja esta na nuvem, entao nao ha o que migrar.")
        print("Para tirar um backup, use --somente-backup.")
        return 2

    print(f"  destino: {mascarar(destino)}")
    print()

    # Nao sobrescrever dado alheio sem pedir: o destino pode ser o banco errado.
    try:
        ja_na_nuvem = contar(destino)
    except psycopg.Error as erro:
        print(f"ERRO ao conectar no destino: {erro}")
        print()
        print("Duas causas comuns no Supabase:")
        print("  - rede IPv4: use o endpoint do POOLER, nao o de conexao direta;")
        print("  - senha: a do banco e a que voce definiu ao criar o projeto.")
        return 1

    povoado = ja_na_nuvem.get("cte", 0)
    if povoado > 0 and not argumentos.forcar:
        print(f"O destino ja tem {povoado} CT-e. Nada foi alterado.")
        print("Se e mesmo para sobrescrever, rode de novo com --forcar.")
        return 1

    arquivo = gerar_dump(origem)
    restaurar(destino, adaptar_para_nuvem(arquivo))

    tudo_certo = conferir(origem, destino)
    try:
        conferir_view(destino)
    except psycopg.Error as erro:
        print(f"  vw_cte: nao consegui consultar ({erro})")
        tudo_certo = False

    print()
    if not tudo_certo:
        print("A copia NAO fechou. O banco local segue intacto - nada foi perdido.")
        print(f"O dump esta em {arquivo}; da para restaurar de novo depois de ajustar.")
        return 1

    print("Copia conferida: as contagens batem.")
    print()
    print("Proximos passos, na ordem:")
    print("  1. Criar o papel de leitura na nuvem para o Power BI (ver README).")
    print("  2. No .env, apontar DATABASE_URL para a nuvem - guarde a linha antiga")
    print("     comentada, para poder voltar atras.")
    print("  3. Rodar: .venv/Scripts/python.exe scripts/situacao.py")
    print("  4. Reapontar o Power BI, agora COM 'usar conexao criptografada'.")
    print()
    print("O banco local nao e apagado: ele fica como rede de seguranca.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
