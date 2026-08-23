-- ============================================================================
--  Preparacao do PostgreSQL para o projeto sieg-cte
--
--  Rode no Query Tool do pgAdmin, conectado como o usuario "postgres".
--
--  NAO execute o arquivo inteiro de uma vez. Ele tem tres blocos que precisam
--  rodar separados:
--
--    PASSO A1  (banco postgres)  cria os dois papeis
--    PASSO A2  (banco postgres)  cria o banco  <- tem que rodar SOZINHO
--    PARTE B   (banco sieg)      permissoes    <- TROCAR DE CONEXAO antes
--
--  Selecione o trecho de cada passo com o mouse e aperte F5: o pgAdmin executa
--  apenas o que estiver selecionado.
--
--  Rodar a Parte B conectado ao banco errado e o engano mais comum aqui: os
--  comandos ate funcionam, mas concedem permissao no banco "postgres" em vez
--  do "sieg", e depois o Power BI enxerga um banco vazio.
--
--  Antes de rodar, troque os dois marcadores TROQUE_SENHA_* por senhas suas.
--  Evite os caracteres @ : / # ? nas senhas: eles teriam que ser escapados na
--  DATABASE_URL do .env, e e facil errar nisso.
-- ============================================================================


-- ============================================================================
--  PARTE A  --  conectado ao banco "postgres"
--
--  Execute os PASSOS A1 e A2 SEPARADAMENTE: selecione so o trecho do passo
--  com o mouse e aperte F5.
--
--  Por que: quando o pgAdmin recebe varios comandos de uma vez, ele os envolve
--  num bloco de transacao - e CREATE DATABASE nao pode rodar dentro de um.
--  O erro e "CREATE DATABASE cannot run inside a transaction block"
--  (SQL state 25001), e ele desfaz TODO o lote junto, inclusive os CREATE ROLE.
-- ============================================================================

-- ---- PASSO A1: os dois papeis (pode selecionar o bloco inteiro) ------------
--
-- Em DO blocks para poder rodar de novo sem erro caso um papel ja exista.
-- Troque as senhas nos dois lugares indicados.

DO $$
BEGIN
    -- Papel que o script de carga usa: e dono do banco e grava.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sieg_app') THEN
        CREATE ROLE sieg_app WITH LOGIN PASSWORD '1234';
        RAISE NOTICE 'Papel sieg_app criado.';
    ELSE
        RAISE NOTICE 'Papel sieg_app ja existia; senha nao alterada.';
    END IF;

    -- Papel que o Power BI usa: so le. Conexao de relatorio circula entre
    -- pessoas, e com este papel ninguem altera dado por engano.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sieg_leitura') THEN
        CREATE ROLE sieg_leitura WITH LOGIN PASSWORD 'CTE1234';
        RAISE NOTICE 'Papel sieg_leitura criado.';
    ELSE
        RAISE NOTICE 'Papel sieg_leitura ja existia; senha nao alterada.';
    END IF;
END $$;

-- Para trocar a senha de um papel que ja existe, use:
--     ALTER ROLE sieg_app WITH PASSWORD 'nova_senha';


-- ---- PASSO A2: o banco (selecione SO estas 4 linhas e aperte F5) ----------
--
-- TEMPLATE template0 evita erro de locale incompativel quando o cluster foi
-- inicializado com um locale diferente de UTF-8.

CREATE DATABASE sieg
    OWNER sieg_app
    ENCODING 'UTF8'
    TEMPLATE template0;


-- ============================================================================
--  >>> PARE AQUI. RECONECTE O QUERY TOOL AO BANCO "sieg". <<<
--
--  No pgAdmin: clique com o botao direito no banco "sieg" (talvez precise dar
--  Refresh em Databases para ele aparecer) e abra um novo Query Tool.
--  GRANT e ALTER DEFAULT PRIVILEGES so valem dentro do banco em que rodam.
-- ============================================================================


-- ============================================================================
--  PARTE B  --  conectado ao banco "sieg"
-- ============================================================================

-- No PostgreSQL 15+ o schema public nao concede mais CREATE a todos. Sem esta
-- linha, o "--criar-schema" falha ao criar as tabelas.
ALTER SCHEMA public OWNER TO sieg_app;

GRANT CONNECT ON DATABASE sieg TO sieg_leitura;
GRANT USAGE ON SCHEMA public TO sieg_leitura;

-- Alcanca o que ja existe (nada ainda, mas deixa o script reaproveitavel).
GRANT SELECT ON ALL TABLES IN SCHEMA public TO sieg_leitura;

-- A linha decisiva: GRANT so alcanca tabelas que JA existem. Sem isto, tudo
-- que o sieg_app criar depois fica invisivel para o sieg_leitura.
ALTER DEFAULT PRIVILEGES FOR ROLE sieg_app IN SCHEMA public
    GRANT SELECT ON TABLES TO sieg_leitura;


-- ============================================================================
--  CONFERENCIA  --  ainda conectado ao banco "sieg"
-- ============================================================================

-- Deve listar sieg_app e sieg_leitura, ambos com rolcanlogin = true.
SELECT rolname, rolcanlogin, rolsuper
  FROM pg_roles
 WHERE rolname LIKE 'sieg%'
 ORDER BY rolname;

-- Deve devolver: current_database = sieg, dono do schema public = sieg_app.
SELECT current_database() AS banco,
       pg_get_userbyid(nspowner) AS dono_do_schema_public
  FROM pg_namespace
 WHERE nspname = 'public';


-- ============================================================================
--  PROXIMO PASSO  --  no terminal, dentro da pasta do projeto
--
--    1. No .env:
--         DATABASE_URL=postgresql://sieg_app:SUA_SENHA@localhost:5432/sieg
--
--    2. .venv\Scripts\python.exe -m sieg_cte --criar-schema
-- ============================================================================
