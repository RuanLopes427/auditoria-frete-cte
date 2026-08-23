"""Avisa por e-mail quando entra CT-e com CIF cobrado indevidamente.

    python -m sieg_cte.aviso              # confere, envia e marca
    python -m sieg_cte.aviso --simular    # mostra o que enviaria, sem enviar

E a ponta final da auditoria: `vw_frete_entrada` ja diz qual CT-e cobrou frete
de quem combinou pagar, mas alguem precisa abrir o Power BI para ver. Aqui o
achado vai atras da pessoa.

Roda depois da carga, no mesmo workflow, e e barato: uma consulta ao banco.
Na maioria das execucoes nao ha nada novo e nenhum e-mail sai.

**A ordem importa**: envia primeiro, marca depois. Se o SMTP falhar, nada fica
marcado e a proxima execucao tenta de novo - o risco vira "aviso repetido", e
nao "aviso perdido". Perder o achado seria o unico erro grave aqui.
"""

from __future__ import annotations

import argparse
import html
import logging
import smtplib
import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from email.message import EmailMessage

import psycopg

from .banco import BancoError
from .config import ConfigEmail, ConfigError, configuracao_email, url_do_banco

log = logging.getLogger("sieg_cte.aviso")


class EnvioError(RuntimeError):
    """O e-mail nao saiu. Separado de ConfigError porque servidor fora do ar
    se resolve esperando a proxima execucao; credencial errada, nao."""

# O alvo do projeto: combinou CIF, com o frete por conta do fornecedor, e o CT-e
# veio cobrando do grupo. As outras divergencias da view sao acompanhamento -
# esta e a que custa dinheiro e tem prazo para reclamar.
DIVERGENCIA_ALVO = "CIF cobrado indevidamente"

# Porta de SMTP sobre TLS implicito. As demais (587, 25) usam STARTTLS.
PORTA_SSL = 465

SQL_PENDENTES = """
    -- Da filial vao apelido e codigo, e nao a UF: o apelido ja e quase sempre a
    -- UF ("PB"), e o codigo do ERP (900106) e o que serve para achar a filial
    -- no sistema. So o codigo distingue as duas de um mesmo estado (PE e PE-2).
    SELECT v.chave, v.numero, v.data_emissao, v.fornecedor_cnpj, v.fornecedor_nome,
           v.emitente_nome, v.filial_apelido, v.filial_codigo, v.valor_total_prestacao,
           v.nfe_numero
      FROM vw_frete_entrada v
     WHERE v.divergencia = %s
       AND NOT EXISTS (
             SELECT 1 FROM aviso_divergencia a
              WHERE a.chave = v.chave AND a.divergencia = v.divergencia)
     ORDER BY v.data_emissao, v.chave
"""

SQL_MARCAR = (
    "INSERT INTO aviso_divergencia (chave, divergencia) VALUES (%s, %s) "
    "ON CONFLICT (chave, divergencia) DO NOTHING"
)


@dataclass(frozen=True)
class Achado:
    """Uma linha da view, do jeito que vai para o e-mail."""

    chave: str
    numero: str | None
    data_emissao: datetime | None
    fornecedor_cnpj: str | None
    fornecedor_nome: str | None
    emitente_nome: str | None
    filial_apelido: str | None
    filial_codigo: str | None
    valor: Decimal | None
    nfe_numero: str | None

    def filial(self) -> str:
        codigo = f" ({self.filial_codigo})" if self.filial_codigo else ""
        return f"{self.filial_apelido or '-'}{codigo}"


def _reais(valor: object) -> str:
    return f"R$ {float(valor or 0):,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")


def _data(quando: datetime | None) -> str:
    return quando.strftime("%d/%m/%Y") if quando else "-"


def _cnpj(documento: str | None) -> str:
    """Formata so o que tem 14 digitos; CPF e documento torto passam inteiros."""
    if not documento or len(documento) != 14:
        return documento or "-"
    return f"{documento[:2]}.{documento[2:5]}.{documento[5:8]}/{documento[8:12]}-{documento[12:]}"


# ------------------------------------------------------------------- consulta


def pendentes(conexao, divergencia: str = DIVERGENCIA_ALVO) -> list[Achado]:
    """CT-e com a divergencia que ainda nao foram avisados."""
    try:
        with conexao.cursor() as cursor:
            cursor.execute(SQL_PENDENTES, (divergencia,))
            return [Achado(*linha) for linha in cursor.fetchall()]
    except psycopg.Error as erro:
        raise BancoError(
            f"nao consegui ler as divergencias: {erro}\n"
            "Se a tabela aviso_divergencia nao existe, rode: python -m sieg_cte --criar-schema"
        ) from erro


