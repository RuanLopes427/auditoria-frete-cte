"""Sonda a API Engine do SIEG.

Contrato confirmado contra o servidor em 18/08/2026 (ver docs/API.md):

    POST /api/v1/create-jwt      X-Client-Id + X-Secret-Key   -> {"Token": "..."}
    POST /api/v1/contar-xmls     Bearer <JWT> + X-Api-Key      -> envelope com Data
    POST /api/v1/baixar-xmls     Bearer <JWT> + X-Api-Key      -> ver passo 3

O fluxo OAuth de navegador NAO e necessario: a chave do painel serve como o
segundo nivel de autenticacao.

O que resta sondar e o **formato do download**. A documentacao diz "ZIP
(Base64)"; o servidor devolveu bytes comecando em ``PK\\x03\\x04``, o que sugere
ZIP cru, sem Base64. Este script olha os bytes em vez de adivinhar.

Nada de credencial e impresso: valores sensiveis saem mascarados.

Uso:
    .venv/Scripts/python.exe scripts/probe_engine.py --cnpj 10203040000555 \
        --de 2026-07-01 --ate 2026-07-31
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sieg_cte.auth import AuthError, cabecalhos, claims_do_jwt, obter_jwt  # noqa: E402
from sieg_cte.config import ConfigError, CredenciaisEngine, credenciais_engine  # noqa: E402

# Limite documentado: 2 requisicoes por minuto. 31 s da a folga de um segundo.
INTERVALO = 31.0

TIPO_XML_CTE = 2
ASSINATURA_ZIP = b"PK\x03\x04"

_ultima_requisicao = 0.0


# ---------------------------------------------------------------------- saida


def mascarar(valor: str) -> str:
    if not valor:
        return "(vazio)"
    if len(valor) <= 12:
        return f"*** ({len(valor)} chars)"
    return f"{valor[:4]}...{valor[-4:]} ({len(valor)} chars)"


def resumir(dados: object) -> str:
    if isinstance(dados, list):
        return f"lista com {len(dados)} item(ns)"
    if isinstance(dados, str):
        return f"string de {len(dados)} char(s): {dados[:120]!r}"
    return f"{type(dados).__name__}: {json.dumps(dados, ensure_ascii=False)[:400]}"


# ------------------------------------------------------------------------ HTTP


def requisitar(url: str, *, headers: dict[str, str], corpo: dict[str, Any]) -> requests.Response:
    """POST com o espacamento minimo entre chamadas ja aplicado."""
    global _ultima_requisicao

    espera = INTERVALO - (time.monotonic() - _ultima_requisicao)
    if _ultima_requisicao and espera > 0:
        print(f"    (aguardando {espera:.0f}s - limite de 2 req/min)")
        time.sleep(espera)
    _ultima_requisicao = time.monotonic()

    return requests.post(url, headers=headers, json=corpo, timeout=120)


def corpo_json(resposta: requests.Response) -> object:
    try:
        return resposta.json()
    except ValueError:
        return None


# ------------------------------------------------------------ passo 1: o JWT


def mostrar_token(cred: CredenciaisEngine) -> Any:
    print("=" * 72)
    print("1) JWT")
    print("=" * 72)
    print(f"  api_key   : {mascarar(cred.api_key)}")
    print(f"  client_id : {mascarar(cred.client_id)}")
    print(f"  secret_key: {mascarar(cred.secret_key)}")
    print()

    token = obter_jwt(cred)
    print(f"  token  : {mascarar(token.valor)}")
    print(f"  validade restante: {token.restante()}")

    claims = claims_do_jwt(token.valor)
    for chave in ("unique_name", "system_type", "iss", "aud"):
        if chave in claims:
            print(f"  {chave}: {claims[chave]}")

    return token


# ------------------------------------------------------- passo 2: a contagem


def contar(cred: CredenciaisEngine, headers: dict[str, str], filtros: dict[str, Any]) -> None:
    print()
    print("=" * 72)
    print("2) contar-xmls")
    print("=" * 72)

    resposta = requisitar(
        f"{cred.base}/contar-xmls", headers=headers, corpo={**filtros, "ContarEventos": True}
    )
    dados = corpo_json(resposta)
    print(f"  HTTP {resposta.status_code} -> {resumir(dados)}")

    if isinstance(dados, dict):
        conteudo = dados.get("Data") if isinstance(dados.get("Data"), dict) else dados
        if isinstance(conteudo, dict):
            print(f"  CT-e no periodo   : {conteudo.get('CTe')}")
            eventos = conteudo.get("CountEvent")
            if isinstance(eventos, dict):
                print(f"  eventos de CT-e   : {eventos.get('CteCount')}")


# ------------------------------------------- passo 3: o formato do download


def descrever_xml(bruto: bytes) -> str:
    encontrado = re.search(rb"<\s*([A-Za-z][\w.:-]*)", bruto[:400])
    raiz = encontrado.group(1).decode("ascii", "replace") if encontrado else "(sem tag)"
    return f"{len(bruto)} bytes, raiz <{raiz}>"


def descrever_zip(bruto: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(bruto)) as pacote:
            nomes = pacote.namelist()
            print(f"  ZIP valido com {len(nomes)} arquivo(s).")
            print(f"  nomes (ate 5): {nomes[:5]}")
            for nome in nomes[:3]:
                print(f"    {nome}: {descrever_xml(pacote.read(nome))}")
    except zipfile.BadZipFile as erro:
        print(f"  Comeca com PK mas nao abre como ZIP: {erro}")


def analisar_formato(
    cred: CredenciaisEngine, headers: dict[str, str], filtros: dict[str, Any], take: int, eventos: bool
) -> None:
    print()
    print("=" * 72)
    print(f"3) baixar-xmls (Take={take}, BaixarEventos={eventos}) - formato da resposta")
    print("=" * 72)

    resposta = requisitar(
        f"{cred.base}/baixar-xmls",
        headers=headers,
        corpo={**filtros, "TipoXml": TIPO_XML_CTE, "Take": take, "Skip": 0, "BaixarEventos": eventos},
    )

    bruto = resposta.content
    print(f"  HTTP {resposta.status_code}")
    print(f"  Content-Type  : {resposta.headers.get('Content-Type')!r}")
    print(f"  Content-Length: {resposta.headers.get('Content-Length')} (recebi {len(bruto)} bytes)")
    disposicao = resposta.headers.get("Content-Disposition")
    if disposicao:
        print(f"  Content-Disposition: {disposicao!r}")
    print(f"  primeiros bytes: {bruto[:16].hex(' ')}")

    if resposta.status_code != 200:
        print(f"  corpo: {bruto[:400]!r}")
        return

    # Caso 1: ZIP cru. E o que o servidor aparentou devolver na primeira sondagem.
    if bruto.startswith(ASSINATURA_ZIP):
        print("  -> ZIP CRU (sem Base64)")
        descrever_zip(bruto)
        return

    # Caso 2: XML solto.
    if bruto.lstrip()[:1] == b"<":
        print(f"  -> XML solto: {descrever_xml(bruto)}")
        return

    # Caso 3: JSON - envelope com array de Base64, ou uma string Base64.
    dados = corpo_json(resposta)
    if dados is not None:
        print(f"  -> JSON: {resumir(dados)}")
        if isinstance(dados, dict):
            print(f"  chaves: {list(dados)}")
            for chave in ("Data", "data", "xmls", "Xmls"):
                if chave in dados:
                    dados = dados[chave]
                    print(f"  conteudo em '{chave}': {resumir(dados)}")
                    break

        itens = dados if isinstance(dados, list) else [dados] if isinstance(dados, str) else []
        for i, item in enumerate(itens[:3], 1):
            if not isinstance(item, str):
                print(f"    item {i}: nao e string ({type(item).__name__})")
                continue
            try:
                conteudo = base64.b64decode(item)
            except Exception as erro:  # noqa: BLE001 - sonda: qualquer falha e informativa
                print(f"    item {i}: nao e Base64 ({erro})")
                continue
            if conteudo.startswith(ASSINATURA_ZIP):
                print(f"    item {i}: Base64 de um ZIP")
                descrever_zip(conteudo)
            else:
                print(f"    item {i}: Base64 de um {descrever_xml(conteudo)}")
        return

    # Caso 4: bytes que nao sao nada disso - tentar Base64 sobre o texto.
    print("  -> nao e ZIP, nem XML, nem JSON. Tentando Base64 sobre o corpo inteiro:")
    try:
        conteudo = base64.b64decode(bruto, validate=False)
    except Exception as erro:  # noqa: BLE001 - sonda: qualquer falha e informativa
        print(f"    falhou: {erro}")
        return
    if conteudo.startswith(ASSINATURA_ZIP):
        print("    era Base64 de um ZIP")
        descrever_zip(conteudo)
    else:
        print(f"    decodificou para {descrever_xml(conteudo)}")


# ------------------------------------------------------------------------ main


def main() -> int:
    parser = argparse.ArgumentParser(description="Sonda a API Engine do SIEG.")
    parser.add_argument("--cnpj", required=True, help="CNPJ com 14 digitos")
    parser.add_argument("--de", required=True, help="AAAA-MM-DD")
    parser.add_argument("--ate", required=True, help="AAAA-MM-DD")
    parser.add_argument(
        "--campo-cnpj",
        default="CnpjTom",
        help="filtro de CNPJ (CnpjTom, CnpjDest, CnpjRem, CnpjEmit). "
        "CnpjTom/CnpjRem retornam apenas CT-e.",
    )
    parser.add_argument("--take", type=int, default=2, help="quantos documentos pedir (padrao 2)")
    parser.add_argument(
        "--com-eventos",
        action="store_true",
        help="pedir tambem os eventos, para ver como eles chegam no mesmo lote",
    )
    parser.add_argument(
        "--pular-contagem",
        action="store_true",
        help="nao chamar contar-xmls; economiza 31 s quando o numero ja e conhecido",
    )
    argumentos = parser.parse_args()

    try:
        cred = credenciais_engine()
    except ConfigError as erro:
        print(f"ERRO: {erro}")
        return 2

    filtros: dict[str, Any] = {
        "DataEmissaoInicio": f"{argumentos.de}T00:00:00",
        "DataEmissaoFim": f"{argumentos.ate}T23:59:59",
        argumentos.campo_cnpj: argumentos.cnpj,
    }

    try:
        token = mostrar_token(cred)
    except AuthError as erro:
        print(f"ERRO ao obter o JWT: {erro}")
        return 1

    headers = cabecalhos(cred, token)

    if not argumentos.pular_contagem:
        contar(cred, headers, filtros)

    analisar_formato(cred, headers, filtros, argumentos.take, argumentos.com_eventos)

    print()
    print("=" * 72)
    print("Me mande esta saida inteira.")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
