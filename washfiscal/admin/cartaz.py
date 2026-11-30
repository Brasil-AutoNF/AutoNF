"""The QR poster a laundromat prints and glues to its wall.

This is the physical entry point to the whole client-facing side: a customer
who wants their nota points a camera at it. Which makes the URL it encodes the
most expensive string in the system to get wrong — it is laminated, mounted,
and discovered to be wrong by customers who conclude the invoicing does not
work. Everything here follows from that:

- **The URL comes from configuration, never from the request.** A `Host`
  header is caller-controlled, so building the QR from it would let anyone mint
  a poster pointing somewhere else and hand it to an operator to print.
- **But the page verifies itself against the request anyway.** Serving this
  from the portal's own hostname means loading it proves that hostname
  resolves, routes and reaches this container. When the two disagree the page
  says so loudly instead of rendering a clean poster — the last cheap moment
  to catch a provisioning mistake is while someone is looking at the thing they
  are about to print.
- **No third-party assets.** §4.7 keeps visitor IPs away from other people's
  servers, and the poster page is served from the public portal like any other.
  The logo and font come from the portal's own `/logo` and `/font`; the QR is
  an inline SVG generated here. (The hand-made posters in `docs/` pull Sora
  from Google Fonts — do not copy that part.)
- **SVG, not a bitmap.** The `docs/` posters carry a fixed-size base64 PNG,
  which is why enlarging one to A4 softens the code. Vector prints crisp at any
  size, and costs less bytes than the PNG it replaces.

It renders HTML and stops there. Producing a PDF server-side would mean a
headless browser in an image we fit ten to fifteen of onto one VPS, to make a
document the operator prints once — the browser's own print dialog already
does it, and the `@page` rules below are what make that work.
"""
from __future__ import annotations

import html

import segno

from ..config import Branding

# Paper sizes in mm, with the scale their type is set at. A6 is A5 folded in
# half, so its linear scale is 1/sqrt(2) — every measurement below is written
# once, in A5 mm, and multiplied.
FORMATOS: dict[str, tuple[float, float, float]] = {
    "a5": (148.0, 210.0, 1.0),
    "a6": (105.0, 148.0, 0.7071),
}
FORMATO_PADRAO = "a5"

# Quiet zone in modules. Four is the spec's minimum; below it, readers start
# failing against a busy background, and a poster is nothing but background.
BORDER = 4


def qr_svg(url: str) -> str:
    """An inline SVG QR for `url`, sized entirely by CSS.

    `omitsize` leaves a viewBox and no width/height, so the same markup prints
    at A5 or A6 without regenerating it. The error-correction level is a floor,
    not a target: segno raises it for free whenever a stronger level fits in
    the same symbol version, which for a URL this short it does.
    """
    return segno.make(url, error="m").svg_inline(
        scale=1, border=BORDER, omitsize=True)


def _aviso(configurado: str, visto: str) -> str:
    """Shown when the page was opened at a hostname that is not the one the QR
    encodes. Almost always a half-finished provisioning: DNS or the Traefik
    rule points here, but WASHFISCAL_PORTAL_URL was never set to match."""
    return f"""<div class="aviso">
<strong>Não imprima este cartaz ainda.</strong>
<p>Esta página foi aberta em <code>{html.escape(visto)}</code>, mas o código QR
aponta para <code>{html.escape(configurado)}</code>. Um dos dois está errado —
corrija <code>WASHFISCAL_PORTAL_URL</code> ou o endereço usado para abrir esta
página, e recarregue.</p></div>"""


def _aviso_ambiente() -> str:
    """Shown, on screen only, while the deployment is not in produção.

    Deliberately not the hostname banner's twin. That one means the poster is
    *wrong* and must not be printed, so it prints too. This one means the
    poster is *right* — the QR, the hostname and the portal are the same
    before and after the cutover, so a sheet printed today keeps working — and
    only the notas behind it are not yet real. Printing it would put a warning
    that ages out on a wall the operator does not revisit.
    """
    return """<div class="aviso aviso-amb">
<strong>Esta instalação está em ambiente de teste.</strong>
<p>O cartaz em si está correto: o endereço e o código QR não mudam na virada
para produção, então esta folha continua valendo depois. Mas enquanto o teste
durar <b>nenhuma nota é emitida</b>, e o cliente que ler o código não vai
encontrar nada no portal. Espere a virada para produção antes de pendurar
esta folha na parede.</p>
<p>Este aviso não sai na impressão.</p></div>"""


def _nao_configurado() -> str:
    return """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<title>Cartaz — falta configurar</title>
<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:3rem auto;
padding:0 1rem;line-height:1.5;color:#1f2937}code{background:#eef4f8;
padding:.1rem .3rem;border-radius:.2rem}</style></head><body>
<h1>Cartaz indisponível</h1>
<p>Este cartaz leva o cliente ao portal de notas desta lavanderia, e o endereço
do portal ainda não foi configurado nesta instalação.</p>
<p>Defina <code>WASHFISCAL_PORTAL_URL</code> no <code>.env</code> — por exemplo
<code>nfse.sualavanderia.com.br</code> — e recarregue.</p>
<p>Um cartaz é impresso e colado na parede. Preferimos não gerar nenhum a
gerar um que aponte para o lugar errado.</p>
</body></html>"""


