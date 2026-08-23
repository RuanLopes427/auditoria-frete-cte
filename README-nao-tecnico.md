# O que é este projeto — explicado sem jargão técnico

> Este texto foi escrito para quem nunca abriu um código na vida. Se você
> programa, o documento técnico completo está em [`README.md`](README.md).
>
> Versão pública: nomes de empresa, CNPJs e números de auditoria foram
> removidos. O funcionamento descrito é o real.

## Por que este projeto existe

Quando um fornecedor vende peças para a empresa, às vezes ele mesmo é quem
contrata e paga o frete — isso se chama, no jargão comercial, **CIF**: o
preço da mercadoria já vem embutido com o transporte. Outras vezes é a
empresa que paga o frete separadamente — isso se chama **FOB**.

O problema que este projeto ataca é simples de descrever e difícil de
enxergar na correria do dia a dia: quem emite o documento de transporte é a
transportadora, não o fornecedor — mas **um fornecedor que combinou CIF —
"eu pago o frete" — às vezes acaba com esse documento cobrando o frete da
própria Distribuidora Exemplo mesmo assim.** Isso pode acontecer de duas formas: o
próprio fornecedor erra a informação de quem paga já na nota fiscal, ou ele
informa certo e é a transportadora que erra ao emitir o documento de
transporte. Dos dois jeitos, o resultado é o mesmo — a Distribuidora Exemplo pagando
por um frete que não era dela — e sem cruzar, um por um, milhares de
documentos de frete contra o cadastro de fornecedores, ninguém percebe.

É exatamente isso que o projeto faz automaticamente, o tempo todo: pega cada
frete que chega, olha quem é o fornecedor e o que foi combinado com ele, e
aponta quando a cobrança não bate com o combinado.

## De onde vêm os dados

A Distribuidora Exemplo já usa um serviço chamado **SIEG**, que guarda automaticamente
uma cópia de dois tipos de documento fiscal, sempre que eles são emitidos:

- **CT-e** (Conhecimento de Transporte eletrônico) — o "recibo" do frete: diz
  quem transportou, de onde para onde, e quanto custou.
- **NF-e** (Nota Fiscal eletrônica) — a nota da mercadoria em si, que às
  vezes viaja junto com o CT-e.

Esse depósito automático do SIEG é chamado, ao longo deste projeto, de
**"o Cofre"**. Ele já existia antes deste projeto e continua funcionando do
mesmo jeito — o projeto não muda nada em como o documento chega até lá. Ele
só vai buscar o que já está guardado.

## O que acontece com o dado, passo a passo

**1. Uma rotina automática busca o que há de novo no Cofre.** Todos os dias,
sem ninguém precisar apertar botão nenhum, um robô pergunta ao SIEG "o que
chegou nos últimos dias?" e baixa esses documentos. Essa pergunta é repetida
com uma folga de alguns dias para trás de propósito — às vezes um documento
demora para ficar realmente disponível para consulta, mesmo já tendo
"chegado" oficialmente, e essa folga evita que ele escape.

O SIEG limita quantos documentos podem ser pedidos por minuto (é uma regra
do próprio serviço, não deste projeto), então baixar tudo de uma vez não é
possível — o robô respeita esse ritmo, um pouquinho de cada vez.

**2. Cada documento é lido e entendido.** O robô abre cada CT-e e cada NF-e e
extrai as informações que interessam: quem emitiu, quem recebe, qual o valor
do frete, se foi cancelado, e — no caso da nota fiscal — se aquela operação
foi uma **venda**, uma **devolução** ou uma **transferência entre filiais**
da própria empresa. Essa última informação, aliás, só a nota fiscal
consegue dizer com certeza — o documento de transporte sozinho não declara
isso.

**3. Só entra no banco o que interessa para a auditoria.** O projeto foi
desenhado para olhar especificamente as operações em que **a Distribuidora Exemplo é
quem recebe a mercadoria** — é aí que mora a pergunta "esse frete estava
combinado como CIF, e mesmo assim está sendo cobrado de nós?". O restante do
movimento (a empresa como quem envia, por exemplo) é identificado e
descartado nessa etapa — mas nada some sem deixar rastro: fica guardada uma
lista do que foi descartado, para conferência.

**4. O dado fica guardado num banco de dados na nuvem.** Não é mais
guardado na máquina de ninguém — está hospedado num serviço chamado
Supabase, que mantém o banco de dados sempre disponível. Isso significa que
a extração continua funcionando mesmo com todo mundo desligado, e qualquer
pessoa autorizada pode consultar de qualquer lugar.

