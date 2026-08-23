"""Configuração lida de variáveis de ambiente / arquivo .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# A API Engine e a segunda API publicada no mesmo host; ver docs/API.md.
API_ENGINE_BASE = "https://api.sieg.com/api/v1"


class ConfigError(RuntimeError):
    """Configuração ausente ou inválida."""


def saida_padrao(saida: Path | None = None) -> Path:
    """Resolve a pasta de saída sem exigir chave de API.

    O modo de leitura em disco não fala com a API, então não pode esbarrar na
    validação de credencial.
    """
    load_dotenv()
    if saida is not None:
        return saida
    return Path(os.getenv("SIEG_SAIDA", "saida"))


def url_do_banco() -> str:
    """String de conexao do PostgreSQL, do .env."""
    load_dotenv()

    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise ConfigError(
            "DATABASE_URL não definida. Acrescente ao .env, por exemplo:\n"
            "  DATABASE_URL=postgresql://usuario:senha@localhost:5432/sieg"
        )
    return url


@dataclass(frozen=True)
class CredenciaisEngine:
    """As tres credenciais que a API Engine exige simultaneamente.

    ``api_key`` vai no header ``X-Api-Key``; ``client_id`` e ``secret_key``
    emitem o JWT que vai no ``Authorization: Bearer``. Ver docs/API.md.
    """

    api_key: str
    client_id: str
    secret_key: str
    base: str = API_ENGINE_BASE


@dataclass(frozen=True)
class ConfigEmail:
    """Servidor de saída e destinatários do aviso de divergência."""

    host: str
    porta: int
    usuario: str
    senha: str
    de: str
    para: tuple[str, ...]


def configuracao_email() -> ConfigEmail:
    """Lê do .env o SMTP e para quem avisar.

    O endereço de destino não tem padrão no código, e isso é deliberado: e-mail
    de pessoa é dado da empresa, como o CNPJ das filiais, e o repositório
    precisa poder virar público um dia. Fica no .env local e no secret do
    GitHub Actions.
    """
    load_dotenv()

    obrigatorios = {
        "SMTP_USUARIO": os.getenv("SMTP_USUARIO", "").strip(),
        "SMTP_SENHA": os.getenv("SMTP_SENHA", "").strip(),
        "AVISO_PARA": os.getenv("AVISO_PARA", "").strip(),
    }
    faltando = [nome for nome, valor in obrigatorios.items() if not valor]
    if faltando:
        raise ConfigError(
            "Faltam variáveis do aviso por e-mail no .env: "
            + ", ".join(faltando)
            + ".\nVeja .env.example. No Gmail, SMTP_SENHA é uma senha de app "
            "(myaccount.google.com/apppasswords), não a senha da conta."
        )

    porta_bruta = os.getenv("SMTP_PORTA", "587").strip() or "587"
    try:
        porta = int(porta_bruta)
    except ValueError:
        raise ConfigError(f"SMTP_PORTA deve ser um número: {porta_bruta!r}") from None

    # Vírgula e ponto e vírgula: quem escreve a lista no secret usa um ou outro
    # sem pensar, e errar aqui só apareceria quando o aviso não chegasse.
    para = tuple(
        endereco.strip()
        for endereco in obrigatorios["AVISO_PARA"].replace(";", ",").split(",")
        if endereco.strip()
    )

    return ConfigEmail(
        host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com",
        porta=porta,
        usuario=obrigatorios["SMTP_USUARIO"],
        senha=obrigatorios["SMTP_SENHA"],
        # Remetente separado do usuário porque contas corporativas costumam
        # autenticar com um endereço e enviar por outro.
        de=os.getenv("AVISO_DE", "").strip() or obrigatorios["SMTP_USUARIO"],
        para=para,
    )


def credenciais_engine() -> CredenciaisEngine:
    """Le do .env as credenciais da API Engine, exigindo as tres."""
    load_dotenv()

    valores = {
        "SIEG_API_KEY": os.getenv("SIEG_API_KEY", "").strip(),
        "SIEG_CLIENT_ID": os.getenv("SIEG_CLIENT_ID", "").strip(),
        "SIEG_SECRET_KEY": os.getenv("SIEG_SECRET_KEY", "").strip(),
    }
    faltando = [nome for nome, valor in valores.items() if not valor]
    if faltando:
        raise ConfigError(
            "Faltam credenciais da API Engine no .env: "
            + ", ".join(faltando)
            + ".\nVeja .env.example; as três são obrigatórias juntas."
        )

    return CredenciaisEngine(
        api_key=valores["SIEG_API_KEY"],
        client_id=valores["SIEG_CLIENT_ID"],
        secret_key=valores["SIEG_SECRET_KEY"],
        base=os.getenv("SIEG_API_ENGINE_BASE", API_ENGINE_BASE).strip() or API_ENGINE_BASE,
    )
