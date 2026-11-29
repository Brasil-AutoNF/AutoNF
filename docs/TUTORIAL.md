# Tutorial do operador — do zero à nota fiscal automática

> Este é o guia **passo a passo, em ordem cronológica**, para quem vai tocar o
> projeto na prática. Ele não presume que você programa. Presume que você tem
> uma lavanderia, uma IA para escrever o código, e paciência para fazer as
> coisas na ordem certa.
>
> A referência técnica completa está em [`REPLICACAO.md`](REPLICACAO.md)
> (🇬🇧 [`REPLICATION.md`](REPLICATION.md)). **Você não precisa lê-la agora.**
> Este tutorial vai mandar você abrir seções específicas dela na hora certa.

---

## O combinado

**O que você vai ter no fim:** um computadorzinho na sua lavanderia que emite
a nota fiscal de cada lavagem sozinho, minutos depois da venda; concilia todo
dia com o extrato da sua adquirente para garantir que nenhum centavo ficou
sem nota; e um site onde seu cliente digita o CPF e acha a nota dele.

**Quanto tempo:** de 4 a 8 semanas de trabalho intercalado. Não é 4 a 8
semanas em tempo integral — são cinco fases, e entre elas você deixa o sistema
rodando alguns dias observando. A implantação de referência levou três meses
porque descobriu tudo pela primeira vez. Você tem o mapa.

**Quanto custa:**

| Item | Custo |
|---|---|
| Certificado A1 | ~R$150–250/ano |
| Computador na loja | R$300–1.500 (serve um Raspberry Pi 4) |
| Domínio | ~R$40/ano |
| Túnel Cloudflare | grátis |
| API de conciliação da adquirente | normalmente já incluída na sua conta |
| SERPRO Consulta CPF | **opcional** — só se você quiser CPF nas notas. Veja a Semana 0 |

**O que é seu e o que é da IA.** A IA escreve todo o código. Você decide tudo
que é fiscal, testa, e diz quando pode virar. As decisões fiscais são suas
porque a responsabilidade legal é sua — e porque a IA, se você deixar, vai
chutar com muita confiança.

---

## Três verdades para levar até o fim

**1. Este programa declara imposto.** Se ele errar, ou você paga imposto duas
vezes sobre o mesmo dinheiro (e aí precisa cancelar nota fiscal real, com
processo formal), ou deixa de declarar dinheiro, que é sonegação. Não existe
um terceiro tipo de erro que importe.

**2. Na dúvida, o sistema para e avisa — nunca chuta e emite.** Se em algum
momento a IA te propuser "para não travar, a gente emite assim mesmo",
a resposta é não.

**3. Você vai ter vontade de pular a homologação.** Homologação é o ambiente
de teste do governo, onde as notas não valem nada. É lá que você quebra as
coisas de propósito. Todo mundo que pulou essa fase pagou depois. Não pule.

---

# SEMANA 0 — Compras e a conversa com o contador

Nada de computador ainda. Esta semana é telefone e papel.

## Passo 1 — Confirme que dá para fazer

Ligue para a prefeitura ou entre em nfse.gov.br e confirme: **seu município
aderiu ao sistema nacional de NFS-e?**

- ✅ **Aderiu** → siga em frente.
- ❌ **Não aderiu, tem sistema próprio** → **pare aqui.** Este projeto
  inteiro é construído em cima da API nacional. Com um sistema municipal
  próprio, é outro projeto. Converse com sua IA sobre o que seu município
  oferece antes de investir tempo.

## Passo 2 — Compre o certificado A1 (faça isso hoje)

É o item de maior prazo. Vá numa certificadora (Serasa, Certisign, Soluti e
outras) e peça:

> **Certificado e-CNPJ, modelo A1** (arquivo `.pfx`, validade 1 ano).

⚠️ **Não é o A3.** O A3 vem em token ou cartão e precisa de alguém enfiando na
máquina. O A1 é um arquivo, e é isso que um sistema automático precisa.

Vai exigir agendamento de validação (vídeo ou presencial). Quando receber:
guarde o arquivo **e a senha** em lugar seguro, e **anote a data de
vencimento na sua agenda com aviso de 30 dias antes.** Quando ele vence, a
emissão para completamente.

> ⏰ **Por que hoje.** Não existe certificado "de teste": os testes contra o
> ambiente de homologação do governo usam o seu certificado oficial, o mesmo
> da produção (explicado no Passo 9). Sem ele em mãos você trava na Semana 3.

## Passo 3 — A reunião com o contador

Marque uma conversa e leve este questionário. **Peça as respostas por escrito**
(e-mail serve). Você vai colar isso no projeto depois.

### Questionário para o contador

```
1. Nosso regime é Simples Nacional ME/EPP?              ____________________

2. Qual o código nacional de serviço (cTribNac) para
   lavanderia self-service?                             ____________________

3. Tem cNBS aplicável?                                  ____________________

4. Qual a nossa alíquota do Simples hoje, em %?         ____________________
   (a que vai impressa na nota como carga tributária
   aproximada — NUNCA pode ser zero)

5. Quem me avisa quando essa alíquota mudar de faixa?   ____________________

6. Qual o código IBGE do nosso município (7 dígitos)?   ____________________

7. Que série de DPS usamos? (normalmente 1)             ____________________

8. A partir de que data podemos começar a emitir
   automaticamente? E quem declara o que veio antes?    ____________________

9. Cada lavagem vira uma nota, ou agrupamos por dia?    ____________________

10. Texto exato que deve aparecer como descrição
    do serviço na nota:                                 ____________________
```

## Passo 4 — Suas próprias decisões

Estas não são do contador, são suas. Decida e escreva:

**a) Quem tem CPF na nota?**

A recomendação forte da implantação de referência: **ninguém, por padrão.**
Nota "sem tomador informado" é legal, correta e é o que sai quando não há
certeza. Só coloque CPF de um cliente que **pediu explicitamente**.

