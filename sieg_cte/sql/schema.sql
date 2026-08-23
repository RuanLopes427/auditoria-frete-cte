-- Esquema da base de CT-e. Idempotente: pode rodar quantas vezes precisar.
--
-- Valores monetarios em numeric(15,2), nunca float: sao dados fiscais e
-- arredondamento binario nao e aceitavel numa conferencia de frete.

CREATE TABLE IF NOT EXISTS empresa (
    cnpj            char(14) PRIMARY KEY,
    nome            text NOT NULL,
    apelido         text,
    codigo          text,
    uf              char(2),
    ativa           boolean NOT NULL DEFAULT true,
    atualizado_em   timestamp NOT NULL DEFAULT now()
);

-- Para bases criadas antes destas colunas existirem.
ALTER TABLE empresa ADD COLUMN IF NOT EXISTS codigo text;
ALTER TABLE empresa ADD COLUMN IF NOT EXISTS uf char(2);

CREATE INDEX IF NOT EXISTS ix_empresa_uf ON empresa (uf);

COMMENT ON TABLE empresa IS
    'CNPJs do grupo. Permite derivar o papel de cada filial no CT-e: a razao social do XML nao serve, pois cada transportadora escreve de um jeito.';

CREATE TABLE IF NOT EXISTS cte (
    chave                   char(44) PRIMARY KEY,
    numero                  text,
    serie                   text,
    data_emissao            timestamp,
    cfop                    text,
    natureza_operacao       text,
    tipo_cte                text,
    uf_inicio               char(2),
    uf_fim                  char(2),
    emitente_cnpj           text,
    emitente_nome           text,
    remetente_cnpj          text,
    remetente_nome          text,
    destinatario_cnpj       text,
    destinatario_nome       text,
    tomador_cnpj            text,
    tomador_nome            text,
    valor_total_prestacao   numeric(15,2),
    valor_receber           numeric(15,2),
    valor_icms              numeric(15,2),
    icms_grupo              text,
    icms_cst                text,
    soma_componentes        numeric(15,2),
    diferenca_componentes   numeric(15,2),
    protocolo               text,
    cancelado               boolean NOT NULL DEFAULT false,
    arquivo_origem          text,
    carregado_em            timestamp NOT NULL DEFAULT now()
);

-- Recortes que o Power BI usa; sem eles a consulta varre a tabela inteira.
CREATE INDEX IF NOT EXISTS ix_cte_data_emissao ON cte (data_emissao);
CREATE INDEX IF NOT EXISTS ix_cte_tomador      ON cte (tomador_cnpj);
CREATE INDEX IF NOT EXISTS ix_cte_emitente     ON cte (emitente_cnpj);
CREATE INDEX IF NOT EXISTS ix_cte_destinatario ON cte (destinatario_cnpj);
CREATE INDEX IF NOT EXISTS ix_cte_remetente    ON cte (remetente_cnpj);
CREATE INDEX IF NOT EXISTS ix_cte_cancelado    ON cte (cancelado) WHERE cancelado;

CREATE TABLE IF NOT EXISTS cte_componente (
    chave   char(44) NOT NULL REFERENCES cte (chave) ON DELETE CASCADE,
    ordem   smallint NOT NULL,
    nome    text NOT NULL,
    valor   numeric(15,2),
    PRIMARY KEY (chave, ordem)
);

COMMENT ON COLUMN cte_componente.nome IS
    'Grafia original do emitente ("Frete Valor" e "FRETE VALOR" convivem). A padronizacao e assunto de uma tabela de-para, nao da extracao.';

CREATE INDEX IF NOT EXISTS ix_componente_nome ON cte_componente (nome);

CREATE TABLE IF NOT EXISTS cte_evento (
    chave        char(44) NOT NULL,
    tipo_evento  text NOT NULL,
    sequencia    text NOT NULL,
    data_evento  timestamp,
    registrado   boolean NOT NULL DEFAULT true,
    carregado_em timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY (chave, tipo_evento, sequencia)
);

COMMENT ON TABLE cte_evento IS
    'Eventos por chave. O 610130 (Comprovante de Entrega) traz a data de entrega, base para medir prazo depois. Os tipos 110111 e 610601 marcam cancelamento.';

CREATE INDEX IF NOT EXISTS ix_evento_tipo ON cte_evento (tipo_evento);

-- `text` e nao `char(14)` como em empresa: o cadastro do ERP traz CPF de 11
-- digitos, e as colunas *_cnpj de cte tambem sao text. Um char(14) completaria
-- o documento com espacos e o join falharia calado.
CREATE TABLE IF NOT EXISTS fornecedor (
    documento     text PRIMARY KEY,
    tipo          text NOT NULL CHECK (tipo IN ('CIF','FOB','CLI')),
    nome          text,
    nome_fantasia text,
    atualizado_em timestamp NOT NULL DEFAULT now()
);

