# Replicando este sistema — uma receita para outra lavanderia

> 🇬🇧 English version: [`REPLICATION.md`](REPLICATION.md) · 👉 Se você é o
> operador e quer um passo a passo guiado em vez de uma referência técnica,
> comece pelo [`TUTORIAL.md`](TUTORIAL.md).

> **O que é isto.** Um contrato passo a passo para construir um emissor
> automático de NFS-e para uma lavanderia self-service: ele observa suas
> vendas, declara cada uma ao gateway nacional (SEFIN Nacional) em tempo real,
> concilia diariamente contra a sua adquirente e publica um portal somente
> leitura onde o cliente encontra a própria nota. Está escrito para que
> **você e sua IA consigam construir tudo a partir deste documento**, e para
> que, se você conseguir uma cópia da implementação de referência, baste
> configurar e implantar (Apêndice B).
>
> **O que não é.** Não é consultoria fiscal e não decide nada fiscal por você.
> Todo número que vai parar numa nota — sua alíquota, seu código de serviço,
> seu município, de quem é o CPF que aparece — é decisão sua e do seu
> contador. Este documento diz *quais* decisões existem e o que acontece se
> você errar cada uma.
>
> **Quem presumimos que você seja.** Um operador de lavanderia rodando o
> sistema de pagamentos **VendPago / erpvending** (portais VendTEF e/ou
> PayBlu), com uma **API de conciliação na sua adquirente** (Stone é o exemplo
> trabalhado; o §9 diz o que qualquer outra adquirente precisa fornecer), seu
> **próprio certificado ICP-Brasil A1**, e uma **máquina Linux com Docker** na
> loja.

> Escrito em 27/07/2026, depois de duas semanas de operação contínua em
> produção na implantação de referência (~380 notas reais) e três meses de
> construção. Os incidentes citados ao longo do texto são reais e cada um
> custou dinheiro ou horas.

---

## 0. Leia isto primeiro: a regra única

**Este programa declara impostos. Um bug não apenas quebra o sistema.** Ou ele
declara o mesmo dinheiro duas vezes — você paga imposto em dobro e precisa
cancelar formalmente documentos fiscais reais — ou deixa de declarar dinheiro,
o que é sonegação. Não existe um terceiro modo de falha que importe.

Cada invariante deste documento existe para impedir um desses dois desfechos.
Quando sua IA propuser uma refatoração mais elegante que mexe em emissão,
casamento (matching), chaves de deduplicação ou identidade: **correção vence
elegância, sempre.** Faça a IA dizer, com as próprias palavras, qual
invariante a mudança dela preserva — antes de escrever o código.

Corolário, aprendido caro: **emitir menos do que deveria exige uma decisão
humana. Emitir mais nunca é aceitável.** Quando o sistema está em dúvida, o
comportamento correto é sempre parar e reportar, jamais chutar e emitir.

---

## 1. O que você precisa ter antes de escrever qualquer código

Junte tudo isto primeiro. Vários itens levam dias, e dois deles (o certificado
e a autorização municipal) podem te travar silenciosamente lá no final.

### 1.1 Fiscal e legal

| Item | De onde vem | Observações |
|---|---|---|
| CNPJ da empresa operadora | Você já tem | Só dígitos, 14 caracteres, entra em toda DPS |
| Inscrição municipal / autorização para emitir NFS-e nacional | Fazenda do seu município, via **Emissor Nacional** (nfse.gov.br) | Confirme que seu município **aderiu ao sistema nacional**. Se ele ainda roda o próprio sistema municipal de ISS, este desenho inteiro não se aplica — seria integração com outra API |
| **Certificado ICP-Brasil A1** (`.pfx`) | Qualquer autoridade certificadora (Serasa, Certisign, Soluti…) | ~R$150–250/ano. **A1 = arquivo de software, validade 1 ano.** Não A3/token — o daemon precisa de um arquivo sem intervenção humana. Compre cedo; a emissão exige videoconferência ou atendimento presencial |
| `cTribNac` — código nacional do serviço | Seu contador | A classificação de "lavanderia self-service". Código errado = notas tributadas errado |
| `cNBS` (opcional) | Seu contador | |
| `cLocEmi` — código IBGE do município, 7 dígitos | Tabela do IBGE | Também vira parte de todo ID de DPS |
| Sua **alíquota do Simples Nacional**, em porcentagem | Seu contador — e ela **muda** com a faixa de receita dos últimos 12 meses | Ver §6.6. Esse número é impresso em toda nota como carga tributária aproximada |
| Confirmação do regime: Simples Nacional ME/EPP? | Seu contador | A implementação de referência fixa `opSimpNac=3`, `regApTribSN=1`, `regEspTrib=0`. Outro regime muda os blocos `regTrib` e `totTrib` |
| O texto **exato** da descrição do serviço | Você | Vai impresso, literalmente, em notas reais. §6.5 |

### 1.2 Contas e credenciais

| Item | Observações |
|---|---|
| Login de operador VendPago/erpvending | O mesmo que você usa no navegador |
| Seu identificador de "banco" | O identificador do operador nas URLs do portal (`op_<algo>`). Aparece na URL depois do login |
| Chave da API de conciliação da adquirente | Stone: *Portal → Perfil → Chaves de autenticação → "API de Conciliação Stone"*. Também o código de afiliação (Stone Code) e o CNPJ usado nos arquivos Pix |
| Um túnel ou endpoint HTTPS público | Cloudflare Tunnel (gratuito, usado aqui) ou um proxy reverso em VPS. Necessário para o webhook de Pix da adquirente e para o portal do cliente |
| Dois nomes DNS | ex.: `nfse.<seudominio>` (portal) e `api.<seudominio>` (webhook) |
| Contrato **SERPRO Consulta CPF** — *opcional* | A única fonte automatizada de CPF → nome legal, cobrada por consulta. Sem ela, toda nota de pessoa física sai *sem tomador informado*, o que é legal e está tudo bem. Leia o §7 antes de gastar dinheiro com isso |

### 1.3 Hardware

- Uma máquina Linux pequena, sempre ligada, com Docker — **seja um computador
  na lavanderia, seja uma VM na nuvem; o sistema não tem nenhuma dependência
  local** (§16.5). De um Raspberry Pi 4, ou de uma instância de 1 vCPU / 1 GB,
  para cima. A referência roda num mini PC com Home Assistant OS na loja porque
  já havia um lá (Apêndice A), não porque precise estar.
- **Uma máquina de desenvolvimento que não seja a caixa da loja.** Você vai
  testar aqui. Ela precisa estar configurada de modo que nunca consiga emitir
  (§10.3).
- Acesso remoto à caixa que sobreviva a mudança de IP. A referência usa
  Tailscale; o IP da LAN era DHCP e mudou duas vezes. Reserva de DHCP no
  roteador mais uma VPN é o mínimo sensato.
- **Backup automático do volume de dados da caixa.** Semanal é o piso.

---

## 2. As decisões que só você pode tomar

Responda a estas **com seu contador, por escrito, antes de construir**. Sua IA
não pode inventar nenhuma delas, e deve se recusar a chutar. Cada uma muda o
que o código faz.

1. **Qual é o fato gerador?** Resposta de referência: cada lavagem/secagem
   individual paga por cartão ou Pix é uma nota, emitida em tempo real.
   Recargas de carteira ("recargas") são uma nota no momento da recarga.
2. **Qual dinheiro *não* é faturado?** Resposta de referência: lavagens pagas
   com saldo pré-carregado da carteira (já declarado na recarga); bônus de
   cashback (não é dinheiro recebido); ajustes manuais de crédito feitos pelo
   operador (não movimentam dinheiro); o autoconsumo do dono.
3. **Por transação ou agregado por dia?** Resposta de referência: por
   transação. Agregar sai mais barato em quantidade de notas, mas torna a
   pergunta "cadê a minha nota?" impossível de responder.
4. **A partir de que data você começa?** Você precisa de uma data de virada
   rígida. Vendas anteriores a ela são declaradas à mão ou pelo contador; o
   sistema **nunca** pode faturá-las automaticamente. §11.
5. **Quem é nomeado na nota?** Resposta de referência: ninguém, a menos que o
   cliente tenha estabelecido a própria identidade por um vínculo sancionado
   **e** você tenha o nome legal dele na Receita. Todo o resto sai *sem
   tomador informado*. §7 — leia antes de decidir qualquer outra coisa, é a
   seção que as pessoas erram.
6. **Você identifica o cliente só a pedido?** Regra do operador de referência:
   o CPF só vai na nota quando aquele cliente pediu explicitamente. Nunca
   preencha em massa, nunca presuma consentimento só porque você por acaso
   sabe o CPF de alguém.
7. **O texto exato da descrição** impresso em toda nota.
8. **Sua alíquota**, e quem a atualiza quando a faixa muda.
9. **A série** das suas DPS. `1`, salvo orientação do contador.

Escreva as respostas no arquivo de contrato do seu projeto (§14) como
decisões, com datas. Quando o código e o contrato discordarem lá na frente, é
do contrato que você argumenta.

---

## 3. A arquitetura em uma página

Um processo, um arquivo SQLite, três trabalhos num laço de ~30 segundos:

```
   ┌────────────────────── a cada ~30 s ───────────────────────┐
   │                                                            │
   │  1. INGESTÃO   consulta os portais → livro (dedup por chave)│
   │  2. RESOLUÇÃO  liquida o que o gateway deixou em dúvida     │
   │  3. EMISSÃO    uma DPS assinada por fato gerador → SEFIN    │
   │  4. RECARGA    consulta recargas → emite                    │
   │  5. CONCILIA   1×/dia após 05:00: ontem vs. adquirente      │
   │  6. SAÚDE      1×/dia: o cliente consegue baixar o PDF?     │
   └────────────────────────────────────────────────────────────┘

   Ao lado, no mesmo contêiner:
     receptor de webhook  ← a adquirente faz POST das URLs de Pix aqui
     portal do cliente    → consulta de notas por CPF/CNPJ, só leitura
     túnel                → publica os dois em HTTPS
```

Escolhas de projeto que valem copiar:

- **Um processo, um arquivo SQLite.** Sem fila de mensagens, sem Postgres, sem
  framework web. O sistema inteiro tem ~5.700 linhas de Python; o daemon e o
  núcleo usam só a biblioteca padrão, e as únicas dependências de terceiros
  são da camada fiscal (`lxml`, `signxml`, `requests`, `cryptography`). Isto
  roda sem supervisão num aparelho por meses — cada dependência é um passivo
  de atualização.