Por quê: para pôr um CPF na nota, o governo **exige** também o nome legal, e
**imprime literalmente o que você mandar, sem conferir**. Se você mandar o
nome que o cliente digitou no cadastro do totem — um apelido, só o primeiro
nome, o nome da empresa com uma letra faltando — isso vira Razão Social num
documento fiscal real. A implantação de referência fez isso em 18 notas
seguidas e precisou substituir todas.

Para pessoa física, o único jeito automático de obter o nome legal é contratar
a **SERPRO Consulta CPF** (paga por consulta). Para empresa (CNPJ), a razão
social é dado público e sai de graça.

> 💡 **Decisão prática:** comece sem SERPRO. Emita tudo sem tomador informado,
> e para o punhado de clientes que pedirem CPF na nota, digite o nome legal à
> mão (você lê no portal Emissor Nacional). Contrate a SERPRO só se essa fila
> virar trabalho de verdade.

**b) O que nunca é faturado?** Lista de referência: o autoconsumo do dono, o
cashback de recarga, e — a mais importante — **lavagem paga com saldo da
carteira**. Esse dinheiro já foi declarado quando o cliente recarregou.
Faturar de novo é declarar duas vezes.

**c) Quem no seu time responde por isso?** Precisa ter um nome. Alguém olha o
relatório diário, alguém renova o certificado.

## Passo 5 — As outras contas

- [ ] Login de operador do VendPago/erpvending em mãos
- [ ] Chave da API de conciliação na adquirente (na Stone:
      *Portal → Perfil → Chaves de autenticação → "API de Conciliação Stone"*),
      mais o código de afiliação e o CNPJ
- [ ] Um domínio (ex.: `sualavanderia.com.br`), com dois subdomínios em mente:
      `nfse.` para o portal do cliente e `api.` para o webhook
- [ ] Conta gratuita na Cloudflare

## Passo 6 — Onde o sistema vai rodar

Você tem duas opções, e **as duas são legítimas**. Escolha agora, porque muda
o que você compra.

> 💡 **Antes de escolher, entenda uma coisa que economiza dinheiro:** este
> sistema **não conversa com as máquinas da sua lavanderia.** Ele não vê a
> lavadora, não vê o totem, não depende da sua rede. Tudo que ele faz é
> conversar pela internet com quatro serviços — o portal do VendPago (que já é
> na nuvem), o SEFIN, sua adquirente e a Cloudflare.
>
> Ou seja: **ele não precisa estar dentro da loja.** A implantação de
> referência roda num computadorzinho na lavanderia só porque já havia um lá,
> não porque seja necessário.

### Opção A — Computador na loja

Qualquer máquina Linux pequena, sempre ligada, com Docker. Raspberry Pi 4 para
cima. Requisitos que as pessoas esquecem:

- [ ] **Reserva de DHCP no roteador** para ele (o IP não pode mudar sozinho)
- [ ] **Uma VPN** para você acessar de fora da loja (Tailscale é grátis e leva
      dez minutos)
- [ ] **Nobreak.** É a máquina que declara seu faturamento.

### Opção B — Uma máquina virtual na nuvem

Uma VM pequena na Google Cloud, AWS, Oracle, Hetzner, DigitalOcean — tanto faz.
**Para este sistema, funciona igual, e em vários aspectos funciona melhor.**

| | Computador na loja | VM na nuvem |
|---|---|---|
| Custo | R$300–1.500 uma vez, + nobreak | ~R$30–80/mês |
| Cai quando falta luz na loja | Sim (por isso o nobreak) | Não |
| Cai quando a internet da loja cai | Sim | Não |
| Pode ser roubado / alagado | Sim | Não |
| Backup | Você monta | Snapshot em dois cliques |
| Onde fica seu certificado A1 | Com você | **No computador de outra empresa** |
| Trabalho de rede | DHCP, VPN, túnel | Praticamente nenhum |

**Tamanho:** o menor que existir. O sistema é um processo Python com um
arquivo SQLite. 1 vCPU e 1 GB de RAM sobra. Nada de banco gerenciado, nada de
Kubernetes — se a IA sugerir isso, recuse.

**Se escolher a nuvem, três cuidados:**

1. **Região no Brasil** (São Paulo). Seu banco guarda CPF de cliente; manter
   isso no país simplifica sua vida com a LGPD.
2. **Fuso horário `America/Sao_Paulo` na máquina.** ⚠️ Máquina de nuvem vem em
   UTC por padrão, e UTC está 3 horas à frente. Sem ajustar, o sistema erra a
   virada do dia e a hora da conciliação — uma venda das 21h30 seria contada
   no dia seguinte. Deixe explícito e confira.
3. **Pagamento automático e alerta de cobrança.** Conta suspensa por fatura
   vencida = emissão parada = vendas sem nota. É um modo de falha novo que o
   computador na loja não tem.

### E o certificado na nuvem?

Esta é a única desvantagem real, e é honesta: o A1 é a identidade digital da
sua empresa, e ele vai ficar num computador que não é seu. Na prática, mitiga-se:
disco criptografado, acesso só por chave SSH, sem deixar snapshot público, e
senha do `.pfx` guardada como segredo — não num arquivo qualquer.

Se isso te incomoda, a Opção A existe justamente por isso. **Não é uma questão
técnica, é uma decisão sua sobre onde você aceita guardar a chave da empresa.**

### Minha recomendação

**Se você não tem um computador sobrando: vá de nuvem.** Sai mais barato no
primeiro ano, elimina os três problemas chatos (luz, internet, IP que muda) e
o backup é trivial. A caixa na loja só ganha se você já tiver o hardware, ou
se preferir o certificado debaixo do seu telhado.

