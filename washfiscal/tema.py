"""The portal's colours: three values a company chooses, the rest derived.

A theme is **data, never code** (CONTRACT §4.7). The process that renders the
portal also holds the A1 certificate and transmits notas, so anything a
company supplies to change how a page looks must be inert: three `#rrggbb`
strings, checked here, and nothing else. No stylesheet, no template, no font
file and no plugin.

The three:

- **primária**: text, headings and the button. Must reach 7:1 against white.
- **destaque**: links, focus ring, the stripe on each card. Any hue that is
  visible on white (2:1); the link colour is derived from it and darkened
  until it reads (4.5:1), so a pale brand blue never becomes a pale link.
- **fundo**: the page behind the white cards. Must be light (relative
  luminance at least 0.7).

Each check is against a fixed reference rather than against the other two, so
the guarantee survives any mix of sources: a primária from the panel, a fundo
from the `.env` and a destaque left at its default still give text that reads
on every surface. 7:1 on white plus a fundo that light leaves primária at
5:1 or better on the fundo.

**What a theme never touches.** The warning colours (the not-produção banner,
the "sem tomador" note, the contact box) are fixed in `portal.py` and
`cartaz.py`: they carry meaning, and a brand red must not make "this nota has
no fiscal value" look like decoration. The DANFSe's layout is NT 008's, and
the admin panel is the operator's, not the company's public face.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Neutral on purpose, on §4.7's reasoning for the identity placeholders: a
# packaged palette that is somebody's brand is a brand every new install
# wears. Slate text, a plain blue, a grey page.
PADRAO_PRIMARIA = "#1f2937"
PADRAO_DESTAQUE = "#2563eb"
PADRAO_FUNDO = "#f3f4f6"

MIN_PRIMARIA_BRANCO = 7.0
MIN_DESTAQUE_BRANCO = 2.0
MIN_FUNDO_LUMINANCIA = 0.7
MIN_TEXTO = 4.5             # WCAG AA, normal text

_HEX = re.compile(r"#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})")

_BRANCO = (255, 255, 255)
_PRETO = (0, 0, 0)


class CorInvalida(ValueError):
    """A colour that is not `#rrggbb`, or one the pages could not use."""


RGB = tuple[int, int, int]


def ler(valor: str) -> RGB:
    """'#2BA6DA', '2ba6da' or '#2ad' -> (43, 166, 218). Anything else raises.

    Strictly hex: CSS colour names, `rgb()` and the like are refused rather
    than passed through, because the value is written into a stylesheet and
    the only way to be sure it cannot carry anything else is for it to be six
    hex digits by the time it gets there.
    """
    m = _HEX.fullmatch(valor.strip())
    if not m:
        raise CorInvalida(
            f"{valor.strip()!r} não é uma cor no formato #rrggbb "
            "(por exemplo #1f2937).")
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def hexa(rgb: RGB) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def luminancia(rgb: RGB) -> float:
    """WCAG 2 relative luminance."""
    def canal(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (canal(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contraste(a: RGB, b: RGB) -> float:
    la, lb = sorted((luminancia(a), luminancia(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def misturar(a: RGB, b: RGB, t: float) -> RGB:
    """`t` of the way from `a` to `b`, in sRGB. Good enough for tints."""
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))  # type: ignore[return-value]


def _escurecer_ate(cor: RGB, fundo: RGB, minimo: float) -> RGB:
    """`cor`, moved toward black only as far as it takes to read on `fundo`."""
    for passo in range(0, 101):
        c = misturar(cor, _PRETO, passo / 100)
        if contraste(c, fundo) >= minimo:
            return c
    return _PRETO


def _clarear_ate(cor: RGB, fundo: RGB, maximo_t: float, minimo: float) -> RGB:
    """`cor` lightened toward white by up to `maximo_t`, stopping while it
    still reads on `fundo`. Used for secondary text."""
    melhor = cor
    for passo in range(0, int(maximo_t * 100) + 1):
        c = misturar(cor, _BRANCO, passo / 100)
        if contraste(c, fundo) < minimo:
            break
        melhor = c
    return melhor


# --- the three checks, one per field -----------------------------------------

def validar_primaria(valor: str) -> str:
    rgb = ler(valor)
    c = contraste(rgb, _BRANCO)
    if c < MIN_PRIMARIA_BRANCO:
        raise CorInvalida(
            f"A cor principal {hexa(rgb)} é clara demais para texto: contraste "
            f"de {c:.1f}:1 com o branco, e o mínimo é "
            f"{MIN_PRIMARIA_BRANCO:.0f}:1. Escolha um tom mais escuro.")
    return hexa(rgb)


def validar_destaque(valor: str) -> str:
    rgb = ler(valor)
    c = contraste(rgb, _BRANCO)
    if c < MIN_DESTAQUE_BRANCO:
        raise CorInvalida(
            f"A cor de destaque {hexa(rgb)} quase não aparece sobre o branco "
            f"(contraste {c:.1f}:1, mínimo {MIN_DESTAQUE_BRANCO:.0f}:1). "
            "Escolha um tom mais forte.")
    return hexa(rgb)


def validar_fundo(valor: str) -> str:
    rgb = ler(valor)
    lum = luminancia(rgb)
    if lum < MIN_FUNDO_LUMINANCIA:
        raise CorInvalida(
            f"A cor de fundo {hexa(rgb)} é escura demais: o texto da página "
            "precisa de um fundo claro. Escolha um tom próximo do branco.")
    return hexa(rgb)


VALIDADORES = {
    "cor_primaria": validar_primaria,
    "cor_destaque": validar_destaque,
    "cor_fundo": validar_fundo,
}


@dataclass(frozen=True)
class Tema:
    """Three validated colours and every shade the pages derive from them.

    Construct through `Tema.de(...)` so the checks always run; the dataclass
    itself trusts its fields.
    """
    primaria: str = PADRAO_PRIMARIA
    destaque: str = PADRAO_DESTAQUE
    fundo: str = PADRAO_FUNDO

    @classmethod
    def de(cls, primaria: str = "", destaque: str = "",
           fundo: str = "") -> "Tema":
        """Empty means the default. Invalid raises `CorInvalida`."""
        return cls(
            primaria=validar_primaria(primaria) if primaria else PADRAO_PRIMARIA,
            destaque=validar_destaque(destaque) if destaque else PADRAO_DESTAQUE,
            fundo=validar_fundo(fundo) if fundo else PADRAO_FUNDO,
        )

    @property
    def padrao(self) -> bool:
        return (self.primaria, self.destaque, self.fundo) == (
            PADRAO_PRIMARIA, PADRAO_DESTAQUE, PADRAO_FUNDO)

    def cores(self) -> dict[str, str]:
        """Every CSS custom property the portal and the poster use."""
        p, d, f = ler(self.primaria), ler(self.destaque), ler(self.fundo)
        # Secondary text sits on the white cards and on the fundo; the fundo
        # is the darker of the two, so reading there means reading on both.
        suave = _clarear_ate(p, f, 0.3, MIN_TEXTO)
        return {
            "--cor-primaria": hexa(p),
            "--cor-destaque": hexa(d),
            "--cor-fundo": hexa(f),
            "--cor-texto-suave": hexa(suave),
            "--cor-link": hexa(_escurecer_ate(d, _BRANCO, MIN_TEXTO)),
            "--cor-borda": hexa(misturar(d, _BRANCO, 0.6)),
            "--cor-borda-leve": hexa(misturar(d, _BRANCO, 0.8)),
            "--cor-info-fundo": hexa(misturar(d, _BRANCO, 0.92)),
        }

    def css(self) -> str:
        """`:root { ... }`, to go in front of the page's stylesheet.

        Every value is a `hexa()` of parsed integers, so nothing a company
        typed reaches the stylesheet as text.
        """
        corpo = " ".join(f"{k}: {v};" for k, v in self.cores().items())
        return f":root {{ {corpo} }}\n"


# The packaged placeholder logo (`admin/logo.svg`) is drawn in exactly these
# three colours, so a deployment with no logo of its own still wears its
# theme. A company's own logo file is served untouched.
_LOGO_CLARO_PADRAO = "#87a9f4"   # misturar(PADRAO_DESTAQUE, branco, 0.45)


def pintar_logo(svg: bytes, tema: Tema) -> bytes:
    """The placeholder SVG with the default colours swapped for `tema`'s.

    Every substitute is a `hexa()` of parsed integers, as in `css()`.
    """
    d = ler(tema.destaque)
    trocas = {
        PADRAO_PRIMARIA: hexa(ler(tema.primaria)),
        PADRAO_DESTAQUE: hexa(d),
        _LOGO_CLARO_PADRAO: hexa(misturar(d, _BRANCO, 0.45)),
    }
    texto = svg.decode("utf-8")
    padrao = re.compile("|".join(re.escape(k) for k in trocas), re.IGNORECASE)
    return padrao.sub(lambda m: trocas[m.group(0).lower()], texto).encode("utf-8")
