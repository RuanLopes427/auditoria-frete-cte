"""Carrega o cadastro de fornecedores do ERP no banco.

    .venv/Scripts/python.exe scripts/importar_fornecedores.py
    .venv/Scripts/python.exe scripts/importar_fornecedores.py --arquivo outro.xlsx

O arquivo padrao e `fornecedores.xlsx` na raiz do projeto. Ele tem os CNPJs dos
parceiros e por isso fica fora do repositorio, como o empresas.toml.

A carga e por upsert, entao rodar de novo depois de atualizar a planilha no ERP
apenas corrige o que mudou. Nao e preciso reprocessar CT-e nenhum: a
classificacao e calculada em consulta, e passa a refletir o cadastro novo na
hora.
"""

from __future__ import annotations

import argparse
import collections
import logging
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from dotenv import load_dotenv  # noqa: E402

from sieg_cte import banco  # noqa: E402
from sieg_cte.config import ConfigError, url_do_banco  # noqa: E402

PADRAO = RAIZ / "fornecedores.xlsx"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--arquivo",
        type=Path,
        default=PADRAO,
        help=f"planilha exportada do ERP (padrao: {PADRAO.name})",
    )
    parser.add_argument(
        "--simular",
        action="store_true",
        help="le e confere a planilha sem gravar no banco",
    )
    argumentos = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_dotenv(RAIZ / ".env")

    if not argumentos.arquivo.exists():
        print(f"ERRO: nao achei {argumentos.arquivo}.")
        print("Exporte o cadastro de fornecedores do ERP para esse caminho.")
        return 2

    fornecedores = banco.ler_fornecedores(argumentos.arquivo)
    if not fornecedores:
        print(f"ERRO: {argumentos.arquivo.name} nao trouxe nenhuma linha valida.")
        return 1

    por_tipo = collections.Counter(f.tipo for f in fornecedores)
    print(f"{argumentos.arquivo.name}: {len(fornecedores)} fornecedor(es)")
    for tipo, quantos in sorted(por_tipo.items()):
        print(f"  {tipo}  {quantos:5d}")

    cpfs = sum(1 for f in fornecedores if len(f.documento) == 11)
    if cpfs:
        print(f"  ({cpfs} com CPF em vez de CNPJ)")

    if argumentos.simular:
        print("\n--simular: nada foi gravado.")
        return 0

    try:
        url = url_do_banco()
    except ConfigError as erro:
        print(f"ERRO: {erro}")
        return 2

    try:
        with banco.conectar(url) as conexao:
            gravados = banco.sincronizar_fornecedores(conexao, fornecedores)
    except banco.BancoError as erro:
        print(f"ERRO: {erro}")
        return 1

    print(f"\n{gravados} fornecedor(es) no banco.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