> Detalhe agradável de quem for para a nuvem: aquele problema do túnel morrendo
> a cada poucas horas (Semana 4) é da rede da lavanderia bloqueando UDP.
> Datacenter não bloqueia. Ainda assim, deixe `--protocol http2` configurado —
> não custa nada e um dia você pode migrar.

### ✅ Fim da Semana 0 quando você tiver

- [ ] Município confirmado como aderente
- [ ] Certificado A1 comprado (pode ainda estar sendo emitido)
- [ ] Questionário do contador respondido **por escrito**
- [ ] Suas decisões dos passos 4a–4c escritas
- [ ] Credenciais do portal e da adquirente em mãos
- [ ] Domínio comprado
- [ ] **Decidido: computador na loja ou VM na nuvem** — e providenciado

---

# SEMANA 1 — Preparar as máquinas e a IA

## Passo 7 — Duas máquinas, papéis diferentes

Você vai trabalhar em **duas** máquinas e nunca pode confundi-las:

| | Máquina de desenvolvimento | Máquina de produção |
|---|---|---|
| O que é | Seu notebook | O computador da loja **ou** sua VM na nuvem (Passo 6) |
| Para quê | Escrever, testar, implantar | **Rodar de verdade** |
| Emite nota? | **NUNCA** | Sim |

⚠️ **Se as duas emitirem ao mesmo tempo, cada venda vira duas notas.** É o
jeito mais rápido de declarar em dobro um mês inteiro. Por isso a primeira
coisa que você vai pedir para a IA é a trava que impede isso.

## Passo 8 — Prepare o repositório

Crie a pasta do projeto no seu notebook e coloque dentro:

1. Uma cópia de [`REPLICACAO.md`](REPLICACAO.md).
2. Um arquivo `CONTRACT.md` — por enquanto, só as respostas do seu contador e
   as suas decisões da Semana 0, com as datas. Ele vai crescer.
3. Um arquivo `CLAUDE.md` (ou o equivalente da sua IA) com o texto pronto que
   está no §14 de REPLICACAO.md.

Esses três arquivos são o que faz sua IA se comportar. Sem eles ela vai
refatorar seu emissor fiscal achando que está ajudando.

## Passo 9 — A primeira conversa com a IA

Abra a IA na pasta do projeto e mande algo assim:

> Vamos construir um emissor automático de NFS-e para uma lavanderia
> self-service, seguindo `REPLICACAO.md`, que está nesta pasta. **Leia o
> documento inteiro antes de sugerir qualquer coisa.**
>
> Hoje vamos fazer só a Fase 0 do §11: estrutura do projeto, ambiente virtual,
> o esquema do banco, o carregador de configuração e o esqueleto dos testes.
> **Nada de emissão ainda.**
>
> Duas coisas obrigatórias já neste primeiro dia:
> 1. A trava de papel de máquina do §10.2 — esta máquina é `standby` e tem que
>    se recusar a emitir.
> 2. Um certificado autoassinado descartável **para a suíte de testes**, gerado
>    na hora, em memória. Os testes assinam XML de mentira e conversam com um
>    gateway falso — nunca com serviço real.
>
> Minhas decisões fiscais estão em `CONTRACT.md`. Não invente nenhuma que não
> esteja lá — pergunte.

### 📌 Os dois certificados — não confunda

Este é um ponto que confunde quase todo mundo no começo, e a confusão custa
tempo lá na Semana 3.

| | Certificado descartável | Seu A1 oficial |
|---|---|---|
| Onde é usado | **Só na suíte de testes** | **Homologação E produção** |
| De onde vem | Gerado na hora pelo próprio teste, em memória | Comprado na certificadora |
| Fala com o governo? | **Nunca.** Nem consegue — não é ICP-Brasil | Sim, nos dois ambientes |
| Para que serve | Provar que a lógica funciona, sem rede | Emitir de verdade |

**O importante: para testar contra o SEFIN de homologação você usa o seu
certificado oficial mesmo.** Não existe versão "de teste" do certificado. O
SEFIN exige ICP-Brasil já no aperto de mão da conexão (mTLS) — um certificado
autoassinado é recusado antes de qualquer coisa ser enviada.

E isso é seguro, não é gambiarra. **O que torna uma nota de homologação sem
valor legal não é o certificado — é o ambiente.** A nota vai marcada com
`tpAmb=2`, entra num registro separado do governo, e simplesmente não existe
para a Receita. Você pode emitir centenas delas com seu certificado oficial
sem consequência nenhuma. Ele não "gasta".

Três consequências práticas:

1. **Você não chega na Semana 3 sem o certificado em mãos.** É por isso que a
   Semana 0 manda comprar no primeiro dia.
2. **A única coisa que separa nota de mentira de nota de verdade é uma linha de
   configuração** (`AMBIENTE=homologacao` vs `producao`). Trate essa linha com
   o respeito que ela merece, e nunca aponte um teste ou experimento para
   produção.
3. **Quando o certificado vence, homologação para também.** Não dá para
   continuar testando enquanto você renova.

**Sinais de que a IA entendeu:** ela cita o documento, pergunta em vez de
chutar valores fiscais, e configura o `standby` sem você repetir.

**Sinal vermelho:** ela começa a escrever código antes de mencionar o
documento. Pare e mande ler de novo.

## Passo 10 — Aprenda dois comandos

Você não precisa programar, mas precisa saber rodar isto:

```
# Rodar todos os testes — a resposta certa é "tudo passou"
python -m pytest tests/

# Ver o resumo do sistema
python -m <seuprojeto> status
```

**Regra que vale para sempre: nenhuma mudança está pronta enquanto os testes
não passam.** Se a IA disser "está pronto" e você rodar os testes e falhar,
está mentindo sem querer. Mande consertar.

### ✅ Fim da Semana 1 quando

