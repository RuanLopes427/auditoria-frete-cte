"""Carga dos CT-e em PostgreSQL.

A gravacao e idempotente por chave de acesso: reprocessar o mesmo XML atualiza
o registro em vez de duplicar. Isso importa porque um CT-e pode ser lido hoje e
so amanha receber o evento de cancelamento - na segunda passada a flag corrige.
"""

from __future__ import annotations

import logging
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg

from .parser import CteResumo, EventoCte, NfeResumo

log = logging.getLogger(__name__)

SCHEMA = Path(__file__).parent / "sql" / "schema.sql"
LOTE = 500

COLUNAS_CTE = (
    "chave", "numero", "serie", "data_emissao", "cfop", "natureza_operacao",
    "tipo_cte", "uf_inicio", "uf_fim", "emitente_cnpj", "emitente_nome",
    "remetente_cnpj", "remetente_nome", "destinatario_cnpj", "destinatario_nome",
    "tomador_cnpj", "tomador_nome", "valor_total_prestacao", "valor_receber",
    "valor_icms", "icms_grupo", "icms_cst", "soma_componentes",
    "diferenca_componentes", "protocolo", "cancelado", "arquivo_origem",
)

_ATUALIZAVEIS = tuple(c for c in COLUNAS_CTE if c != "chave")

SQL_CTE = (
    f"INSERT INTO cte ({', '.join(COLUNAS_CTE)}) "
    f"VALUES ({', '.join('%s' for _ in COLUNAS_CTE)}) "
    "ON CONFLICT (chave) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _ATUALIZAVEIS)
    + ", carregado_em = now()"
)

SQL_COMPONENTE = (
    "INSERT INTO cte_componente (chave, ordem, nome, valor) VALUES (%s, %s, %s, %s)"
)

SQL_CTE_NFE = (
    "INSERT INTO cte_nfe (cte_chave, nfe_chave) VALUES (%s, %s) "
    "ON CONFLICT (cte_chave, nfe_chave) DO NOTHING"
)

SQL_EVENTO = (
    "INSERT INTO cte_evento (chave, tipo_evento, sequencia, data_evento, registrado) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (chave, tipo_evento, sequencia) DO UPDATE SET "
    "data_evento = EXCLUDED.data_evento, registrado = EXCLUDED.registrado, "
    "carregado_em = now()"
)

SQL_EMPRESA = (
    "INSERT INTO empresa (cnpj, nome, apelido, codigo, uf) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (cnpj) DO UPDATE SET nome = EXCLUDED.nome, "
    "apelido = EXCLUDED.apelido, codigo = EXCLUDED.codigo, uf = EXCLUDED.uf, "
    "atualizado_em = now()"
)

COLUNAS_NFE = (
    "chave", "numero", "serie", "data_emissao", "natureza_operacao", "finalidade",
    "tipo_nf", "cfop", "natureza", "emitente_cnpj", "emitente_nome",
    "destinatario_cnpj", "destinatario_nome", "valor_total", "arquivo_origem",
)

SQL_NFE = (
    f"INSERT INTO nfe ({', '.join(COLUNAS_NFE)}) "
    f"VALUES ({', '.join('%s' for _ in COLUNAS_NFE)}) "
    "ON CONFLICT (chave) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUNAS_NFE if c != "chave")
    + ", carregado_em = now()"
)

SQL_FORNECEDOR = (
    "INSERT INTO fornecedor (documento, tipo, nome, nome_fantasia) "
    "VALUES (%s, %s, %s, %s) "
    "ON CONFLICT (documento) DO UPDATE SET tipo = EXCLUDED.tipo, "
    "nome = EXCLUDED.nome, nome_fantasia = EXCLUDED.nome_fantasia, "
    "atualizado_em = now()"
)

SQL_FORA_ESCOPO = (
    "INSERT INTO cte_fora_escopo (chave, data_emissao, destinatario_cnpj) "
    "VALUES (%s, %s, %s) "
    "ON CONFLICT (chave) DO UPDATE SET visto_em = now()"
)

SQL_ARQUIVO = (
    "INSERT INTO arquivo_processado (caminho, tamanho, modificado_em) "
    "VALUES (%s, %s, %s) "
    "ON CONFLICT (caminho) DO UPDATE SET tamanho = EXCLUDED.tamanho, "
    "modificado_em = EXCLUDED.modificado_em, processado_em = now()"
)


