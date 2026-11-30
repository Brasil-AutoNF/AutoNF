"""AutoNF: the self-installed Windows edition of WashFiscal.

A shell around the `washfiscal` package, never a fork of it (docs/spec.md §3).
Everything that declares tax (ingest, emission, the ledger, the DPS sequence,
every CONTRACT §4 invariant) lives in the pinned `washfiscal` wheel. This
package only installs it, configures it, supervises it and shows it.
"""

__version__ = "0.1.2"
