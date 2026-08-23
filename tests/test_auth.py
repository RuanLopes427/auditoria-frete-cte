from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from sieg_cte.auth import (
    AuthError,
    Token,
    cabecalhos,
    claims_do_jwt,
    emitir_jwt,
    obter_jwt,
)
from sieg_cte.config import CredenciaisEngine

CRED = CredenciaisEngine(
    api_key="chave-do-painel",
    client_id="protheus-123",
    secret_key="segredo",
    base="https://api.sieg.com/api/v1",
)


def jwt_falso(**claims) -> str:
    """Monta um JWT com assinatura de mentira - so o payload nos interessa."""
    def b64url(dados: dict) -> str:
        bruto = json.dumps(dados).encode("utf-8")
        return base64.urlsafe_b64encode(bruto).decode("ascii").rstrip("=")

    return f"{b64url({'alg': 'HS256'})}.{b64url(claims)}.assinatura-falsa"


def jwt_valido_por(horas: float) -> str:
    vencimento = datetime.now(timezone.utc) + timedelta(hours=horas)
    return jwt_falso(exp=int(vencimento.timestamp()), client_id="protheus-123")


class RespostaFalsa:
    def __init__(self, dados, status_code: int = 200):
        self._dados = dados
        self.status_code = status_code
        self.text = str(dados)

    def json(self):
        if isinstance(self._dados, ValueError):
            raise self._dados
        return self._dados


class SessaoFalsa:
    def __init__(self, *respostas):
        self.respostas = list(respostas)
        self.chamadas: list[dict] = []

    def post(self, url, headers=None, timeout=None, **kwargs):
        self.chamadas.append({"url": url, "headers": headers or {}})
        resposta = self.respostas.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return resposta


# ------------------------------------------------------------------- claims


def test_le_claims_do_payload():
    token = jwt_falso(client_id="protheus-123", unique_name="PROTHEUS")

    assert claims_do_jwt(token)["unique_name"] == "PROTHEUS"


@pytest.mark.parametrize("token", ["", "sem-pontos", "a.b", "a.@@@.c"])
def test_token_ilegivel_devolve_claims_vazias(token):
    assert claims_do_jwt(token) == {}


# ------------------------------------------------------------------ emissao


def test_emite_jwt_com_os_headers_da_documentacao():
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))

    token = emitir_jwt(CRED, sessao=sessao)

    enviado = sessao.chamadas[0]
    assert enviado["url"] == "https://api.sieg.com/api/v1/create-jwt"
    assert enviado["headers"]["X-Client-Id"] == "protheus-123"
    assert enviado["headers"]["X-Secret-Key"] == "segredo"
    assert token.restante() > timedelta(hours=23)


def test_validade_vem_da_claim_exp_e_nao_das_24h_nominais():
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(2)}))

    token = emitir_jwt(CRED, sessao=sessao)

    assert timedelta(hours=1.5) < token.restante() < timedelta(hours=2.5)


def test_sem_claim_exp_assume_24h():
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_falso(client_id="x")}))

    token = emitir_jwt(CRED, sessao=sessao)

    assert token.restante() > timedelta(hours=23)


def test_aceita_token_embrulhado_em_data():
    sessao = SessaoFalsa(RespostaFalsa({"Data": {"Token": jwt_valido_por(24)}}))

    assert emitir_jwt(CRED, sessao=sessao).valor.count(".") == 2


def test_erro_http_virou_autherror_com_a_mensagem_do_servidor():
    sessao = SessaoFalsa(
        RespostaFalsa({"Message": "SecretKey e ClientId são obrigatórios"}, status_code=401)
    )

    with pytest.raises(AuthError, match="SecretKey e ClientId"):
        emitir_jwt(CRED, sessao=sessao)


def test_resposta_200_sem_token_e_erro():
    sessao = SessaoFalsa(RespostaFalsa({"IsSuccess": True, "Data": {}}))

    with pytest.raises(AuthError, match="sem token"):
        emitir_jwt(CRED, sessao=sessao)


def test_falha_de_rede_virou_autherror():
    sessao = SessaoFalsa(requests.ConnectionError("sem rota"))

    with pytest.raises(AuthError, match="falha de rede"):
        emitir_jwt(CRED, sessao=sessao)


# -------------------------------------------------------------------- cache


def test_reaproveita_token_do_cache_sem_chamar_a_api(tmp_path):
    caminho = tmp_path / ".tokens.json"
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))
    primeiro = obter_jwt(CRED, caminho=caminho, sessao=sessao)

    segundo = obter_jwt(CRED, caminho=caminho, sessao=SessaoFalsa())

    assert segundo.valor == primeiro.valor
    assert len(sessao.chamadas) == 1


def test_token_quase_vencido_e_reemitido(tmp_path):
    """A margem de 1 h existe para uma execucao longa nao ficar sem token."""
    caminho = tmp_path / ".tokens.json"
    obter_jwt(CRED, caminho=caminho, sessao=SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(0.5)})))

    novo = jwt_valido_por(24)
    obter_jwt(CRED, caminho=caminho, sessao=SessaoFalsa(RespostaFalsa({"Token": novo})))

    assert json.loads(caminho.read_text(encoding="utf-8"))["jwt"]["valor"] == novo


def test_forcar_ignora_o_cache(tmp_path):
    caminho = tmp_path / ".tokens.json"
    obter_jwt(CRED, caminho=caminho, sessao=SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)})))

    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))
    obter_jwt(CRED, caminho=caminho, sessao=sessao, forcar=True)

    assert len(sessao.chamadas) == 1


@pytest.mark.parametrize("conteudo", ["", "{ nao e json", '{"jwt": {}}', '{"jwt": {"valor": "x"}}'])
def test_cache_corrompido_nao_interrompe_a_execucao(tmp_path, conteudo):
    caminho = tmp_path / ".tokens.json"
    caminho.write_text(conteudo, encoding="utf-8")
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))

    assert obter_jwt(CRED, caminho=caminho, sessao=sessao).valor.count(".") == 2


def test_cache_inexistente_apenas_emite(tmp_path):
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))

    obter_jwt(CRED, caminho=tmp_path / "nao-existe.json", sessao=sessao)

    assert len(sessao.chamadas) == 1


def test_pasta_inacessivel_nao_derruba_a_emissao(tmp_path):
    """Sem poder gravar o cache o programa segue: so reemite na proxima vez."""
    sessao = SessaoFalsa(RespostaFalsa({"Token": jwt_valido_por(24)}))

    token = obter_jwt(CRED, caminho=tmp_path / "sem" / "essa" / "pasta.json", sessao=sessao)

    assert token.valor.count(".") == 2


# --------------------------------------------------------------- cabecalhos


def test_cabecalhos_levam_os_dois_niveis():
    token = Token(valor="eyJ.abc.xyz", expira_em=datetime.now(timezone.utc) + timedelta(hours=24))

    enviados = cabecalhos(CRED, token)

    assert enviados["Authorization"] == "Bearer eyJ.abc.xyz"
    assert enviados["X-Api-Key"] == "chave-do-painel"


def test_vencido_respeita_a_margem():
    agora = datetime.now(timezone.utc)

    assert Token("x", agora + timedelta(minutes=30)).vencido()
    assert not Token("x", agora + timedelta(hours=5)).vencido()
    assert not Token("x", agora + timedelta(minutes=30)).vencido(margem=timedelta(0))
