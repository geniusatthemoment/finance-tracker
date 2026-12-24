"""Regression tests for Issue #8: conditional complexity in investments.results."""

import unittest
from datetime import date
from decimal import Decimal

from investments import results


D = Decimal
MATURITY = date(2026, 12, 31)


def trade(identity, quantity, amount, fee, nkd, settled):
    return {
        "id": identity,
        "quantity": quantity,
        "amount": amount,
        "fee": fee,
        "nkd": nkd,
        "date": settled,
        "settled": settled,
    }


def buy():
    return trade("1", "2", "1900", "6", "20", "2026-09-01")


def position(quantity="2", trades=None, complete=True, history_complete=True,
             asof=MATURITY, expected_quantity=2):
    if trades is None:
        trades = [buy()]
    return {
        "quantity": quantity,
        "trades": {item["id"]: item for item in trades},
        "complete": complete,
        "history_complete": history_complete,
        "asof": asof,
        "expected_quantity": D(expected_quantity),
    }


def market(price=98, face=1000, accrued=10, currency="RUB"):
    return {
        "price": price,
        "security": {
            "FACEVALUE": face,
            "ACCRUEDINT": accrued,
            "FACEUNIT": currency,
            "MATDATE": MATURITY.isoformat(),
        },
        "description": {},
        "amortizations": [
            {"amortdate": MATURITY.isoformat(), "value": 1000, "faceunit": "RUB"}
        ],
    }


def payment(kind, amount, when=MATURITY):
    return {"kind": kind, "amount": amount, "date": when.isoformat()}


class ResultsRefactoringTest(unittest.TestCase):
    def test_basis_nonzero_position_with_complete_market_data(self):
        actual = results(position(), market(), [])

        self.assertEqual(actual["value"], D("1980"))
        self.assertEqual(actual["cost"], D("1906"))
        self.assertEqual(actual["total"], D("74"))
        self.assertTrue(actual["complete"])

    def test_basis_each_required_market_value_missing(self):
        for field in ("price", "face", "accrued"):
            with self.subTest(field=field):
                actual = results(position(), market(**{field: None}), [])

                self.assertIsNone(actual["value"])
                self.assertIsNone(actual["total"])
                self.assertIsNone(actual["unrealized"])
                self.assertEqual(actual["cost"], D("1906"))

    def test_equivalence_classes_of_market_currency(self):
        for currency, expected in (("RUB", D("1980")), ("SUR", D("1980")),
                                   ("USD", None), ("EUR", None)):
            with self.subTest(currency=currency):
                actual = results(position(), market(currency=currency), [])

                self.assertEqual(actual["value"], expected)
                self.assertEqual(actual["total"], D("74") if expected is not None else None)

    def test_data_flow_fifo_partial_sale_crosses_two_purchase_lots(self):
        second_buy = trade("2", "2", "2000", "4", "20", "2026-09-02")
        sale = trade("3", "-3", "3150", "4", "30", "2026-09-03")
        bond = position(quantity="1", trades=[sale, second_buy, buy()])

        actual = results(bond, market(), [])

        self.assertEqual(actual["cost"], D("1002"))
        self.assertEqual(actual["realized"], D("238"))
        self.assertEqual(actual["unrealized"], D("-12"))
        self.assertEqual(actual["fees"], D("14"))
        self.assertEqual(actual["net_trades"], D("-764"))
        self.assertEqual(actual["total"], D("226"))

    def test_error_guessing_coupon_and_accrued_interest_not_counted_twice(self):
        actual = results(position(), market(), [payment("coupon", "60")])

        self.assertEqual(actual["coupons"], D("60"))
        self.assertEqual(actual["price_result"], D("80"))
        self.assertEqual(actual["accrued_result"], D("0"))
        self.assertEqual(actual["fees"], D("6"))
        self.assertEqual(actual["total"], D("134"))
        self.assertEqual(actual["total"], actual["price_result"] + actual["accrued_result"]
                         + actual["coupons"] - actual["fees"])

    def test_boundary_report_date_before_on_and_after_maturity(self):
        cash = [payment("principal", "2000")]
        for asof, expected_complete in ((date(2026, 12, 30), False),
                                        (MATURITY, True), (date(2027, 1, 1), True)):
            with self.subTest(asof=asof):
                bond = position(quantity="0", complete=False, asof=asof)
                actual = results(bond, market(price=None), cash)

                self.assertEqual(actual["complete"], expected_complete)
                self.assertEqual(actual["total"], D("94") if expected_complete else None)

    def test_boundary_redemption_one_kopeck_below_exact_and_above(self):
        for amount, expected_complete in (("1999.99", False), ("2000.00", True),
                                          ("2000.01", False)):
            with self.subTest(amount=amount):
                bond = position(quantity="0", complete=False)
                actual = results(bond, market(price=None), [payment("principal", amount)])

                self.assertEqual(actual["complete"], expected_complete)
                self.assertEqual(actual["principal"], D(amount))
                self.assertEqual(actual["total"], D("94") if expected_complete else None)

    def test_compound_boundaries_zero_quantity_and_unavailable_market_data(self):
        one_bond = trade("1", "1", "950", "3", "10", "2026-09-01")
        empty = position(quantity="0", trades=[], expected_quantity=0)
        held = position(quantity="1", trades=[one_bond], expected_quantity=1)
        cases = (
            (empty, None, None, None, D("0"), D("0")),
            (held, None, None, None, None, None),
            (held, 0, 1000, 0, D("0"), D("-953")),
        )
        for bond, price, face, accrued, expected_value, expected_total in cases:
            with self.subTest(quantity=bond["quantity"], price=price):
                actual = results(bond, market(price=price, face=face, accrued=accrued), [])

                self.assertEqual(actual["value"], expected_value)
                self.assertEqual(actual["total"], expected_total)

    def test_bad_data_incomplete_history_cannot_be_reconciled_by_payment(self):
        bond = position(quantity="0", complete=False, history_complete=False)
        actual = results(bond, market(price=None), [payment("principal", "2000"),
                                                     payment("coupon", "60")])

        self.assertFalse(actual["complete"])
        self.assertIsNone(actual["total"])
        self.assertIsNone(actual["cost"])
        self.assertEqual(actual["principal"], D("2000"))
        self.assertEqual(actual["coupons"], D("60"))

    def test_good_data_minimum_normal_configuration_empty_position(self):
        actual = results(position(quantity="0", trades=[], expected_quantity=0), market(), [])

        self.assertTrue(actual["complete"])
        for field in ("value", "cost", "total", "realized", "unrealized", "coupons",
                      "principal", "fees", "net_trades", "price_result", "accrued_result"):
            with self.subTest(field=field):
                self.assertEqual(actual[field], D("0"))


if __name__ == "__main__":
    unittest.main()
