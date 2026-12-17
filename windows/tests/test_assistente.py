"""The wizard (spec §5): what it writes, and above all what it refuses to."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from autonf import assistente, cnpj as cnpj_mod, instalacao, locais

from .conftest import CNPJ, CHAVE, MUNICIPIO, FakeERP, FakeSefin, Roteiro, nota_xml, pfx

SENHA = "uma-senha-bem-longa"


def empresa(**muda):
    base = dict(cnpj=CNPJ, razao_social="LAVANDERIA TESTE LTDA",
                nome_fantasia="Lava Teste", uf="ES", municipio="Vitória",
                cod_municipio=MUNICIPIO, simples=True,
                endereco="Rua A, 1, Centro, CEP 29700-000", fonte="teste")
    base.update(muda)
    return cnpj_mod.Empresa(**base)


def respostas(*, chave=CHAVE, aliquota=None, loja=1, filial=False,
              termo=True, confirma=True, extra_serie=(), cores=None,
              logo=()):
    return [
        "export-pw",                  # senha do certificado
        True,                         # os dados são da empresa
        chave,                        # chave de acesso
        None, None, None, None,       # quatro campos fiscais: aceita a nota
        None, None,                   # as duas descrições: aceita o padrão
        aliquota,                     # alíquota
        0,                            # ERP: VendPago
        "usuario-vp", "senha-vp",     # login VendPago
        loja,                         # qual loja
        filial,                       # outra filial do mesmo CNPJ?
        *extra_serie,
        None, None, None, None, None,  # portal: aceita as propostas
        *([True, *cores] if cores else [None]),  # cores: padrão, ou estas
        *([True, *logo] if logo else [None]),    # logotipo: não, ou estes passos
        termo,                        # aceita o termo
        SENHA, SENHA,
        False,                        # autenticador agora? não
        0 if confirma else -1,        # revisão: instalar, ou cancelar
    ]


@pytest.fixture
def arquivo_pfx(tmp_path):
    p = tmp_path / "a1.pfx"
    p.write_bytes(pfx())
    return p


def montar(roteiro, *, emp=None, sefin=None, unidades=None, vendas=2,
           instalar=None, **extra):
    erps = []

    def cliente(cfg):
        e = FakeERP(cfg, unidades=unidades, vendas_por_dia=vendas)
        erps.append(e)
        return e
    a = assistente.Assistente(
        roteiro, consultar_cnpj=lambda c: emp or empresa(),
        sefin=sefin or FakeSefin(), cliente_erp=cliente,
        hoje=date(2026, 11, 29), instalar_servico=instalar, **extra)
    return a, erps


def arquivos(raiz: Path) -> list[str]:
    if not raiz.exists():
        return []
    return sorted(str(p.relative_to(raiz)) for p in raiz.rglob("*") if p.is_file())


def test_a_full_run_installs_homologacao(raiz, arquivo_pfx):
    chamadas = []
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, erps = montar(r, instalar=lambda: chamadas.append(1))
    assert a.rodar() == 0, r.texto
    assert chamadas == [1]

    env = instalacao.ler_env()
    assert env["WASHFISCAL_AMBIENTE"] == "homologacao"
    assert "WASHFISCAL_EMIT_SINCE" not in env      # produção is Phase 2
    assert env["WASHFISCAL_CNPJ"] == CNPJ
    assert env["WASHFISCAL_COD_MUNICIPIO"] == MUNICIPIO
    assert env["WASHFISCAL_SERIE_DPS"] == "1"
    assert env["WASHFISCAL_POLICY"] == "per_transaction"

    # The A1 is re-encrypted under a password of our own, never his.
    from washfiscal.fiscal.certificate import expira_no_arquivo
    senha = instalacao.ler_segredos()["pfx_password"]
    assert senha and senha != "export-pw"
    assert expira_no_arquivo(locais.caminho_pfx(), senha) is not None

    from washfiscal import segredo
    dados = locais.pasta_dados()
    # Sealed with DPAPI on Windows, so read the way washfiscal reads it.
    cred = json.loads(segredo.ler_texto(dados / "config-credenciais.json"))["campos"]
    assert (cred["banco"], cred["oid"]) == ("op_teste__praia", "12")
    fiscal = json.loads((dados / "config-fiscal.json").read_text(
        encoding="utf-8"))["campos"]
    assert fiscal["cod_trib_nacional"] == "141001"
    assert set(fiscal) == {"cod_trib_nacional", "cod_nbs",
                           "cod_municipio_prestacao", "reg_ap_trib_sn",
                           "descricao_servico", "descricao_recarga"}
    assert (dados / "config-admin.json").exists()
    assert (dados / "termo-aceito.json").exists()
    # The alíquota is never confirmed by the wizard (CONTRACT §4.4d).
    assert not (dados / "ALIQUOTA_SN").exists()
    assert env["WASHFISCAL_ALIQUOTA_SN"] == "6.00"
    # It read sales from the chosen shop, three days, after choosing it.
    assert erps[-1].cfg.banco == "op_teste__praia"
    assert "li 6 vendas, R$ 107,40" in r.texto


def test_saying_no_at_the_end_writes_nothing(raiz, arquivo_pfx):
    r = Roteiro(respostas(confirma=False), arquivo=arquivo_pfx)
    a, _ = montar(r, instalar=lambda: pytest.fail("instalou"))
    assert a.rodar() == 1
    assert arquivos(raiz) == []
    assert "Nada foi gravado" in r.texto


def test_the_staging_folder_does_not_outlive_the_wizard(raiz, arquivo_pfx):
    r = Roteiro(respostas(confirma=False), arquivo=arquivo_pfx)
    a, _ = montar(r)
    a.rodar()
    assert a._tmp is None


def test_another_companys_nota_stops_everything(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, sefin=FakeSefin(nota_xml(cnpj="45333147000131")))
    assert a.rodar() == 1
    assert "outro CNPJ" in r.texto
    assert arquivos(raiz) == []


def test_a_zero_aliquota_is_red_and_never_offered_as_the_answer(raiz, arquivo_pfx):
    r = Roteiro(respostas(aliquota="5,5"), arquivo=arquivo_pfx)
    a, _ = montar(r, sefin=FakeSefin(nota_xml(aliquota="0.00")))
    assert a.rodar() == 0, r.texto
    assert "0,00%" in r.texto and assistente.VERMELHO in r.texto
    assert instalacao.ler_env()["WASHFISCAL_ALIQUOTA_SN"] == "5.50"


def test_the_shop_is_always_chosen_never_defaulted(raiz, arquivo_pfx):
    r = Roteiro(respostas(loja=0), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0
    assert "Loja Centro | Loja Praia" in r.texto
    assert "Loja" in r.perguntas


def test_a_hand_nota_on_the_same_series_forces_another(raiz, arquivo_pfx):
    r = Roteiro(respostas(extra_serie=("1", "2")), arquivo=arquivo_pfx)
    a, _ = montar(r, sefin=FakeSefin(nota_xml(serie="1")))
    assert a.rodar() == 0, r.texto
    assert instalacao.ler_env()["WASHFISCAL_SERIE_DPS"] == "2"


@pytest.mark.parametrize("uf", sorted(cnpj_mod.FUSO_DIFERENTE))
def test_a_state_outside_brasilia_time_stops(raiz, arquivo_pfx, uf):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, emp=empresa(uf=uf))
    assert a.rodar() == 1
    assert "fuso" in r.texto
    assert arquivos(raiz) == []


def test_a_company_outside_the_simples_stops(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, emp=empresa(simples=False))
    assert a.rodar() == 1
    assert "Simples" in r.texto


def test_an_existing_installation_is_never_overwritten(raiz, arquivo_pfx):
    locais.pasta_dados().mkdir(parents=True)
    (locais.pasta_dados() / "washfiscal.db").write_bytes(b"nao mexa")
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, instalar=lambda: pytest.fail("instalou"))
    assert a.rodar() == 1
    assert "Já existe uma instalação" in r.texto
    assert (locais.pasta_dados() / "washfiscal.db").read_bytes() == b"nao mexa"
    assert not locais.arquivo_env().exists()


def test_a_failure_while_installing_leaves_no_half_tenant(raiz, arquivo_pfx):
    def falha():
        raise RuntimeError("sc.exe recusou")
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, instalar=falha)
    with pytest.raises(RuntimeError):
        a.rodar()
    sobrou = [f for f in arquivos(raiz) if "logs" not in f]
    assert sobrou == []


def test_zero_sales_read_is_said_and_not_taken_for_success(raiz, arquivo_pfx):
    resp = respostas()
    # Right after choosing the shop (index 13): "Continuar mesmo assim?" -> no.
    # Not resp.index(False): the ERP choice is the integer 0, and 0 == False.
    assert resp[13] == 1
    resp.insert(14, False)
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r, vendas=0)
    assert a.rodar() == 1
    assert "Não li nenhuma venda" in r.texto
    assert arquivos(raiz) == []


def test_secrets_are_dropped_from_memory_after_installing(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0
    assert a.p.pfx_senha == "" and a.p.erp_senha == ""


def test_washfiscal_reads_the_installation_as_the_panel_would(raiz, arquivo_pfx,
                                                              monkeypatch):
    """The judge is washfiscal's own readiness checklist (`pronto`), the page
    the tenant opens first: every item the wizard is responsible for must be
    green, read back through washfiscal's own loaders."""
    from washfiscal.admin import auth, pronto
    fixo = auth.new_totp_secret()
    monkeypatch.setattr(auth, "new_totp_secret", lambda: fixo)
    resp = respostas()
    i = resp.index(SENHA) + 2          # "Configurar o autenticador agora?"
    resp[i:i + 1] = [True, auth.totp_now(fixo)]
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    cfg = instalacao.config_washfiscal()
    assert cfg.ambiente == "homologacao"
    assert (cfg.banco, cfg.oid) == ("op_teste__praia", "12")
    assert cfg.vendpago_username == "usuario-vp"
    assert cfg.serie_dps == "1"
    assert cfg.data_dir == locais.pasta_dados()
    itens = pronto.checklist(cfg, None)["itens"]
    for item in ("certificado", "login", "termo", "feed", "fiscal", "portal"):
        assert itens[item]["ok"], (item, itens[item])
    # Not the wizard's to make green: the alíquota is confirmed on its page,
    # and the cutover is Phase 2.
    assert not itens["aliquota"]["ok"]
    assert not itens["cutover"]["ok"]