COMMENT ON TABLE fornecedor IS
    'Cadastro de fornecedores do ERP. CIF = o fornecedor paga o frete; FOB = a Distribuidora Exemplo paga; CLI = cliente cadastrado como fornecedor para dar entrada em devolucao, processo da Garantia.';

CREATE INDEX IF NOT EXISTS ix_fornecedor_tipo ON fornecedor (tipo);
CREATE INDEX IF NOT EXISTS ix_fornecedor_raiz ON fornecedor (left(documento, 8))
    WHERE length(documento) = 14;

-- Cabecalho da NF-e. Sem itens de proposito: guardar produto multiplicaria a
-- base por dezenas e nao responde a pergunta do frete. O CFOP e lido dos itens
-- na extracao, mas so para escolher um representante.
CREATE TABLE IF NOT EXISTS nfe (
    chave              char(44) PRIMARY KEY,
    numero             text,
    serie              text,
    data_emissao       timestamp,
    natureza_operacao  text,
    finalidade         text,
    tipo_nf            text,
    cfop               text,
    natureza           text,
    emitente_cnpj      text,
    emitente_nome      text,
    destinatario_cnpj  text,
    destinatario_nome  text,
    valor_total        numeric(15,2),
    arquivo_origem     text,
    carregado_em       timestamp NOT NULL DEFAULT now()
);

COMMENT ON COLUMN nfe.natureza IS
    'VENDA, DEVOLUCAO, TRANSFERENCIA ou OUTRA, do ponto de vista de quem emitiu - e o que o CFOP declara. Gravada e nao calculada porque a regra vive no parser; mudar a regra pede --reprocessar.';

COMMENT ON COLUMN nfe.finalidade IS
    'finNFe da nota. O valor 4 (Devolucao) e o unico jeito FISCAL de saber que houve devolucao: o CT-e nao carrega essa informacao - zero ocorrencias de "devolucao" em natureza_operacao entre 22.804 documentos.';

CREATE INDEX IF NOT EXISTS ix_nfe_destinatario ON nfe (destinatario_cnpj);
CREATE INDEX IF NOT EXISTS ix_nfe_emitente     ON nfe (emitente_cnpj);
CREATE INDEX IF NOT EXISTS ix_nfe_data         ON nfe (data_emissao);
CREATE INDEX IF NOT EXISTS ix_nfe_natureza     ON nfe (natureza);

CREATE TABLE IF NOT EXISTS cte_nfe (
    cte_chave char(44) NOT NULL REFERENCES cte (chave) ON DELETE CASCADE,
    nfe_chave char(44) NOT NULL,
    PRIMARY KEY (cte_chave, nfe_chave)
);

COMMENT ON TABLE cte_nfe IS
    'Notas que cada CT-e diz transportar (infDoc/infNFe/chave). Sem chave estrangeira para nfe de proposito: a nota pode nao ter sido coletada ainda, ou estar fora do escopo, e perder a referencia por isso seria pior que guarda-la solta.';

CREATE INDEX IF NOT EXISTS ix_cte_nfe_nota ON cte_nfe (nfe_chave);

CREATE TABLE IF NOT EXISTS cte_fora_escopo (
    chave             char(44) PRIMARY KEY,
    data_emissao      timestamp,
    destinatario_cnpj text,
    visto_em          timestamp NOT NULL DEFAULT now()
);

COMMENT ON TABLE cte_fora_escopo IS
    'Chaves recusadas pelo filtro de escopo - a auditoria so olha onde o grupo e destinatario. Guarda o minimo para provar que o filtro recusou o que devia e para denunciar estabelecimento do grupo ainda nao cadastrado; sem ela o descarte seria silencioso e definitivo.';

CREATE INDEX IF NOT EXISTS ix_fora_escopo_dest ON cte_fora_escopo (destinatario_cnpj);

CREATE TABLE IF NOT EXISTS arquivo_processado (
    caminho       text PRIMARY KEY,
    tamanho       bigint NOT NULL,
    modificado_em timestamp NOT NULL,
    processado_em timestamp NOT NULL DEFAULT now()
);

COMMENT ON TABLE arquivo_processado IS
    'Controle incremental: uma filial gera ~8000 arquivos/mes, entao reler tudo a cada execucao deixa de ser viavel conforme o historico cresce.';