- **Idempotência mora nas chaves primárias**, não na lógica da aplicação.
  Reconsultas, replays após queda e entregas duplicadas de webhook são todos
  inofensivos porque a chave já existe.
- **A conciliação é auditora, não emissora.** Ela confirma que cada centavo
  liquidado corresponde a exatamente uma nota, e só emite para dinheiro que
  nada mais explicou.
- **Proteja cada fase do laço separadamente.** As seis etapas falham por
  motivos independentes — seus portais, o gateway, sua adquirente e o host do
  PDF são quatro panes diferentes — então cada uma ganha seu próprio
  `try`/`except` e uma falha custa apenas a própria fase. O formato óbvio (um
  `try` em volta do ciclo) põe a ingestão em primeiro lugar e deixa um portal
  lento cancelar *emissão e recuperação*, que não têm nada a ver com ele. A
  implementação de referência subiu assim e pagou: em 27/07/2026 os endpoints
  de relatório do portal ficaram lentos a ponto de estourar um timeout HTTP de
  30 s e **todo ciclo morreu na primeira linha por duas horas**, levando junto
  a etapa de recuperação do §6.2. **Um portal que você não consegue ler nunca
  pode impedir que você declare vendas que já leu.**
- **Degradar para anônimo, nunca para errado.** Qualquer incerteza sobre
  identidade resolve para *sem tomador informado*.

---

## 4. O modelo do dinheiro — o coração da coisa

Desenhe esta tabela para a **sua** lavanderia antes de escrever código. Todo
caminho que o dinheiro percorre precisa ter **exatamente um** lugar onde ele
vira nota.

| Caminho do dinheiro | Detectado por | Faturado por | Quando |
|---|---|---|---|
| Lavagem/secagem direta (cartão ou Pix na máquina) | Consulta do relatório de vendas → `transactions` | emissor de lavagem | tempo real (~30 s) |
| Recarga de carteira (no totem) | Consulta do relatório de recargas → `recharge_events` | emissor de recarga | no mesmo dia, tempo real |
| Lavagem com carteira (saldo pré-carregado) | Consulta de vendas → `transactions` | **nunca** | o dinheiro já foi declarado na recarga |
| Dinheiro que a adquirente liquidou e nenhum registro do portal explica | Conciliação diária | emissor de contingência | D+1, após revisão |

Dois valores que nunca são faturados: **cashback** de recarga (crédito bônus,
não é dinheiro recebido) e qualquer coisa de uma **identidade excluída** (o
autoconsumo do dono).

O invariante que você está protegendo: **cada centavo, exatamente uma nota.**
Escreva essa frase no topo do seu módulo de conciliação.

> **Por que a lavagem com carteira é a armadilha.** Ela *parece* exatamente
> uma venda: mesmo relatório, mesmo formato de linha, um valor e um horário.
> Se você faturar, declarou aquele dinheiro duas vezes — uma quando o cliente
> recarregou, outra quando ele gastou. A implementação de referência a exclui
> no seletor de linhas *e* reconfere a bandeira de pagamento dentro do
> emissor, porque uma única guarda num caminho de dupla declaração não basta.

---

## 5. O modelo de dados

Um arquivo SQLite em modo WAL. Crie com `IF NOT EXISTS` a cada conexão, mais
uma função de migração aditiva. Tabelas principais:

| Tabela | Chave | Guarda |
|---|---|---|
| `transactions` | `dedup_key` = `"{portal}:{id_transacao}"` | toda lavagem/secagem consultada |
| `recharge_events` | `dedup_key` = `"{paid_at}\|{terminal}\|{customer}\|{centavos}"` | recargas no totem (o relatório não tem id — você precisa sintetizar um) |
| `invoices` | `UNIQUE (ambiente, dps_id)` | uma linha por DPS; `status` ∈ pending/emitted/rejected/unknown |
| `clients` | `name_norm` único; `cpf`/`cnpj` | cadastro de identidades |
| `acquirer_transactions` | `"card:{nsu}"` / `"pix:{e2e_id}"` | linhas de liquidação |
| `pix_files` | `reference_date` | URLs de CSV entregues por webhook |
| `recon_runs` | id | uma linha por execução diária, com lista JSON de divergências |
| `dps_sequence` | `(ambiente, serie)` | o número monotônico da nota |

### 5.1 Chaves de deduplicação são sagradas

**Mudar o formato de qualquer chave faz todo registro já visto parecer novo na
próxima consulta → emissão em massa duplicada.** Se um formato precisar mudar,
a mesma release tem de migrar as chaves armazenadas. Coloque isso no seu
arquivo de contrato como um "nunca faça".

A chave de recarga é composta porque aquele relatório não traz id, nem NSU,
nem documento — só nome de conta, bandeira, valor e horário. Escolha os
componentes de modo que duas recargas genuinamente distintas nunca colidam, e
que a mesma recarga sempre produza a mesma string.

### 5.2 Valores são centavos inteiros, do início ao fim

Nunca deixe um float entrar no armazenamento ou na aritmética. Formate para
string decimal só na borda, ao montar o XML ou renderizar HTML.

### 5.3 Mudanças de esquema são só aditivas

O banco de produção é anterior a toda mudança que você fizer. Nunca presuma
banco novo, nunca renomeie ou remova coluna sem migração.

> **Caso real — a reconstrução que comeu uma coluna.** O SQLite não consegue
> remover um `UNIQUE` declarado inline, então *afrouxar* uma restrição obriga
> a reconstruir a tabela inteira: cria a nova, copia, dropa, renomeia. A
> reconstrução da implementação de referência copiava uma **lista de colunas
> fixa no código**, e uma coluna adicionada por migração posterior não estava
> nela. Toda reconstrução descartava silenciosamente aquela coluna e seus
> dados — e a conexão seguinte a recriava, vazia, que é exatamente por que o
> teste de formato do esquema nunca percebeu. Copie as colunas que a tabela
> antiga **realmente tem** (`PRAGMA table_info`), nunca uma lista digitada.
> Reconstrua dentro de uma transação com `foreign_keys=OFF`, verifique
> `PRAGMA foreign_key_check` antes do commit, e **ensaie contra uma cópia do
> banco real**.

---

## 6. O pipeline de emissão

### 6.1 Emissão em duas fases — o contrato de segurança contra quedas

Este é o trecho de código mais importante do sistema. Exatamente uma função
pode criar notas, e o contrato dela é:

**Fase 1 — uma transação SQLite, commitada *antes* de qualquer chamada de
rede:** reserva o próximo número de DPS, monta o XML, assina, **grava o XML
assinado em disco**, insere a linha em `invoices` como `pending` e a vincula à
linha de origem (transação / recarga / linha de liquidação). Tudo atômico.

**Fase 2 — transmitir:** POST no gateway; atualiza o status para `emitted`,
`rejected` ou `unknown`.

**Fase 3 — recuperação:** para toda nota `pending`/`unknown` do ambiente
ativo, consulte `GET /dps/{dps_id}`. Autorizada → marca emitida e adota a
chave devolvida. Não encontrada → **retransmita exatamente o mesmo XML
assinado, com o mesmo número, lido do disco.**

Por que este formato: o número e o documento assinado existem em disco antes
que qualquer coisa possa dar errado, então uma queda em qualquer ponto deixa
um estado recuperável, e a recuperação é uma *consulta*, nunca uma reemissão.
Retransmitir um ID de DPS idêntico é seguro — o gateway o trata como o mesmo
documento.

Consequências que você precisa preservar:

- **Nunca apague os arquivos XML de DPS arquivados.** Eles são a fonte da
  retransmissão. Particione o arquivo **por ambiente** (ver 6.3).
- **Nunca reutilize nem zere um número de DPS.** Buracos por emissões
  rejeitadas são legais e esperados.
- **`rejected` é fila de mensagens mortas.** Erros de esquema e de regra não
  se curam sozinhos; só reprocesse manualmente, depois de corrigir a causa.
  **Nunca reprocesse `rejected` automaticamente.**
- **Falhas internas do gateway (HTTP 5xx, código `E999`) têm de continuar
  reprocessáveis** — marque como `unknown`, nunca como morta.

### 6.2 Rode a recuperação dentro do laço, não só na inicialização

> **Caso real — seis dias de dinheiro não declarado.** A recuperação rodava
> exatamente uma vez, na partida do daemon. Um timeout de leitura deixou a
> nota nº 161 de produção como `unknown`; a caixa então rodou treze dias sem
> reiniciar. A nota ficou encalhada seis dias e R$17,90 deixaram de ser
> declarados. O gateway, de fato, nunca a havia gerado (`E2404`).
>
> O que a tornou invisível: `unknown` é o único estado que significa *pode
> haver dinheiro não declarado*, e ele está escondido de todas as outras redes
> de segurança — a transação já está vinculada àquela nota, então saiu da
> consulta de "precisa emitir" e nenhum outro caminho a pegaria de novo. O
> relatório de status mostrava um limpo `pending_emission: 0`. Só a lista de
> pendências do comando de auditoria a mostrava, e nada escalou.

Chame a recuperação **dentro do laço**, antes da etapa que gera números novos.
Coloque um intervalo (5 minutos é o certo — a causa usual de `unknown` é uma
indisponibilidade do gateway, e reenviar por ela a cada 30 segundos é carga
inútil), e faça com que ela **nunca lance exceção**: recuperação é "melhor
esforço" e não pode derrubar o ciclo que declara as vendas de hoje.

### 6.3 Separação de ambientes

Dois ambientes: **homologação** (teste; as notas não têm valor legal) e
**produção** (real). Uma variável de ambiente seleciona: a URL base do
gateway, o campo `tpAmb`, a sequência de números de DPS, o diretório de
arquivamento do XML assinado e quais notas a recuperação pode tocar.

> **Caso real — a colisão que travou a emissão.** O ID da DPS é
> `"DPS" + município(7) + tipo(1) + CNPJ(14) + série(5) + número(15)` — 45
> caracteres que **não embutem o ambiente**. Produção reinicia a numeração em
> 1, indo direto para IDs que homologação já gastou. O esquema declarava
> `dps_id TEXT NOT NULL UNIQUE` globalmente. No segundo dia de produção, o
> primeiro número que homologação já havia usado bateu nessa restrição, a
> transação de emissão sofreu rollback, e **a emissão em produção parou
> completamente** — um laço de retry a cada 30 segundos que jamais poderia dar
> certo, com vendas ficando sem declaração até alguém notar.
>
> A unicidade tem de ser `UNIQUE (ambiente, dps_id)`. A mesma armadilha vale
> para o arquivo de XML em disco: um diretório plano deixa o arquivo de
> produção sobrescrever o de homologação para o mesmo número. Particione como
> `dps/{ambiente}/{dps_id}.xml`.