def marcar_avisados(conexao, achados: list[Achado], divergencia: str = DIVERGENCIA_ALVO) -> None:
    """Registra que estes ja foram comunicados, para nao sairem de novo."""
    if not achados:
        return
    try:
        with conexao.cursor() as cursor:
            cursor.executemany(SQL_MARCAR, [(a.chave, divergencia) for a in achados])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"nao consegui marcar os avisos: {erro}") from erro


# -------------------------------------------------------------------- mensagem


def _assunto(achados: list[Achado], divergencia: str) -> str:
    plural = "CT-e novo" if len(achados) == 1 else "CT-e novos"
    return f"[Auditoria de frete] {len(achados)} {plural} - {divergencia}"


# Sem texto explicativo, por decisao de quem recebe: o destino e a auditoria,
# que faz essa conferencia todo dia e nao precisa que se explique o que e CIF
# nem por que a cobranca esta indevida. O e-mail entrega o dado e sai.
def _texto(achados: list[Achado], total: Decimal) -> str:
    linhas = []
    for indice, achado in enumerate(achados, 1):
        # Numerado para dar como se referir a um caso especifico na resposta.
        linhas.append(
            f"{indice}. {achado.fornecedor_nome or '(sem nome)'}  {_cnpj(achado.fornecedor_cnpj)}"
        )
        linhas.append(
            f"   CT-e {achado.numero or '-'} - {_data(achado.data_emissao)} - "
            f"{achado.filial()} - {_reais(achado.valor)}"
        )
        nota = f"NF-e {achado.nfe_numero} - " if achado.nfe_numero else ""
        linhas.append(f"   {nota}{achado.emitente_nome or '-'}")
        linhas.append(f"   {achado.chave}")
        linhas.append("")

    linhas.append(f"Total: {len(achados)} CT-e, {_reais(total)}.")
    return "\n".join(linhas)


# Estilo inline e tabela: cliente de e-mail corporativo ignora <style> no head.
_CELULA = "padding:8px 10px;border-bottom:1px solid #e5e5e5;font-size:14px"
_TITULO = (
    "padding:8px 10px;border-bottom:2px solid #333;font-size:12px;"
    "text-transform:uppercase;color:#555"
)
_TOTAL = "padding:10px;border-top:2px solid #333;font-size:14px"


def _html(achados: list[Achado], total: Decimal) -> str:
    partes = [
        '<div style="font-family:Segoe UI,Arial,sans-serif;color:#222;max-width:900px">',
        '<table style="border-collapse:collapse;width:100%">',
        "<tr>",
        f'<th style="{_TITULO};text-align:left">Fornecedor</th>',
        f'<th style="{_TITULO};text-align:left">CT-e</th>',
        f'<th style="{_TITULO};text-align:left">Emissão</th>',
        f'<th style="{_TITULO};text-align:left">Filial</th>',
        f'<th style="{_TITULO};text-align:right">Frete</th>',
        "</tr>",
    ]

    for achado in achados:
        partes.extend(
            [
                "<tr>",
                f'<td style="{_CELULA}"><strong>{html.escape(achado.fornecedor_nome or "(sem nome)")}</strong>'
                f'<br><span style="color:#777;font-size:12px">{html.escape(_cnpj(achado.fornecedor_cnpj))}</span></td>',
                f'<td style="{_CELULA}">{html.escape(achado.numero or "-")}</td>',
                f'<td style="{_CELULA}">{_data(achado.data_emissao)}</td>',
                f'<td style="{_CELULA};white-space:nowrap">{html.escape(achado.filial())}</td>',
                f'<td style="{_CELULA};text-align:right;white-space:nowrap">{_reais(achado.valor)}</td>',
                "</tr>",
                # Segunda linha: o que serve para localizar o documento no SIEG,
                # sem roubar largura das colunas que a pessoa le primeiro.
                '<tr><td colspan="5" style="padding:0 10px 10px;border-bottom:1px solid #e5e5e5;'
                'font-size:11px;color:#777;word-break:break-all">'
                f"Transportadora: {html.escape(achado.emitente_nome or '-')}"
                + (f" &middot; Nota fiscal: {html.escape(achado.nfe_numero)}" if achado.nfe_numero else "")
                + f" &middot; Chave: {achado.chave}</td></tr>",
            ]
        )

    # O total fecha a propria tabela, e nao um paragrafo solto embaixo dela.
    partes.extend(
        [
            "<tr>",
            f'<td colspan="4" style="{_TOTAL}"><strong>{len(achados)} CT-e</strong></td>',
            f'<td style="{_TOTAL};text-align:right;white-space:nowrap">'
            f"<strong>{_reais(total)}</strong></td>",
            "</tr>",
            "</table>",
            "</div>",
        ]
    )
    return "\n".join(partes)


