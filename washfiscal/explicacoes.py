"""What each tax field means, in four parts (plano-0.1.5 §1.2).

One text per field, read by the setup wizard's "?" and by the panel's
`/ajuda`, so the two never say different things.

**RASCUNHO.** Not yet read by an accountant. Every place that shows these says
so (`RASCUNHO` below), and the accountant's review is what removes the flag.
They explain tax: a confident wrong sentence is worse than a short one, so each
says only what the layout and the Portal Nacional say, and sends the decision
to the accountant. Nothing here chooses a value (CONTRACT §8.4).
"""
from __future__ import annotations

RASCUNHO = True
AVISO_RASCUNHO = ("Rascunho, a confirmar com o contador. Em caso de dúvida, "
                  "vale o que o seu contador disser.")

# Keyed by the perfil `Campo.nome` (and two names that are not Campos:
# the alíquota and the série). Order is the order /ajuda shows them.
EXPLICACOES: dict[str, dict[str, str]] = {
    "cod_trib_nacional": {
        "titulo": "Código de tributação nacional",
        "o_que_e": "O código do serviço na lista nacional de serviços (a "
                   "mesma lista da Lei Complementar 116). Ele diz à "
                   "prefeitura que serviço foi prestado.",
        "onde_achar": "Numa nota que você já emitiu no Emissor Nacional, no "
                      "campo \"Código de Tributação Nacional\". O assistente "
                      "já lê esse valor da sua nota.",
        "comum": "Lavanderia costuma usar 14.01.01 (tinturaria e "
                 "lavanderia), escrito aqui sem pontos: 140101.",
        "se_errado": "A nota sai com o serviço errado, e o ISS pode ser "
                     "calculado de outro jeito. Corrigir exige cancelar ou "
                     "substituir as notas já emitidas.",
    },
    "cod_nbs": {
        "titulo": "Código NBS",
        "o_que_e": "A Nomenclatura Brasileira de Serviços, uma segunda "
                   "classificação do serviço, usada pela Receita Federal.",
        "onde_achar": "Na sua nota, se ela tiver o campo NBS. Se a nota não "
                      "tiver, pode deixar em branco.",
        "comum": "Hoje é opcional. Com a reforma tributária (IBS/CBS) ele "
                 "tende a ganhar importância; pergunte ao seu contador.",
        "se_errado": "Um código que não existe faz a SEFIN recusar a nota. "
                     "Um código existente, mas de outro serviço, classifica a "
                     "venda errado.",
    },
    "cod_municipio_prestacao": {
        "titulo": "Município da prestação",
        "o_que_e": "O código IBGE da cidade onde o serviço é feito. É a cidade "
                   "que recebe o ISS.",
        "onde_achar": "Na sua nota, no local da prestação. Em branco, o "
                      "sistema usa a cidade de emissão.",
        "comum": "Em branco: a lavanderia lava e seca na própria loja, na "
                 "mesma cidade em que emite.",
        "se_errado": "O ISS vai para a cidade errada.",
    },
    "reg_ap_trib_sn": {
        "titulo": "Como o seu Simples recolhe os impostos",
        "o_que_e": "Este sistema é só para empresas do Simples Nacional "
                   "(ME/EPP). As três opções são todas dentro do Simples: "
                   "dizem se os tributos federais e o ISS são pagos pela guia "
                   "única do Simples (DAS) ou por fora dela.",
        "onde_achar": "Na sua nota, no campo \"Regime de apuração dos tributos "
                      "(SN)\". O assistente já deixa marcado o que a sua nota "
                      "diz.",
        "comum": "A opção 1 (tudo pelo Simples) é a mais comum numa ME/EPP. "
                 "Se não souber, mantenha o que veio da sua nota e confirme "
                 "com o contador.",
        "se_errado": "A nota declara uma forma de recolhimento que não é a "
                     "sua, e o contador vai precisar corrigir.",
    },
    "aliquota_sn": {
        "titulo": "Alíquota do Simples",
        "o_que_e": "O percentual aproximado de tributos que a nota mostra ao "
                   "cliente (Lei 12.741/2012). É a sua alíquota efetiva do "
                   "Simples.",
        "onde_achar": "Com o seu contador: ela muda conforme o faturamento "
                      "dos últimos 12 meses. O painel lembra você de revisar "
                      "a cada 90 dias.",
        "comum": "Depende do anexo e da faixa de faturamento; quem calcula "
                 "é o contador.",
        "se_errado": "O cliente vê um valor de tributos errado na nota. O "
                     "imposto pago é o do DAS, não este número.",
    },
    "serie": {
        "titulo": "Série da DPS",
        "o_que_e": "Um número que separa as sequências de notas. Cada série "
                   "tem a sua numeração.",
        "onde_achar": "Se você já emite no Emissor Nacional, use uma série "
                      "diferente da que ele usa, para as numerações nunca "
                      "baterem.",
        "comum": "Uma série só para este sistema, por exemplo 2 se o Emissor "
                 "Nacional usa a 1. Cada loja de um mesmo CNPJ precisa da "
                 "sua.",
        "se_errado": "Duas lojas ou dois sistemas na mesma série tentam usar o "
                     "mesmo número, e a SEFIN recusa a nota.",
    },
    "descricao_servico": {
        "titulo": "Descrição da lavagem",
        "o_que_e": "O texto que aparece na nota de cada lavagem ou secagem. "
                   "A SEFIN copia como está.",
        "onde_achar": "Você escolhe. {product} vira a forma de pagamento "
                      "(Pix, cartão) e {paid_at} a data da venda.",
        "comum": "O texto padrão sai assim: \"Servico de lavagem/secagem "
                 "autonoma - Pix em 2026-12-07\".",
        "se_errado": "Só a leitura da nota fica ruim; o imposto não muda.",
    },
    "descricao_recarga": {
        "titulo": "Descrição da recarga",
        "o_que_e": "O texto que aparece na nota de cada recarga de crédito "
                   "no aplicativo.",
        "onde_achar": "Você escolhe.",
        "comum": "O texto padrão sai assim: \"Servicos de lavagem/secagem "
                 "autonoma - credito pre-pago em 2026-12-07\".",
        "se_errado": "Só a leitura da nota fica ruim; o imposto não muda.",
    },
}


def de(nome: str) -> dict[str, str] | None:
    return EXPLICACOES.get(nome)


def texto(nome: str) -> str:
    """The four parts as plain text, for the console wizard's `?`."""
    e = EXPLICACOES[nome]
    linhas = [e["titulo"], "",
              "O que é: " + e["o_que_e"],
              "Onde achar o seu: " + e["onde_achar"],
              "O comum numa lavanderia: " + e["comum"],
              "Se estiver errado: " + e["se_errado"]]
    if RASCUNHO:
        linhas += ["", AVISO_RASCUNHO]
    return "\n".join(linhas)