E mais: **a recuperação tem de ser restrita ao ambiente ativo.** Consultar uma
nota de homologação remanescente contra o gateway de produção — ou pior,
retransmiti-la para lá — é como você empurra um documento de teste, sem valor,
para dentro do registro real.

### 6.4 Montando e assinando a DPS

Layout nacional da NFS-e, versão 1.01, namespace
`http://www.sped.fazenda.gov.br/nfse`. A ordem dos campos importa — o esquema
valida por sequência. Para um prestador do Simples Nacional ME/EPP, o
documento mínimo é:

```
DPS[versao=1.01]
└── infDPS[Id=<id de DPS, 45 caracteres>]
    ├── tpAmb            1=produção, 2=homologação
    ├── dhEmi            ISO-8601 com offset, precisão de segundos
    ├── verAplic         identificador da sua aplicação
    ├── serie, nDPS
    ├── dCompet          competência (usamos a data da venda)
    ├── tpEmit           1 = emitida pelo prestador
    ├── cLocEmi          código IBGE do município
    ├── prest
    │   ├── CNPJ
    │   └── regTrib  { opSimpNac=3, regApTribSN=1, regEspTrib=0 }
    ├── toma             OPCIONAL — omita inteiro para sem tomador informado
    │   ├── CPF | CNPJ   exatamente um
    │   └── xNome        OBRIGATÓRIO quando toma está presente
    ├── serv
    │   ├── locPrest/cLocPrestacao
    │   └── cServ { cTribNac, xDescServ, cNBS? }
    └── valores
        ├── vServPrest/vServ
        └── trib
            ├── tribMun { tribISSQN=1, tpRetISSQN=1 }
            └── totTrib/pTotTribSN      ← sua alíquota, nunca 0
```

**Assinatura:** XMLDSIG *enveloped*, **RSA-SHA1** com digest SHA-1 e Canonical
XML 1.0, referenciando `#<o Id do infDPS>`. Sim, SHA-1 — é o que o padrão
nacional exige. Sua biblioteca de criptografia vai brigar com você por causa
disso; a implementação de referência estende a classe do assinador para
desligar a checagem de obsolescência. Não "atualize" para SHA-256; o gateway
rejeita o documento. O esquema também espera um `<Signature>` sem prefixo de
namespace.

**Transmissão:** `POST {base}/nfse` com um corpo JSON carregando o XML
assinado **comprimido em gzip e depois codificado em base64**. O sucesso
devolve a `chaveAcesso` (50 dígitos) e o XML da NFS-e autorizada, codificado
do mesmo jeito — arquive isso também.

Endpoints necessários:

| Para quê | Chamada |
|---|---|
| Emitir | `POST {sefin}/nfse` |
| Consultar por ID de DPS (recuperação) | `GET {sefin}/dps/{dps_id}` |
| Consultar por chave | `GET {sefin}/nfse/{chave}` |
| **PDF da DANFSe** | `GET {adn}/danfse/{chave}` — **host diferente**, ver §12.2 |

Tudo sobre **mTLS com seu certificado A1**. Carregue o `.pfx` uma vez na
partida, extraia chave e certificado para arquivos temporários `0600` (as
bibliotecas HTTP geralmente querem caminhos de arquivo) e apague-os na saída.

Códigos de erro do gateway que vale conhecer antes de encontrá-los:

| Código | Significado | Tratar como |
|---|---|---|
| `E999` | erro interno não catalogado, visto em todo o ambiente durante quedas | **transitório**, reprocessar |
| HTTP 5xx | erro interno do gateway | **transitório**, reprocessar |
| `E0207` | documento do tomador rejeitado contra o cadastro vivo da Receita | permanente — seu vínculo está errado |
| `E1235` | violação de esquema (notadamente `toma` sem `xNome`) | permanente |
| `E0712` | `indTotTrib` é proibido para ME/EPP | permanente |
| `E2404` | não existe NFS-e para aquele ID de DPS | **prova de que nunca foi autorizada** — seguro retransmitir |

### 6.5 A descrição é impressa literalmente

O que você puser em `xDescServ` aparece num documento fiscal real. O gateway
não confere. Valide seu template na hora de carregar a configuração: rejeite
marcadores desconhecidos (um erro de formatação no meio da emissão travaria o
daemon) e rejeite marcações de desenvolvimento como `(MOCKUP)` quando o
ambiente for produção.

E mais: **nunca deixe número de cartão ou metadado de cadastro vazar para a
descrição.** Nomes de pagador vindos do portal chegam como
`"Nome - Nº Cartão: 13688169085 - Matrícula: "`. Limpe isso antes de virar
`{payer}`.

### 6.6 A alíquota divulgada nunca é zero

Toda NFS-e precisa informar a carga tributária total aproximada (Lei
12.741/2012). Para o Simples Nacional ME/EPP isso é `<totTrib><pTotTribSN>`, e
é a *única* divulgação disponível — `indTotTrib` é proibido para ME/EPP.

> **Caso real.** Foi ao ar fixo em `0.00`. Toda nota de produção até a nº 18
> declara o serviço como **não tributado**, que não era o que a nota feita à
> mão pelo operador dizia (6,00%). Foi preciso corrigir uma a uma.

Faça disso configuração, não constante — muda com sua faixa de receita — e
faça o carregador de configuração **se recusar a iniciar** com valor fora de
`(0, 100]`.

### 6.7 Quando uma nota sai errada

Mais cedo ou mais tarde uma vai sair: alíquota errada, tomador errado, uma
descrição da qual você se arrepende, um cliente que pede o CPF *depois* de a
nota ter sido emitida. Defina o procedimento antes de precisar dele, porque
você vai precisar sob pressão.

**O sistema não cancela e não substitui.** Isso é proposital. Cancelamento e
substituição são operações raras, cheias de julgamento e com prazo, sobre
documentos que já existem no registro do governo — exatamente o tipo de coisa
que não pode acontecer automaticamente às 3 da manhã porque um laço de
retentativa achou que devia. Seu emissor cria documentos fiscais; nada nele
destrói ou substitui documento.

Então a correção acontece **à mão, no portal Emissor Nacional**, por você ou
pelo seu contador. Qual remédio se aplica, dentro de que prazo e para que tipos
de erro, é regra fiscal, não software — confirme com seu contador, não com sua
IA.

**A parte que é software, e a que morde:** depois de você consertar um
documento à mão, seu banco e a realidade divergiram, e a automação não sabe.
Três regras impedem que isso vire dupla declaração.

1. **Acerte a linha de origem, não a linha da nota.** Nunca edite a tabela
   `invoices` à mão (a regra do §6.1, de que só o emissor escreve nela,
   continua valendo — uma linha de nota editada à mão é um registro fiscal que
   você falsificou em silêncio). Em vez disso, marque a **transação ou o evento
   de recarga** que a gerou, usando o mesmo mecanismo de `excluded` que a
   identidade de autoconsumo do dono usa, e registre por quê e quando. É isso
   que impede o daemon de ver aquela venda como não faturada e emitir uma
   segunda nota para ela.
2. **Nota cancelada significa dinheiro não declarado de novo.** Cancelar sem
   redeclarar é como uma correção vira sonegação. Decida explicitamente, caso a
   caso, se aquela venda ganha nota nova — e, se ganhar, emita pelo caminho
   normal, não inserindo linha à mão.
3. **Confira que série o portal usa antes de emitir qualquer coisa à mão.** Seu
   daemon é dono de uma sequência de números por `(ambiente, série)`, e o ID da
   DPS é montado a partir de série + número (§6.3). Se uma nota feita à mão
   consumir um número que o daemon ainda acredita estar livre, a próxima
   emissão automática colide — a mesma classe de falha que travou a produção no
   caso real do §6.3. **O padrão seguro é uma série separada para tudo que for
   manual**, o que ainda deixa seu trabalho manual trivialmente auditável
   depois.

Dois hábitos que valem desde o começo: mantenha um registro em texto puro de
toda ação fiscal manual (data, número da nota, o que estava errado, o que você
fez, que linhas marcou), e faça da primeira pergunta de qualquer correção
*"este dinheiro está declarado agora, uma vez?"* — não *"como faço o erro
sumir?"*.

---

## 7. Identidade: quem é nomeado numa nota

Esta é a seção mais tentadora de errar, porque ser prestativo aqui é
exatamente o modo de falha.

### 7.1 A regra

Nomear um tomador exige **duas coisas independentes**, e faltando qualquer uma
a nota sai **sem tomador informado**:

1. **Um vínculo baseado em identificador** — um documento que o próprio
   cliente estabeleceu.
2. **Um nome legal da Receita** para aquele documento.

*Sem tomador informado* é legal, correto e o padrão certo. **Um documento
errado ou um nome errado num documento fiscal real é pior do que nenhuma
identificação.**

### 7.2 Vínculos sancionados — e só estes

Um CPF ou CNPJ só chega a uma nota por um identificador que o cliente
estabeleceu, **nunca** por casamento de nome:

1. **ID de carteira** — o e-mail da conta ou o id de usuário do portal na
   transação.
2. **Eco do login no totem** — um cliente cadastrado pagando por Pix/cartão no
   totem não tem id de carteira, mas o portal embute o número do cartão de
   cadastro ou a matrícula dele num campo de texto livre. Isso é um ID que o
   cliente digitou.
3. **Junção por nome de conta, só para recargas** — a string de cliente do
   relatório de recargas *é* o nome de exibição da própria conta de carteira,
   a mesma que o cadastro lista. Juntar por ela é um vínculo por id de conta,
   não um chute de nome, porque os dois lados vêm do mesmo registro de conta.
   Um nome de pagador observado num *extrato bancário* nunca pode satisfazer
   essa junção.
4. **Vínculo manual pelo operador** — uma afirmação explícita, registrada.

Um documento meramente *observado* como pagador de Pix num arquivo de
liquidação é registrado para eventual vínculo posterior, mas **não é elegível
a tomador**. Arquivos de adquirente também mascaram documentos de pagador
(`***XXXXXX**`), então eles nunca podem ser iguais a um documento armazenado —
não tente "consertar" identidade com eles.

CPF e CNPJ são tratados de forma idêntica, distinguidos **só pelo
comprimento** (11 vs 14 dígitos, cada um com seu dígito verificador mod-11).
Vivem em colunas exclusivas e elementos XML exclusivos: **um CNPJ num campo de
CPF é uma NFS-e quebrada**, e o gateway rejeita.

