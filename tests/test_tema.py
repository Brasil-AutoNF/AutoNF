"""The portal's colours (tema.py, CONTRACT §4.7).

A theme is three checked hex values, never a stylesheet or code. What these
tests hold the code to:

  * only `#rrggbb` reaches a stylesheet, whatever was typed;
  * every combination the checks accept still gives readable text;
  * a bad colour costs the colour, never the portal;
  * the warning colours are not the theme's to change.
"""
from __future__ import annotations

import itertools
import random
import re

import pytest

from washfiscal import perfil, tema
from washfiscal.admin import cartaz, portal
from washfiscal.config import _PACKAGED_LOGO, Branding

from .test_branding import OUTRO_CNPJ, clean_env, portal_ao_vivo, server  # noqa: F401
from .test_portal import get

COR_VARS = ("WASHFISCAL_COR_PRIMARIA", "WASHFISCAL_COR_DESTAQUE",
            "WASHFISCAL_COR_FUNDO")

# The first deployment's palette, which must keep passing the checks: it is
# the one live theme, set in the box's .env by deploy/box/preparar-marca.sh.
AQUA = ("#041e52", "#2ba6da", "#f0f7fb")
BRANCO = (255, 255, 255)


@pytest.fixture(autouse=True)
def sem_cores(monkeypatch):
    for var in COR_VARS:
        monkeypatch.delenv(var, raising=False)


# --- parsing -----------------------------------------------------------------

@pytest.mark.parametrize("txt,rgb", [
    ("#2BA6DA", (43, 166, 218)),
    ("2ba6da", (43, 166, 218)),
    ("  #2ad ", (34, 170, 221)),
])
def test_hex_is_read_in_its_usual_spellings(txt, rgb):
    assert tema.ler(txt) == rgb


@pytest.mark.parametrize("txt", [
    "red", "rgb(0,0,0)", "#12345", "#1234567", "",
    "#fff;} body{display:none", "#041e52</style><script>",
    "var(--x)", "#gggggg",
])
def test_anything_but_hex_is_refused(txt):
    with pytest.raises(tema.CorInvalida):
        tema.ler(txt)


def test_the_stylesheet_carries_only_hex_values():
    css = tema.Tema.de(*AQUA).css()
    valores = re.findall(r"--[a-z-]+: ([^;]*);", css)
    assert len(valores) == len(tema.Tema().cores())
    assert all(re.fullmatch(r"#[0-9a-f]{6}", v) for v in valores)


# --- the checks --------------------------------------------------------------

def test_the_packaged_palette_and_the_first_deployments_pass():
    tema.Tema()                  # the defaults, unchecked by construction...
    tema.Tema.de(tema.PADRAO_PRIMARIA, tema.PADRAO_DESTAQUE,
                 tema.PADRAO_FUNDO)                  # ...pass the checks too
    assert tema.Tema.de(*AQUA).primaria == "#041e52"


def test_the_packaged_palette_is_neutral():
    """Not somebody's brand (§4.7): the defaults are not the first
    deployment's colours."""
    assert not set(AQUA) & {tema.PADRAO_PRIMARIA, tema.PADRAO_DESTAQUE,
                             tema.PADRAO_FUNDO}


def test_a_light_primary_is_refused():
    with pytest.raises(tema.CorInvalida, match="clara demais"):
        tema.validar_primaria("#2ba6da")


def test_an_invisible_accent_is_refused():
    with pytest.raises(tema.CorInvalida, match="quase não aparece"):
        tema.validar_destaque("#f5f5f5")


def test_a_dark_background_is_refused():
    with pytest.raises(tema.CorInvalida, match="escura demais"):
        tema.validar_fundo("#333333")


def test_empty_means_the_default():
    assert tema.Tema.de("", "", "") == tema.Tema()
    assert tema.Tema.de("", "", "").padrao


def _aceitas(n: int, seed: int) -> list[str]:
    rnd = random.Random(seed)
    return ["#%06x" % rnd.randrange(0x1000000) for _ in range(n)]