class BancoError(RuntimeError):
    """Falha ao falar com o banco."""


@dataclass
class Carga:
    """Quanto entrou em cada tabela."""

    cte: int = 0
    componentes: int = 0
    eventos: int = 0
    notas: int = 0


def conectar(url: str):
    try:
        return psycopg.connect(url)
    except psycopg.Error as erro:
        raise BancoError(f"nao consegui conectar: {erro}") from erro


def aplicar_schema(conexao) -> None:
    """Cria tabelas, indices e a view. Seguro rodar de novo."""
    with conexao.cursor() as cursor:
        cursor.execute(SCHEMA.read_text(encoding="utf-8"))
    conexao.commit()
    log.info("Schema aplicado.")


def _linha_cte(resumo: CteResumo, arquivo: str | None) -> tuple:
    return (
        resumo.chave,
        resumo.numero,
        resumo.serie,
        resumo.data_emissao,
        resumo.cfop,
        resumo.natureza_operacao,
        resumo.tipo_cte,
        resumo.uf_inicio,
        resumo.uf_fim,
        resumo.emitente_cnpj,
        resumo.emitente_nome,
        resumo.remetente_cnpj,
        resumo.remetente_nome,
        resumo.destinatario_cnpj,
        resumo.destinatario_nome,
        resumo.tomador_cnpj,
        resumo.tomador_nome,
        resumo.valor_total_prestacao,
        resumo.valor_receber,
        resumo.valor_icms,
        resumo.icms_grupo,
        resumo.icms_cst,
        resumo.soma_componentes,
        resumo.diferenca_componentes,
        resumo.protocolo,
        resumo.cancelado,
        arquivo,
    )


def gravar_ctes(
    conexao, resumos: Sequence[CteResumo], origens: dict[str, str] | None = None
) -> Carga:
    """Grava CT-e e suas parcelas numa unica transacao."""
    if not resumos:
        return Carga()

    origens = origens or {}
    carga = Carga()

    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(resumos), LOTE):
                bloco = resumos[inicio : inicio + LOTE]
                cursor.executemany(
                    SQL_CTE, [_linha_cte(r, origens.get(r.chave)) for r in bloco]
                )
                carga.cte += len(bloco)

                # As parcelas sao um conjunto: substituir inteiro evita sobra de
                # uma carga anterior em que o CT-e tinha mais componentes.
                chaves = [(r.chave,) for r in bloco if r.componentes]
                if chaves:
                    cursor.executemany(
                        "DELETE FROM cte_componente WHERE chave = %s", chaves
                    )

                parcelas = [
                    (r.chave, ordem, c.nome, c.valor)
                    for r in bloco
                    for ordem, c in enumerate(r.componentes, start=1)
                ]
                if parcelas:
                    cursor.executemany(SQL_COMPONENTE, parcelas)
                    carga.componentes += len(parcelas)

                vinculos = [
                    (r.chave, nota) for r in bloco for nota in r.notas
                ]
                if vinculos:
                    cursor.executemany(SQL_CTE_NFE, vinculos)
                    carga.notas += len(vinculos)

        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao gravar CT-e: {erro}") from erro

    log.info(
        "Banco: %d CT-e, %d parcela(s), %d vinculo(s) com NF-e.",
        carga.cte,
        carga.componentes,
        carga.notas,
    )
    return carga


def gravar_eventos(conexao, eventos: Sequence[EventoCte]) -> int:
    if not eventos:
        return 0

    linhas = [
        (e.chave, e.tipo_evento, e.sequencia, e.data_evento, e.registrado)
        for e in eventos
    ]
    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(linhas), LOTE):
                cursor.executemany(SQL_EVENTO, linhas[inicio : inicio + LOTE])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao gravar eventos: {erro}") from erro

    log.info("Banco: %d evento(s).", len(linhas))
    return len(linhas)


# ------------------------------------------------------------------ empresas


@dataclass(frozen=True)
class Empresa:
    """Uma filial do grupo."""

    cnpj: str
    nome: str
    apelido: str | None = None
    codigo: str | None = None
    uf: str | None = None

    def para_linha(self) -> tuple:
        return (self.cnpj, self.nome, self.apelido, self.codigo, self.uf)