### 7.3 O nome legal — o gateway imprime o que você mandar

Dois fatos, ambos estabelecidos contra o gateway real:

- **`xNome` é obrigatório** dentro de `toma`. Enviar só o documento é
  rejeitado (`E1235`). Não existe modo "deixa o governo preencher", e a API
  **não expõe** consulta de CPF → nome.
- **O gateway copia `xNome` literalmente** para a NFS-e autorizada. Uma sonda
  enviou a string literal `"NOME QUE NAO DEVE APARECER"` com um CPF válido e
  voltou **autorizada, carregando esse texto**. Ele valida o *documento*,
  nunca o nome.

Portanto: **o que você enviar *é* o Nome/Razão Social da nota.**

> **Caso real.** O campo `name` do cadastro de clientes é digitado pelo
> próprio cliente no momento do registro. No cadastro da implantação de
> referência ele é rotineiramente um primeiro nome solto, um apelido, um erro
> de digitação, ou um nome de empresa com uma letra faltando. Usar esse campo
> como `xNome` afirmou nome legal falso em documentos fiscais reais. Dezoito
> notas consecutivas saíram assim antes de esta regra existir, e precisaram de
> substituição formal.

Então mantenha uma coluna **separada** `nome_legal`, cacheada por documento,
preenchida por exatamente três fontes:

| Documento | Fonte | Custo |
|---|---|---|
| CNPJ | Base **pública** de CNPJ da Receita (razão social é dado público) | **grátis**, sem contrato |
| CPF | SERPRO Consulta CPF | contratado, cobrado por consulta |
| qualquer um | O operador, lendo o nome no portal Emissor Nacional | trabalho manual |

Essa assimetria é por que empresa é fácil e pessoa é difícil. Os espelhos
públicos de CNPJ limitam taxa (medido numa tarde: um devolveu 429, um 503, um
funcionou), então tente uma lista configurável em ordem e cacheie a resposta
para sempre.

**Sem nome legal, emita sem tomador informado.** Degradar para anonimato é
sempre correto; degradar para um nome chutado, nunca.

Construa um comando de lista de trabalho que mostre os documentos vinculados
que estão transacionando *sem* nome legal — são exatamente os clientes cujas
notas estão saindo anônimas. É uma lista de trabalho, não uma gambiarra.

### 7.4 Nunca conserte isso editando nomes no portal do operador

Isso derrota a regra (um campo digitado pelo cliente é indistinguível de um
verificado) **e corrompe o dinheiro**: o cadastro sincroniza clientes pelo nome
normalizado, enquanto os saldos de carteira dependem do id da linha de
cliente. Renomear um cliente insere uma *segunda* linha — o crédito da recarga
cai na nova, as lavagens com carteira continuam consumindo da antiga, e
lavagens já pagas no momento da recarga são faturadas uma segunda vez.

O portal do operador é lugar de *ler* nomes, nunca de escrever.

### 7.5 Identidades excluídas

Marque a conta do próprio dono (e qualquer outra identidade de autoconsumo)
como excluída. **Todo** caminho de emissão precisa checar: emissor de lavagem,
emissor de recarga e a contingência da conciliação. Adicione um filtro por
nome na ingestão como defesa em profundidade.

---

## 8. Ingestão — VendPago / erpvending

Concreto, porque você tem o mesmo sistema. Espere que os detalhes mudem; o que
copiar é o *formato*.

### 8.1 O handshake de autenticação

Sem navegador. HTTP puro com um cookie jar:

1. `GET {erp}/auth/login/index` → cookie de sessão inicial
2. `POST {erp}/auth/login/index` com `username` / `password` / `login`
3. `GET {erp}/` → **raspe o token SSO rotativo** do HTML da home (ele aparece
   dentro de URLs de portal no formato `/token/{hex}/`)
4. `GET {portal}/token/{TOKEN}/link_redirect/;/banco_redirect/{banco}/client_redirect/`
   → cria a sessão própria daquele portal

Sessões expiram. **Todo caminho de busca precisa capturar isso e refazer o
login.** Detecte expiração de dois jeitos: um HTTP 301/302/401/403, *e* um 200
cujo content-type seja HTML em vez de JSON (uma sessão deslogada devolve a
casca da tela de login com status de sucesso).

Distinga **sessão expirada** (refazer login) de **rede inacessível** (tentar
depois, a sessão pode estar boa) — exigem respostas diferentes, e confundir as
duas faz uma falha momentânea de DNS queimar um login a cada ciclo.

### 8.2 Os endpoints

| O quê | Chamada |
|---|---|
| Lavagens, um dia | `POST {portal}/relatoriogeral/relatorioVendasGeral/format/json/dia/{AAAA-MM-DD}` com header `X-Requested-With: XMLHttpRequest` → `consumos[]` |
| Recargas | `POST {portal}/relatoriogeral/relatorioRecargasTotensGeral/format/json` → `recargas[]` |
| Cadastro de clientes | `POST {portal}/private-label/usuario` com formulário todo vazio = listar tudo → tabela HTML (Nome, Matrícula, Nº Cartão, e o id de usuário nos links das linhas) |

> **Peculiaridade que molda o projeto: o relatório de recargas serve SÓ HOJE.**
> O filtro `/data/{date}` dele está **quebrado no servidor** — todo formato,
> todo método, toda data, inclusive o dia corrente, devolve lista vazia. Então
> recargas só podem ser capturadas por consulta contínua. Se seu daemon
> estiver fora do ar na virada da meia-noite, o feed de recargas daquele dia
> **some para sempre** — que é justamente por que a conciliação com a
> adquirente existe como contingência para dinheiro que nenhum registro do
> portal explica.

Consulte o relatório de vendas dos **últimos 2 dias**, não só hoje: ele
funciona para dias passados, linhas de liquidação tardia aparecem, e a
deduplicação torna o replay gratuito.

### 8.3 Peculiaridades dos dados

- Nomes são digitados pelos usuários. Erros de digitação e apelidos são a
  norma.
- Campos de carteira só vêm preenchidos em pagamentos da bandeira de carteira.
  Um cliente logado pagando por Pix ou cartão aparece só dentro da string
  composta de texto livre.
- Registros de recarga não têm id, nem NSU, nem documento — só nome de conta,
  bandeira, valor, cashback e horário.
- Valores chegam com nomes de campo diferentes por portal, alguns em centavos.
  Normalize na fronteira para um único modelo interno, e **guarde o payload
  bruto** na linha. Você vai precisar dele quando algo parecer estranho seis
  semanas depois.

---

## 9. A adquirente — o que qualquer banco precisa te dar

Stone é o exemplo trabalhado. Se você está em outra adquirente, esta é a
interface a satisfazer; o resto do sistema não se importa.

**Sua camada de adquirente precisa produzir**, para uma data de referência,
uma lista de linhas de liquidação com:

| Campo | Obrigatório? | Usado para |
|---|---|---|
| Uma **chave única estável** | **sim** | dedup: `"card:{nsu}"` / `"pix:{e2e_id}"` |
| valor em centavos | **sim** | casamento, totais |
| data de referência | **sim** | de qual dia é a conciliação |
| NSU / código de autorização | para cartão | casar com as lavagens do portal |
| **uma chave que o PORTAL DO OPERADOR também informe** | **sim, para cada meio de pagamento** | separar lavagem de recarga (§9.1b) |
| nome/documento do pagador | só Pix, se houver | *observação* de identidade apenas (§7.2) |
| horário de captura | bom ter | |

Nada mais no sistema toca a adquirente.

### 9.1b A chave de dedup e a chave de casamento não são a mesma chave

> **Esta custou duas semanas de notas duplicadas. Leia duas vezes.**

Uma linha de liquidação precisa de **dois** identificadores, e normalmente
eles são campos diferentes:
>
> - a **chave de dedup**, que só precisa ser única e estável *dentro dos dados
>   da própria adquirente* (para Pix, a e2e id é a escolha natural);
> - a **chave de casamento**, que precisa ser um valor que o **portal do
>   operador também informe na mesma venda**. A única função dela é responder
>   "esta linha é uma lavagem que o portal já me contou, ou é dinheiro novo?"

Para cartão as duas coincidem com frequência suficiente para você nunca
perceber. Para Pix, não. No exemplo trabalhado, a e2e id do arquivo Pix
(`E1823…`) **não aparece em lugar nenhum** do portal do operador, enquanto o
id de transação da própria adquirente (`A3086…`, *outra coluna do mesmo CSV*)
é idêntico ao campo que o portal chama de `autorizacao`. Pegue a coluna errada
e toda lavagem paga por Pix vira uma linha que não casa com nada.

**Prove o mapeamento com dado real antes de confiar nele.** Para cada meio de
pagamento que suas máquinas aceitam, pegue uma venda real e ache o mesmo
identificador dos dois lados — arquivo da adquirente e relatório do portal. Se
não achar nenhum, não coloque no ar a nota de contingência para aquele meio de
pagamento; deixe essas linhas para um humano. Escreva o mapeamento no seu
documento de contrato, porque ele é invisível no código: parece um nome de
coluna qualquer.

Duas armadilhas em volta disso:

- **Casamento aproximado de cabeçalho vai te trair.** Esses CSVs têm colunas
  chamadas `id`, `pix_transaction__e2e_id`, `transaction_id`. Um teste frouxo
  de "o cabeçalho contém `id`" escolhe a errada em silêncio — e continua
  escolhendo depois de uma mudança de cabeçalho, então nada nunca dá erro.
  Case o nome da coluna **exatamente**, e teste que um arquivo *sem* aquela
  coluna produz chave vazia, e não uma chave errada de aparência plausível.
- **Um meio de pagamento pode chegar pelos dois caminhos.** Uma lavagem paga
  por Pix e uma recarga de carteira paga por Pix caem no mesmo arquivo,
  idênticas a não ser pela chave. "Pix quer dizer recarga" é uma suposição
  errada que se lê como óbvia.

### 9.1 Especificidades da Stone

- **XML de liquidação de cartão**: disponível na manhã D+1 por data de
  referência, buscado por um GET simples. **Não contém nenhum documento de
  pagador.** Capturas de crédito podem aparecer **dias** depois da venda.
- **CSV de Pix**: **só por webhook — não existe API de consulta.** Você dispara
  um pedido assíncrono de arquivo; a Stone depois faz POST de uma **URL
  pré-assinada e expirável** num webhook que você registrou. Ou seja, você
  precisa de um receptor HTTPS público antes de a conciliação de Pix funcionar.
  Documentos de pagador no CSV vêm **mascarados**.
