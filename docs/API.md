# API do SIEG — o que foi apurado

Levantado em 15/08/2026 por engenharia reversa do Swagger e **revisado em 18/08/2026**
contra a documentação oficial, indicada pelo suporte junto com as credenciais.

Fontes, em ordem de autoridade:

1. **Documentação oficial** "API SIEG para Sistemas Externos". Onde as páginas se
   contradizem, vale a de data de modificação mais recente — e elas se contradizem.
   Convém guardar uma cópia local das páginas: a base de conhecimento anterior
   (`sieg.movidesk.com`) saiu do ar sem aviso.
2. Swagger publicado pelo servidor: <https://api.sieg.com/swagger/ui/index> (specs em
   `/swagger/docs/ver` e `/swagger/docs/engine`). Está **desatualizado** em pontos
   anotados abaixo. As cópias versionadas que o projeto usa não estão neste
   repositório público — são a especificação do fornecedor, não deste projeto.
3. Comportamento observado do servidor.

## Existem duas APIs no mesmo host

| | Legada (`docs/ver`) | Engine (`docs/engine`) |
|---|---|---|
| Título | SIEG SOLUÇÕES | SIEG API Engine |
| Download em lote | `POST /BaixarXmls`, `POST /BaixarXmlsV2` | `POST /api/v1/baixar-xmls` |
| Contagem | `POST /ContarXmls` | `POST /api/v1/contar-xmls` |
| Eventos | `POST /BaixarEventos` | `POST /api/v1/baixar-eventos` |
| Autenticação | `?api_key=<chave>` na query string | JWT de `/api/v1/create-jwt` + autorização por base |
| Campo do tipo | `XmlType` | `TipoXml` |
| Flag de eventos | `Downloadevent` | `BaixarEventos` |
| Filtro de evento | `TypeEvent` | `TipoEvento` |
| Valor / margem | `Value` / `ValueRange` | `Valor` / `IntervaloValorNota` |

Nenhuma das duas declara `securityDefinitions` no Swagger — a autenticação está descrita
na documentação oficial e no comportamento do servidor, não na spec.

A Engine é a API de **sistema externo**: o consumidor se cadastra (`CompanyName`,
`SystemName`, `SystemUrlInfo`) e recebe `ClientId` + `SecretKey`. É o formato de
integração de *software house*, e foi por esse caminho que o suporte nos cadastrou — o
grupo é, ao mesmo tempo, o sistema externo e o cliente cuja base é acessada.

## Contrato do download em lote

`POST https://api.sieg.com/api/v1/baixar-xmls`

```json
{
  "TipoXml": 2,
  "Take": 50,
  "Skip": 0,
  "DataEmissaoInicio": "2026-08-01T00:00:00",
  "DataEmissaoFim": "2026-08-31T23:59:59",
  "CnpjTom": "00000000000000",
  "BaixarEventos": true
}
```

Campos: `TipoXml`, `Take`, `Skip`, `DataEmissaoInicio`, `DataEmissaoFim`,
`DataUploadInicio`, `DataUploadFim`, `CnpjEmit`, `CnpjDest`, `CnpjRem`, `CnpjTom`,
`Tag`, `BaixarEventos`, `TipoEvento`, `Valor`, `IntervaloValorNota`.

`TipoXml` — o enum do Swagger aceita `[1,2,3,4,5,6,7,8,10,99,100]` sem nomear nada, mas
a documentação oficial nomeia os que importam:

| Valor | Documento |
|---|---|
| 1 | NF-e |
| **2** | **CT-e** |
| 3 | NFS-e |
| 4 | NFC-e |
| 5 | CF-e |

### ⚠️ `BaixarEventos: true` corrompe a consulta

O defeito mais caro que apareceu no levantamento, medido em 18/08/2026 sobre dias
reais:

| Consulta | `BaixarEventos: true` | `BaixarEventos: false` | Verdade |
|---|---|---|---|
| Emissão de 01/08 | 168 documentos | **259** | 259 (`contar-xmls`) |
| Emissão de 16/08 | **zero** (HTTP 404) | **55** | 55 (o app já tinha esses 55) |

Ligando os eventos, a mesma consulta devolve menos do que existe — ou nada — **sem
erro algum**. Para 16/08 o número desligado (55) bate exatamente com o que o App SIEG
havia baixado por conta própria, o que fecha a conta pelos dois lados.