**5. O dado é cruzado com o cadastro de fornecedores.** A empresa mantém uma
lista de fornecedores marcando cada um como CIF, FOB, ou cliente (clientes
que fazem devolução também entram nessa lista, para o processo de garantia).
Toda vez que alguém consulta o resultado, o sistema junta essa lista com os
documentos de frete e calcula, na hora, se aquele frete específico bate com
o combinado.

**6. O resultado fica pronto para consulta.** O resultado final é uma lista
única — uma linha por documento de transporte de entrada, já dizendo se há
algo estranho ou não. Hoje, com os dados mais recentes, essa lista aponta
os casos de fornecedor que combinou pagar o frete e mesmo assim cobrou da
empresa. O que vale aqui não é o número de um dia: é o acompanhamento
contínuo, que mostra se o problema cresce, diminui ou se repete sempre com
os mesmos fornecedores.

Além disso, a mesma consulta aponta uma segunda lista, tão útil quanto a
primeira: fornecedores que enviam mercadoria para a Distribuidora Exemplo mas **nem
sequer estão cadastrados** — sem saber se combinaram CIF ou FOB, não dá para
saber se o frete deles está certo. Essa lista mostra exatamente quem
cadastrar primeiro, porque já vem ordenada por quanto de frete está em
jogo.

## Onde tudo isso roda

A extração roda sozinha, todos os dias, numa infraestrutura da própria
GitHub (a plataforma onde o código deste projeto vive) — não depende de
nenhum computador ligado, nem de ninguém lembrar de rodar nada. O documento
de transporte é buscado todo dia; a nota fiscal, nos dias úteis (ela é
informação de apoio, não o dado principal do frete, então não precisa da
mesma urgência).

Existiu, no passado, uma versão que rodava direto num computador do
escritório, ligada e agendada. Essa versão foi **desligada** quando a
automação na nuvem entrou em funcionamento.

## O aviso por e-mail

Depois de cada busca diária, o sistema confere se apareceu algum caso novo de
frete cobrado indevidamente. Se apareceu, ele mesmo manda um e-mail para o
setor responsável, com a lista: nome do fornecedor, número do documento de
transporte, data, filial que recebeu a mercadoria, valor do frete e a
transportadora que emitiu.

A mensagem é só a lista, sem texto explicativo — quem recebe já faz essa
conferência todos os dias e não precisa que se explique o problema.

Três detalhes que importam no dia a dia:

- **Cada caso é avisado uma vez só.** O sistema guarda o que já comunicou, e
  não repete o mesmo documento na busca do dia seguinte.
- **Se não há nada novo, nenhum e-mail sai.** A caixa de entrada não recebe
  mensagem "sem novidade" — silêncio significa que não apareceu nada.
- **Se o envio falhar**, o caso não é marcado como avisado e entra de novo na
  tentativa seguinte. É melhor arriscar um e-mail repetido do que perder um
  achado.

O e-mail não substitui a consulta ao banco — ele existe para que ninguém
precise lembrar de olhar. O achado vai atrás da pessoa, e não o contrário.

## Como o resultado pode ser usado

O banco de dados pode ser conectado diretamente a ferramentas como o **Power
BI**, para montar painéis visuais. Também existe um comando simples que
qualquer pessoa técnica pode rodar para ver, numa tela só, um resumo do que
está acontecendo: quanto entrou hoje, se algum dia ficou sem nenhum
documento (o que seria sinal de algo errado), e a lista dos casos de frete
cobrado indevidamente.

## Resumo do papel de cada etapa

| Etapa | O que faz |
|---|---|
| SIEG (o Cofre) | Recebe e guarda automaticamente os documentos fiscais — não faz parte deste projeto, já existia antes |
| Busca automática | Pergunta ao Cofre o que há de novo, todos os dias, respeitando o ritmo permitido |
| Leitura dos documentos | Extrai as informações relevantes de cada CT-e e NF-e |
| Filtro | Mantém só as operações em que a Distribuidora Exemplo recebe a mercadoria |
| Banco de dados na nuvem | Guarda tudo de forma permanente e acessível |
| Cruzamento com o cadastro | Compara cada frete com o que foi combinado com o fornecedor |
| Resultado final | Uma lista pronta, apontando o que está fora do combinado |
| Aviso por e-mail | Manda para o setor responsável cada caso novo de frete cobrado indevidamente, uma única vez |

## O que este projeto ainda não faz

Vale deixar claro, para não criar expectativa maior do que existe hoje: o
projeto identifica **quem deveria estar pagando o frete** segundo o
combinado, mas ainda não confere se o **valor cobrado** está de acordo com
uma tabela de preços acertada com cada fornecedor — essa é uma etapa futura,
ainda não construída.