- **Um webhook por chave de API** (409 significa que já existe — use a chamada
  de atualização para movê-lo). A Stone valida a URL no registro com um POST
  que precisa receber 2xx **em até 3 segundos**, então o receptor tem de estar
  no ar *antes* do registro.

### 9.2 A conciliação

Uma vez por dia, depois das 05:00 local (os arquivos ficam prontos por volta
das 04:00 de Brasília), para ontem, exatamente uma vez por data:

1. Importe as linhas de liquidação (dedup pela chave).
2. **Case as lavagens**: linha de liquidação → transação do portal por NSU,
   depois por código de autorização, depois — só se existir exatamente um
   candidato — por valor+dia.
3. **Tudo o que não casou é recarga.** Amarre à recarga que ela liquida: o
   evento mais antigo de mesmo valor ainda não amarrado, olhando **para trás**
   até 35 dias (capturas de crédito atrasam). Uma vez amarrado, é permanente.
   - Se a nota daquele evento ainda estiver pendente, **espere** — revisite na
     próxima execução. Emitir pelo lado da liquidação aqui duplicaria a nota.
   - Só dinheiro que **nenhum evento reportou** ganha nota de contingência.
4. **Sanidade de totais**: dinheiro liquidado vs. dinheiro faturado. Diferenças
   entram numa lista de divergências.

**Nada na conciliação é corrigido automaticamente.** Divergências ficam
registradas em JSON para um humano ler. Um relatório diário que conserta as
coisas em silêncio é um relatório diário que ninguém lê.

#### O passo 3 é a linha de código mais perigosa do sistema

"Tudo o que não casou é recarga" é uma **suposição sobre a qualidade do passo
2**. Quando o passo 2 para de casar um meio de pagamento inteiro em silêncio,
o passo 3 não falha — ele alegremente fatura dinheiro que já estava faturado,
uma vez por dia, para sempre. É a falha descrita em §9.1b, e ela rodou duas
semanas antes de alguém notar.

Duas coisas tornam isso sobrevivível:

- **O fallback por mesmo valor não vai te salvar.** Se todas as suas vendas
  têm o mesmo preço, "casar por valor quando existe exatamente um candidato"
  nunca dispara, porque os candidatos nunca são únicos. Não conte com ele como
  rede de segurança; ele é só uma conveniência para o valor esquisito raro.
- **Coloque um alarme para quando o passo 3 disparar em cima de algo
  suspeito.** Antes de faturar uma linha de contingência, verifique se ela cai
  sobre o valor de uma lavagem **já faturada** com poucos minutos de
  diferença. Se cair, registre na lista de divergências e force o status da
  rodada para "precisa de atenção".

Faça o alarme **avisar, nunca suprimir.** É tentador simplesmente pular a
emissão — resista. A checagem é heurística, e uma recarga verdadeira pulada
por engano sub-declara receita real, o que é pior do que uma duplicata
sinalizada que você pode cancelar. Sinalize e deixe o humano decidir.

E garanta que o aviso chegue ao humano: se parte da sua conciliação termina de
forma **assíncrona** (um arquivo entregue por webhook que chega depois de a
rodada da manhã já ter fechado e escrito seu "ok"), os achados dela precisam
ser devolvidos ao relatório daquele dia. Senão o alarme dispara dentro de um
log que ninguém lê — que foi exatamente como duas semanas se passaram.

---

## 10. Exatamente um daemon escreve

### 10.1 A regra

Dois daemons não compartilham estado e cada um emitiria uma nota para cada
venda. É o jeito mais rápido de declarar em dobro um mês inteiro de
faturamento.

### 10.2 Dê dentes à regra, no código

Uma variável de ambiente não basta — alguém vai rodar um comando na máquina
errada às 2 da manhã durante uma pane. Na implementação de referência:

- Toda máquina tem um **papel**: `production` (padrão) ou `standby`.
- Numa máquina standby, **todo comando capaz de emitir, ingerir, conciliar,
  receber webhooks ou reapontá-los se recusa a iniciar**, com uma mensagem de
  erro que diz o que fazer em vez disso.
- O contorno sancionado é uma **tomada de controle por desastre** explícita,
  que grava um **arquivo** marcador no diretório de dados — não uma variável
  de ambiente, para que ela sobreviva a reinícios durante a emergência mas não
  possa ficar ligada em silêncio numa configuração comitada.
- Declarar a tomada de controle **primeiro sonda a caixa de produção por TCP**
  e se recusa enquanto ela responder. Existe um `--force` para "a caixa está
  de pé mas o disco morreu", e deve ser desconfortável de digitar.
- O `status` mostra o papel e qualquer tomada ativa, para você distinguir as
  duas máquinas de relance.

### 10.3 O portal do cliente abre o banco somente leitura

`file:...?mode=ro`. Ele serve a internet pública; nunca pode conseguir
escrever.

---

## 11. Subida: o plano em fases

Não vá do repositório vazio direto para notas reais. Cada fase tem um portão
que você precisa passar antes da próxima.

### Fase 0 — máquina de desenvolvimento, sem rede para nada real
Repositório, venv, esquema, carregador de configuração, esqueleto da suíte de
testes. Gere um **certificado autoassinado descartável** para os testes.
Defina `role=standby` no `.env` de desenvolvimento **no primeiro dia**, antes
de o emissor existir — é muito mais difícil impor essa disciplina depois.

*Portão:* os testes rodam.

### Fase 1 — só ingestão
Handshake do portal, consultas, normalização, o livro, chaves de dedup.
Deixe a política em **`off`**: registra tudo, não emite nada.

*Portão:* rode um dia inteiro. As linhas do seu livro batem com o que você
consegue ver à mão no portal, incluindo uma lavagem com carteira, uma lavagem
com cartão e uma recarga. Sem duplicatas depois de reiniciar.

### Fase 2 — emissão em homologação
Aponte para o gateway de **homologação** com seu certificado real. Ligue a
política por transação. Notas de homologação não têm valor legal — é aqui que
você quebra as coisas.

*Portão:* uma nota é autorizada de ponta a ponta; você provocou e se recuperou
deliberadamente de um timeout, de uma rejeição e de uma morte no meio da
emissão (`kill -9` no processo entre a fase 1 e a fase 2, e confirme que a
recuperação retransmite o mesmo número). Confira o XML resultante contra o que
seu contador espera, campo a campo, pelo menos uma vez.

### Fase 3 — conciliação
API da adquirente, receptor de webhook, uma URL pública, a execução diária.

*Portão:* um dia inteiro concilia com zero divergências, e você viu um CSV de
Pix chegar por webhook e se importar sozinho.

### Fase 4 — o portal
Consulta somente leitura, busca e cache da DANFSe. §12.

*Portão:* você consegue consultar uma nota real (de homologação) por documento
e baixar o PDF dela.

### Fase 5 — a virada para produção

Isto é uma **época fiscal**, e é de mão única. Faça direito:

- Escolha a **data** da virada com seu contador.
- Defina um corte **"emitir a partir de"**: vendas datadas **estritamente
  antes** dessa data **nunca são faturadas automaticamente por nenhum
  caminho** — nem o emissor de lavagem, nem o de recarga, nem a contingência
  da conciliação. Aquele passivo é declarado à mão. A conciliação ainda deve
  *reportar* esse dinheiro como "emitir manualmente", para nada ser esquecido.
- Espere que a numeração de produção **comece em 1** — veja o caso da colisão
  em §6.3 e garanta que sua unicidade seja por ambiente **antes** de virar.
- Vire, e assista à primeira nota ser autorizada. Confira em nfse.gov.br pela
  chave, como um cliente faria.

> **A regra do passivo, sem rodeios.** Dinheiro que você já declarou à mão tem
> de ficar permanentemente excluído da automação. O operador da implantação de
> referência faturou tudo à mão antes da virada; o corte "emitir a partir de"
> é o que impede o daemon de declarar aquilo uma segunda vez, para sempre.
> Qualquer coisa que você faturar manualmente depois — uma correção, uma
> substituição — precisa do mesmo tratamento: marque as linhas de origem como
> excluídas no banco, com uma nota explicando.

---

## 12. O portal do cliente

Uma página pública, somente leitura, onde o cliente digita CPF ou CNPJ e
encontra suas notas. Vale construir: transforma "cadê minha nota?" de uma
mensagem de WhatsApp num link, e é o que torna todo o sistema visível para
seus clientes.

### 12.1 As promessas dele sustentam o resto

- Conexão **somente leitura** com o banco. Sem estado de sessão.
- **Sem cookies, sem armazenamento no navegador, sem analytics, sem recursos
  externos.** Hospede fontes e imagens você mesmo — um link para o Google
  Fonts entrega o IP dos seus visitantes a um terceiro. Se você publicar uma
  página de privacidade afirmando isso (e deve, pela LGPD), então qualquer
  mudança futura que adicione um cookie é uma decisão jurídica consciente, não
  um ajuste de estilo.
- **Documentos são validados por dígito verificador, e entrada malformada e
  resultado vazio devolvem a *mesma* resposta genérica.** Caso contrário o
  portal vira um oráculo para "esse CPF é cliente aqui?".
- **Não registre em log os documentos consultados.**
- Limite de requisições por IP.
- Notas emitidas para desconhecidos não cadastrados não têm tomador e são
  intencionalmente **não localizáveis** — a resposta vazia incentiva o
  cadastro.

### 12.2 O PDF da DANFSe vem de outro host

> **Caso real — o "bad gateway" silencioso.** `GET /danfse/{chave}` contra o
> gateway principal responde **501**, nos *dois* ambientes. Foi isso que
> chegou aos clientes como download quebrado por semanas, e ninguém notou até
> um cliente reclamar. O PDF é servido pelo **ADN** (Ambiente de Dados
> Nacional), pelo mesmo certificado mTLS:
> `https://adn.nfse.gov.br/danfse/{chave}` (produção),
> `https://adn.producaorestrita.nfse.gov.br/...` (homologação). Derive esse
> host do ambiente como configuração própria — **nunca monte o cliente de
> DANFSe sobre a URL base de emissão.**

Sirva PDFs **apenas** para chaves presentes na sua própria tabela de notas
(nunca um proxy aberto), e cacheie em disco. O ADN é instável de forma
intermitente — um 502 foi observado segundos depois de uma busca bem-sucedida
— então tente de novo uma vez antes de concluir que algo quebrou.

### 12.3 Verificação de saúde: prove que o cliente consegue baixar

