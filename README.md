# auditoria-frete-cte

Pipeline que extrai CT-e e NF-e do cofre fiscal do SIEG, carrega num PostgreSQL
(hospedado no Supabase) e classifica cada operação de entrada para auditar
frete de fornecedor — especificamente, achar fornecedor que negociou **CIF**
(frete por conta dele) e mesmo assim acabou com o CT-e cobrando da empresa
destinatária.

Automação: **GitHub Actions**, rodando na nuvem, gravando direto no Supabase.
Não depende de nenhuma máquina ligada.

> **Sobre este repositório.** É a versão pública de um sistema que roda em
> produção numa distribuidora de autopeças. Todo identificador foi
> substituído por dado sintético — CNPJs, razões sociais, códigos de filial
> e chaves de acesso nos testes são fictícios, e nenhum número de auditoria
> (valores de frete, divergências encontradas) aparece aqui. O código do
> pipeline é o mesmo; o que saiu foi dado da empresa.
>
> Por isso alguns arquivos citados no histórico do projeto não estão aqui:
> os XMLs reais, o cadastro de filiais (`empresas.toml`), o cadastro de
> fornecedores (`fornecedores.xlsx`) e a correspondência com o suporte do
> SIEG. O que está versionado roda e passa nos testes sem nenhum deles.

## Sumário