- [ ] `python -m pytest tests/` passa
- [ ] O `.env` da máquina de desenvolvimento diz `ROLE=standby`
- [ ] `CONTRACT.md` tem suas decisões
- [ ] Nada emite nada ainda

---

# SEMANA 2 — Só olhar (ingestão)

Agora o sistema começa a enxergar suas vendas. Mas não emite nada. A
configuração fica em `POLICY=off`: registra tudo, não declara nada.

## Passo 11 — Peça a ingestão

> Fase 1 do §11: ingestão apenas. Implemente o handshake dos portais VendPago
> (§8.1), a consulta dos relatórios (§8.2), a normalização e o livro
> (`transactions` e `recharge_events`), com as chaves de deduplicação do §5.1.
>
> `POLICY=off`: nada de emissão.
>
> Atenção especial: (a) sessão expirada tem que ser distinguida de rede
> inacessível; (b) o relatório de recargas só serve o dia de hoje e o filtro de
> data dele está quebrado no servidor — não tente consertar, é do lado deles.

## Passo 12 — Deixe rodando um dia inteiro

Ligue na sua máquina de desenvolvimento e deixe. No fim do dia, **confira à
mão**:

- [ ] Abra o portal VendPago no navegador, escolha um dia, conte as lavagens.
      O número bate com o que está no banco?
- [ ] Uma lavagem paga com **cartão** aparece?
- [ ] Uma lavagem paga com **saldo da carteira** aparece, e está marcada como
      carteira?
- [ ] Uma **recarga** no totem aparece?
- [ ] **Reinicie o programa.** Ele duplicou alguma linha? (Não pode.)

> 🎯 **Este é o passo mais importante do projeto inteiro.** Aqui você aprende
> o formato do seu próprio dinheiro. Se algo parecer estranho agora, investigue
> agora — daqui a duas semanas essa mesma estranheza vira nota fiscal errada.

## Passo 13 — Desenhe a tabela do dinheiro

Com o que você viu, preencha esta tabela e cole no `CONTRACT.md`:

| Caminho do dinheiro | Como eu vejo | Vira nota? | Quando |
|---|---|---|---|
| Lavagem no cartão/Pix | | Sim | na hora |
| Recarga no totem | | Sim | na hora |
| Lavagem com saldo da carteira | | **NÃO** | já declarada na recarga |
| Cashback | | **NÃO** | não é dinheiro recebido |
| Autoconsumo do dono | | **NÃO** | identidade excluída |

**Cada centavo, exatamente uma nota.** Se você não consegue preencher essa
tabela com convicção, não passe para a Semana 3.

---

# SEMANA 3 — Notas de mentira (homologação)

Homologação é o ambiente de teste do governo. As notas emitidas lá **não têm
valor legal nenhum**. É onde você quebra as coisas de propósito.

## Passo 14 — Peça a emissão

> Fase 2 do §11: emissão em homologação. Implemente a emissão em duas fases do
> §6.1 exatamente como descrita, o montador e assinador de DPS do §6.4, e a
> recuperação **dentro do laço** do §6.2.
>
> Regras que não podem ser negociadas:
> - separação de ambientes do §6.3 — `UNIQUE (ambiente, dps_id)`, e o arquivo
>   de XML particionado por ambiente;
> - a alíquota vem da configuração e a config recusa iniciar com zero (§6.6);
> - sem tomador por enquanto: toda nota sai sem tomador informado.
>
> Antes de dizer que está pronto, escreva os testes do §13, incluindo os
> "NÃO pode emitir".

## Passo 15 — A primeira nota

Ponha o certificado A1 de verdade — sim, o oficial, é o único que o SEFIN
aceita (Passo 9) —, ambiente `homologacao`, política `per_transaction`. Faça
uma lavagem na loja (ou espere uma).

⚠️ Confira o ambiente **antes** de ligar, e confira de novo depois: a diferença
entre nota de mentira e nota real é essa única linha.

Em ~30 segundos você deve ver uma nota autorizada, com **chave de acesso** de
50 dígitos.

🎉 Comemore. Depois volte ao trabalho, porque agora vem a parte que importa.

## Passo 16 — Confira a nota com o contador

Pegue o XML dessa nota e mande para o contador. **Campo a campo.** Especialmente:

- [ ] O valor está certo?
- [ ] O código de serviço é o que ele mandou?
- [ ] A alíquota aparece e **não é zero**?
- [ ] A descrição está com o texto que vocês combinaram?
- [ ] A competência (data do serviço) é a data da venda?

Faça isso **uma vez, bem feito**, agora. Em produção, o mesmo erro vira 300
notas erradas.

## Passo 17 — Quebre de propósito

Este passo separa quem vai dormir tranquilo de quem não vai. Peça para a IA:

> Vamos provocar as três falhas do portão da Fase 2, em homologação:
>
> 1. **Timeout:** simule o gateway não respondendo. A nota tem que ficar
>    `unknown`, e a recuperação tem que resolver sozinha depois — sem eu
>    reiniciar nada.
> 2. **Rejeição:** mande uma DPS inválida de propósito. Tem que virar
>    `rejected` e **não** ser reprocessada automaticamente.
> 3. **Morte no meio:** `kill -9` no processo entre a fase 1 e a fase 2.
>    Ao voltar, tem que retransmitir **o mesmo número, o mesmo XML assinado** —
>    e nunca gerar um número novo para a mesma venda.
>
> Me mostre o resultado de cada uma.

> ⚠️ **Por que o teste 1 é o mais importante.** Na implantação de referência,
> um timeout deixou uma nota como `unknown` e a recuperação só rodava quando o
> programa reiniciava. A máquina ficou treze dias no ar. A nota ficou seis dias
> encalhada e R$17,90 não foram declarados. E o pior: **o relatório de status
> mostrava tudo limpo** — aquela venda tinha sumido de todas as contas. Só a
> lista de pendências da auditoria mostrava. Garanta que a recuperação roda
> dentro do laço e que `unknown` aparece no seu status.