def test_colours_are_optional_and_default_to_nothing_stored(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    portal = json.loads((locais.pasta_dados() / "config-portal.json").read_text(
        encoding="utf-8"))["campos"]
    assert not {"cor_primaria", "cor_destaque", "cor_fundo"} & set(portal)


def test_chosen_colours_reach_the_portal_and_a_bad_one_is_asked_again(
        raiz, arquivo_pfx):
    """The engine's own check refuses the light primária, the wizard asks
    again, and the portal reads back exactly what was chosen."""
    r = Roteiro(respostas(cores=("#eeeeee", "#041E52", "", "#f0f7fb")),
                arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert "clara demais" in r.texto
    assert "Amostra:" in r.texto
    from washfiscal import tema
    from washfiscal.config import Branding
    cfg = instalacao.config_washfiscal()
    b = Branding.from_env(cfg.cnpj, cfg.data_dir, cfg.ambiente)
    assert (b.tema.primaria, b.tema.destaque, b.tema.fundo) == (
        "#041e52", tema.PADRAO_DESTAQUE, "#f0f7fb")


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def test_without_a_logo_the_portal_gets_none(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert locais.logo_da_empresa() is None
    assert "WASHFISCAL_LOGO_PATH" not in instalacao.ambiente_processo({})


def test_a_chosen_logo_is_copied_and_served(raiz, arquivo_pfx, tmp_path):
    """The bad file is refused by its bytes, the good one is copied into
    config, and the portal's Branding points at the copy, never at the
    original, which may be on a USB stick."""
    falso = tmp_path / "logo.png"
    falso.write_bytes(b"<svg onload='x'/>")       # named .png, is not one
    bom = tmp_path / "marca.png"
    bom.write_bytes(PNG)
    r = Roteiro(respostas(logo=(True,)), arquivo=arquivo_pfx,
                logos=[falso, bom])
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert "não é uma imagem PNG, JPG ou WEBP" in r.texto
    copia = locais.pasta_config() / "logo.png"
    assert copia.read_bytes() == PNG
    from washfiscal.config import Branding
    cfg = instalacao.config_washfiscal()
    assert Branding.from_env(cfg.cnpj).logo_path == copia


def test_giving_up_on_the_logo_installs_without_one(raiz, arquivo_pfx, tmp_path):
    r = Roteiro(respostas(logo=(False,)), arquivo=arquivo_pfx,
                logos=[tmp_path / "nao-existe.png"])
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert "Não consegui ler" in r.texto
    assert locais.logo_da_empresa() is None


@pytest.mark.parametrize("dados,ext", [
    (PNG, ".png"),
    (b"\xff\xd8\xff\xe0" + b"\0" * 16, ".jpg"),
    (b"RIFF\0\0\0\0WEBPVP8 ", ".webp"),
])
def test_the_logo_type_comes_from_its_bytes(dados, ext):
    assert instalacao.extensao_logo(dados) == ext


@pytest.mark.parametrize("dados", [
    b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    b"GIF89a",
    PNG + b"\0" * instalacao.LOGO_MAXIMO,
])
def test_anything_else_is_refused(dados):
    with pytest.raises(instalacao.LogoInvalido):
        instalacao.extensao_logo(dados)


def test_a_logo_dropped_in_config_by_hand_is_picked_up(raiz, arquivo_pfx):
    """The support path for an existing install: an administrator copies the
    file into config and restarts the service; no line to edit."""
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    (locais.pasta_config() / "logo.webp").write_bytes(b"RIFF\0\0\0\0WEBP")
    env = instalacao.ambiente_processo({})
    assert env["WASHFISCAL_LOGO_PATH"] == str(locais.pasta_config() / "logo.webp")


# --- 0.1.5: the wizard's presentation (plano-0.1.5 §1) -----------------------

def _fiscal(raiz):
    return json.loads((locais.pasta_dados() / "config-fiscal.json").read_text(
        encoding="utf-8"))["campos"]


@pytest.mark.parametrize("regime,indice", [("1", 0), ("2", 1), ("3", 2)])
def test_the_regime_is_a_list_with_the_notas_answer_marked(
        raiz, arquivo_pfx, regime, indice):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, sefin=FakeSefin(nota_xml(regime=regime)))
    assert a.rodar() == 0, r.texto
    assert _fiscal(raiz)["reg_ap_trib_sn"] == regime
    linha = next(d for d in r.dito if "Simples Nacional" in d and " | " in d)
    opcoes = linha.split(" | ")
    assert len(opcoes) == 3
    assert [i for i, o in enumerate(opcoes) if "é o que a sua nota diz" in o] \
        == [indice]
    assert not any(o.strip().isdigit() for o in opcoes)   # sentences, not 1/2/3
    assert "só para empresas do Simples Nacional" in r.texto


def test_another_regime_can_be_chosen_than_the_notas(raiz, arquivo_pfx):
    resp = respostas()
    resp[6] = 2                                  # the regime: option 3
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert _fiscal(raiz)["reg_ap_trib_sn"] == "3"


def test_every_tax_question_offers_an_explanation(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0
    # three typed fiscal fields, the regime list, two descrições, the alíquota
    assert len(r.explicacoes) == 7, r.explicacoes


def test_voltar_goes_back_one_step_and_the_install_still_completes(
        raiz, arquivo_pfx):
    from .conftest import VOLTAR
    resp = respostas()
    # At the chave (step 3), go back: step 2 asks "os dados são da empresa?"
    # again, then the chave again.
    resp[2:2] = [VOLTAR, True]
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert r.perguntas.count("Estes dados são da sua empresa?") == 2
    assert locais.arquivo_env().exists()


def test_voltar_is_not_offered_on_the_first_step(raiz, arquivo_pfx):
    from .conftest import VOLTAR
    r = Roteiro([VOLTAR], arquivo=arquivo_pfx)
    a, _ = montar(r)
    with pytest.raises(AssertionError, match="não pode"):
        a.rodar()


def test_the_review_corrects_one_step_without_starting_over(raiz, arquivo_pfx):
    resp = respostas()
    revisao = resp.pop()                         # the final "instalar"
    assert revisao == 0
    i_serie = 1 + [n for n, _ in assistente.CORRIGIVEIS].index("serie")
    # Corrigir: série -> "another filial?" yes -> série 7 -> back to the review.
    resp += [i_serie, True, "7", 0]
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert instalacao.ler_env()["WASHFISCAL_SERIE_DPS"] == "7"
    assert r.perguntas.count("O que fazer") == 2
    assert r.perguntas.count("Chave de acesso") == 1      # nothing else redone


def test_nothing_is_written_until_the_review_says_install(raiz, arquivo_pfx):
    resp = respostas()
    resp.pop()
    i_termo = 1 + [n for n, _ in assistente.CORRIGIVEIS].index("termo")
    resp += [i_termo, False, -1]                 # redo the termo, then cancel
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 1
    assert arquivos(raiz) == []


def test_the_description_shows_what_a_nota_will_say(raiz, arquivo_pfx):
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0
    assert "Pix em 2026-12-07" in r.texto
    assert "{product}" in r.texto           # the template is explained too


# --- cancelling: keep (default) or remove the program (plano-0.1.5 §1.4) ----

DESINSTALADOR = Path("C:/Program Files/AutoNF/unins000.exe")
PERGUNTA_REMOVER = "O que fazer agora"


def test_a_cancel_keeps_the_program_by_default_and_says_where_to_resume(
        raiz, arquivo_pfx):
    r = Roteiro(respostas(confirma=False) + [None], arquivo=arquivo_pfx)
    a, _ = montar(r, desinstalador=DESINSTALADOR)
    assert a.rodar() == 1
    assert r.perguntas[-1] == PERGUNTA_REMOVER
    assert a.remover is False
    assert "Iniciar > AutoNF > Assistente de instalação" in r.texto
    assert arquivos(raiz) == []


def test_a_cancel_can_ask_for_the_uninstaller_and_writes_nothing(
        raiz, arquivo_pfx):
    r = Roteiro(respostas(confirma=False) + [1], arquivo=arquivo_pfx)
    a, _ = montar(r, desinstalador=DESINSTALADOR)
    assert a.rodar() == 1
    assert a.remover is True
    assert "desinstalador do Windows" in r.texto
    assert arquivos(raiz) == []


def test_a_failure_offers_the_same_choice(raiz, arquivo_pfx):
    r = Roteiro(["export-pw", True, CHAVE, None], arquivo=arquivo_pfx)
    a, _ = montar(r, sefin=FakeSefin(nota_xml(cnpj="45333147000131")),
                  desinstalador=DESINSTALADOR)
    assert a.rodar() == 1
    assert "outro CNPJ" in r.texto
    assert r.perguntas[-1] == PERGUNTA_REMOVER
    assert a.remover is False


def test_removal_is_never_offered_while_a_service_exists(raiz, arquivo_pfx):
    # The roteiro ends at the review: one more question would fail the test.
    r = Roteiro(respostas(confirma=False), arquivo=arquivo_pfx)
    a, _ = montar(r, desinstalador=DESINSTALADOR, servico_existe=lambda: True)
    assert a.rodar() == 1
    assert PERGUNTA_REMOVER not in r.perguntas
    assert a.remover is False
    assert "Iniciar > AutoNF" in r.texto


def test_removal_is_never_offered_over_an_existing_installation(
        raiz, arquivo_pfx):
    locais.pasta_dados().mkdir(parents=True)
    (locais.pasta_dados() / "washfiscal.db").write_bytes(b"nao mexa")
    r = Roteiro(respostas(), arquivo=arquivo_pfx)
    a, _ = montar(r, desinstalador=DESINSTALADOR,
                  instalar=lambda: pytest.fail("instalou"))
    assert a.rodar() == 1
    assert "Já existe uma instalação" in r.texto
    assert PERGUNTA_REMOVER not in r.perguntas
    assert a.remover is False


def test_without_an_uninstaller_removal_is_not_offered(raiz, arquivo_pfx):
    r = Roteiro(respostas(confirma=False), arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 1
    assert PERGUNTA_REMOVER not in r.perguntas
    assert "Iniciar > AutoNF" in r.texto


def test_a_closed_window_asks_nothing_more(raiz, arquivo_pfx):
    class Fechada(Roteiro):
        def senha(self, rotulo):
            raise assistente.JanelaFechada("Janela fechada. Nada foi gravado.")
    r = Fechada([], arquivo=arquivo_pfx)
    a, _ = montar(r, desinstalador=DESINSTALADOR)
    assert a.rodar() == 1
    assert PERGUNTA_REMOVER not in r.perguntas
    assert a.remover is False


def test_the_authenticator_is_offered_unchecked(raiz, arquivo_pfx):
    """0.1.6: optional, off unless he ticks it (engine CONTRACT §4.9c)."""
    resp = respostas()
    i = resp.index(SENHA) + 2
    resp[i] = None                      # Enter: the default
    r = Roteiro(resp, arquivo=arquivo_pfx)
    a, _ = montar(r)
    assert a.rodar() == 0, r.texto
    assert "Usar aplicativo autenticador (recomendado)" in r.perguntas
    from washfiscal.admin import auth
    assert not auth.Credentials.load(locais.pasta_dados()).dois_fatores