Sua auditoria prova que o *dinheiro* está declarado. Ela não diz nada sobre o
cliente conseguir obter o documento. Adicione uma checagem diária que baixe o
PDF da nota mais recente **exatamente do jeito que o portal faz** e registre OK
ou QUEBRADO. Tente de novo uma vez antes de gritar (um monitor que alarma a
cada oscilação é ignorado, o que te devolve ao ponto de partida). Ela nunca
pode lançar exceção: uma DANFSe quebrada é falha de relatório, não fiscal, e
nunca pode parar a emissão.

### 12.4 Se você oferecer um recibo para notas anônimas

Um cliente *cadastrado* cuja nota saiu anônima por falta de nome legal não é a
mesma coisa que um desconhecido não cadastrado: ele vinculou um documento, e
responder "nenhuma nota encontrada" o pune por uma lacuna que é sua. A
implementação de referência entrega a ele um **recibo de atendimento**: HTML
imprimível, gerado sob demanda, não armazenado. Se você copiar:

- Ele **não é documento fiscal** e precisa dizer isso, com destaque. Imprima o
  número e a chave da nota real para o cliente conferir a nota (anônima) em
  nfse.gov.br. **Nunca deixe um cliente acreditar que o CPF dele está numa
  nota quando não está.**
- Registre *quem comprou* uma nota separadamente de *quem está no documento* —
  duas colunas com dois significados. **O id do comprador nunca pode chegar à
  DPS.**
- Chaveie pela **chave de acesso, nunca por um id sequencial** — uma URL por
  id deixa qualquer um enumerar `/recibo/1,2,3…` e colher nomes.
- Faça expirar (24 h é o certo), com validação **na rota**, não só escondendo
  o link, para que uma URL salva pare de funcionar.
- Publique **só o primeiro nome** e o documento mascarado nos últimos dígitos.

---

## 13. Testes — os dentes do contrato

**Regra: todo caminho de dinheiro precisa de um teste para o caso positivo *e*
para o caso "NÃO pode emitir".** O segundo é o teste que te salva.
Concretamente, a suíte deve provar, no mínimo:

- Uma lavagem com carteira **não** gera nota.
- Cashback **não** é faturado.
- Uma identidade excluída não emite nada, em **todos** os caminhos.
- Uma venda anterior à data de virada nunca é faturada automaticamente, em
  todos os caminhos.
- Reconsultar a mesma transação não cria uma segunda nota.
- Um timeout deixa `unknown`, e a recuperação **retransmite o mesmo número com
  o mesmo XML assinado** quando o gateway não tem aquela DPS…
- …e **não retransmite** quando o gateway diz que foi autorizada — adota a
  chave devolvida.
- Uma rejeição **não** é reprocessada automaticamente.
- **Uma ingestão que falha ainda emite o que já está no livro** — o isolamento
  de fases do §3, e o teste que teria pegado o bug de 27/07/2026.
- Uma consulta que volta com **zero linhas ainda conta como olhada
  bem-sucedida** (§17.2), para que uma hora parada não seja confundida com uma
  hora cega.
- Uma linha de liquidação que liquida uma recarga já faturada vincula em vez
  de emitir.
- **Uma lavagem já faturada em tempo real não gera segunda nota quando a linha
  de liquidação dela é conciliada — um teste para cada meio de pagamento que
  suas máquinas aceitam** (§9.1b). Verifique também a *classificação*, não só
  a contagem de notas: uma linha que hoje não emite porque outra guarda a
  pegou vai começar a emitir no dia em que aquela guarda mudar.
- O parser da adquirente coloca o id **casável com o portal** no campo de
  casamento, e um arquivo sem aquela coluna produz chave vazia em vez de uma
  chave errada de aparência plausível.
- Um documento não vinculado nunca vira tomador; um nome digitado pelo cliente
  nunca vira `xNome`.
- Um CNPJ nunca cai num campo de CPF.
- O portal devolve a mesma resposta genérica para um documento inválido e para
  um válido sem resultados.
- A migração de esquema é idempotente, e um banco migrado tem o mesmo conjunto
  **e a mesma ordem** de colunas de um banco novo.

A suíte tem de rodar contra um **certificado descartável** e um **gateway
falso**. Nunca pode falar com um serviço real, e **jamais, sob nenhuma
circunstância, aponte um teste ou experimento para produção.**

Rode a suíte inteira antes de considerar qualquer mudança pronta. Amarre isso
ao que sua IA entende por "pronto".

---

## 14. Configure sua IA para não te machucar

Coloque dois arquivos na raiz do repositório e trate-os como inegociáveis.

**`CONTRACT.md`** — a sua versão dos invariantes: seu modelo de dinheiro, suas
chaves de dedup, sua regra de tomador, sua data de virada, sua lista de "nunca
faça", e as decisões de operador do §2 com datas. Este documento é seu ponto de
partida; reescreva-o nos seus termos conforme constrói, e **atualize-o no mesmo
commit de qualquer mudança que o afete.** Quando uma IA futura discutir com uma
regra, o contrato é o que você aponta — e os casos reais são o motivo de ela
manter a regra em vez de "simplificar".

**`CLAUDE.md`** (ou o equivalente da sua IA) — curto, e quase todo ponteiro:

```markdown
# <projeto> — instruções para assistentes de IA

**Antes de propor ou fazer QUALQUER mudança, leia CONTRACT.md por inteiro.**
Ele é a descrição autoritativa deste sistema: o modelo do dinheiro, os
invariantes rígidos (chaves de dedup, emissão em duas fases, regra do tomador,
separação de ambientes, a virada para produção), as peculiaridades dos
sistemas externos e a lista de "nunca faça". Este programa declara impostos de
um negócio real — um bug declara dinheiro em dobro ou sonega, então correção
vence qualquer instinto de refatoração.

- Rode a suíte de testes inteira antes de considerar qualquer mudança pronta;
  caminhos de dinheiro precisam de teste tanto para o caso que emite quanto
  para o que NÃO pode emitir.
- Produção roda em <a caixa>; implante só por <o comando de deploy>. Nunca
  inicie os serviços de daemon/webhook da máquina de desenvolvimento.
- Mudanças de esquema são só aditivas; nunca mude formato de chave de dedup.
- Semântica fiscal (o quê / quando / quanto / CPF de quem) é decisão do
  operador — pergunte, não chute.
- Atualize CONTRACT.md no mesmo commit de qualquer mudança que o afete.
```

Dois hábitos que se pagaram na construção de referência:

- **Faça a IA nomear o invariante** que a mudança preserva, na mensagem de
  commit, sempre que tocar emissão, casamento, dedup ou identidade.
- **Faça-a escrever primeiro o teste do "NÃO pode".** Uma IA que acabou de
  escrever um teste provando que dinheiro não é declarado duas vezes discute a
  refatoração de um jeito muito diferente de uma que não escreveu.

---

## 15. Configuração

Um `.env`, um namespace, carregado na inicialização. Agrupe de modo que dê para
ver o que é fiscal (perigoso) e o que é operacional (seguro):

```ini
# --- Portais do operador (ingestão) ---
<NS>_VENDPAGO_USERNAME=
<NS>_VENDPAGO_PASSWORD=
<NS>_BANCO=                 # seu identificador de operador nas URLs do portal
<NS>_PORTALS=vendtef,payblu
<NS>_POLL_INTERVAL=30
<NS>_POLL_DAYS=2

# --- Fiscal ---
<NS>_AMBIENTE=homologacao   # homologacao | producao
<NS>_PFX_PATH=certificado.pfx
<NS>_PFX_PASSWORD=
<NS>_CNPJ=                  # só dígitos
<NS>_COD_MUNICIPIO=         # IBGE, 7 dígitos
<NS>_SERIE_DPS=1
<NS>_COD_TRIB_NACIONAL=     # do seu contador
<NS>_COD_NBS=
<NS>_ALIQUOTA_SN=6.00       # sua faixa do Simples. NUNCA 0. A config deve rejeitar 0.
<NS>_DESCRICAO_SERVICO=     # impresso literalmente em notas reais
<NS>_DESCRICAO_RECARGA=
<NS>_EMIT_SINCE=AAAA-MM-DD  # a virada; vendas anteriores NUNCA são faturadas

# --- Adquirente ---
<NS>_STONE_API_KEY=
<NS>_STONE_AFFILIATION_CODE=
<NS>_STONE_DOCUMENT=
<NS>_WEBHOOK_SECRET=        # defina ANTES de registrar o webhook

# --- Identidade (opcional) ---
<NS>_SERPRO_KEY=            # vazio = toda nota de CPF sai sem tomador informado
<NS>_SERPRO_SECRET=
# <NS>_CNPJ_SOURCES=        # espelhos públicos gratuitos, tentados em ordem

# --- Portal ---
<NS>_ENDERECO=
# <NS>_PORTAL_HISTORY_DAYS=7
# <NS>_PORTAL_RECIBO_HORAS=24

# --- Política / segurança ---
<NS>_POLICY=off             # off = só ingestão; per_transaction = emissão real
<NS>_EXCLUDED_CUSTOMERS=    # autoconsumo do dono, separado por ponto e vírgula
<NS>_ROLE=standby           # na máquina de DESENVOLVIMENTO. A caixa usa production.
<NS>_PRODUCTION_HOST=       # sondado antes de permitir tomada de controle
<NS>_CLOUDFLARED_TOKEN=
```

Valide agressivamente no carregamento e **saia** com erro em qualquer coisa
errada. Um erro de configuração na partida é de graça; o mesmo erro descoberto
no meio da emissão é um daemon travado e vendas sem declaração.

**Mantenha os parâmetros fiscais no arquivo de configuração da própria caixa,
preservado entre deploys**, para que corrigir sua alíquota seja uma edição por
SSH e um restart, não um deploy inteiro.

---

## 16. Implantando na sua caixa (Docker)

### 16.1 Layout

```
/opt/<projeto>/
├── .env                      ← configuração, modo 600, FORA do git
├── certificado.pfx           ← modo 600, FORA do git
├── docker-compose.yml
└── data/                     ← o volume que precisa sobreviver a tudo
    ├── <projeto>.db
    ├── dps/{ambiente}/*.xml  ← a fonte de retransmissão. NUNCA apague.
    ├── nfse/*.xml
    └── danfse/*.pdf
```

### 16.2 Compose

```yaml
services:
  fiscal:
    build: .
    restart: unless-stopped
    environment:
      TZ: America/Sao_Paulo
    env_file: .env
    volumes:
      - ./data:/data
      - ./certificado.pfx:/app/certificado.pfx:ro
    # Nenhuma porta publicada: o túnel alcança os processos por localhost.
```