### ✅ Fim da Semana 3 quando

- [ ] Nota autorizada em homologação, de ponta a ponta
- [ ] Contador conferiu o XML campo a campo
- [ ] As três falhas provocadas e recuperadas
- [ ] Todos os testes passam, incluindo os "NÃO pode emitir"

---

# SEMANA 4 — Conciliação e portal

## Passo 18 — Conciliação com a adquirente

> Fase 3 do §11: a conciliação diária do §9.2, mais o receptor de webhook e o
> túnel. Lembre que o CSV de Pix da Stone **só chega por webhook**, e que o
> webhook precisa estar no ar respondendo 2xx em 3 segundos **antes** de eu
> registrá-lo.
>
> A conciliação **reporta**, nunca conserta sozinha.

Aponte o túnel Cloudflare para `nfse.` e `api.` do seu domínio. **Use
`--protocol http2`** — o padrão usa UDP, e a rede da loja pode bloquear (na
implantação de referência bloqueava, e o túnel morria a cada poucas horas de
forma intermitente, que é o pior jeito de falhar).

> ⚠️ Antes de deixar a conciliação emitir qualquer nota sozinha, exija a prova
> do §9.1b: para **cada** meio de pagamento que suas máquinas aceitam, uma
> venda real localizada nos dois lados — no arquivo da adquirente e no
> relatório do portal — pelo **mesmo identificador**. Sem essa prova, o que
> não casa vira "recarga" e é faturado de novo. Foi assim que a implantação de
> referência duplicou duas semanas de notas de Pix.

**Portão:** um dia inteiro concilia com zero divergências, você viu um CSV de
Pix chegar sozinho pelo webhook, e — o portão que importa — **o número de notas
do dia bate com o número de vendas do dia, meio de pagamento por meio de
pagamento**.

## Passo 19 — O portal do cliente

> Fase 4 do §11: o portal do §12. Somente leitura, sem cookies, sem analytics,
> sem recursos externos (fontes hospedadas por nós). Documento inválido e
> "sem resultados" devolvem **a mesma resposta genérica**. Não registrar em log
> os documentos consultados. Limite por IP.
>
> ⚠️ O PDF da DANFSe **não** vem do gateway de emissão — vem do ADN (§12.2).
> Inclua a verificação diária de saúde do §12.3.

**Portão:** você consulta uma nota de homologação pelo documento e baixa o PDF.

## Passo 20 — Instale na máquina de produção

> Daqui para frente este tutorial chama de **"a caixa"** a máquina que roda de
> verdade — seja o computador da loja, seja sua VM na nuvem (Passo 6). Os
> comandos são os mesmos nos dois casos; só muda o endereço do `ssh`.

> §16: Dockerfile, docker-compose, e um comando único de deploy que preserve o
> `.env` e o banco da caixa. Depois de todo deploy quero verificar três coisas:
> o daemon subiu com o ambiente certo, a auditoria não tem pendências novas, e
> portal e webhook respondem 200.

⚠️ Ao configurar a caixa: `ROLE=production` **na caixa**, `ROLE=standby`
**no notebook**. Confira duas vezes.

Deixe a caixa rodando em **homologação** por alguns dias. Olhe os logs. Aprenda
como é o ruído normal do seu ambiente — timeouts de portal que se resolvem
sozinhos, reconexões do túnel, avisos de versão. Se você não aprender agora,
vai confundir ruído com problema depois.

---

# O DIA DA VIRADA

Escolha um dia em que você esteja disponível. **Não vire numa sexta.**

## Antes de virar — confira tudo

- [ ] Contador confirmou a data de início por escrito
- [ ] `EMIT_SINCE` está com essa data (vendas anteriores **nunca** são
      faturadas automaticamente — esse passivo é declarado à mão)
- [ ] A alíquota está com o valor certo e **não é zero**
- [ ] A descrição do serviço não tem nenhuma marcação de teste
- [ ] Certificado válido, vencimento na agenda com aviso de 30 dias
- [ ] `UNIQUE (ambiente, dps_id)` — **confirme isto explicitamente com a IA**
- [ ] Backup automático da caixa configurado e testado (restaure um, de
      verdade, para ver se funciona)
- [ ] Todos os testes passam
- [ ] O notebook está `standby`

> ⚠️ **A armadilha do dia da virada.** A numeração de produção começa do 1 —
> ou seja, ela vai reusar números que homologação já gastou. Se a unicidade do
> banco não for **por ambiente**, na primeira colisão a emissão trava
> completamente, num laço de tentativas que nunca dá certo, com as vendas
> ficando sem nota até alguém perceber. Foi exatamente o que aconteceu na
> implantação de referência, no segundo dia de produção.

## Vire

Mude o ambiente para `producao` e reinicie.

## Nos primeiros 30 minutos

- [ ] O log mostra o daemon subindo com `ambiente=producao`
- [ ] A primeira venda gerou uma nota **autorizada**
- [ ] Você pegou a chave de acesso e conferiu em **nfse.gov.br**, como um
      cliente faria
- [ ] Você baixou o PDF pelo seu próprio portal

Se qualquer um falhar, volte para `homologacao` e conserte. Voltar é barato;
uma nota real errada não é.

---

# AS DUAS PRIMEIRAS SEMANAS EM PRODUÇÃO

Todo dia, cinco minutos:

```
<seuprojeto> status         # visão geral
<seuprojeto> audit --days 3 # dinheiro vs. notas, dia a dia
```

**O que você quer ver:**

| Item | Valor certo |
|---|---|
| `ingest.stale` | `false` — **veja abaixo, é o mais traiçoeiro** |
| `pending_emission` | 0 |
| `unknown` | 0 — **qualquer número aqui é alarme** |
| `rejected` | 0 |
| Pendências na auditoria | nenhuma |
| Saúde da DANFSe | ok |

