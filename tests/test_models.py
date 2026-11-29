"""Tests for vendpago_fetch.models.normalize() and the Transaction model."""
import unittest

from washfiscal.ingest.models import Transaction, normalize

TZ = "America/Sao_Paulo"

# Trimmed real records (see samples/) plus synthetic edge cases.
VENDTEF_REC = {
    "tid": 3,
    "nserial": "PB0921A675037",
    "mac_address": "b9:11:6e:42:b8:1d",
    "cod_produto": "1 - LAVAR - 1",
    "preco": 1790,          # VendTEF: amount lives in `preco`
    "produto": "Lavagem",
    "data": "07/07/2026",
    "hora": "10:30:06",
    "idTransacao": 13607,
    "nsu": "",
    "autorizacao": "A28868uj4uhTGHp3UEzX9Y9Lg4T",
    "numero_logico": "000",
    "rede": "Stone",
    "bandeira": "Pix",
    "tipo_cartao": "Pix",
    "usuario": "Joao Pereira",
    "cliente": "Estoque - LAVANDERIA X - CENTRO",
}

PAYBLU_REC = {
    "tid": 552,
    "mac_address": "0c:8b:95:e8:11:5e",
    "nserial": "655001438",
    "produto": "1 Pulso(s)",
    "cod_produto": "1 Pulso(s)",
    "preco": 1790,
    "valor_pago": 1690,     # PayBlu: amount lives in `valor_pago` -> wins over preco
    "desconto": 100,
    "data": "07/07/2026",
    "hora": "12:02:50",
    "idTransacao": 552,
    "bandeira": "Private Label",
    "rede": "Private Label",
    "usuario": "Antonio Carlos Brito",
    "cliente": "Estoque - LAVANDERIA X - CENTRO",
}


class NormalizeTests(unittest.TestCase):
    def test_vendtef_amount_from_preco(self):
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        assert txn is not None
        self.assertEqual(txn.amount_cents, 1790)
        self.assertEqual(txn.amount_brl, 17.90)
        self.assertEqual(txn.product, "Lavagem")
        self.assertEqual(txn.selection, "1 - LAVAR - 1")
        self.assertEqual(txn.payment_brand, "Pix")

    def test_payblu_valor_pago_wins_over_preco(self):
        txn = normalize("payblu", PAYBLU_REC, TZ)
        assert txn is not None
        self.assertEqual(txn.amount_cents, 1690)      # valor_pago, not preco (1790)
        self.assertEqual(txn.amount_brl, 16.90)
        self.assertEqual(txn.discount_cents, 100)

    def test_valor_pago_empty_falls_back_to_preco(self):
        rec = dict(VENDTEF_REC, valor_pago="")        # empty string must be ignored
        txn = normalize("vendtef", rec, TZ)
        assert txn is not None
        self.assertEqual(txn.amount_cents, 1790)

    def test_valor_pago_none_falls_back_to_preco(self):
        rec = dict(VENDTEF_REC, valor_pago=None)
        txn = normalize("vendtef", rec, TZ)
        assert txn is not None
        self.assertEqual(txn.amount_cents, 1790)

    def test_missing_amount_defaults_zero(self):
        rec = {k: v for k, v in VENDTEF_REC.items() if k != "preco"}
        txn = normalize("vendtef", rec, TZ)
        assert txn is not None
        self.assertEqual(txn.amount_cents, 0)
        self.assertEqual(txn.amount_brl, 0.0)

    def test_missing_id_returns_none(self):
        rec = {k: v for k, v in VENDTEF_REC.items() if k != "idTransacao"}
        self.assertIsNone(normalize("vendtef", rec, TZ))

    def test_empty_id_returns_none(self):
        self.assertIsNone(normalize("vendtef", dict(VENDTEF_REC, idTransacao=""), TZ))

    def test_string_id_is_coerced(self):
        txn = normalize("vendtef", dict(VENDTEF_REC, idTransacao="13607"), TZ)
        assert txn is not None
        self.assertEqual(txn.id_transacao, 13607)

    def test_non_numeric_id_returns_none(self):
        self.assertIsNone(normalize("vendtef", dict(VENDTEF_REC, idTransacao="abc"), TZ))

    def test_timestamp_parsed_with_sao_paulo_offset(self):
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        assert txn is not None
        # Brazil has no DST -> fixed -03:00.
        self.assertEqual(txn.paid_at, "2026-07-07T10:30:06-03:00")

    def test_timestamp_without_seconds(self):
        txn = normalize("vendtef", dict(VENDTEF_REC, hora="10:30"), TZ)
        assert txn is not None
        self.assertEqual(txn.paid_at, "2026-07-07T10:30:00-03:00")

    def test_missing_time_defaults_midnight(self):
        txn = normalize("vendtef", dict(VENDTEF_REC, hora=""), TZ)
        assert txn is not None
        self.assertEqual(txn.paid_at, "2026-07-07T00:00:00-03:00")

    def test_unparseable_date_yields_none_paid_at_but_keeps_raw(self):
        txn = normalize("vendtef", dict(VENDTEF_REC, data="nonsense"), TZ)
        assert txn is not None
        self.assertIsNone(txn.paid_at)
        self.assertEqual(txn.date_raw, "nonsense")

    def test_bad_discount_defaults_zero(self):
        txn = normalize("payblu", dict(PAYBLU_REC, desconto="oops"), TZ)
        assert txn is not None
        self.assertEqual(txn.discount_cents, 0)

    def test_empty_string_fields_become_none(self):
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        assert txn is not None
        self.assertIsNone(txn.nsu)          # nsu was "" in the record

    def test_dedup_key_namespaced_by_system(self):
        v = normalize("vendtef", dict(VENDTEF_REC, idTransacao=1), TZ)
        p = normalize("payblu", dict(PAYBLU_REC, idTransacao=1), TZ)
        assert v is not None and p is not None
        # Same numeric id in different systems must NOT collide.
        self.assertEqual(v.dedup_key, "vendtef:1")
        self.assertEqual(p.dedup_key, "payblu:1")
        self.assertNotEqual(v.dedup_key, p.dedup_key)

    def test_to_event_omits_raw_and_adds_dedup_key(self):
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        assert txn is not None
        event = txn.to_event()
        self.assertNotIn("raw", event)
        self.assertEqual(event["dedup_key"], "vendtef:13607")
        self.assertEqual(event["amount_brl"], 17.90)

    def test_raw_is_preserved_on_model(self):
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        assert txn is not None
        self.assertEqual(txn.raw["autorizacao"], "A28868uj4uhTGHp3UEzX9Y9Lg4T")

    def test_returns_transaction_instance(self):
        self.assertIsInstance(normalize("vendtef", VENDTEF_REC, TZ), Transaction)