Um contêiner roda quatro processos supervisionados — daemon, receptor de
webhook, portal, túnel — cada um reiniciado ao sair por um pequeno script de
inicialização. Mantê-los juntos significa um deploy, um fluxo de logs, e
nenhuma chance de o portal rodar contra um banco que o daemon moveu.

Baseie a imagem numa imagem Python de verdade (`python:3.13-slim-bookworm` ou
similar). Instale as dependências, copie a aplicação, defina
`PYTHONUNBUFFERED=1` e seu fuso horário.

### 16.3 O túnel

O Cloudflare Tunnel é gratuito e só de saída, então não precisa de
redirecionamento de porta e **segue a máquina que o estiver rodando** — que é
exatamente o que faz a história de recuperação de desastre funcionar. Aponte
`nfse.<domínio>` para a porta do portal e `api.<domínio>` para a do webhook.
Ligue Always-HTTPS e HSTS.

> **Caso real — o túnel que morria a cada poucas horas.** O transporte padrão
> é QUIC sobre **UDP/7844**. A rede da lavanderia bloqueava UDP de saída, então
> as conexões davam timeout e degeneravam num laço permanente de reconexão
> depois de algumas horas — de forma intermitente, que é o pior jeito de
> falhar. Rode o túnel com `--protocol http2`; ele usa TCP/443, que toda rede
> permite.
>
> E mais: **reconexões de borda e avisos de versão no log do túnel são
> normais.** Aprenda cedo como é o seu próprio ruído, ou você vai caçar
> fantasmas.

### 16.4 Procedimento de deploy

Faça disso **um comando** rodado da máquina de desenvolvimento, e faça-o
preservar o `.env` e o banco da caixa. Depois **verifique, toda vez**:

1. o daemon registrou a linha de partida com o ambiente esperado;
2. a auditoria não mostra pendências novas;
3. portal e webhook respondem 200.

**O repositório e a caixa não podem divergir: implante o que você comitou,
comite o que você implantou.** Quando você corrigir algo às pressas por SSH,
comite no mesmo dia, ou o próximo deploy reverte sua correção em silêncio.

---

### 16.5 Na loja ou na nuvem — o sistema não se importa

**Não existe dependência local.** O daemon nunca fala com uma lavadora, uma
secadora ou um totem. Todo endpoint externo é uma URL pública: o portal do
operador (que já é um serviço de nuvem), o gateway do SEFIN, o ADN, a API da
adquirente e o túnel. Os únicos endereços de loopback no código são o túnel
alcançando o webhook e o portal dentro do mesmo contêiner.

Ou seja, uma VM na nuvem é um destino de implantação de primeira classe, não um
arranjo. A implantação de referência fica na lavanderia porque já havia uma
máquina lá.

| | Computador na loja | VM na nuvem |
|---|---|---|
| Custo | hardware uma vez + nobreak | mensalidade pequena |
| Sobrevive a queda de luz na loja | só com nobreak | sim |
| Sobrevive à internet da loja cair | não | sim |
| Roubo, alagamento, calor | risco real | não é seu |
| Backups | você monta | snapshots |
| Onde fica o certificado A1 | com você | no computador de outra empresa |
| Trabalho de rede | reserva de DHCP, VPN, túnel | quase nenhum |

Dimensione pequeno: isto é um processo Python e um arquivo SQLite. 1 vCPU / 1 GB
sobra. **Não** deixe virar banco gerenciado ou cluster Kubernetes — a regra de
poucas dependências do §3 é o que mantém isso sustentável por uma pessoa só.

Indo para a nuvem, quatro coisas mudam:

1. **Região.** Mantenha no Brasil. O banco guarda CPF de cliente; residência
   doméstica simplifica a conversa sobre LGPD.
2. **Fuso horário — um bug de verdade se você pular.** Imagens de nuvem vêm em
   UTC, três horas à frente do horário brasileiro. O daemon deriva os dias a
   consultar e a hora da conciliação diária do relógio local, então sob UTC uma
   venda das 21h30 cai no dia errado e a conciliação dispara na hora errada.
   Defina `TZ=America/Sao_Paulo` no contêiner **e** confira.
3. **Um modo de falha novo: cobrança.** Conta suspensa é emissor parado. Ligue
   pagamento automático e alerta de gasto. Um computador na loja não falha
   assim.
4. **O certificado passa a viver no computador de outra empresa.** Essa é a
   única desvantagem genuína, e é uma decisão de julgamento, não técnica: o A1
   é a identidade digital da sua empresa. Mitigue com disco criptografado, SSH
   só por chave, nenhum snapshot público, e a senha do `.pfx` guardada como
   segredo em vez de num arquivo ao lado dele. Se essa troca não te agrada, use
   um computador na loja — é um motivo legítimo.

Uma coisa fica mais fácil: a degradação do túnel por QUIC/UDP do §16.3 é um
problema da rede da lavanderia. Datacenter não bloqueia UDP de saída. Ainda
assim mantenha `--protocol http2` — não custa nada e sobrevive a uma migração
futura.

**O que não muda:** tudo do §10. Uma VM na nuvem torna *mais fácil* subir um
segundo emissor por acidente (outra instância é um clique), então a trava de
papel importa mais, não menos.

## 17. Operação do dia a dia

### 17.1 Construa estes comandos cedo

São eles que transformam o sistema de caixa-preta em algo confiável:

| Comando | O que responde |
|---|---|
| `status` | resumo de livro/notas/carteira, ambiente, papel da máquina, saúde da DANFSe, contagem de emissões pendentes |
| `audit --days N` | **por dia: dinheiro vs. notas, mais a lista de pendências.** O comando mais valioso — foi ele que revelou o `unknown` de seis dias |
| `resolve` | liquidar notas pendentes/desconhecidas agora |
| `recon --date` | reexecutar a conciliação de um dia |
| `bind` | vincular manualmente um documento a uma conta; marcar identidade como excluída |
| `nome --pending` / `--set` / `--fetch` | a lista de trabalho de nomes legais |
| `ambiente [valor]` | mostrar ou trocar o ambiente (e reiniciar) |
| `logs` | acompanhar os logs ao vivo |
| `deploy` | reconstruir e enviar |
| `cert <novo.pfx>` | instalar um certificado renovado |

Empacote os remotos como atalhos de shell na máquina de desenvolvimento, para
que cada um seja uma palavra só. Em fish:

```fish
function fiscal-audit --description "Vendas vs. notas por dia, na caixa"
    ssh <caixa> docker exec <contêiner> python -m <projeto> audit $argv
end
```

### 17.2 O `status` não pode parecer limpo com dinheiro não declarado

Ao desenhar a saída do status, pergunte de cada estado de falha: *isso
apareceria aqui?* Dois já responderam que não, pelo mesmo motivo de fundo.

**Uma nota `unknown` não aparecia**, porque já estava vinculada à sua transação
e portanto tinha saído da contagem de "emissão pendente" (§6.2). Exponha
`unknown` explicitamente e trate contagem diferente de zero como alarme.

**Estar cego também não aparecia.** Em 27/07/2026 a ingestão da implantação de
referência falhou por duas horas e o `status` continuou respondendo
`pending_emission: 0` com a verificação de PDF saudável — porque *uma venda que
ninguém ingeriu é uma venda que ninguém consegue chamar de pendente*. Cada
contador estava correto e o quadro geral era mentira.

A generalização merece ficar na parede: **ausência de dado nunca pode ser
renderizada como ausência de problema.** Então publique um sinal de vida, não
só contadores:

- Carimbe um horário a cada **consulta bem-sucedida** e informe a idade dele
  com um flag `stale`. Persista (uma tabelinha operacional de chave/valor) — um
  comando rodando em outro processo não enxerga a memória do daemon.
- **Carimbe também numa consulta que voltou com zero linhas.** Se você só
  carimbar quando chegam vendas novas, uma terça-feira parada e um portal morto
  ficam idênticos, e você construiu um monitor que grita todas as noites e fica
  mudo na pane de verdade.
- Mantenha essa tabela estritamente operacional: nada fiscal guardado nela,
  nenhum caminho de emissão lendo dela, para que perdê-la jamais mude o que é
  emitido.

### 17.3 O certificado vence em um ano

Coloque a data de vencimento na agenda **com aviso de 30 dias**, e confira
direto na caixa (não numa anotação) a cada revisão. Quando ele vence, **toda
emissão para** — o mTLS falha, todo POST falha, e as vendas se acumulam sem
declaração.

Faça da instalação do certificado um único comando que: valide o arquivo novo
localmente (senha e validade) **antes** de tocar a caixa, copie, confira o
checksum depois da transferência, atualize a senha na configuração e reinicie.
Fazer isso à mão sob pressão é como se termina com um certificado pela metade.

### 17.4 Ruído que não é problema

Aprenda sua linha de base. Na implantação de referência estes se repetem
diariamente e são inofensivos: timeouts **isolados** de DNS/SSL/leitura dos
portais, reconexões de borda e avisos de versão do túnel, e 502s isolados do
host do PDF que funcionam na segunda tentativa.

**Mas a diferença entre ruído e pane é a duração, não o tipo — e a linha de log
é a mesma nos dois casos.** O incidente de 27/07/2026 era idêntico aos timeouts
que vinham sendo inofensivos por duas semanas; a única característica distintiva
é que eles não pararam. Duas consequências:

- Julgue erro de portal por **quanto tempo faz desde o último sucesso**, nunca
  por haver erro. É exatamente para isso que serve o sinal de obsolescência do
  §17.2; sem ele você está lendo log e adivinhando.
- **O backoff exponencial esconde a escalada.** Conforme as falhas se acumulam,
  as tentativas se espaçam — na implementação de referência até um teto de 10
  minutos — então uma pane que piora produz *menos* linhas de log por hora, não
  mais. Não leia um log que silencia como sistema se recuperando.

Um botão prático antes de concluir que o lado de lá caiu: o seu timeout HTTP.
30 s era marginal contra um portal degradado; aumentá-lo restaurou a ingestão
na hora. Faça dele configuração, e ponha no arquivo que a caixa preserva entre
deploys (§15), para que a correção seja uma edição e um restart.

O que **nunca** é inofensivo: uma nota rejeitada, contagem de `unknown`
diferente de zero, um sinal de ingestão obsoleto, uma conciliação com
divergências que você não leu, e qualquer buraco na contagem de notas por dia
da auditoria.

---

## 18. Recuperação de desastre

Presuma que a caixa foi roubada, alagada ou morreu. **Cada pedaço de estado
local precisa ter uma fonte de verdade sobrevivente.**