> ⚠️ **Por que `ingest.stale` vem primeiro.** Ele responde "há quanto tempo eu
> consigo *enxergar* as vendas?". Os outros só respondem "está tudo certo com o
> que eu enxerguei" — e se você parou de enxergar, todos ficam verdes.
>
> Aconteceu na implantação de referência: o portal ficou lento, o sistema ficou
> duas horas sem conseguir ler venda nenhuma, e o `status` mostrava
> `pending_emission: 0` o tempo todo. **Estava tecnicamente correto e
> completamente enganoso** — venda que ninguém leu não tem como aparecer como
> pendente. Naquele dia não houve venda na janela cega, então não se perdeu
> nada. Foi sorte.

**Uma vez por semana**, faça o que seu cliente faria: entre no portal, digite
um documento, baixe o PDF. A auditoria prova que o dinheiro foi declarado; ela
não prova que o cliente consegue pegar o documento dele. Na implantação de
referência, os downloads ficaram quebrados por semanas e ninguém soube até um
cliente reclamar.

---

# ROTINA PERMANENTE

| Quando | O quê |
|---|---|
| **Todo dia** (5 min) | `status` e `audit --days 3`. `ingest.stale` é `false`? O resto zerado? |
| **Toda semana** | Baixar um PDF pelo portal, como cliente. Ler as divergências da conciliação |
| **Todo mês** | Conferir se sua alíquota do Simples ainda é a mesma faixa. Confirmar que o backup está rodando |
| **A cada 3 meses** | Ensaiar a recuperação de desastre (§18 de REPLICACAO.md) — ela roda em modo ensaio e não emite nada |
| **1× por ano, com 30 dias de antecedência** | **Renovar o certificado A1** |

---

# QUANDO ALGO DÁ ERRADO

## Ruído normal (não é problema)

- Timeouts **isolados** de DNS/SSL nos portais → se resolvem no ciclo seguinte
- Reconexões e avisos de versão do túnel → normais
- Um 502 isolado no PDF da DANFSe que funciona na segunda tentativa → o
  servidor do governo oscila

> ⚠️ **A pegadinha: ruído e pane produzem a MESMA linha de log.** A diferença
> é só quanto tempo dura. Aqueles timeouts de portal foram inofensivos por duas
> semanas; num dia eles simplesmente não pararam mais, e o sistema ficou duas
> horas cego.
>
> Por isso não julgue pelo erro aparecer — julgue por **`ingest.stale`**, que
> responde há quanto tempo foi a última leitura bem-sucedida. É a única
> pergunta que separa "está oscilando" de "parei de enxergar".
>
> E cuidado com uma armadilha: quando as falhas se acumulam, o sistema espera
> cada vez mais entre as tentativas (até 10 minutos). Então **uma pane que
> piora gera menos mensagens de erro por hora, não mais.** Log que vai
> silenciando não é sinal de melhora.

## Problema de verdade

| Sintoma | O que significa | O que fazer |
|---|---|---|
| `unknown` maior que zero | **Pode ter dinheiro não declarado** | Rode `resolve`. Se não resolver, chame a IA com o log. **Não ignore** |
| `rejected` maior que zero | Nota recusada pelo governo; não se conserta sozinha | Leia o motivo no log. Corrija a causa, depois reprocesse **manualmente** |
| Auditoria com pendências | Venda sem nota | Investigue a venda específica antes de emitir qualquer coisa |
| Nenhuma nota há horas, com movimento na loja | Emissão travada | Veja os logs. Certificado vencido? Portal fora? |
| Cliente diz que não acha a nota | Pode ser correto (nota sem tomador) ou o portal quebrado | Teste você mesmo pelo portal |
| "Bad gateway" ao baixar PDF | O host do PDF é outro (§12.2) | Confira a verificação de saúde da DANFSe |
| Nota emitida com dado errado | Conserto é manual, e o sistema não sabe | Veja "Quando uma nota sai errada", abaixo |
| `ingest.stale: true` | **Você parou de enxergar as vendas** | Veja "Quando o portal fica lento", abaixo. Não é o mesmo que "não teve venda" |
| Tudo verde, mas nenhuma venda há horas num horário movimentado | Provavelmente o mesmo de cima | Confira `ingest.stale` antes de comemorar |

## Quando o portal fica lento (e você fica cego)

Sintoma: `ingest.stale: true`, ou erros de timeout que não param. O portal do
VendPago não caiu — ficou **lento**, e as consultas passaram a estourar o
tempo limite.

**Isso não perde dinheiro na hora.** O sistema reconsulta os dois últimos dias
quando voltar, e a deduplicação faz o replay ser inofensivo. As vendas entram
atrasadas e são faturadas.

**Mas tem um prazo: a meia-noite.** O relatório de recargas do totem só mostra
o dia de hoje. Se você cruzar 00:00 ainda cego, o feed de recargas daquele dia
some — sobra a conciliação com a adquirente no dia seguinte para pegar o
dinheiro. Ou seja: cego às 14h é chato; cego às 23h é urgente.

O que fazer, nesta ordem:

1. **Veja se é o portal ou a sua rede.** Um teste simples de conexão com o
   portal responde isso em segundos. Se a sua rede está boa e o portal
   responde devagar, é do lado deles.
2. **Aumente o tempo limite.** Existe uma configuração de timeout HTTP no
   `.env` da caixa. O padrão de 30 segundos é apertado para um portal
   degradado; subir para 90 resolveu na implantação de referência, na hora. É
   editar e reiniciar — não precisa de deploy.
3. **Reinicie o serviço.** Zera a espera acumulada entre tentativas, que a essa
   altura já pode estar em 10 minutos.
4. **Se não voltar até a noite**, avise que as recargas daquele dia vão depender
   da conciliação, e confira a auditoria no dia seguinte com atenção redobrada.