def montar_mensagem(
    achados: list[Achado],
    de: str,
    para: tuple[str, ...],
    divergencia: str = DIVERGENCIA_ALVO,
) -> EmailMessage:
    """Monta o e-mail em texto e HTML.

    As duas versoes carregam o mesmo conteudo: cliente que bloqueia HTML - e
    encaminhamento para celular - continua mostrando o achado inteiro.
    """
    total = sum((a.valor or Decimal(0) for a in achados), Decimal(0))

    mensagem = EmailMessage()
    mensagem["Subject"] = _assunto(achados, divergencia)
    mensagem["From"] = de
    mensagem["To"] = ", ".join(para)
    mensagem.set_content(_texto(achados, total))
    mensagem.add_alternative(_html(achados, total), subtype="html")
    return mensagem


# ----------------------------------------------------------------------- envio


def enviar(config: ConfigEmail, mensagem: EmailMessage) -> None:
    """Entrega pelo SMTP configurado."""
    try:
        if config.porta == PORTA_SSL:
            with smtplib.SMTP_SSL(config.host, config.porta, timeout=60) as servidor:
                servidor.login(config.usuario, config.senha)
                servidor.send_message(mensagem)
        else:
            with smtplib.SMTP(config.host, config.porta, timeout=60) as servidor:
                servidor.starttls()
                servidor.login(config.usuario, config.senha)
                servidor.send_message(mensagem)
    except smtplib.SMTPAuthenticationError as erro:
        raise ConfigError(
            f"o servidor recusou o login de {config.usuario}: {erro}\n"
            "No Gmail, SMTP_SENHA precisa ser uma senha de app, nao a senha da conta."
        ) from erro
    except (smtplib.SMTPException, OSError) as erro:
        raise EnvioError(f"falha ao enviar por {config.host}:{config.porta}: {erro}") from erro


# ------------------------------------------------------------------------ main


def montar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sieg_cte.aviso",
        description=f"Avisa por e-mail os CT-e novos com {DIVERGENCIA_ALVO!r}.",
    )
    parser.add_argument(
        "--simular",
        action="store_true",
        help="mostra o e-mail que sairia, sem enviar e sem marcar nada como avisado",
    )
    parser.add_argument(
        "--divergencia",
        default=DIVERGENCIA_ALVO,
        help=f"outra divergencia da vw_frete_entrada (padrao: {DIVERGENCIA_ALVO!r})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log detalhado")
    return parser


def executar(argumentos: argparse.Namespace) -> int:
    try:
        url = url_do_banco()
        # A configuracao do e-mail e conferida antes da consulta de proposito:
        # descobrir que falta um secret depois de achar a divergencia seria
        # descobrir tarde. No --simular ela nem e exigida.
        config = None if argumentos.simular else configuracao_email()
    except ConfigError as erro:
        log.error("%s", erro)
        return 2

    conexao = None
    try:
        conexao = psycopg.connect(url)
        achados = pendentes(conexao, argumentos.divergencia)

        if not achados:
            log.info("Nenhum CT-e novo com %r. Nada a enviar.", argumentos.divergencia)
            return 0

        total = sum((a.valor or Decimal(0) for a in achados), Decimal(0))
        log.info("%d CT-e novo(s), %s de frete.", len(achados), _reais(total))

        if argumentos.simular:
            mensagem = montar_mensagem(
                achados, "simulacao@local", ("simulacao@local",), argumentos.divergencia
            )
            print("=" * 72)
            print(f"Assunto: {mensagem['Subject']}")
            print("=" * 72)
            print(mensagem.get_body(("plain",)).get_content())
            log.info("Simulacao: nada foi enviado nem marcado.")
            return 0

        mensagem = montar_mensagem(achados, config.de, config.para, argumentos.divergencia)
        enviar(config, mensagem)
        log.info("Enviado para %s.", ", ".join(config.para))

        # So depois do envio confirmado. Ver a docstring do modulo.
        marcar_avisados(conexao, achados, argumentos.divergencia)
        log.info("%d CT-e marcado(s) como avisado(s).", len(achados))
        return 0

    except (BancoError, ConfigError, EnvioError) as erro:
        log.error("%s", erro)
        return 1
    except psycopg.Error as erro:
        log.error("Banco: %s", erro)
        return 1
    finally:
        if conexao is not None:
            conexao.close()


def main(argv: list[str] | None = None) -> int:
    argumentos = montar_parser().parse_args(argv)

    # O console do Windows abre em cp1252 e trocaria por "?" todo acento do
    # --simular - justamente o texto que se quer conferir antes de enviar. Nao
    # afeta o e-mail em si, que o EmailMessage ja codifica em UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=logging.DEBUG if argumentos.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stdout,
    )
    return executar(argumentos)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