Por isso [`client.py`](../sieg_cte/client.py) mantém `BaixarEventos: false` sempre, e
os eventos vêm da rota dedicada `/api/v1/baixar-eventos`, em uma segunda passada. São
duas chamadas em vez de uma; é o preço do dado inteiro.

E o download confere o total contra o `contar-xmls`, gravando **ERRO** quando falta
([`_conferir`](../sieg_cte/cli.py)) — foi essa conferência que expôs o problema, e é
ela que pegaria uma regressão futura.

### O filtro de emissão ignora a hora

Pedir das 08:00 às 11:59 de 01/08/2026 devolve **404**, embora 82 dos 259 documentos
do dia tenham sido emitidos nesse intervalo (verificado nos `<dhEmi>` dos XMLs
baixados). Só o dia inteiro funciona.

Consequência prática: **não existe recorte menor que um dia** nesse eixo. O dia é a
menor unidade de retomada do backfill.

### Os dois eixos de data

O `contar-xmls` e o `baixar-xmls` aceitam filtrar por emissão **ou** por *upload*
(chegada ao Cofre). Os dois funcionam, e servem a propósitos diferentes:

- **upload** para a rotina diária: traz o que chegou desde a última execução, sem
  reler o passado. É incremental por natureza, e a hora funciona nesse eixo.
- **emissão** para reconstruir um período histórico, dia por dia.

Cuidado ao dimensionar pelo eixo de upload: quando os certificados foram cadastrados,
o SIEG capturou o **histórico** de uma vez. Uploads de 01 a 18/08/2026 somam 53.508
CT-e, com emissões espalhadas por meses anteriores — não são 53.508 documentos de
agosto.

### O Cofre pode guardar a mesma chave duas vezes

Para 01/08/2026 o `contar-xmls` diz 259 e a paginação entrega 259 registros — mas
apenas **209 chaves distintas**. Os 50 repetidos aparecem juntos no fim da listagem,
o que sugere uma segunda gravação posterior do mesmo documento.

Não é perda nem duplicação no destino: a carga desduplica por chave. Mas explica por
que o "CT-e no resumo" da carga pode ficar abaixo do número que o `contar-xmls`
informou — e por que essa diferença, sozinha, não é motivo de alarme.

A ordenação do servidor **é estável**: a mesma consulta repetida devolveu as mesmas 50
chaves, o que torna a paginação por `Skip` confiável.

Regras:

- `Take` máximo **50**.
- O filtro de emissão aceita `"AAAA-MM-DD"` ou `"AAAA-MM-DDTHH:MM:SS.SSS"` para NF-e,
  NFC-e, **CT-e** e CF-e. Para NFS-e, só dia/mês/ano.
- Com `BaixarEventos: true` a resposta pode passar de 50 registros: são até 50
  documentos **mais** os eventos de cada um. A paginação continua contando documentos.
- `IntervaloValorNota` é a margem sobre `Valor` (padrão R$ 1,00): `Valor: 20` com
  intervalo `1` busca de 19 a 21.
- `Tag` filtra pela tag cadastrada no Cofre.

## A rota de eventos: `POST /api/v1/baixar-eventos`

Como `BaixarEventos: true` corrompe a consulta de documentos (acima), os eventos vêm
por esta rota, em passada separada. Duas coisas medidas em 19/08/2026, e as duas
contrariam a documentação:

**1. `TipoEvento` é obrigatório.** Não existe "todos os eventos" numa chamada:

| Corpo | Resposta |
|---|---|
| sem `TipoEvento` | `HTTP 400 Dados inválidos` |
| `TipoEvento: 0` | `HTTP 400 Dados inválidos` |
| `TipoEvento: 110111` | **200, com os eventos** |

**2. O código que funciona é o do padrão SEFAZ, não o do SIEG.** Para cancelamento de
CT-e, no mesmo período e com o mesmo filtro de CNPJ:

| Código | Origem | Resultado |
|---|---|---|
| **`110111`** | padrão SEFAZ, é o que está no `<tpEvento>` do XML | **12 eventos**, raiz `procEventoCTe` |
| `610601` | o que a tabela do SIEG lista como filtro | 404, nada |

O código varre os dois ([`TIPOS_EVENTO_CTE`](../sieg_cte/client.py)) — uma requisição
a mais por janela é barata comparada a perder um cancelamento, e protege caso o
comportamento do `610601` seja corrigido depois.