5. **Se durar mais de um dia**, reclame com o VendPago. Cinco segundos para
   responder uma página não é normal.

> 💡 O que **não** adianta: reinstalar, redeployar, mexer no código. Se o
> problema é do lado deles, o único botão que é seu é o tempo limite.

## Quando uma nota sai errada

Vai acontecer: alíquota errada, CPF errado, ou o cliente que pede o CPF na nota
**depois** de ela já ter saído. Saiba disto antes de precisar, porque a hora de
precisar é sempre ruim.

**O sistema não cancela nem substitui nota.** De propósito. Isso é conserto de
documento que já existe no registro do governo, tem prazo e exige decisão — não
é coisa para um programa fazer sozinho às 3 da manhã porque achou que devia.

Então o conserto é **manual, no portal Emissor Nacional**, feito por você ou
pelo contador. Que remédio cabe e em que prazo é **pergunta para o contador**,
não para a IA.

### O passo que quase todo mundo esquece

Depois de consertar à mão, **o sistema não sabe que você consertou.** Ele
continua com a versão antiga na cabeça. Três regras:

1. **Nunca edite a tabela de notas à mão** — nem você, nem a IA. Aquilo é
   registro fiscal. Quem marca é a **linha da venda**: marque a transação (ou a
   recarga) como excluída, do mesmo jeito que se marca o autoconsumo do dono, e
   anote o motivo. É isso que impede o sistema de achar que aquela venda está
   sem nota e emitir outra.
2. **Cancelou uma nota? Aquele dinheiro voltou a estar sem declaração.**
   Decida na hora se aquela venda ganha nota nova. Cancelar e esquecer
   transforma uma correção em sonegação.
3. **Antes de emitir qualquer nota à mão, veja qual série o portal usa.** Seu
   sistema controla a numeração da série dele. Se uma nota manual consumir um
   número que ele acha que está livre, a emissão automática trava na próxima
   colisão — foi assim que a produção parou no segundo dia, na implantação de
   referência. **Use uma série separada para tudo que for manual.**

> 📒 **Mantenha um caderno.** Um arquivo de texto simples: data, número da nota,
> o que estava errado, o que você fez, que linha marcou. Seis meses depois, na
> primeira dúvida do contador, esse caderno vale mais que qualquer log.

### O caso especial: a nota duplicada

Nota errada você percebe. Nota **duplicada** você não percebe — ela está
certinha: valor certo, dia certo, serviço certo. Só existe duas vezes.

Na implantação de referência, toda lavagem paga por Pix saiu duas vezes
durante **duas semanas**: uma na hora da venda e outra às 05:00 do dia
seguinte, quando o arquivo da adquirente chegava e o sistema achava que aquele
dinheiro era uma recarga de carteira que ninguém tinha reportado. Ninguém
reclamou, porque nota duplicada não incomoda cliente nenhum — só o seu imposto.
Foram 80 notas antes de alguém olhar.

**O hábito de 30 segundos que pega isso.** Uma vez por semana, compare duas
contagens do mesmo dia:

> Quantas vendas eu tive ontem, e quantas notas foram emitidas para ontem?
> Mostre os dois números separados por meio de pagamento.

Se saíram mais notas do que vendas, alguma coisa está faturando duas vezes.
**Isso não pode virar rotina da IA e ponto final** — o número tem que passar
pelos seus olhos, porque o dia em que ele ficar errado é justamente o dia em
que o programa vai achar que está tudo bem.

Sinais de alerta que valem uma pergunta na hora:

- **Um lote de notas sempre no mesmo horário**, em geral de madrugada, logo
  depois da conciliação (que é quando o dinheiro "não identificado" vira nota).
- **O relatório diário vira "precisa de atenção" e você não lê.** Ele é o
  aviso; se ninguém abre, ele não existe.
- **Um meio de pagamento novo** (Pix, uma bandeira nova, um totem novo) que
  entrou em operação nas últimas semanas. É exatamente aí que o casamento entre
  a venda e a liquidação costuma quebrar em silêncio.

Achou duplicata? Não deixe a IA cancelar nada. Peça a **lista** primeiro:

> Sem emitir e sem cancelar nada: liste as notas que faturam o mesmo dinheiro
> duas vezes. Para cada uma, a nota legítima, a duplicada, a chave de acesso e
> a venda que deu origem. Quero conferir antes de qualquer conserto.

Com a lista na mão, o conserto é o mesmo de qualquer nota errada: manual, no
Emissor Nacional, e o prazo é pergunta para o contador. E **não tente
compensar deixando de emitir notas depois** — trocar declaração a mais por
omissão de nota em venda real é trocar um erro por uma infração.

## A regra de ouro do socorro

Quando algo der errado, **não deixe a IA "consertar rápido" um caminho de
dinheiro.** Peça primeiro:

> Explique o que aconteceu antes de propor qualquer correção. Este dinheiro
> foi declarado, não foi declarado, ou não sabemos? Se não sabemos, como
> descobrimos **sem emitir nada**?

Quase sempre existe uma consulta somente leitura que responde. Consultar é
grátis; emitir duas vezes, não.

## Se a caixa morrer

Não entre em pânico e **não** ligue o emissor no notebook por impulso — duas
máquinas emitindo declaram cada venda duas vezes.

1. Confirme que a caixa está mesmo morta (fisicamente, se for na loja; pelo
   console do provedor, se for na nuvem — e lá "morta" costuma ser conta
   suspensa ou disco perdido, não hardware).
2. Declare a tomada de controle pelo comando do §10.2 (ele confere sozinho se
   a caixa ainda responde e se recusa se ela responder).
3. Rode a reconstrução em **modo ensaio** primeiro. Ela nunca emite.
4. Leia o relatório. Só depois disso, e com revisão sua, emita a lacuna.