| Estado perdido | Volta de onde |
|---|---|
| Notas | **Do próprio gateway.** O ID da DPS é determinístico (município + CNPJ + série + número sequencial), então percorrer os números via `GET /dps/{id}` enumera todo documento autorizado *e* o verdadeiro próximo número livre — sem precisar de endpoint de listagem |
| Dinheiro (cartão + Pix) | Arquivos de conciliação da adquirente: busca por dia, para qualquer data passada |
| Dinheiro (lavagens) | O relatório diário de vendas do portal, até a data da virada |
| Dinheiro (recargas) | **Irrecuperável** — aquele relatório é só do dia. Recupere pelas linhas de liquidação da adquirente |
| Identidade | Ressincronização do cadastro; os `xNome` das notas recuperadas viram nomes legais em cache. **Vínculos manuais não são inventados** — são listados como não vinculados para o operador refazer |

Construa um comando `dr-rebuild` com estas propriedades:

- **Ele nunca emite.** Reconstrói e vincula; a lacuna residual é então emitida
  pelos caminhos normais e testados, depois de você revisar.
- **A execução padrão é ensaio** contra uma cópia do banco. `--apply` é a flag
  explícita.
- **Qualquer estado inexplicado bloqueia o "tudo certo"**: uma nota emitida
  que não casa com dinheiro nenhum, um dia de Pix faltando, uma linha do banco
  que o gateway nega.
- Quando uma liquidação ainda não chegou, plante um evento de recarga
  sintético para que o casamento um-para-um normal a absorva depois, em vez de
  emitir uma segunda nota de contingência.

Mais duas coisas que fazem isso funcionar:

- **Um backup restaurado está defasado**, e isso é perigoso: transações
  faturadas depois do backup parecem não faturadas e seriam emitidas de novo.
  **Nunca deixe o daemon começar a emitir contra um banco restaurado antes de
  rodar a reconstrução contra ele.**
- Como o túnel é só de saída, suas URLs públicas seguem a máquina que o roda —
  então a máquina standby assume webhook e portal sem mudança de DNS.

Ensaie. Num sistema saudável, a reconstrução funciona também como auditoria de
consistência gateway↔banco, o que é uma boa razão para rodá-la
trimestralmente em vez de nunca.

---

## 19. A lista de "nunca faça"

Copie isto para o seu contrato e vá acrescentando os seus, conforme conquistá-los.

- Nunca rode um segundo daemon contra o mesmo negócio.
- Nunca crie uma nota fora da única função de emissão em duas fases.
- Nunca edite à mão a tabela de notas ou a sequência de números.
- Nunca apague XML de DPS arquivado; nunca reutilize um número de DPS.
- Nunca torne o ID de DPS único entre ambientes.
- Nunca reprocesse automaticamente uma nota rejeitada; nunca dê como morta uma
  5xx ou E999.
- Nunca mude um formato de chave de dedup sem migrar as chaves armazenadas.
- Nunca vincule um documento por semelhança de nome; nunca use documentos
  mascarados de arquivos de liquidação como tomador.
- Nunca escreva um CNPJ num campo de CPF, nem o contrário.
- Nunca envie um `xNome` que não seja nome legal da Receita — o gateway o
  imprime literalmente. Sem nome legal → sem tomador informado.
- Nunca publique alíquota divulgada zero; nunca deixe marcação de
  desenvolvimento numa descrição de produção.
- Nunca fature automaticamente uma venda anterior à data de virada.
- Nunca fature cashback, lavagens com carteira, identidades excluídas ou
  ajustes manuais de crédito.
- Nunca consulte ou retransmita uma nota contra o gateway do outro ambiente.
- Nunca aponte um teste ou experimento para produção.
- Nunca adicione cookies, analytics ou recursos externos ao portal; nunca
  registre em log documentos consultados; nunca diferencie "documento
  inválido" de "sem resultados".
- Nunca deixe o id interno do comprador chegar à DPS; nunca chaveie um
  documento público por id sequencial; nunca publique nome completo ou
  documento completo.
- Nunca conserte um problema de identidade editando nomes no portal do
  operador.

---

## Apêndice A — variante Home Assistant OS

Se sua máquina sempre-ligada já roda Home Assistant OS (situação comum num
pequeno negócio — um mini PC cuidando de câmeras e automações), você pode
rodar isto como **add-on local** em vez de Docker puro. Você ganha início
automático no boot, inclusão nos backups semanais do HA, e uma máquina a menos.

- Pasta de add-on com `config.yaml`, `Dockerfile`, `run.sh` e o código da
  aplicação embutido — o Supervisor constrói a imagem **na caixa**.
- `startup: services`, `boot: auto`, `map: [share:rw]`. A configuração fica em
  `/share/<projeto>/.env` (sobrevive a redeploys); o estado em `/data`
  (persiste entre atualizações e entra nos backups do HA).
- Implante copiando a pasta para o diretório de add-ons locais da caixa, depois
  `ha addons reload` + `ha addons rebuild` + `ha addons restart`.

Peculiaridades da caixa que custaram tempo real na implantação de referência:

- **O Supervisor pode ignorar o `build.yaml`** e substituir pela base Alpine
  dele, que não tem apt nem Python. Fixe `FROM python:3.13-slim-bookworm` no
  Dockerfile.
- O DNS do Supervisor falhou em resolver durante builds até ser apontado para
  um resolvedor público.
- Habilite SSH root persistente na porta 22222 pela importação USB `CONFIG` do
  HAOS (rotule a partição do pendrive como `CONFIG`, ponha seu
  `authorized_keys` nela, rode `ha os import`). O Supervisor nunca reverte
  isso.
- **Se já houver um túnel ou add-on de outra pessoa naquela caixa — por
  exemplo o de acesso remoto da sua empresa de TI — nunca toque nele.** Rode o
  seu, separado. Compartilhar acaba quebrando os dois.
- `/root/.ssh/authorized_keys` pode conter chaves de outras pessoas.
  **Acrescente, nunca sobrescreva.**

---

## Apêndice B — o caminho rápido: adaptando a implementação de referência

Se você obteve o código de referência, não precisa construir nada dos §5–§12.
Faça isto:

1. **Leia o `CONTRACT.md` dele por inteiro.** Todo. Depois leia §2, §7 e §11
   deste documento.
2. `cp .env.example .env` e preencha. Troque no mínimo: as credenciais do
   operador e o identificador `BANCO`, `CNPJ`, `COD_MUNICIPIO`,
   `COD_TRIB_NACIONAL`, `COD_NBS`, `ALIQUOTA_SN`, os dois templates de
   descrição, `EMIT_SINCE`, as chaves da adquirente e `EXCLUDED_CUSTOMERS`.
3. Coloque **o seu** `.pfx` no lugar. Defina `ROLE=standby` na máquina de
   desenvolvimento.
4. Rode a suíte de testes. Ela usa certificado descartável e gateway falso,
   então deve passar antes de você configurar qualquer coisa real.
5. Remova os dados específicos do operador anterior: CNPJ, município,
   identificador do portal, domínios e o `docs/` dele (cartazes, runbook da
   caixa, blueprints de arquitetura).
6. Apague ou substitua o banco histórico dele. **Não herde o livro-caixa de
   outro negócio** — aqueles números de DPS pertencem ao registro do CNPJ
   dele.
7. Homologação primeiro (portão da fase 2 do §11), depois siga as fases 3–5.
8. Reescreva o `CONTRACT.md` como *seu* contrato: sua data de virada, suas
   decisões do §2, seus incidentes conforme forem acontecendo.

Coisas que são dele e não podem ser levadas: o CNPJ e o município, os nomes de
domínio e o token do túnel, o certificado, o cadastro de clientes e quaisquer
documentos vinculados, a sequência de DPS, o `EMIT_SINCE` e as identidades
excluídas dele.

---

## Apêndice C — glossário

| Termo | Significado |
|---|---|
| **NFS-e** | Nota Fiscal de Serviço eletrônica |
| **DPS** | Declaração de Prestação de Serviços — o XML assinado que você envia; uma DPS → uma NFS-e |
| **SEFIN Nacional** | A API do governo que autoriza uma DPS e devolve a NFS-e |
| **ADN** | Ambiente de Dados Nacional — onde o PDF da DANFSe realmente vive |
| **tomador** | O destinatário do serviço nomeado na nota. *Sem tomador informado* = emitida sem identificar o cliente — legal, e o padrão correto |
| **prestador** | Você, quem presta o serviço |
| **chave de acesso** | Chave nacional de 50 dígitos de uma NFS-e autorizada; verificável publicamente em nfse.gov.br |
| **DANFSe** | A representação em PDF, imprimível, de uma NFS-e |
| **homologação / produção** | Ambiente fiscal de teste vs. real |
| **competência** | A data em que o serviço é considerado prestado |
| **CPF / CNPJ** | Documentos de contribuinte pessoa física / jurídica, 11 / 14 dígitos, dígito verificador mod-11 |
| **matrícula / Nº cartão** | Campos do cadastro do portal onde clientes digitam o documento |
| **recarga** | Carga de saldo na carteira — o fato gerador do dinheiro de carteira |
| **NSU / autorização** | Identificadores de transação da adquirente, usados para casar liquidações com vendas |
| **A1** | Certificado ICP-Brasil de software (`.pfx`), validade 1 ano, usado para assinatura e mTLS |
| **Simples Nacional ME/EPP** | Regime tributário simplificado; determina os blocos `regTrib` e `totTrib` |

---

## Apêndice D — o resumo mais curto possível

Se você não ler mais nada:

1. Cada centavo percorre exatamente um caminho até exatamente uma nota.
   Desenhe essa tabela primeiro.
2. Grave o número e o XML assinado em disco **antes** de chamar o gateway, e
   recupere **consultando**, nunca reemitindo.
3. Rode a recuperação **dentro do laço**, e torne `unknown` visível no status.
4. Idempotência é uma chave primária. Nunca mude um formato de chave.
5. Sem nome legal → sem tomador. Anônimo está certo; chutado não.
6. Exatamente uma máquina emite, e isso é imposto no código.
7. A data de virada é permanente: nunca fature automaticamente nada anterior.
8. Teste o caso "NÃO pode emitir". É o teste que te salva.
9. A conciliação reporta; ela não conserta.
10. "O que não casou é dinheiro novo" só vale enquanto o casamento funciona.
    Case por uma chave que os **dois** lados informam, e prove isso com venda
    real, um meio de pagamento por vez.
11. Escreva o contrato, e atualize-o no mesmo commit do código.