Eixo de data: `DataInicioEvento`/`DataFimEvento` filtram pela data **do evento**, não
pela emissão do documento. Um CT-e de julho cancelado em agosto aparece na janela de
agosto — e é isso que mantém a flag `cancelado` em dia.

## Códigos de evento (filtro `TipoEvento`)

| Evento | Código |
|---|---|
| Confirmação da operação | 210200 |
| Ciência da operação | 210210 |
| Desconhecimento da operação | 210220 |
| Operação não realizada | 210240 |
| Cancelamento da NF-e | 110111 |
| Cancelamento NF-e por substituição | 110112 |
| Carta de Correção | 110110 |
| **Cancelamento CT-e** | **610601** — ver ressalva abaixo |
| Cancelamento NFS-e | 101101 |
| Cancelamento NFS-e por substituição | 105102 |
| Cancelamento NFS-e deferido | 105104 |
| Averbação para exportação | 790700 |

**Ressalva importante sobre o `610601`.** Esta é a tabela publicada pelo SIEG, mas para
cancelamento de CT-e ela não funciona na prática: medido em 19/08/2026, `610601`
devolve 404 e **`110111` devolve os eventos**. Dentro do XML, o `<tpEvento>` também é
`110111` — ou seja, o padrão SEFAZ vale nos dois lugares, e o código próprio do SIEG
não corresponde a nada nessa rota.

[`parser.py`](../sieg_cte/parser.py) aceita os dois valores no `<tpEvento>`, o que
tornou o pipeline imune a essa divergência antes mesmo de ela ser descoberta.

## Contagem antes de baixar

`POST /api/v1/contar-xmls` recebe só os filtros de CNPJ e data (**limite de 3 meses** por
consulta) e devolve as contagens por tipo:

```json
{"NFe": 0, "NFCe": 0, "CTe": 0, "CFe": 0, "NFSe": 0, "CountEvent": {}}
```

Com 2 requisições por minuto, contar antes de paginar deixa de ser refinamento e passa a
ser necessário: é como se sabe quantas páginas o período exige antes de entrar nele.

Observação valiosa da documentação: usar `CnpjTom`/`CnpjRem` **retorna apenas CT-e**.
Como o grupo é tomador em 100% dos casos, o filtro por tomador entrega exatamente o que
interessa — nada de NF-e baixada à toa, ao contrário do que acontece na pasta local.

## Envelope de resposta

Medido em 18/08/2026: o sucesso do `baixar-xmls` **não é JSON**. O corpo é um **ZIP
cru**, sem Base64:

```
HTTP 200
Content-Type: application/zip
Content-Disposition: attachment; filename="xmls_20260818205249.zip"
```

Dentro, os membros são `xml_1.xml`, `xml_2.xml`, ... — CT-e e eventos misturados, na
mesma numeração. Com `Take=2` e `BaixarEventos: true` vieram 4 arquivos: 2 `<cteProc>`
e 2 `<procEventoCTe>`.

Isso tem duas consequências:

- Ler `resposta.json()` falha, e `resposta.text` devolve o binário deturpado pelo
  encoding. É preciso usar `resposta.content`.
- **`Take` conta documentos, não arquivos.** A paginação também precisa contar só CT-e —
  senão uma página de 50 CT-e com 70 eventos parece ter 120 documentos.

O Swagger e as páginas antigas descrevem um **array de Base64**;
[`client.py`](../sieg_cte/client.py) aceita os dois (detecta o ZIP pela assinatura
`PK\x03\x04`) e normaliza para ZIP antes de gravar, de forma que o disco receba sempre
o mesmo formato.

### Erros e o caso do resultado vazio

**Período sem documentos devolve `HTTP 404`**, não uma lista vazia:

```json
{"IsSuccess":false,"ErrorMessage":"Nenhum arquivo XML localizado.",
 "StatusCode":404,"Data":null,"IsFailure":true}
```

Tratar esse 404 como falha quebraria a rotina em todo dia sem frete, e também
impediria a paginação de terminar. No cliente, 404 é *resultado vazio*.

As rotas de dados usam o envelope `ResultApiGeneralObject` — `IsSuccess`,
`ErrorMessage`, `StatusCode`, `Data`, `IsFailure` — com o conteúdo em `Data`. O
`DownloadResponse` antigo (`Status`, `Codigo`, `Mensagens`) também aparece. Os formatos
são tratados em [`_conteudo_json`](../sieg_cte/client.py).

