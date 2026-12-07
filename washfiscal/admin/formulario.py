"""The stylesheet every panel form is written against.

It lived inside `configuracao.py` until 2026-08-19, and `/credenciais` was
written against it without including it. Nothing failed: unknown classes are
not an error in CSS, so the page rendered with **every input, block and button
unstyled** and nobody noticed on a desktop, where a bare `<input>` is merely
plain. On a phone it is the difference between a form and a mess, and it was
also why the *"já guardada"* marker sat flush against its label and read as one
word: `.campo .opt`, which puts the space there, was among the missing rules.

So the shared half moved here, and importing it is now the only way to get it.
That is the point of the module — a second page written against these classes
either imports this or visibly has no styling at all, rather than silently
half-working. `tests/test_estilos.py` checks every page for classes it uses and
does not define.
"""
from __future__ import annotations

CSS = """
.campo{margin:1.1rem 0}
.campo label{display:block;color:var(--suave);font-size:.8rem;text-transform:uppercase;
letter-spacing:.05em;margin-bottom:.25rem}
.campo input,.campo select{width:100%;padding:.55rem .7rem;border-radius:.4rem;
border:1px solid var(--linha);background:var(--campo);color:var(--texto);font:inherit}
.campo.ruim input,.campo.ruim select{border-color:#d9534f}
.campo .ajuda{color:var(--suave);font-size:.82rem;margin:.3rem 0 0}
.campo .erro-campo{color:#a12121;font-size:.82rem;margin:.3rem 0 0}
/* Its own line, not a suffix. As an inline span with a left margin it read as
   part of the label on a narrow screen ("Senha VendPago  já guardada"), which
   is how it got reported as the single word "Senha VendPagodefinido" before
   this stylesheet was reaching the page at all. */
.campo .opt{display:block;text-transform:none;letter-spacing:0;
font-size:.75rem;color:#17663a;margin:.15rem 0 0}
.bloco{background:var(--cartao);border:1px solid var(--linha);border-radius:.6rem;
padding:1.2rem 1.4rem;margin:1rem 0}
.acoes{display:flex;gap:.6rem;flex-wrap:wrap;margin-top:1.2rem}
.acoes button{padding:.6rem 1.1rem;border:0;border-radius:.4rem;font:inherit;
font-weight:600;cursor:pointer}
button.prim{background:var(--texto);color:#fff}
button.sec{background:var(--neutro);color:var(--texto)}
.dupla{display:grid;gap:.8rem;grid-template-columns:repeat(auto-fit,minmax(14rem,1fr))}
/* `.bloco` was spending 2.8rem of a phone's width on side padding alone.
   Buttons go full width because a 44 px touch target that also spans the
   column is the one both hands find. The page-level spacing lives in the base
   stylesheet, which every page gets. */
@media (max-width: 34rem){
.bloco{padding:.9rem .8rem;border-radius:.5rem}
.acoes{flex-direction:column}
.acoes button{width:100%}
.campo{margin:.9rem 0}
}
"""