⚠️ **Se você restaurar um backup, ele está desatualizado.** As notas emitidas
depois do backup parecem não emitidas — e seriam emitidas de novo. **Nunca
deixe o sistema emitir contra um banco restaurado antes de rodar a
reconstrução.**

---

# COMO FALAR COM A IA

## Frases que funcionam

> Leia `CONTRACT.md` inteiro antes de propor qualquer coisa.

> Qual invariante esta mudança preserva? Me diga antes de escrever o código.

> Escreva primeiro o teste do "NÃO pode emitir".

> Isso é decisão fiscal minha, não sua. Me pergunte, não chute.

> Rode os testes e me mostre a saída antes de dizer que está pronto.

## O que nunca aceitar

| Se a IA disser… | Sua resposta |
|---|---|
| "Para simplificar, unifiquei as chaves de deduplicação" | **Não.** Mudar formato de chave faz todo registro antigo parecer novo → emissão em massa duplicada |
| "Coloquei um retry automático nas rejeitadas" | **Não.** Erro de regra não se cura sozinho; retentar é emitir errado sem parar |
| "Uso o nome do cadastro como nome do tomador" | **Não.** O governo imprime literalmente. Sem nome legal → sem tomador informado |
| "Deixei a alíquota em 0 por enquanto" | **Não.** Isso declara o serviço como não tributado em nota real |
| "Testei direto em produção para ser mais rápido" | **Não.** Nunca. Homologação existe para isso |
| "Está pronto" (sem mostrar testes) | "Rode os testes e me mostre" |

## O hábito que mais protege

Faça a IA **escrever primeiro o teste que prova que algo NÃO é faturado.** Uma
IA que acabou de escrever um teste provando que o dinheiro não é declarado
duas vezes discute a refatoração seguinte de um jeito completamente diferente.

---

# GLOSSÁRIO RÁPIDO

| Termo | Em português claro |
|---|---|
| **NFS-e** | A nota fiscal de serviço eletrônica |
| **DPS** | O arquivo assinado que você manda ao governo pedindo a nota. Uma DPS → uma nota |
| **SEFIN Nacional** | O sistema do governo que autoriza |
| **chave de acesso** | O número de 50 dígitos da nota; qualquer um confere em nfse.gov.br |
| **DANFSe** | O PDF imprimível da nota |
| **tomador** | O cliente nomeado na nota. "Sem tomador informado" = nota sem identificar o cliente. **É legal e é o padrão certo** |
| **homologação** | Ambiente de teste. Notas não valem nada |
| **produção** | Ambiente real. Notas valem |
| **certificado A1** | O arquivo `.pfx` que assina tudo. Vale 1 ano |
| **`unknown`** | "O governo não respondeu e não sabemos se a nota saiu." **O estado perigoso** |
| **`rejected`** | O governo recusou. Não se conserta sozinho |
| **conciliação** | Conferência diária: todo dinheiro que entrou tem exatamente uma nota? |
| **recarga** | Cliente põe saldo na carteira. **É aqui que o dinheiro da carteira vira nota** |

---

# CHECKLIST GERAL

```
SEMANA 0 — Compras e contador
  [ ] Município aderiu ao sistema nacional
  [ ] Certificado A1 comprado (A1, não A3) — bloqueia a Semana 3
  [ ] Questionário do contador respondido por escrito
  [ ] Decidido: quem tem CPF na nota (recomendado: ninguém, salvo a pedido)
  [ ] Credenciais do portal e da adquirente
  [ ] Domínio comprado
  [ ] Decidido onde roda (Passo 6):
      computador na loja  → + reserva de DHCP + VPN + nobreak
      VM na nuvem         → + região no Brasil + fuso America/Sao_Paulo
                            + pagamento automático e alerta de cobrança

SEMANA 1 — Preparação
  [ ] CONTRACT.md com as decisões
  [ ] CLAUDE.md com as instruções para a IA
  [ ] Notebook em ROLE=standby
  [ ] Testes rodam

SEMANA 2 — Ingestão
  [ ] Um dia inteiro registrado, conferido à mão contra o portal
  [ ] Cartão, carteira e recarga aparecem e são distinguíveis
  [ ] Reinício não duplica nada
  [ ] Tabela do dinheiro preenchida no CONTRACT.md

SEMANA 3 — Homologação
  [ ] Primeira nota autorizada
  [ ] Contador conferiu o XML campo a campo
  [ ] Timeout provocado e recuperado sozinho
  [ ] Rejeição provocada, sem retry automático
  [ ] kill -9 no meio, retransmitiu o mesmo número
  [ ] Testes "NÃO pode emitir" escritos e passando

SEMANA 4 — Conciliação, portal, caixa
  [ ] Um dia concilia com zero divergências
  [ ] CSV de Pix chegou sozinho pelo webhook
  [ ] Cada meio de pagamento casa venda × liquidação pelo mesmo id (§9.1b)
  [ ] Nº de notas do dia = nº de vendas do dia, por meio de pagamento
  [ ] Portal consulta e baixa PDF
  [ ] Rodando na caixa, em homologação, papéis conferidos
  [ ] Ruído normal do ambiente aprendido

VIRADA
  [ ] EMIT_SINCE na data combinada
  [ ] Alíquota certa, diferente de zero
  [ ] UNIQUE (ambiente, dps_id) confirmado
  [ ] Backup testado com restauração de verdade
  [ ] Primeira nota real conferida em nfse.gov.br

PERMANENTE
  [ ] Rotina diária de 5 minutos
  [ ] Conferência semanal: notas do dia × vendas do dia (pega duplicata)
  [ ] Teste semanal do portal, como cliente
  [ ] Renovação do certificado na agenda com 30 dias
```

---

Se em algum momento você se sentir perdido: volte para a tabela do dinheiro
(Passo 13). Todo o resto do sistema existe para servir a uma única frase —
**cada centavo, exatamente uma nota.**
