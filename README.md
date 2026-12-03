# AutoNF

Emissão automática de **NFS-e** (padrão nacional, SEFIN Nacional) para
lavanderias self-service. Cada venda lida do sistema da lavanderia vira uma
nota fiscal de serviço, emitida na hora, assinada com o certificado digital A1
da própria empresa. Os clientes consultam as suas notas por CPF ou CNPJ num
portal próprio.

O AutoNF roda **no computador da lavanderia**, instalado pelo próprio dono:
ninguém mais, nem quem escreveu o programa, tem acesso ao certificado, às
senhas, aos clientes ou ao dinheiro.

> **Estado: em teste.** O instalador ainda não é assinado digitalmente (o
> Windows mostra "editor desconhecido"). Toda instalação começa em
> **homologação**, o ambiente de testes da SEFIN, onde nada tem valor fiscal.
> A passagem para produção é uma decisão explícita, feita depois.

## Requisitos

- Windows 10 ou 11, 64 bits, **ligado até o fim de cada dia**. A VendPago só
  mostra as recargas de carteira do dia corrente: as feitas com o computador
  desligado só são lidas se ele for ligado de novo no mesmo dia. As outras ficam
  sem nota e precisam ser emitidas à mão (o ícone do AutoNF avisa quando isso
  aconteceu). As lavagens dos últimos 7 dias são
  recuperadas quando o computador volta, mas **nada do período em que ele
  ficou desligado vira nota sem você confirmar** no painel (Vendas retidas):
  você marca o que já emitiu à mão e o sistema emite o resto. Uma venda de
  outro mês nunca é emitida pelo sistema, porque a nota sairia com a
  competência errada: ela aparece na mesma página para você emitir à mão.
- **Certificado digital A1** (arquivo `.pfx`) da empresa. Um A3 (cartão ou
  token) não funciona: a chave dele não pode ser copiada para o programa.
- Empresa optante pelo **Simples Nacional**, num município que emite pelo
  **Emissor Nacional** de NFS-e.
- Vendas registradas no **VendPago** (VendTEF/PayBlu). Outros sistemas exigem
  um conector novo (`washfiscal/ingest/erp.py`).
- Município no fuso de Brasília. Os estados fora dele ainda são recusados pelo
  instalador (o horário das notas é fixo em `America/Sao_Paulo`).

## Instalação

Baixe `AutoNF-<versão>-instalador.exe` da página
[Releases](https://github.com/Brasil-AutoNF/AutoNF/releases) e dê dois cliques. Ou, no
PowerShell, deixe um script baixar e conferir o arquivo por você (ele pede
permissão de administrador uma vez, na hora de instalar):

```powershell
irm https://github.com/Brasil-AutoNF/AutoNF/releases/latest/download/install.ps1 | iex
```

O script baixa o instalador da versão publicada, **confere o SHA-256** contra
o valor gravado nele e só então executa. Cada versão também pode ser baixada à
mão na página [Releases](https://github.com/Brasil-AutoNF/AutoNF/releases), com o seu
arquivo `.sha256`, e cada arquivo tem um atestado de origem do GitHub
(`gh attestation verify <arquivo> --repo Brasil-AutoNF/AutoNF`) que prova de qual commit e
de qual execução da CI ele saiu.

Depois de instalado, o assistente de instalação abre numa janela e pede,
nesta ordem: o
certificado, os dados da empresa (consultados pelo CNPJ), as regras fiscais
(importadas de uma nota que você já emitiu), o acesso ao VendPago, a série da
DPS, como o portal apresenta a empresa (nome, contato e, se quiser, as três
cores da página e o logotipo), o termo de responsabilidade e o login do
painel. As cores mudam depois no painel. Para trocar o logotipo, copie a
imagem (PNG, JPG ou WEBP, até 2 MB) para `C:\ProgramData\AutoNF\config\`
com o nome `logo.png`, `logo.jpg` ou `logo.webp` e reinicie o serviço AutoNF.
Um tema é só isso, três cores e uma imagem, nunca um código que o programa
execute. (O mesmo assistente roda no console com `autonf.exe assistente`.)

O painel de auditoria só fica no ar enquanto a janela do AutoNF está aberta,
e para sozinho 20 minutos depois que ela é fechada: no resto do tempo, o
programa ocupa só a memória do serviço que emite e da página do cliente.

## O que ele faz, e o que não faz

- **Emite** uma NFS-e por venda, em tempo real, e confere a numeração com a
  SEFIN antes de usar cada número.
- **Nunca emite duas vezes** a mesma venda, nem depois de uma queda de energia
  no meio de um envio.
- **Não decide nada fiscal sozinho.** Código de tributação, alíquota, regime e
  descrição das notas são decisões do contribuinte e do seu contador. O
  programa aplica o que foi configurado e avisa quando a alíquota não é
  revista há 90 dias.
- **Não emite fora da produção.** Em homologação as vendas são lidas e
  registradas, e nada é transmitido.
- O portal do cliente não usa cookies nem rastreadores e não registra o
  documento consultado.

Este software declara impostos. Ele é distribuído **sem garantia** (veja a
licença). A empresa que emite continua sendo a contribuinte e responsável
pelos documentos emitidos em seu nome.

## Estrutura

```
washfiscal/        o motor: leitura das vendas, emissão, portal, painel
tests/             a suíte do motor (roda sem rede, contra uma SEFIN falsa)
CONTRACT.md        as regras invioláveis do motor e o porquê de cada uma (em inglês)
windows/           a edição Windows: instalador, assistente, serviço, bandeja
deploy/            o motor como add-on do Home Assistant ou contêiner Docker
docs/              guias de replicação, onboarding e arquitetura
```

**Leia o `CONTRACT.md` antes de mudar qualquer coisa.** Um erro aqui não
derruba um site: declara o mesmo dinheiro duas vezes ou deixa de declarar.

## Desenvolvimento

Python 3.13. Funciona no Linux para tudo, menos as partes exclusivas do
Windows.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest tests/

.venv/bin/pip install --no-deps . -r windows/requirements.txt
cd windows && ../.venv/bin/python -m pytest tests/
```

A CI roda as duas suítes no Linux e no Windows, gera o instalador no Windows,
instala-o numa máquina limpa e faz um teste de fumaça do programa instalado.
Nada nos testes fala com a SEFIN nem com o VendPago.

## Suporte

O programa é livre. Instalação assistida e suporte são oferecidos como
serviço pelo mantenedor: <clerio95@gmail.com>. Problemas e sugestões: abra uma
*issue*. **Nunca** publique numa *issue* o seu
certificado, senhas, CNPJ de clientes ou o relatório de diagnóstico sem lê-lo
antes.

## Licença

[GNU Affero General Public License v3.0](LICENSE). Quem modificar o AutoNF e
oferecê-lo a terceiros, inclusive como serviço pela rede, precisa publicar as
modificações sob a mesma licença.

A fonte Sora é distribuída sob a SIL Open Font License 1.1
(`washfiscal/admin/sora-OFL.txt`). VendPago, Windows e demais marcas citadas
pertencem aos seus donos; este projeto não tem vínculo com eles, nem com a
Receita Federal.