def ler_empresas(caminho: Path) -> list[Empresa]:
    """Le empresas.toml.

    Formato:
        [[empresa]]
        cnpj = "10203040000555"
        nome = "Distribuidora Exemplo de Pecas Ltda"
        apelido = "F-PE"
        codigo = "900104"
        uf = "PE"
    """
    if not caminho.exists():
        return []

    dados = tomllib.loads(caminho.read_text(encoding="utf-8"))
    empresas = []
    for item in dados.get("empresa", []):
        cnpj = "".join(ch for ch in str(item.get("cnpj", "")) if ch.isdigit())
        if len(cnpj) != 14:
            log.warning("CNPJ invalido em %s: %r", caminho.name, item.get("cnpj"))
            continue
        uf = (item.get("uf") or "").strip().upper() or None
        empresas.append(
            Empresa(
                cnpj=cnpj,
                nome=item.get("nome") or cnpj,
                apelido=item.get("apelido"),
                codigo=str(item["codigo"]) if item.get("codigo") is not None else None,
                uf=uf,
            )
        )
    return empresas


def sincronizar_empresas(conexao, empresas: Iterable[Empresa]) -> int:
    linhas = [e.para_linha() for e in empresas]
    if not linhas:
        return 0

    try:
        with conexao.cursor() as cursor:
            cursor.executemany(SQL_EMPRESA, linhas)
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao gravar empresas: {erro}") from erro

    log.info("Banco: %d empresa(s) sincronizada(s).", len(linhas))
    return len(linhas)


# ---------------------------------------------------------------------- NF-e


def _linha_nfe(resumo: NfeResumo, origem: str | None) -> tuple:
    return (
        resumo.chave,
        resumo.numero,
        resumo.serie,
        resumo.data_emissao,
        resumo.natureza_operacao,
        resumo.finalidade,
        resumo.tipo_nf,
        resumo.cfop,
        resumo.natureza,
        resumo.emitente_cnpj,
        resumo.emitente_nome,
        resumo.destinatario_cnpj,
        resumo.destinatario_nome,
        resumo.valor_total,
        origem,
    )


def gravar_nfes(
    conexao, resumos: Sequence[NfeResumo], origens: dict[str, str] | None = None
) -> int:
    """Grava o cabecalho das NF-e. Idempotente por chave, como os CT-e."""
    if not resumos:
        return 0

    origens = origens or {}
    linhas = [_linha_nfe(r, origens.get(r.chave)) for r in resumos]
    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(linhas), LOTE):
                cursor.executemany(SQL_NFE, linhas[inicio : inicio + LOTE])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao gravar NF-e: {erro}") from erro

    log.info("Banco: %d NF-e.", len(linhas))
    return len(linhas)


def separar_nfes_por_escopo(
    resumos: Sequence[NfeResumo], cnpjs: frozenset[str]
) -> tuple[list[NfeResumo], list[NfeResumo]]:
    """Mesmo criterio dos CT-e: so interessa a nota em que o grupo recebe.

    Sem CNPJ conhecido nao descarta nada, pela mesma razao de la: apagar tudo em
    silencio e sempre pior do que guardar demais.
    """
    if not cnpjs:
        return list(resumos), []

    dentro: list[NfeResumo] = []
    fora: list[NfeResumo] = []
    for resumo in resumos:
        destinatario = (resumo.destinatario_cnpj or "").strip()
        (dentro if destinatario in cnpjs else fora).append(resumo)
    return dentro, fora


# --------------------------------------------------------------- fornecedores

TIPOS_FORNECEDOR = frozenset({"CIF", "FOB", "CLI"})


@dataclass(frozen=True)
class Fornecedor:
    """Uma linha do cadastro de fornecedores do ERP.

    ``tipo`` diz quem paga o frete no combinado: CIF o fornecedor, FOB a
    empresa. CLI e cliente cadastrado como fornecedor para dar entrada em
    devolucao - e por isso aparece aqui apesar do nome da tabela.
    """

    documento: str
    tipo: str
    nome: str | None = None
    nome_fantasia: str | None = None

    def para_linha(self) -> tuple:
        return (self.documento, self.tipo, self.nome, self.nome_fantasia)


def so_digitos(valor: object) -> str:
    """Tira mascara de CNPJ/CPF. Mesmo criterio usado para as empresas."""
    return "".join(ch for ch in str(valor or "") if ch.isdigit())


def raiz_do_cnpj(documento: str) -> str | None:
    """Os 8 primeiros digitos, que identificam a empresa - None para CPF.

    A raiz e o que permite reconhecer um estabelecimento novo do grupo, ou uma
    filial de fornecedor que o ERP cadastrou por outro CNPJ.
    """
    documento = so_digitos(documento)
    return documento[:8] if len(documento) == 14 else None