- [O problema e o objetivo](#o-problema-e-o-objetivo)
- [Arquitetura, em uma frase por peça](#arquitetura-em-uma-frase-por-peça)
- [Pipeline ponta a ponta](#pipeline-ponta-a-ponta)
- [A API do SIEG: dois hosts, uma pegadinha central](#a-api-do-sieg-dois-hosts-uma-pegadinha-central)
- [Banco de dados](#banco-de-dados)
- [A view `vw_frete_entrada`, o objetivo do projeto](#a-view-vw_frete_entrada-o-objetivo-do-projeto)
- [CLI (`python -m sieg_cte`)](#cli-python--m-sieg_cte)
- [Scripts](#scripts)
- [Automação em nuvem (GitHub Actions)](#automação-em-nuvem-github-actions)
- [Aviso por e-mail (`python -m sieg_cte.aviso`)](#aviso-por-e-mail-python--m-sieg_cteaviso)
- [Configuração](#configuração)
- [Instalação e uso local](#instalação-e-uso-local)
- [Testes](#testes)
- [Estrutura do repositório](#estrutura-do-repositório)
- [Limitações conhecidas](#limitações-conhecidas)

---

## O problema e o objetivo

Alguns fornecedores da Distribuidora Exemplo negociam o frete como **CIF** — o
fornecedor paga o transporte, o preço da mercadoria já embute esse custo.
Quem emite o CT-e é a **transportadora**, não o fornecedor — o fornecedor só
entra na história como quem deveria ter contratado e pago esse frete,
segundo o combinado. Na prática, o CT-e às vezes sai com a Distribuidora Exemplo como
tomadora mesmo assim, e o erro pode nascer em dois lugares diferentes: o
próprio fornecedor indica errado na nota fiscal quem paga o frete (deveria
ser CIF, sai FOB), ou o fornecedor indica certo e é a transportadora que
erra ao emitir o CT-e, colocando a Distribuidora Exemplo como tomadora de um frete que
não era dela. Os dois casos produzem o mesmo sintoma — o CT-e cobrando de
quem não deveria pagar — e sem cruzar CT-e contra o cadastro de
fornecedores isso passa despercebido.

O comentário do próprio banco de dados resume o objetivo (`schema.sql`,
`COMMENT ON VIEW vw_frete_entrada`):

> "Auditoria de frete de fornecedor: uma linha por CT-e em que o grupo é
> destinatário. `divergencia` = CIF cobrado indevidamente é o objetivo do
> projeto."

O que o projeto entrega não é um achado único, e sim **monitoramento
contínuo**: a cada execução, todo CT-e novo que chega passa pela mesma regra,
sem ninguém precisar conferir documento a documento.

O escopo é deliberadamente estreito: só CT-e em que **a empresa é
destinatária**. O restante do tráfego do Cofre (a empresa como remetente —
frete de saída, acompanhado por outro caminho) é descartado na carga — ver
[O filtro de escopo](#o-filtro-de-escopo).

## Arquitetura, em uma frase por peça

| Peça | Papel |
|---|---|
| **SIEG (Cofre)** | Vault fiscal de terceiros — recebe CT-e e NF-e da Distribuidora Exemplo automaticamente, via certificado digital, do lado do SIEG |
| **API SIEG Engine** | `https://api.sieg.com/api/v1` — a fonte que este projeto consome; autenticação em dois níveis (JWT + chave de painel) |
| **`sieg_cte/` (pacote Python)** | Cliente HTTP, parser de XML, carga no banco — o que baixa, entende e grava o dado |
| **PostgreSQL / Supabase** | Onde o dado fica — 10 tabelas + 2 views |
| **GitHub Actions** | Executa a coleta na nuvem, sem depender de máquina ligada |
| **Power BI / consultas diretas** | Como o dado é consumido — a `vw_frete_entrada` é o ponto de entrada da auditoria |

## Pipeline ponta a ponta

```
SIEG (Cofre)
   │  POST /api/v1/baixar-xmls  (paginado, 50 docs/página, 2 req/min)
   ▼
sieg_cte/client.py   — autenticação, paginação, retry/backoff
   │  bytes de um ZIP (ou array Base64 — os dois formatos são aceitos)
   ▼
sieg_cte/storage.py  — grava a página crua em disco (saida/api/.../pagina_NNNNNN.zip)
   │
   ▼
sieg_cte/parser.py   — CT-e, NF-e e eventos, por tag local (ignora namespace)
   │  CteResumo / NfeResumo / EventoCte
   ▼
sieg_cte/banco.py    — filtro de escopo, upsert idempotente por chave
   │
   ▼
PostgreSQL (Supabase) — 10 tabelas + 2 views
   │
   ├──▶ Power BI  /  scripts/situacao.py  /  consulta SQL direta
   │
   ▼
sieg_cte/aviso.py    — e-mail dos CT-e novos com "CIF cobrado indevidamente"
```

Os dois eixos de data que a API aceita, e quando cada um é usado
(`client.py::_filtros`):

- **emissão** (`DataEmissaoInicio/Fim`) — a data própria do documento; serve
  para reconstrução histórica (`--de`/`--ate`), não para "o que é novo" (um
  CT-e emitido ontem pode só chegar ao Cofre hoje).
- **upload** (`DataUploadInicio/Fim`) — data de chegada ao Cofre; é o eixo da
  rotina diária (`--upload-de`/`--upload-ate`), porque documento atrasado é
  pego pela chegada recente, independente de quando foi emitido.

## A API do SIEG: dois hosts, uma pegadinha central

Existem duas APIs publicadas no mesmo host (`api.sieg.com`): a **legada**
(`/BaixarXmls`, autenticação por `?api_key=` na query string) e a **Engine**
(`/api/v1/...`, autenticação por JWT). Só a Engine é usada — a legada está
documentada em `docs/API.md` como "não usar" e o cliente HTTP fala só com
ela.

**Autenticação em dois níveis** (`sieg_cte/auth.py`):

```
POST /api/v1/create-jwt
    X-Client-Id: <ClientId>
    X-Secret-Key: <SecretKey>
→ {"Token": "eyJ..."}     válido 24h
```

As rotas de dado então exigem **os dois** headers juntos:
`Authorization: Bearer <JWT>` + `X-Api-Key: <chave do painel>`. O JWT é
cacheado em `.tokens.json` (gitignored) e só reemitido quando falta menos de
1h de validade — reemitir a cada chamada custaria metade do orçamento de
vazão só em autenticação.

**Limite de vazão: 2 requisições por minuto, 50 documentos por página**
(`client.py::REQUISICOES_POR_MINUTO`, `MAX_TAKE`). É o gargalo de todo o
projeto — cada decisão de frequência de automação parte desse número. O
espaçamento real entre chamadas é 31,5s (`INTERVALO_MINIMO`, 5% de folga
sobre o teórico).

**Cinco comportamentos reais do servidor**, medidos e documentados no
docstring de `client.py` e em `docs/API.md`, cada um com um workaround no
código:

1. **A resposta é um ZIP cru** (`application/zip`, membros `xml_1.xml`,
   `xml_2.xml`...), não o array de Base64 que o Swagger ainda descreve —
   `client.py` aceita os dois formatos.
2. **Período vazio devolve HTTP 404** com `"Nenhum arquivo XML localizado."`
   — tratado como resultado vazio, não como erro (senão todo dia sem frete
   quebraria a rotina).
3. **`BaixarEventos: true` corrompe a consulta por emissão** — medido: um dia
   real devolveu 168 de 259 documentos com eventos ligados, outro devolveu
   zero de 55. Por isso `paginas()` mantém `com_eventos=False` sempre, e
   eventos vêm de uma segunda rota (`/baixar-eventos`).
4. **O filtro de emissão ignora a hora** — pedir 08:00–11:59 de um dia com
   259 documentos devolve 404 mesmo havendo 82 documentos nesse intervalo.
   Só o dia inteiro funciona.
5. **Um 401 avulso pode aparecer com token ainda válido por 20h** — o
   cliente renova o JWT uma vez e repete a chamada antes de desistir
   (`client.py::_post`, o flag `renovar_jwt`).

**A rota de eventos exige `TipoEvento` explícito** (0 ou omitido devolve
`HTTP 400`), e o código que de fato funciona para cancelamento de CT-e é o
padrão **SEFAZ `110111`** — o código que a própria documentação do SIEG
lista para isso, `610601`, devolve 404 na prática. O cliente consulta os
dois (`client.py::TIPOS_EVENTO_CTE = (110111, 610601, 610130)`) porque uma
chamada a mais é barata comparada a perder um cancelamento.

**Paginação por `Skip`, sem filtro de "o que falta"** — o servidor mantém
ordenação estável entre chamadas idênticas, o que torna o `Skip`
sequencial confiável. Uma chave pode aparecer mais de uma vez entre páginas
vizinhas (medido: 1677 registros para 1511 chaves distintas num dia real) —
a deduplicação acontece na carga, por chave.

## Banco de dados

PostgreSQL, hoje hospedado no **Supabase** (Session Pooler, porque conexão
direta é só IPv6 no plano gratuito). Aplicar/atualizar o schema:

```bash
python -m sieg_cte --criar-schema
```

Idempotente — pode rodar quantas vezes precisar (`sql/schema.sql` usa
`IF NOT EXISTS`/`OR REPLACE`/`DROP IF EXISTS`, nunca um `CREATE` puro).
Regra de projeto declarada no topo do schema: **valores monetários são
sempre `numeric(15,2)`, nunca float** — "são dados fiscais e arredondamento
binário não é aceitável numa conferência de frete."

Estado medido em 22/08/2026: **50 MB**, 19 empresas cadastradas, período de
CT-e cobrindo 03/07 a 22/08/2026.

### As 10 tabelas

| Tabela | Chave primária | Papel |
|---|---|---|
| `empresa` | `cnpj char(14)` | CNPJs do grupo — 19 cadastradas. Resolve o papel de cada filial no CT-e, já que a razão social do XML varia por transportadora |
| `cte` | `chave char(44)` | O CT-e em si — 27 colunas, incluindo `soma_componentes`/`diferenca_componentes` (a soma da composição de frete deve bater com `valor_total_prestacao`) |
| `cte_componente` | `(chave, ordem)`, FK→`cte` `ON DELETE CASCADE` | Parcelas da composição do frete ("FRETE VALOR", "GRIS"...), mantidas como o emitente escreveu — "a padronização é assunto de uma tabela de-para, não da extração" |
| `cte_evento` | `(chave, tipo_evento, sequencia)` — **sem FK para `cte`** | Cancelamento e comprovante de entrega (610130) |
| `fornecedor` | `documento text` (aceita CPF de 11 dígitos) | Cadastro do ERP — `tipo` é `CIF`/`FOB`/`CLI` (`CHECK` no banco). `CLI` existe porque cliente que devolve mercadoria é cadastrado como fornecedor para dar entrada, processo da Garantia |
| `nfe` | `chave char(44)` | Cabeçalho da NF-e — sem itens de propósito. `natureza` (VENDA/DEVOLUCAO/TRANSFERENCIA/OUTRA) é **gravada, não calculada em consulta** — a regra vive no parser, então mudar a regra pede `--reprocessar` |
| `cte_nfe` | `(cte_chave, nfe_chave)`, FK→`cte` — **sem FK para `nfe`** | Vínculo N-para-N: um CT-e pode transportar mais de uma NF-e (medido: até 22 notas num único CT-e; média 1,24). Sem FK para `nfe` de propósito — a nota pode ainda não ter sido coletada |
| `cte_fora_escopo` | `chave char(44)` | O que o filtro de escopo recusou — prova que o descarte foi correto e denuncia filial do grupo ainda não cadastrada |
| `arquivo_processado` | `caminho text` | Controle incremental — evita reler o que já foi processado |
| `aviso_divergencia` | `(chave, divergencia)` — **sem FK para `cte`** | O que já foi comunicado por e-mail. A divergência entra na chave primária porque um CT-e pode mudar de classificação (o remetente entra no cadastro e ele passa de `Remetente fora do cadastro` para `CIF cobrado indevidamente`), e isso é fato novo. Sem FK de propósito: a marca precisa sobreviver ao CT-e ser apagado e recoletado, senão o mesmo aviso sairia de novo |

### As 2 views

**`vw_cte`** — uma linha por CT-e **por filial envolvida** (duplica se mais
de uma empresa do grupo aparece no mesmo CT-e). Power BI já aponta para ela;
por isso ela nunca leva `DROP`, só `CREATE OR REPLACE`. Somar valor direto
nela sem filtrar por `empresa_cnpj` conta frete duplicado.

**`vw_frete_entrada`** — a view da auditoria, descrita na próxima seção.

## A view `vw_frete_entrada`, o objetivo do projeto

Uma linha por CT-e em que uma empresa do grupo é **destinatária**, já
classificado. Ao contrário da `vw_cte`, não duplica — o `JOIN` com `empresa`
é por chave única, então somar valor nela é seguro.

**Como o fornecedor é resolvido**, em ordem:
1. CNPJ exato contra `fornecedor.documento`.
2. Se não achou, a **raiz** do CNPJ (8 primeiros dígitos) contra
   `fornecedor`, mas só se todos os fornecedores daquela raiz tiverem o
   **mesmo tipo** — existe para pegar outro estabelecimento do mesmo
   fornecedor (ex.: um fornecedor emite por um CNPJ que não está cadastrado, mas
   a raiz está), e a exigência de tipo único existe porque "chutar entre CIF
   e FOB inverteria a conclusão da auditoria".
3. Se o remetente é uma **filial do grupo**, marca `'FILIAL DO GRUPO'` em
   vez de herdar tipo por raiz — necessário porque a raiz `10203040` também
   pertence à Comercial Irmã, cadastrada no ERP como `CLI`, e sem essa
   distinção o remetente-filial herdaria essa classificação por engano.

**Como a operação é classificada**: se o CT-e tem uma NF-e vinculada (via
`cte_nfe`, pegando a de **maior valor** quando há mais de uma), a
`natureza` gravada na NF-e manda — é fato fiscal, não inferência. Sem NF-e
vinculada, a operação é inferida do tipo de fornecedor
(`operacao_origem` diz qual dos dois caminhos foi usado). Medido: o CT-e
sozinho **não tem** essa informação — zero ocorrências de "devolução" em
`natureza_operacao` entre 22.804 documentos reais.

**A regra de divergência**, exata, do `schema.sql`:

```sql
CASE
    WHEN rem.cnpj IS NOT NULL THEN NULL                      -- transferência entre filiais
    WHEN tipo = 'CIF' AND t.cnpj IS NOT NULL
        THEN 'CIF cobrado indevidamente'                     -- <- o alvo do projeto
    WHEN tipo = 'FOB' AND t.cnpj IS NULL
         AND c.tomador_cnpj = c.remetente_cnpj
        THEN 'FOB emitido contra o fornecedor'
    WHEN tipo = 'FOB' AND t.cnpj IS NULL
        THEN 'FOB emitido contra terceiro'                   -- provável redespacho
    WHEN f.documento IS NULL AND rf.tipo IS NULL
        THEN 'Remetente fora do cadastro'
END
```

Sem `ELSE` — qualquer caso não coberto (por exemplo, CIF corretamente pago
pelo fornecedor) fica `NULL`, sem divergência. Os rótulos de FOB descrevem
**o documento**, não quem pagou de fato: se o fornecedor adiantou o frete e
repassou no preço da nota, o custo chega igual, e isso o CT-e não mostra —
por isso são dois rótulos, não um.

Na prática, a maior parte do volume não tem divergência nenhuma. Entre as
que aparecem, `Remetente fora do cadastro` costuma ser a mais numerosa — e
ela não é um erro de cobrança, é uma lacuna de cadastro: sem saber se aquele
fornecedor combinou CIF ou FOB, o CT-e dele simplesmente não pode ser
auditado. Por isso a lista de remetentes sem cadastro vem ordenada por valor
de frete em `scripts/situacao.py`: ela diz onde cadastrar rende mais.

> Os números reais de cada categoria são resultado de auditoria interna e
> não fazem parte deste repositório público.

### O filtro de escopo

`banco.py::separar_por_escopo` divide todo CT-e/NF-e baixado em "dentro" e
"fora" pelo `destinatario_cnpj`, comparado ao **CNPJ inteiro** (não à
raiz) contra `empresa`. A comparação foi deliberadamente feita por CNPJ
completo, e não por raiz — quando a Comercial Irmã (raiz `10203040`, hoje uma
filial cadastrada) ainda não estava em `empresa`, ela já aparecia no
cadastro de fornecedores como `CLI`; casar por raiz teria puxado esse tipo
de ambiguidade para dentro do filtro de escopo. CNPJ completo evita esse
risco de forma geral, independente de quem estiver ou não cadastrado no
momento.

Se `empresa` estiver vazia, o filtro **se desliga** e passa tudo para
dentro — descartar a carga inteira por falta de cadastro seria pior que
rodar sem filtro por uma execução. O que é recusado vai para
`cte_fora_escopo` — não é log, é o que permite provar depois que o descarte
foi correto e denunciar filial do grupo ainda não cadastrada.

**Assimetria conhecida**: para CT-e, o que é recusado é persistido em
`cte_fora_escopo`. Para NF-e, `separar_nfes_por_escopo` também separa, mas
o lado "fora" é apenas descartado — não existe uma `nfe_fora_escopo`. Ver
[Limitações conhecidas](#limitações-conhecidas).

## CLI (`python -m sieg_cte`)

```
python -m sieg_cte --cnpj 00000000000000 --de 2026-08-01 --ate 2026-08-31
```

| Flag | Efeito |
|---|---|
| `--pasta CAMINHO` | Lê XMLs de um diretório/`.xml`/`.zip` em vez de chamar a API. Repetível |
| `--cnpj` | CNPJ (14 dígitos). Opcional no modo API — sem ele, a consulta traz o Cofre inteiro |
| `--de` / `--ate` | Intervalo por **data de emissão** |
| `--upload-de` / `--upload-ate` | Intervalo por **data de chegada ao Cofre** — o eixo da rotina diária |
| `--saida` | Pasta de destino (padrão `./saida`) |
| `--papel` | `todos`\|`tom`\|`dest`\|`rem`\|`emit` — papel do `--cnpj` no CT-e |
| `--sem-eventos` | Não baixa eventos (sem eles não dá para marcar cancelamento) |
| `--organizar` | Com `--pasta`: também copia XMLs para `CNPJ/ano/mes` |
| `--banco` | Carrega no PostgreSQL de `DATABASE_URL` |
| `--sem-planilha` | Não gera `.xlsx`/`.csv` — usado na execução agendada |
| `--reprocessar` | Ignora o controle incremental, relê tudo |
| `--criar-schema` | Aplica `schema.sql` e sincroniza `empresas.toml` |
| `--xml-type` | Código do tipo de documento (padrão `2` = CT-e; `1` = NF-e) |
| `-v` / `--verbose` | Log em DEBUG |

**Modos de execução** (`cli.py::executar`): `--criar-schema` tem prioridade;
senão, `--pasta` cai no modo pasta; senão, modo API. No modo API, `--de/--ate`
percorre dia a dia (histórico); `--upload-de/--upload-ate` faz uma passada só
na janela (rotina diária).

**Códigos de saída**: `2` — argumentos inválidos ou configuração ausente;
`1` — falha de banco, falha de API, ou o **alarme de silêncio** (nenhum
documento chegou num dia útil — o único sinal de falha silenciosa, já que a
API é a fonte única, sem um segundo caminho para comparar); `130` —
interrompido (`Ctrl+C`); `0` — sucesso.

## Scripts

| Script | O que faz | Chama a API? |
|---|---|---|
| `scripts/probe_engine.py` | Diagnóstico manual contra a API real — token, contagem, formato de resposta | Sim |
| `scripts/situacao.py` | Painel de leitura: cobertura por dia, por filial, a auditoria (divergências, lista nominal de "CIF cobrado indevidamente"), fornecedores sem cadastro, `cte_fora_escopo`, `vw_cte` vs. `cte`, validade do token, alarmes do log | Não |
| `scripts/migrar_nuvem.py` | Backup (`--somente-backup`) ou migração completa local→Supabase, com conferência de contagem por tabela | Não (só bancos) |
| `scripts/recortar_escopo.py` | Apaga do banco o CT-e fora do escopo — **irreversível**, com `--confirmar` obrigatório e recomendação de backup antes | Não |
| `scripts/importar_fornecedores.py` | Carrega `fornecedores.xlsx` (cadastro do ERP) na tabela `fornecedor` | Não |
| `scripts/preparar_banco.sql` | Bootstrap manual do PostgreSQL local (roles `sieg_app`/`sieg_leitura`, banco `sieg`) — rodar em três blocos separados no pgAdmin | Não (SQL puro) |

## Automação em nuvem (GitHub Actions)

`.github/workflows/extrair.yml` — **único método em produção**. Grava direto
no Supabase; não depende de nenhuma máquina ligada.

Dois agendamentos (`on.schedule`), cada um cobrindo um tipo de documento:

| | Frequência | Horário (Brasília) | Janela |
|---|---|---|---|
| CT-e | 1×/dia, todo dia | 07:00 | 3 dias (`dias=2`, conta para trás) |
| NF-e | 1×/dia, só dias úteis | 11:00 | 3 dias |

CT-e e NF-e rodam em frequências diferentes de propósito: CT-e é o dado
primário (custo do frete), NF-e é dado de apoio (classifica a operação) —
menor volume, não compensa gastar minuto de fim de semana.

**Por que a janela é de 3 dias**: o campo de data de chegada do SIEG pode
ficar registrado com uma data anterior a quando o documento fica de fato
consultável por esta API. Com janela curta demais, esse atraso faz o
documento escapar para sempre — a próxima execução já não olha tão para
trás.

**Orçamento de minutos** (comentário do próprio `extrair.yml`, com volume
médio real medido de ~22 dias de agosto): CT-e ~1.143 min/mês, NF-e ~330
min/mês, total **~1.473 min/mês** contra o limite gratuito de 2.000 min/mês
em repositório privado (~26% de margem). Um teste real da janela de 3 dias
mediu 67 min numa única execução — acima do previsto, atribuído a um
backlog de documentos represados por uma interrupção do Cofre em 18–20/08
(ver [Limitações conhecidas](#limitações-conhecidas)); o uso real precisa
ser acompanhado em Settings → Billing do GitHub.

Os dois passos (`Baixar CT-e`/`Baixar NF-e`) dividem o mesmo job e o mesmo
`concurrency` group — o limite de 2 req/min é do lado do SIEG, não do
GitHub, então duas coletas simultâneas disputariam a mesma cota. A condição
de cada step usa `!cancelled()` em vez do padrão: sem isso, se o CT-e falhar
(o alarme de silêncio, saída 1), o GitHub pularia o step de NF-e por
padrão; `!cancelled()` deixa os dois independentes, mas ainda para tudo se
alguém cancelar a execução manualmente.

Disparo manual: aba **Actions → Extração de CT-e e NF-e → Run workflow**,
com `tipo` (`ambos`/`cte`/`nfe`) e `dias`.

## Aviso por e-mail (`python -m sieg_cte.aviso`)

Terceiro passo do mesmo workflow, depois das duas cargas. A `vw_frete_entrada`
já sabe qual CT-e cobrou frete de quem tinha combinado pagar, mas alguém
precisa abrir o Power BI para ver — aqui o achado vai atrás da pessoa.

```bash
python -m sieg_cte.aviso              # confere, envia e marca
python -m sieg_cte.aviso --simular    # mostra o que enviaria, sem enviar nem marcar
```

O que ele faz: consulta a `vw_frete_entrada` por
`divergencia = 'CIF cobrado indevidamente'`, descarta o que já consta em
`aviso_divergencia`, e se sobrar alguma coisa envia **um** e-mail com todas —
em texto e HTML, com fornecedor, CNPJ, número do CT-e, emissão, filial
(apelido + código do ERP), valor do frete, nota fiscal vinculada quando
existe, transportadora emitente e a chave de 44 dígitos.

**O e-mail não explica nada** — abre direto na lista e fecha no total. É
decisão de quem recebe: o destino é a auditoria, que faz essa conferência
diariamente e não precisa que se explique o que é CIF nem por que a cobrança
está indevida. Ao mexer no texto, manter essa régua.

**Envia primeiro, marca depois.** Se o SMTP falhar, nada é marcado e a
próxima execução tenta de novo: o risco vira "aviso repetido", nunca "aviso
perdido". Perder o achado seria o único erro grave aqui.

Na maioria das execuções não há nada novo e **nenhum e-mail sai** — o passo
custa uma consulta ao banco. Sem os secrets de SMTP o passo **reprova de
propósito**: aviso que falha calado é pior que aviso nenhum, porque passa a
impressão de que está tudo certo.

O `--divergencia` aceita qualquer outro rótulo da view (`FOB emitido contra
o fornecedor`, `Remetente fora do cadastro`...), mas o workflow só dispara o
alvo do projeto — as outras têm volume bem maior e viram ruído num e-mail
diário.

## Configuração

Variáveis de ambiente (`.env`, a partir de `.env.example`):

| Variável | Uso |
|---|---|
| `SIEG_API_KEY` | Chave do painel SIEG — vai no header `X-Api-Key` |
| `SIEG_SAIDA` | Pasta de saída das planilhas (padrão `saida`) |
| `DATABASE_URL` | Conexão do PostgreSQL de destino |
| `SIEG_CLIENT_ID` / `SIEG_SECRET_KEY` | Emitem o JWT — fornecidas pelo suporte do SIEG |
| `DATABASE_URL_NUVEM` | Só para `migrar_nuvem.py`, destino da migração |
| `SMTP_USUARIO` / `SMTP_SENHA` | Conta de saída do aviso por e-mail. No Gmail a senha é uma **senha de app**, não a da conta |
| `AVISO_PARA` | Quem recebe o aviso — vários separados por vírgula ou ponto e vírgula |
| `SMTP_HOST` / `SMTP_PORTA` | Padrão `smtp.gmail.com`/`587`. Porta 465 muda para SSL implícito; as demais usam STARTTLS |
| `AVISO_DE` | Remetente, se diferente de `SMTP_USUARIO` (conta corporativa costuma autenticar num endereço e enviar por outro) |

O endereço de destino **não tem padrão no código**, de propósito: e-mail de
pessoa é dado da empresa, como o CNPJ das filiais. Fica no `.env` local e no
secret do GitHub. No GitHub Actions, as mesmas variáveis são secrets do
repositório — `SMTP_USUARIO`, `SMTP_SENHA` e `AVISO_PARA` são obrigatórios;
os outros três têm padrão.

`empresas.toml` (gitignored, a partir de `empresas.toml.example`) — os
CNPJs do grupo: `cnpj`, `nome`, `apelido` obrigatórios; `codigo` (código
interno, para cruzar com o ERP) e `uf` opcionais, mas usados por `vw_cte` e
por `situacao.py`. Fora do repositório porque carrega CNPJ real.

`fornecedores.xlsx` (gitignored) — exportação do cadastro do ERP, colunas na
ordem `documento, nome, tipo, fantasia`; `tipo` precisa ser `CIF`, `FOB` ou
`CLI`. Também fora do repositório, pelo mesmo motivo: é cadastro real de
fornecedor.

## Instalação e uso local

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # Windows
cp .env.example .env                             # preencher as credenciais
cp empresas.toml.example empresas.toml            # preencher as filiais reais

python -m sieg_cte --criar-schema
python -m sieg_cte --upload-de 2026-08-01 --upload-ate 2026-08-22 --banco --sem-planilha
python scripts/situacao.py
```

## Testes

257 funções de teste (`pytest.ini`: `testpaths = tests`), sem rede e sem
banco real — usam duplos de HTTP e de conexão. Num clone deste repositório
público, 255 rodam e 2 são puladas: são justamente as que conferem os
cadastros reais, que não estão aqui. Os três pontos de skip condicional,
todos em `tests/test_banco.py`:

- Validação de sintaxe SQL via `sqlglot` — pulada se a lib não estiver
  instalada (`pytest.importorskip`).
- `test_empresas_reais_do_grupo` — pulado se `empresas.toml` não existir.
- `test_cadastro_real_de_fornecedores` — pulado se `fornecedores.xlsx` não
  existir.

```bash
python -m pytest -q
```

## Estrutura do repositório

```
sieg_cte/
  __main__.py       ponto de entrada (python -m sieg_cte)
  cli.py             parser de argumentos, modos de execução, alarmes
  client.py          cliente HTTP da API Engine, paginação, retry/backoff
  auth.py            JWT: emissão, cache, renovação
  config.py          leitura de .env
  parser.py          CT-e/NF-e/eventos por XML, classificação por CFOP
  banco.py           upsert idempotente, filtro de escopo, fornecedores
  pasta.py           leitura de XML em disco (modo --pasta)
  storage.py         persistência das páginas baixadas
  report.py          geração de planilha (.xlsx/.csv)
  aviso.py           e-mail dos CT-e com CIF cobrado indevidamente
  sql/schema.sql      10 tabelas + 2 views
scripts/             ver tabela em Scripts
tests/               257 testes + fixtures XML
docs/
  API.md             contrato da API SIEG, defeitos medidos
.github/workflows/
  extrair.yml         coleta agendada, produção
  testes.yml          pytest a cada push/PR
```

## Limitações conhecidas

- **`cte_evento` não tem chave estrangeira para `cte`** — um evento pode
  chegar antes do CT-e correspondente; `ColetorCte.finalizar()` casa o que
  encontra no mesmo lote e loga quando não encontra.
- **NF-e fora de escopo não fica registrada em lugar nenhum** — ao contrário
  de CT-e (que vai para `cte_fora_escopo`), o descarte de NF-e fora do
  escopo é silencioso. Comportamento atual, não corrigido nesta rodada.
- **Histórico de NF-e não cobre antes de 01/08/2026**, mesmo havendo CT-e
  desde 03/07/2026 — a coleta de NF-e começou depois. Um CT-e antigo que
  referencia nota anterior a essa data nunca vai achar o vínculo.
- **Conferência de valor do frete FOB contra o combinado ainda não existe**
  — o projeto identifica *quem deveria* pagar; não confere *quanto* foi
  cobrado contra uma tarifa acordada.
- **O orçamento de minutos do GitHub Actions tem margem apertada** (~26%
  em teoria, um teste real já mediu acima do previsto) — repositório
  privado tem 2.000 min/mês grátis; tornar o repositório público removeria
  o limite, mas exigiria antes remover o CNPJ real e o nome da empresa de
  comentários/fixtures de teste, hoje presentes no código.