## Autenticação

A API Engine autentica em **dois níveis**: o JWT identifica o *sistema externo*, e um
segundo credencial define *a que base de dados* a requisição vai. Faz sentido: o modelo
foi desenhado para software house que atende vários clientes SIEG. Aqui o sistema
externo e o cliente são a mesma empresa, o que simplifica na prática mas não muda o
protocolo.

### Nível 1 — o JWT (24 horas)

`POST https://api.sieg.com/api/v1/create-jwt`, **sem corpo**, com as credenciais nos
headers:

```
X-Client-Id: <ClientId>
X-Secret-Key: <SecretKey>
```

Resposta: `{"Token": "eyJ..."}`. Vale **24 horas** e deve ser reaproveitado — reemitir a
cada chamada desperdiça o limite de vazão, que é baixo (adiante).

> A página "Fluxo geral" (10/06/2026) manda `X-Client-Id`/`X-Secret-Key`; a tabela da
> página de JWT (09/06/2026) lista `clientId`/`secretKey`. Os exemplos de cURL usam a
> primeira forma, que é a adotada aqui.

O `ClientId` e a `SecretKey` **não aparecem no painel**: saem do cadastro do sistema
externo, feito pelo suporte. Foi o que travou o projeto até 18/08/2026.

### Nível 2 — a autorização por base

Em todas as rotas de dados vai `Authorization: Bearer <JWT>` mais um segundo header. **É
aqui que as fontes divergem:**

| Fonte | Segundo header |
|---|---|
| Páginas de 02–05/2026 (`Enviar XMLs`, demos gerados) | `X-API-Key` — a chave do painel |
| Páginas de 06–08/2026 (`Fluxo geral`, `Baixar XMLs`) | `X-OAuth-Token` — token de 30 dias |

O comportamento observado antes de termos as credenciais favorece a primeira: mandando
só `X-Api-Key`, o servidor respondeu `"Token não fornecido."` — ou seja, **aceitou a
chave** e reclamou apenas do JWT. Se a chave do painel serve como nível 2, o fluxo OAuth
inteiro é dispensável. [`probe_engine.py`](../scripts/probe_engine.py) mede isso.

### Fluxo OAuth 2.0, se o `X-OAuth-Token` for obrigatório

Não é `client_credentials`: exige um **navegador**, porque o dono da base autoriza o
sistema externo explicitamente.

1. Abrir `https://app.sieg.com/AuthorizeAccess.aspx?clientId=<id>&state=<qualquer>&accessLevel=read`
   — `accessLevel` aceita `read`, `write` ou `fullAccess`. Para baixar, `read` basta.
2. Login na plataforma SIEG e autorização. O SIEG redireciona para a **URL de callback
   cadastrada** com um **token temporário, válido por 10 minutos**.
3. `POST /api/v1/oauth/generate-token` com `{AccessToken, State, RedirectUri}` e os
   headers `X-Client-Id`/`X-Secret-Key` → **token definitivo, 30 dias**.
4. `/api/v1/oauth/refresh` renova; `/api/v1/oauth/revoke` invalida. Ambos recebem
   `{"Token": "..."}`.

A URL de callback faz parte do cadastro do sistema externo — se este caminho for
necessário, é preciso saber do suporte qual URL ficou registrada.

### API legada — não usar

A `POST /BaixarXmls?api_key=` nunca autenticou: `401 "Não Autenticado: Erro ao obter
dados de usuário."` com a chave na query, `401 "Api Key Não Informada"` em qualquer
outro transporte. A chave do painel não resolve para um usuário lá. Toda a integração
usa a Engine.

## Limite de requisições

**2 requisições por minuto, por API Key** — documentado na página de `baixar-xmls`, com
50 XMLs por requisição. Ao exceder, `429 Too Many Requests`; a recomendação da própria
documentação é backoff exponencial, que
[`client.py`](../sieg_cte/client.py) já implementa.

O número anterior (30/min) veio do material antigo e estava errado por um fator de 15.
Isso é o que dimensiona todo o projeto: **100 documentos por minuto** é o teto absoluto.
Uma filial com 2900 CT-e no mês exige 58 requisições, ou meia hora de download.

Observado à parte: quando as chamadas **falham**, o `429` chega antes disso — ~8 chamadas
em 36 s. O throttle parece pesar erro de autenticação mais que sucesso, o que torna
sondagem malfeita caro.
