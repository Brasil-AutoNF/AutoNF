"""WashFiscal — automated NFS-e issuance for laundromat sales.

Merges transaction ingestion (VendPago portals), fiscal emission (SEFIN
Nacional NFS-e).
"""

# Date of the last change AutoNF must be able to tell apart (its wheel is
# vendored by version AND hash; the box never reads this).
__version__ = "2026.11.30.1"