def render(branding: Branding, formato: str = FORMATO_PADRAO,
           host_visto: str = "", *, ambiente: str) -> str:
    """The poster, or an explanation of why there isn't one.

    `ambiente` is keyword-only and required, on §4.7's precedent for the
    portal's `_page`: a default would have to be produção, and would silently
    unlabel every future call site.
    """
    url = branding.cartaz_url
    if not url:
        return _nao_configurado()

    largura, altura, s = FORMATOS.get(formato.lower(),
                                      FORMATOS[FORMATO_PADRAO])

    # The Host header carries a port when a browser is talking to a non-default
    # one (the ssh -L case); the configured value never does.
    visto = host_visto.split(":")[0].strip().lower()
    aviso = ""
    if visto and visto != branding.cartaz_host.split("/")[0].lower():
        aviso = _aviso(branding.cartaz_host, visto)
    # Keyed on *not* produção, never on == "homologacao" (§4.7): a third
    # ambiente warns rather than falling through to "this poster is live".
    if ambiente != "producao":
        aviso += _aviso_ambiente()

    def mm(v: float) -> str:
        return f"{v * s:.2f}mm"

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<title>Cartaz — Nota Fiscal</title>
<style>
  {branding.tema.css()}
  @font-face {{ font-family: Sora; src: url('/font') format('woff2');
                font-weight: 400 800; font-display: swap; }}
  @page {{ size: {formato.upper()} portrait; margin: 0; }}
  * {{ box-sizing: border-box; margin: 0; }}
  html, body {{ width: {largura}mm; height: {altura}mm; }}
  body {{ font-family: Sora, system-ui, sans-serif; color: var(--cor-primaria);
         background: #fff; display: flex; flex-direction: column;
         align-items: center; padding: {mm(6)} {mm(10)}; text-align: center;
         justify-content: center; }}
  img.logo {{ width: {mm(70)}; margin-bottom: {mm(3.5)}; }}
  .rule {{ width: {mm(40)}; height: {mm(1.3)}; background: var(--cor-destaque);
          border-radius: {mm(0.7)}; }}
  h1 {{ font-size: {mm(10.5)}; line-height: 1.12; font-weight: 800;
       margin: {mm(4.5)} 0 {mm(2.5)}; letter-spacing: -0.3mm; }}
  .sub {{ font-size: {mm(4.8)}; color: var(--cor-texto-suave); margin-bottom: {mm(4.5)}; }}
  .qrbox {{ border: {mm(1.6)} solid var(--cor-primaria); border-radius: {mm(4.5)};
           padding: {mm(4.5)}; margin-bottom: {mm(3.5)}; }}
  .qrbox svg {{ width: {mm(72)}; height: {mm(72)}; display: block; }}
  .url {{ font-size: {mm(5)}; font-weight: 600; color: var(--cor-link);
         margin-bottom: {mm(5)}; overflow-wrap: anywhere; }}
  .obs {{ font-size: {mm(4.5)}; background: var(--cor-fundo);
         border: {mm(0.5)} solid var(--cor-borda); border-radius: {mm(2.8)};
         padding: {mm(3.5)} {mm(5.5)}; max-width: {mm(124)}; }}
  .obs strong {{ font-weight: 800; }}
  .prazo {{ margin-top: {mm(3)}; border-left: {mm(1.4)} solid var(--cor-destaque); }}
  /* The warning prints. Hiding it on paper was the first instinct and the
     wrong one: it would turn "operator ignores a red box" into "operator holds
     a clean poster with the wrong QR on it", which is the silent failure this
     whole page exists to prevent. A ruined print costs a sheet of paper. */
  .aviso {{ background: #fff4f4; border: 1mm solid #c0392b; color: #7b241c;
           border-radius: 2mm; padding: 4mm; margin-bottom: 4mm;
           text-align: left; font-size: 4mm; max-width: {mm(124)}; }}
  .aviso code {{ overflow-wrap: anywhere; }}
  /* ...and this one does not, which is the whole difference between them:
     the sheet it sits on is correct and outlives the test. See
     `_aviso_ambiente`. */
  .aviso-amb {{ background: #fff8e8; border-color: #b7791f; color: #6b4c14; }}
  @media print {{ .aviso-amb {{ display: none; }} }}
</style></head><body>
  {aviso}
  <img class="logo" src="/logo" alt="{html.escape(branding.nome)}">
  <div class="rule"></div>
  <h1>Precisa da Nota Fiscal?</h1>
  <div class="sub">Aponte a câmera do celular para o código</div>
  <div class="qrbox">{qr_svg(url)}</div>
  <div class="url">{html.escape(branding.cartaz_host)}</div>
  <div class="obs"><strong>Obs.:</strong> É necessário ter cadastro na
   maquininha</div>
  <div class="obs prazo">Notas fiscais disponíveis em
   <strong>poucos minutos</strong> — em casos raros, até a manhã do dia
   seguinte</div>
</body></html>"""