def test_every_accepted_combination_reads():
    """The checks are per field, so this is the guarantee that matters: any
    primária, destaque and fundo that each pass, in any mix, give text that
    reads on the white cards and on the page (4.5:1, WCAG AA)."""
    def passa(f, v):
        try:
            f(v)
            return True
        except tema.CorInvalida:
            return False

    prim = [c for c in _aceitas(4000, 1) if passa(tema.validar_primaria, c)][:25]
    dest = [c for c in _aceitas(4000, 2) if passa(tema.validar_destaque, c)][:25]
    fund = [c for c in _aceitas(20000, 3) if passa(tema.validar_fundo, c)][:25]
    assert len(prim) == len(dest) == len(fund) == 25
    # The edges, not just the random middle: the darkest/lightest allowed.
    prim.append("#595959")       # ~7:1 on white
    fund.append("#dadada")       # luminance ~0.70
    for p, d, f in itertools.product(prim, dest, fund):
        try:
            t = tema.Tema.de(p, d, f)
        except tema.CorInvalida:
            continue             # an edge value just outside the line
        c = {k: tema.ler(v) for k, v in t.cores().items()}
        fundo = c["--cor-fundo"]
        assert tema.contraste(c["--cor-primaria"], fundo) >= tema.MIN_TEXTO
        assert tema.contraste(c["--cor-primaria"], BRANCO) >= tema.MIN_TEXTO
        assert tema.contraste(c["--cor-texto-suave"], fundo) >= tema.MIN_TEXTO
        assert tema.contraste(c["--cor-texto-suave"], BRANCO) >= tema.MIN_TEXTO
        assert tema.contraste(c["--cor-link"], BRANCO) >= tema.MIN_TEXTO


def test_a_pale_accent_still_gives_a_readable_link():
    t = tema.Tema.de(destaque="#3fa9f5")
    link = tema.ler(t.cores()["--cor-link"])
    assert tema.contraste(tema.ler("#3fa9f5"), BRANCO) < tema.MIN_TEXTO
    assert tema.contraste(link, BRANCO) >= tema.MIN_TEXTO


# --- where the values come from ----------------------------------------------

def test_colours_come_from_the_environment(monkeypatch):
    for var, cor in zip(COR_VARS, AQUA):
        monkeypatch.setenv(var, cor.upper())
    b = Branding.from_env(OUTRO_CNPJ)
    assert (b.tema.primaria, b.tema.destaque, b.tema.fundo) == AQUA


def test_a_bad_colour_costs_the_colour_not_the_portal(monkeypatch, caplog):
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", "#ffff00")
    monkeypatch.setenv("WASHFISCAL_COR_DESTAQUE", "#2ba6da")
    b = Branding.from_env(OUTRO_CNPJ)
    assert b.tema.primaria == tema.PADRAO_PRIMARIA
    assert b.tema.destaque == "#2ba6da"     # the good one survives
    assert "WASHFISCAL_COR_PRIMARIA" in caplog.text


def test_colours_alone_do_not_count_as_configured(monkeypatch):
    """A tenant who picked colours but no name still gets the warning."""
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", AQUA[0])
    assert Branding.from_env(OUTRO_CNPJ).unconfigured is True


def test_the_panel_refuses_what_the_portal_would_ignore():
    with pytest.raises(perfil.PerfilInvalido, match="clara demais"):
        perfil.PORTAL.validar("cor_primaria", "#eeeeee", "homologacao")
    with pytest.raises(perfil.PerfilInvalido, match="#rrggbb"):
        perfil.PORTAL.validar("cor_fundo", "white", "homologacao")
    assert perfil.PORTAL.validar("cor_destaque", "2BA6DA",
                                 "homologacao") == "#2ba6da"
    assert perfil.PORTAL.validar("cor_destaque", "", "homologacao") == ""


def test_a_colour_set_on_the_panel_reaches_the_portal(portal_ao_vivo):
    cfg, base = portal_ao_vivo
    assert tema.PADRAO_PRIMARIA in get(base + "/")[1].decode()
    perfil.PORTAL.gravar(cfg.data_dir,
                         {"empresa_nome": "Lava Bem", "cor_primaria": "#4a0d2e"},
                         "op", cfg.ambiente)
    assert "--cor-primaria: #4a0d2e;" in get(base + "/")[1].decode()


