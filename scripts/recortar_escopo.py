"""Apaga do banco os CT-e fora do escopo da auditoria.

    .venv/Scripts/python.exe scripts/recortar_escopo.py             # so mostra
    .venv/Scripts/python.exe scripts/recortar_escopo.py --confirmar # apaga

O projeto audita frete de fornecedor, entao so interessa o CT-e em que uma
empresa do grupo e **destinataria**. O resto foi coletado porque o Cofre entrega
tudo de uma vez, e ocupa espaco sem servir a pergunta.

APAGAR E IRREVERSIVEL. Recoletar do Cofre custa horas - a API entrega 50
documentos por requisicao e aceita 2 por minuto - e so funciona enquanto o
periodo ainda estiver la. Tire o backup antes:

    .venv/Scripts/python.exe scripts/migrar_nuvem.py --somente-backup

O que sai daqui nao some sem registro: a chave vai para `cte_fora_escopo`, que e
o que permite conferir depois e o que denuncia filial do grupo nao cadastrada.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from dotenv import load_dotenv  # noqa: E402

from sieg_cte import banco  # noqa: E402
from sieg_cte.config import ConfigError, url_do_banco  # noqa: E402

# Os CT-e fora do escopo, sempre pelo mesmo criterio: o destinatario nao e uma
# empresa cadastrada. Comparacao por CNPJ inteiro, nunca por raiz - a raiz
# 10203040 tambem esta no cadastro de fornecedores, via a COMERCIAL IRMA, que
# hoje e filial cadastrada mas ainda aparece la como CLI.
FORA = """
    SELECT chave, data_emissao, destinatario_cnpj
    FROM cte
    WHERE destinatario_cnpj IS NULL
       OR destinatario_cnpj NOT IN (SELECT cnpj FROM empresa)
"""


def contar(cursor) -> tuple[int, int, int, int]:
    """(total, fora do escopo, eventos que ficariam orfaos, componentes)."""
    cursor.execute("SELECT count(*) FROM cte")
    total = cursor.fetchone()[0]

    cursor.execute(f"SELECT count(*) FROM ({FORA}) f")
    fora = cursor.fetchone()[0]

    # cte_evento nao tem chave estrangeira para cte: o DELETE em cte nao leva os
    # eventos junto, e eles ficariam apontando para chave nenhuma.
    cursor.execute(
        f"SELECT count(*) FROM cte_evento e WHERE e.chave IN (SELECT chave FROM ({FORA}) f)"
    )
    eventos = cursor.fetchone()[0]

    # cte_componente tem ON DELETE CASCADE, entao sai sozinha - conta so para o
    # relatorio nao esconder o tamanho do que esta sendo apagado.
    cursor.execute(
        f"SELECT count(*) FROM cte_componente k WHERE k.chave IN (SELECT chave FROM ({FORA}) f)"
    )
    return total, fora, eventos, cursor.fetchone()[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--confirmar",
        action="store_true",
        help="apaga de verdade; sem esta opcao o script so mostra o que sairia",
    )
    parser.add_argument(
        "--sem-vacuum",
        action="store_true",
        help="nao roda VACUUM FULL depois (ele bloqueia a tabela enquanto roda)",
    )
    argumentos = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_dotenv(RAIZ / ".env")

    try:
        url = url_do_banco()
    except ConfigError as erro:
        print(f"ERRO: {erro}")
        return 2

    with banco.conectar(url) as conexao, conexao.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM empresa")
        if not cursor.fetchone()[0]:
            print("ERRO: nenhuma empresa cadastrada.")
            print("Sem a lista do grupo, TODO CT-e seria considerado fora do escopo.")
            print("Rode antes: python -m sieg_cte --criar-schema")
            return 2

        total, fora, eventos, componentes = contar(cursor)
        fica = total - fora

        print("=" * 68)
        print("RECORTE DO ESCOPO - so fica CT-e em que o grupo e destinatario")
        print("=" * 68)
        print(f"  CT-e no banco        : {total:7d}")
        print(f"  fora do escopo       : {fora:7d}  ({fora / total * 100:.1f}%)" if total else "")
        print(f"  eventos que sairiam  : {eventos:7d}")
        print(f"  parcelas que sairiam : {componentes:7d}  (por cascata)")
        print(f"  CT-e que FICAM       : {fica:7d}")

        # Um estabelecimento do grupo ainda nao cadastrado seria apagado aqui - e
        # so a raiz denuncia isso antes, nao depois.
        cursor.execute(
            f"""SELECT destinatario_cnpj, count(*) FROM ({FORA}) f
                WHERE left(destinatario_cnpj, 8) IN (SELECT DISTINCT left(cnpj, 8) FROM empresa)
                GROUP BY 1 ORDER BY 2 DESC"""
        )
        parecidos = cursor.fetchall()
        if parecidos:
            print()
            print("  ATENCAO: CNPJ com a raiz do grupo entre os que sairiam:")
            for cnpj, quantos in parecidos:
                print(f"    {cnpj}  {quantos} CT-e")
            print("    Se for filial nossa, cadastre no empresas.toml ANTES de confirmar.")

        if not argumentos.confirmar:
            print()
            print("Nada foi apagado. Para apagar de verdade:")
            print("  1) .venv/Scripts/python.exe scripts/migrar_nuvem.py --somente-backup")
            print("  2) .venv/Scripts/python.exe scripts/recortar_escopo.py --confirmar")
            return 0

        if not fora:
            print("\nNada a apagar.")
            return 0

        print()
        print("Apagando...")
        try:
            cursor.execute(
                f"INSERT INTO cte_fora_escopo (chave, data_emissao, destinatario_cnpj) "
                f"SELECT chave, data_emissao, destinatario_cnpj FROM ({FORA}) f "
                f"ON CONFLICT (chave) DO NOTHING"
            )
            guardadas = cursor.rowcount
            cursor.execute(
                f"DELETE FROM cte_evento WHERE chave IN (SELECT chave FROM ({FORA}) f)"
            )
            evt = cursor.rowcount
            cursor.execute(f"DELETE FROM cte WHERE chave IN (SELECT chave FROM ({FORA}) f)")
            ct = cursor.rowcount
            conexao.commit()
        except Exception as erro:  # noqa: BLE001 - qualquer falha aqui desfaz tudo
            conexao.rollback()
            print(f"ERRO: {erro}")
            print("Nada foi apagado (rollback).")
            return 1

        print(f"  chaves guardadas em cte_fora_escopo: {guardadas}")
        print(f"  eventos apagados                   : {evt}")
        print(f"  CT-e apagados                      : {ct}")

    if not argumentos.sem_vacuum:
        # Fora da transacao: VACUUM FULL nao roda dentro de uma.
        print("\nRecuperando espaco (VACUUM FULL)...")
        with banco.conectar(url) as conexao:
            conexao.autocommit = True
            with conexao.cursor() as cursor:
                for tabela in ("cte", "cte_componente", "cte_evento"):
                    cursor.execute(f"VACUUM FULL {tabela}")
                cursor.execute("SELECT pg_size_pretty(pg_database_size(current_database()))")
                print(f"  banco agora: {cursor.fetchone()[0]}")

    print("\nPronto. Confira com: .venv/Scripts/python.exe scripts/situacao.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