if __name__ == "__main__":
    unittest.main()


# A wallet sale exactly as the live feed serves it (Marcos Teixeira, 15/08/2026,
# fetched from the box 2026-08-16). Note what is null: idTransacao, bandeira,
# rede, nsu, autorizacao — there is no card transaction behind it at all.
CARTEIRA_REC = {
    "tid": 4,
    "nome": "totem smart",
    "usuario": "Marcos Teixeira - Nº Cartão: 19990397007 - Matrícula: ",
    "cliente": "Estoque - LAVANDERIA X - CENTRO",
    "nserial": "PB09247179435",
    "cod_produto": "1 - LAVAR - 1",
    "preco": 1790,
    "produto": "Lavagem",
    "data": "15/08/2026",
    "hora": "16:28:49",
    "vid": 15059,
    "user_pl": 762,
    "idTransacao": None,
    "bandeira": None,
    "rede": None,
    "nsu": None,
    "autorizacao": None,
}


class CarteiraTests(unittest.TestCase):
    """Wallet sales: no TEF transaction, so no idTransacao. These were dropped
    in silence until 2026-08-16 — 7 rows in 7 days, R$125,30."""

    def test_a_wallet_sale_is_no_longer_dropped(self):
        txn = normalize("vendtef", CARTEIRA_REC, TZ)
        assert txn is not None, "the wallet sale was discarded again"
        self.assertEqual(txn.amount_cents, 1790)
        self.assertEqual(txn.wallet_user_id, "762")
        self.assertEqual(txn.paid_at[:19], "2026-08-15T16:28:49")

    def test_it_is_stamped_private_label_or_it_would_be_invoiced_twice(self):
        """The must-NOT case, and the reason this row cannot be ingested as it
        arrives. Every guard keeping wallet washes out of emission is written
        `payment_brand IS NOT 'Private Label'`, and SQLite passes NULL through
        that test — so an unstamped row would be handed to the emitter and
        declare money already invoiced at recharge time (§2, §4.6b)."""
        txn = normalize("vendtef", CARTEIRA_REC, TZ)
        self.assertEqual(txn.payment_brand, "Private Label")
        self.assertEqual(txn.payment_network, "Private Label")

    def test_the_dedup_key_cannot_collide_with_a_tef_id(self):
        """`vid` and `idTransacao` are different series, so the same integer can
        be both. Namespacing keeps them apart; reusing the bare id would merge
        two unrelated sales into one row."""
        carteira = normalize("vendtef", CARTEIRA_REC, TZ)
        cartao = normalize("vendtef", dict(VENDTEF_REC, idTransacao=15059), TZ)
        self.assertEqual(carteira.dedup_key, "vendtef:pl:15059")
        self.assertEqual(cartao.dedup_key, "vendtef:15059")
        self.assertNotEqual(carteira.dedup_key, cartao.dedup_key)

    def test_an_ordinary_card_sale_keeps_its_key_byte_for_byte(self):
        """Existing keys must not move: CONTRACT §8.5 forbids rewriting a dedup
        key format, and every row already in the box carries the old shape."""
        txn = normalize("vendtef", VENDTEF_REC, TZ)
        self.assertEqual(txn.dedup_key, "vendtef:13607")
        self.assertIsNone(txn.wallet_sale_id)

    def test_a_row_with_neither_id_nor_wallet_is_still_refused(self):
        """Unidentifiable stays unidentifiable — but now says so in the log
        instead of vanishing."""
        órfão = dict(CARTEIRA_REC, vid=None, user_pl=None)
        self.assertIsNone(normalize("vendtef", órfão, TZ))