def test_the_panel_beats_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", AQUA[0])
    perfil.PORTAL.gravar(tmp_path, {"cor_primaria": "#4a0d2e"}, "op",
                         "homologacao")
    b = Branding.from_env(OUTRO_CNPJ, tmp_path, "homologacao")
    assert b.tema.primaria == "#4a0d2e"


# --- what the pages do with it -----------------------------------------------

def test_every_client_page_carries_the_theme(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_COR_DESTAQUE", "#7b2cbf")
    b = Branding.from_env(OUTRO_CNPJ)
    assert "--cor-destaque: #7b2cbf;" in portal.render_home(b, ambiente="producao")
    b = Branding(**{**b.__dict__, "portal_url": "nfse.exemplo.com.br"})
    assert "--cor-destaque: #7b2cbf;" in cartaz.render(b, ambiente="producao")


def test_no_brand_colour_is_left_in_the_stylesheets():
    """The first deployment's palette was compiled in until 2026-11-30. All
    of it now comes from `Tema`, or every install wears that brand."""
    for estilo in (portal._STYLE, portal._RECIBO_STYLE):
        for cor in AQUA + ("#5fceff", "#1583b4", "#3c5470", "#a9cde2"):
            assert cor not in estilo.lower()
    b = Branding.from_env(OUTRO_CNPJ)
    b = Branding(**{**b.__dict__, "portal_url": "nfse.exemplo.com.br"})
    poster = cartaz.render(b, ambiente="producao").lower()
    for cor in AQUA + ("#5fceff", "#1583b4"):
        assert cor not in poster


def test_the_test_ambiente_warning_is_not_the_themes(monkeypatch):
    """A brand red must not restyle "this nota has no fiscal value": the
    banner keeps its own literal colours whatever the theme says."""
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", "#7c1d12")
    monkeypatch.setenv("WASHFISCAL_COR_FUNDO", "#fdf1f0")
    b = Branding.from_env(OUTRO_CNPJ)
    pagina = portal.render_home(b, ambiente="homologacao")
    assert "amb-teste" in pagina
    regra = re.search(r"\.amb-teste \{[^}]*\}", portal._STYLE).group(0)
    assert "var(" not in regra
    assert "#c0392b" in regra


# --- the placeholder logo ----------------------------------------------------

def test_the_placeholder_logo_is_drawn_in_the_default_palette_only():
    svg = _PACKAGED_LOGO.read_text().lower()
    cores = set(re.findall(r"#[0-9a-f]{6}", svg))
    assert cores == {tema.PADRAO_PRIMARIA, tema.PADRAO_DESTAQUE,
                     tema._LOGO_CLARO_PADRAO, "#ffffff"}
    assert tema._LOGO_CLARO_PADRAO == tema.hexa(tema.misturar(
        tema.ler(tema.PADRAO_DESTAQUE), BRANCO, 0.45))


def test_the_placeholder_logo_wears_the_theme(monkeypatch, server):
    for var, cor in zip(COR_VARS, AQUA):
        monkeypatch.setenv(var, cor)
    _, _, base = server
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    status, body, _ = get(base + "/logo")
    svg = body.decode()
    assert status == 200
    assert AQUA[0] in svg and AQUA[1] in svg
    assert tema.PADRAO_PRIMARIA not in svg and tema.PADRAO_DESTAQUE not in svg


def test_a_companys_own_logo_is_served_untouched(monkeypatch, tmp_path, server):
    logo = tmp_path / "marca.svg"
    original = f'<svg><rect fill="{tema.PADRAO_PRIMARIA}"/></svg>'.encode()
    logo.write_bytes(original)
    monkeypatch.setenv("WASHFISCAL_LOGO_PATH", str(logo))
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", AQUA[0])
    _, _, base = server
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    assert get(base + "/logo")[1] == original