def ler_fornecedores(caminho: Path) -> list[Fornecedor]:
    """Le o cadastro exportado do ERP (.xlsx).

    Colunas esperadas, na ordem da exportacao: documento, nome, tipo, fantasia.
    Linha sem documento ou com tipo fora de CIF/FOB/CLI e descartada com aviso -
    um tipo desconhecido classificaria frete errado, e errar calado aqui e pior
    do que ficar sem a linha.
    """
    if not caminho.exists():
        return []

    try:
        import openpyxl
    except ImportError as erro:  # pragma: no cover - dependencia declarada
        raise BancoError(f"openpyxl e necessario para ler {caminho.name}: {erro}") from erro

    planilha = openpyxl.load_workbook(caminho, read_only=True, data_only=True)
    aba = planilha[planilha.sheetnames[0]]

    fornecedores: list[Fornecedor] = []
    for linha in aba.iter_rows(min_row=2, values_only=True):
        documento = so_digitos(linha[0] if linha else None)
        if len(documento) not in (11, 14):
            if documento or (linha and linha[0]):
                log.warning("Documento invalido em %s: %r", caminho.name, linha[0])
            continue

        tipo = str(linha[2] or "").strip().upper()
        if tipo not in TIPOS_FORNECEDOR:
            log.warning("Tipo desconhecido em %s (%s): %r", caminho.name, documento, linha[2])
            continue

        fornecedores.append(
            Fornecedor(
                documento=documento,
                tipo=tipo,
                nome=str(linha[1]).strip() if linha[1] else None,
                nome_fantasia=str(linha[3]).strip() if len(linha) > 3 and linha[3] else None,
            )
        )

    planilha.close()
    return fornecedores


def sincronizar_fornecedores(conexao, fornecedores: Iterable[Fornecedor]) -> int:
    linhas = [f.para_linha() for f in fornecedores]
    if not linhas:
        return 0

    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(linhas), LOTE):
                cursor.executemany(SQL_FORNECEDOR, linhas[inicio : inicio + LOTE])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao gravar fornecedores: {erro}") from erro

    log.info("Banco: %d fornecedor(es) sincronizado(s).", len(linhas))
    return len(linhas)


# ----------------------------------------------------------- escopo da carga


def cnpjs_do_grupo(conexao) -> frozenset[str]:
    """CNPJs das empresas cadastradas, para o filtro de escopo.

    Comparacao por **CNPJ inteiro**, nao por raiz. Chegou-se a cogitar a raiz,
    para reconhecer estabelecimento novo do grupo antes de ele ser cadastrado -
    mas a raiz 10203040 tambem pertencia a COMERCIAL IRMA quando ela ainda nao
    estava cadastrada, e o proprio ERP ja a classificava como cliente naquela
    epoca. Raiz igual nao quer dizer mesma empresa (ela hoje esta cadastrada,
    mas continua tambem no cadastro de fornecedores como CLI - a mesma raiz
    ainda aponta para duas coisas), e o empresas.toml e a lista curada.

    O risco que a raiz tentava cobrir fica com a `cte_fora_escopo`: o que for
    recusado guarda a chave, entao um estabelecimento novo aparece no relatorio
    em vez de sumir.
    """
    try:
        with conexao.cursor() as cursor:
            cursor.execute("SELECT cnpj FROM empresa")
            return frozenset(cnpj.strip() for (cnpj,) in cursor if cnpj)
    except psycopg.Error as erro:
        raise BancoError(f"falha ao ler as empresas do grupo: {erro}") from erro


def separar_por_escopo(
    resumos: Sequence[CteResumo], cnpjs: frozenset[str]
) -> tuple[list[CteResumo], list[CteResumo]]:
    """Divide em (dentro, fora) conforme o destinatario seja do grupo.

    Sem nenhum CNPJ conhecido a divisao e impossivel, e descartar tudo seria a
    pior resposta possivel - some a base inteira em silencio. Nesse caso passa
    tudo adiante e avisa: ficar sem o filtro por uma execucao custa espaco;
    perder os dados custa horas de recoleta.
    """
    if not cnpjs:
        log.warning(
            "Nenhuma empresa cadastrada: o filtro de escopo fica desligado nesta "
            "execucao, para nao descartar a carga inteira."
        )
        return list(resumos), []

    dentro: list[CteResumo] = []
    fora: list[CteResumo] = []
    for resumo in resumos:
        destinatario = (resumo.destinatario_cnpj or "").strip()
        (dentro if destinatario in cnpjs else fora).append(resumo)
    return dentro, fora