-- Marca o que ja foi avisado por e-mail. A chave primaria inclui a divergencia
-- de proposito: se um CT-e mudar de classificacao - o remetente entra no
-- cadastro como CIF e ele deixa de ser 'Remetente fora do cadastro' e vira
-- 'CIF cobrado indevidamente' - isso e fato novo e merece aviso novo, sem
-- apagar o registro do aviso anterior.
CREATE TABLE IF NOT EXISTS aviso_divergencia (
    chave       char(44) NOT NULL,
    divergencia text NOT NULL,
    enviado_em  timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY (chave, divergencia)
);

COMMENT ON TABLE aviso_divergencia IS
    'Divergencias ja comunicadas por e-mail. Sem chave estrangeira para cte de proposito: a marca precisa sobreviver ao CT-e ser apagado e recoletado, senao o mesmo aviso sairia de novo. E a unica coisa que impede a rotina de reenviar o mesmo alerta a cada execucao.';

-- Papel ja resolvido, para o Power BI nao replicar a regra.
CREATE OR REPLACE VIEW vw_cte AS
SELECT
    c.*,
    e.cnpj    AS empresa_cnpj,
    e.nome    AS empresa_nome,
    e.apelido AS empresa_apelido,
    e.codigo  AS empresa_codigo,
    e.uf      AS empresa_uf,
    concat_ws(', ',
        CASE WHEN c.tomador_cnpj      = e.cnpj THEN 'Tomador'      END,
        CASE WHEN c.destinatario_cnpj = e.cnpj THEN 'Destinatario' END,
        CASE WHEN c.remetente_cnpj    = e.cnpj THEN 'Remetente'    END,
        CASE WHEN c.emitente_cnpj     = e.cnpj THEN 'Emitente'     END
    ) AS papel
FROM cte c
JOIN empresa e
  ON e.cnpj IN (c.tomador_cnpj, c.destinatario_cnpj, c.remetente_cnpj, c.emitente_cnpj);

COMMENT ON VIEW vw_cte IS
    'Um CT-e aparece uma vez por filial do grupo envolvida nele. Para totais de valor, filtre por empresa_cnpj ou use a tabela cte direto.';

-- A visao da auditoria: uma linha por CT-e de entrada, ja classificada.
--
-- Ao contrario da vw_cte, nao duplica - o recorte e uma ponta so (somos
-- destinatarios), entao somar valor aqui e seguro.
-- DROP antes do CREATE porque `CREATE OR REPLACE VIEW` recusa remover coluna, e
-- esta visao ainda esta ganhando forma. A vw_cte nao leva DROP de proposito: o
-- Power BI ja aponta para ela.
DROP VIEW IF EXISTS vw_frete_entrada;

