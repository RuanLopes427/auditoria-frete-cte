"""Credenciais da API Engine do SIEG: emissao e cache do JWT.

Modelo confirmado contra o servidor em 18/08/2026 (ver docs/API.md):

    POST /api/v1/create-jwt
        X-Client-Id: <ClientId>
        X-Secret-Key: <SecretKey>
    -> {"Token": "eyJ..."}   valido por 24 horas

    Rotas de dados:
        Authorization: Bearer <JWT>
        X-Api-Key: <chave do painel>

O cache existe por causa do limite de vazao: sao 2 requisicoes por minuto, e
reemitir o JWT em cada execucao gastaria metade de um minuto de orcamento para
obter um token que ainda estava valido por 23 horas.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from .config import CredenciaisEngine

log = logging.getLogger(__name__)

CAMINHO_TOKENS = Path(".tokens.json")

# Renova antes de vencer: uma execucao longa nao pode ficar sem token no meio.
MARGEM_RENOVACAO = timedelta(hours=1)

# Usado quando o JWT nao traz a claim 'exp'.
VALIDADE_PADRAO = timedelta(hours=24)


class AuthError(RuntimeError):
    """Nao foi possivel obter um token de acesso."""


@dataclass(frozen=True)
class Token:
    valor: str
    expira_em: datetime

    def vencido(self, *, margem: timedelta = MARGEM_RENOVACAO) -> bool:
        return datetime.now(timezone.utc) + margem >= self.expira_em

    def restante(self) -> timedelta:
        return self.expira_em - datetime.now(timezone.utc)


# ------------------------------------------------------------------- claims


def claims_do_jwt(token: str) -> dict[str, Any]:
    """Le o payload do JWT sem validar a assinatura.

    Nao e verificacao de seguranca - quem valida o token e o servidor. Serve
    para saber a validade real em vez de assumir as 24 horas nominais.
    """
    partes = token.split(".")
    if len(partes) != 3:
        return {}

    corpo = partes[1] + "=" * (-len(partes[1]) % 4)  # Base64url do JWT vem sem padding.
    try:
        return json.loads(base64.urlsafe_b64decode(corpo))
    except (ValueError, json.JSONDecodeError):
        log.debug("Payload do JWT ilegivel; usando a validade nominal.")
        return {}


def _expiracao(token: str) -> datetime:
    exp = claims_do_jwt(token).get("exp")
    if exp is not None:
        try:
            return datetime.fromtimestamp(int(exp), timezone.utc)
        except (TypeError, ValueError, OSError):
            pass
    return datetime.now(timezone.utc) + VALIDADE_PADRAO


# -------------------------------------------------------------------- cache


def _ler_cache(caminho: Path) -> Token | None:
    """Le o token gravado. Cache ilegivel e tratado como ausente, nao como erro."""
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as erro:
        log.warning("Cache de token ilegivel (%s); emitindo um novo.", erro)
        return None

    jwt = dados.get("jwt") if isinstance(dados, dict) else None
    if not isinstance(jwt, dict) or not jwt.get("valor"):
        return None

    try:
        expira_em = datetime.fromisoformat(jwt["expira_em"])
    except (KeyError, TypeError, ValueError):
        return None

    if expira_em.tzinfo is None:
        expira_em = expira_em.replace(tzinfo=timezone.utc)

    return Token(valor=str(jwt["valor"]), expira_em=expira_em)


def _gravar_cache(caminho: Path, token: Token) -> None:
    conteudo = {
        "jwt": {
            "valor": token.valor,
            "expira_em": token.expira_em.isoformat(),
        }
    }
    try:
        caminho.write_text(json.dumps(conteudo, indent=2), encoding="utf-8")
    except OSError as erro:
        # Sem cache o programa ainda funciona: so reemite o token na proxima vez.
        log.warning("Nao consegui gravar o cache de token em %s: %s", caminho, erro)


# ------------------------------------------------------------------ emissao


def emitir_jwt(cred: CredenciaisEngine, *, sessao: Any | None = None, timeout: int = 60) -> Token:
    """Emite um JWT novo em /api/v1/create-jwt."""
    http = sessao or requests
    url = f"{cred.base}/create-jwt"

    try:
        resposta = http.post(
            url,
            headers={
                "Accept": "application/json",
                "X-Client-Id": cred.client_id,
                "X-Secret-Key": cred.secret_key,
            },
            timeout=timeout,
        )
    except requests.RequestException as erro:
        raise AuthError(f"falha de rede ao emitir o JWT: {erro}") from erro

    try:
        dados = resposta.json()
    except ValueError:
        dados = resposta.text

    if resposta.status_code != 200:
        raise AuthError(f"HTTP {resposta.status_code} ao emitir o JWT: {_mensagem(dados)}")

    valor = _token_da_resposta(dados)
    if not valor:
        raise AuthError(f"resposta de /create-jwt sem token: {_mensagem(dados)}")

    token = Token(valor=valor, expira_em=_expiracao(valor))
    log.info("JWT emitido; valido por %.0f h.", token.restante().total_seconds() / 3600)
    return token


def _token_da_resposta(dados: object) -> str | None:
    if isinstance(dados, str) and dados.count(".") == 2:
        return dados.strip()
    if isinstance(dados, dict):
        for chave in ("Token", "token", "Jwt", "jwt"):
            valor = dados.get(chave)
            if isinstance(valor, str) and valor.strip():
                return valor.strip()
        # O envelope ResultApiGeneralObject embrulha o conteudo em "Data".
        for chave in ("Data", "data"):
            if isinstance(dados.get(chave), (dict, str)):
                achado = _token_da_resposta(dados[chave])
                if achado:
                    return achado
    return None


def _mensagem(dados: object) -> str:
    if isinstance(dados, dict):
        for chave in ("ErrorMessage", "Message", "Mensagem"):
            if dados.get(chave):
                return str(dados[chave])
        return json.dumps(dados, ensure_ascii=False)[:300]
    return str(dados)[:300]


# ------------------------------------------------------------------ fachada


def obter_jwt(
    cred: CredenciaisEngine,
    *,
    caminho: Path = CAMINHO_TOKENS,
    sessao: Any | None = None,
    forcar: bool = False,
) -> Token:
    """Devolve um JWT valido, reaproveitando o do cache quando der."""
    if not forcar:
        token = _ler_cache(caminho)
        if token is not None and not token.vencido():
            log.debug("JWT do cache; ainda valido por %s.", token.restante())
            return token

    token = emitir_jwt(cred, sessao=sessao)
    _gravar_cache(caminho, token)
    return token


def cabecalhos(cred: CredenciaisEngine, token: Token) -> dict[str, str]:
    """O par que toda rota de dados exige.

    Sao dois niveis: o Bearer identifica o sistema externo (nosso cadastro) e a
    X-Api-Key define a base de dados acessada.
    """
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {token.valor}",
        "X-Api-Key": cred.api_key,
    }