def registrar_fora_escopo(conexao, resumos: Sequence[CteResumo]) -> int:
    """Guarda a chave do que o filtro recusou.

    Nao e log: e o que permite provar depois que o descarte foi correto, e o que
    denuncia estabelecimento do grupo ainda nao cadastrado.
    """
    if not resumos:
        return 0

    linhas = [(r.chave, r.data_emissao, r.destinatario_cnpj) for r in resumos]
    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(linhas), LOTE):
                cursor.executemany(SQL_FORA_ESCOPO, linhas[inicio : inicio + LOTE])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao registrar fora de escopo: {erro}") from erro

    return len(linhas)


def chaves_fora_escopo(conexao, chaves: Sequence[str]) -> frozenset[str]:
    """Quais das chaves dadas ja constam como recusadas pelo filtro."""
    if not chaves:
        return frozenset()

    try:
        with conexao.cursor() as cursor:
            cursor.execute(
                "SELECT chave FROM cte_fora_escopo WHERE chave = ANY(%s)", (list(chaves),)
            )
            return frozenset(chave.strip() for (chave,) in cursor)
    except psycopg.Error as erro:
        raise BancoError(f"falha ao consultar o fora de escopo: {erro}") from erro


# -------------------------------------------------------------- incremental


def arquivos_conhecidos(conexao) -> dict[str, tuple[int, datetime]]:
    """Mapa caminho -> (tamanho, modificado_em) do que ja foi processado."""
    try:
        with conexao.cursor() as cursor:
            cursor.execute("SELECT caminho, tamanho, modificado_em FROM arquivo_processado")
            return {caminho: (tamanho, mod) for caminho, tamanho, mod in cursor}
    except psycopg.Error as erro:
        raise BancoError(f"falha ao ler o controle incremental: {erro}") from erro


CAMPOS_CNPJ = frozenset({"tomador_cnpj", "destinatario_cnpj", "remetente_cnpj", "emitente_cnpj"})


TABELAS_CONTAVEIS = frozenset({"cte", "nfe"})


def contar_ctes(
    conexao,
    *,
    de: date,
    ate: date,
    cnpj: str | None = None,
    campo: str | None = None,
    tabela: str = "cte",
) -> int:
    """Quantos CT-e o banco ja tem no periodo - de um CNPJ/papel, ou de todos.

    Comparado com o que a API diz existir, isso responde "esse periodo ja foi
    baixado?" sem nenhum arquivo de controle a mais - e se corrige sozinho,
    porque a resposta vem sempre do estado real do banco.
    """
    if tabela not in TABELAS_CONTAVEIS:
        raise BancoError(f"tabela invalida para contagem: {tabela!r}")

    condicoes = ["data_emissao >= %s", "data_emissao < %s"]
    valores: list[object] = [de, ate + timedelta(days=1)]

    if cnpj:
        if campo not in CAMPOS_CNPJ:
            raise BancoError(f"campo de CNPJ invalido: {campo!r}")
        condicoes.append(f"{campo} = %s")
        valores.append(cnpj)

    try:
        with conexao.cursor() as cursor:
            cursor.execute(
                # As colunas vem da lista fechada acima; os valores sao parametros.
                # A tabela vem da lista fechada acima; os valores sao parametros.
                f"SELECT count(*) FROM {tabela} WHERE {' AND '.join(condicoes)}",  # noqa: S608
                tuple(valores),
            )
            linha = cursor.fetchone()
    except psycopg.Error as erro:
        raise BancoError(f"falha ao contar CT-e: {erro}") from erro

    return int(linha[0]) if linha else 0


def registrar_arquivos(conexao, arquivos: Sequence[tuple[str, int, datetime]]) -> int:
    if not arquivos:
        return 0

    try:
        with conexao.cursor() as cursor:
            for inicio in range(0, len(arquivos), LOTE):
                cursor.executemany(SQL_ARQUIVO, arquivos[inicio : inicio + LOTE])
        conexao.commit()
    except psycopg.Error as erro:
        conexao.rollback()
        raise BancoError(f"falha ao registrar arquivos: {erro}") from erro

    return len(arquivos)