CREATE VIEW vw_frete_entrada AS
WITH raiz_fornecedor AS (
    -- Segundo nivel de casamento, para pegar outro estabelecimento do mesmo
    -- fornecedor - um fornecedor emite por um CNPJ que nao esta no cadastro, mas a
    -- raiz esta. Raiz com mais de um tipo fica de fora: chutar entre CIF e FOB
    -- inverteria a conclusao da auditoria. A coluna fornecedor_origem diz
    -- quando o casamento veio por aqui, para a conferencia nao ficar cega.
    SELECT left(documento, 8) AS raiz, min(tipo) AS tipo
    FROM fornecedor
    WHERE length(documento) = 14
    GROUP BY 1
    HAVING count(DISTINCT tipo) = 1
)
SELECT
    c.chave,
    c.numero,
    c.data_emissao,
    c.cfop,
    c.uf_inicio,
    c.uf_fim,
    c.valor_total_prestacao,
    c.cancelado,
    c.emitente_cnpj,
    c.emitente_nome,
    e.cnpj                                           AS filial_cnpj,
    e.apelido                                        AS filial_apelido,
    e.codigo                                         AS filial_codigo,
    e.uf                                             AS filial_uf,
    c.remetente_cnpj                                 AS fornecedor_cnpj,
    coalesce(f.nome_fantasia, f.nome, c.remetente_nome) AS fornecedor_nome,
    CASE
        -- Filial do grupo nao e fornecedor. Sem esta linha ela herdaria o tipo
        -- pela raiz, porque a COMERCIAL IRMA divide a raiz 10203040 e esta no
        -- cadastro do ERP como CLI.
        WHEN rem.cnpj IS NOT NULL THEN 'FILIAL DO GRUPO'
        ELSE coalesce(f.tipo, rf.tipo, 'NAO CADASTRADO')
    END                                              AS fornecedor_tipo,
    CASE
        WHEN rem.cnpj    IS NOT NULL THEN 'filial'
        WHEN f.documento IS NOT NULL THEN 'documento'
        WHEN rf.tipo     IS NOT NULL THEN 'raiz'
        ELSE 'nao cadastrado'
    END                                              AS fornecedor_origem,
    (t.cnpj IS NOT NULL)                             AS frete_do_grupo,
    nota.chave                                       AS nfe_chave,
    nota.numero                                      AS nfe_numero,
    nota.valor_total                                 AS nfe_valor,
    nota.natureza_operacao                           AS nfe_natureza_operacao,
    CASE
        -- A NF-e declara a operacao; o resto e inferencia. Quando ela existe,
        -- manda. `natureza` vem do ponto de vista de quem emitiu: a venda de um
        -- fornecedor e a nossa compra.
        WHEN nota.natureza = 'DEVOLUCAO'      THEN 'DEVOLUCAO'
        WHEN nota.natureza = 'TRANSFERENCIA'  THEN 'TRANSFERENCIA'
        WHEN nota.natureza = 'VENDA'          THEN 'COMPRA'
        WHEN rem.cnpj IS NOT NULL                 THEN 'TRANSFERENCIA'
        WHEN coalesce(f.tipo, rf.tipo) = 'CLI'    THEN 'DEVOLUCAO DE CLIENTE'
        WHEN coalesce(f.tipo, rf.tipo) IN ('CIF','FOB') THEN 'COMPRA'
        ELSE 'INDEFINIDO'
    END                                              AS operacao,
    CASE WHEN nota.chave IS NOT NULL THEN 'nota' ELSE 'inferida' END AS operacao_origem,
    CASE
        -- Transferencia entre filiais nao tem fornecedor para cobrar.
        WHEN rem.cnpj IS NOT NULL THEN NULL
        -- O alvo do projeto: combinou CIF e mesmo assim cobrou o frete de nos.
        WHEN coalesce(f.tipo, rf.tipo) = 'CIF' AND t.cnpj IS NOT NULL
            THEN 'CIF cobrado indevidamente'
        -- Combinou FOB (o frete e nosso) e o CT-e saiu com outro tomador. O
        -- rotulo fala do DOCUMENTO, nao de quem pagou no fim: se o fornecedor
        -- adiantou e repassou na nota, o custo chega igual - e isso o CT-e nao
        -- mostra. Separado em dois porque sao situacoes diferentes.
        WHEN coalesce(f.tipo, rf.tipo) = 'FOB' AND t.cnpj IS NULL
             AND c.tomador_cnpj = c.remetente_cnpj
            THEN 'FOB emitido contra o fornecedor'
        WHEN coalesce(f.tipo, rf.tipo) = 'FOB' AND t.cnpj IS NULL
            -- Nem nos, nem o fornecedor: costuma ser transportadora
            -- subcontratando outra (redespacho).
            THEN 'FOB emitido contra terceiro'
        WHEN f.documento IS NULL AND rf.tipo IS NULL
            THEN 'Remetente fora do cadastro'
    END                                              AS divergencia
FROM cte c
-- O escopo sai do empresas.toml, por CNPJ inteiro: raiz igual nao quer dizer
-- mesma empresa (a raiz 10203040 tambem esta no cadastro de fornecedores,
-- via a COMERCIAL IRMA, que hoje e filial cadastrada mas ainda aparece la
-- como CLI - a mesma raiz aponta para as duas coisas ao mesmo tempo).
JOIN empresa e             ON e.cnpj = c.destinatario_cnpj
LEFT JOIN empresa t        ON t.cnpj = c.tomador_cnpj
LEFT JOIN empresa rem      ON rem.cnpj = c.remetente_cnpj
LEFT JOIN fornecedor f     ON f.documento = c.remetente_cnpj
LEFT JOIN raiz_fornecedor rf
       ON f.documento IS NULL AND rf.raiz = left(c.remetente_cnpj, 8)
-- LATERAL porque um CT-e pode transportar mais de uma nota (media medida: 1,24)
-- e a visao precisa continuar com uma linha por CT-e. Pega a de maior valor,
-- que e a que representa a carga.
LEFT JOIN LATERAL (
    SELECT n.*
    FROM cte_nfe ln
    JOIN nfe n ON n.chave = ln.nfe_chave
    WHERE ln.cte_chave = c.chave
    ORDER BY n.valor_total DESC NULLS LAST, n.chave
    LIMIT 1
) nota ON true
WHERE NOT c.cancelado;

COMMENT ON VIEW vw_frete_entrada IS
    'Auditoria de frete de fornecedor: uma linha por CT-e em que o grupo e destinatario. `divergencia` = CIF cobrado indevidamente e o objetivo do projeto. `operacao` e inferencia a partir do cadastro - o CT-e nao declara devolucao (zero ocorrencias em natureza_operacao entre 22.804 documentos).';
