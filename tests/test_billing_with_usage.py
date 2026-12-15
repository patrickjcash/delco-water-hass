"""Tests that recorded bills are skipped before their PDFs are downloaded."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from test_bill_pdf_urls import api_module


BILLING_DATA = {
    "billing": [
        {"billId": "old", "billDate": "2026-09-12"},
        {"billId": "new", "billDate": "2026-10-12"},
    ]
}

PARSED = {
    "old": {"service_from": "07/30/2026", "service_to": "08/29/2026"},
    "new": {"service_from": "08/29/2026", "service_to": "09/29/2026"},
}


class TestBillingWithUsage(unittest.TestCase):
    """Test get_billing_with_usage's reuse and skip options."""

    def setUp(self) -> None:
        self.api = api_module.DelCoWaterAPI("user@example.com", "password")
        self.api.access_token = "access-token"

    def _run(self, **kwargs):
        with (
            patch.object(self.api, "get_billing_history") as history,
            patch.object(
                self.api, "get_bill_pdf", side_effect=lambda bill_id, _: bill_id
            ) as get_pdf,
            patch.object(
                self.api, "parse_bill_pdf", side_effect=lambda pdf: PARSED[pdf]
            ),
        ):
            result = self.api.get_billing_with_usage(
                billing_data=BILLING_DATA, **kwargs
            )
        return result, history, get_pdf

    def test_reuses_billing_data_without_refetching(self) -> None:
        result, history, get_pdf = self._run()

        history.assert_not_called()
        self.assertEqual(get_pdf.call_count, 2)
        self.assertEqual([bill["bill_id"] for bill in result], ["old", "new"])

    def test_skipped_bills_are_not_downloaded(self) -> None:
        result, _, get_pdf = self._run(
            skip_bill=lambda bill: bill["billId"] == "old"
        )

        get_pdf.assert_called_once_with("new", "2026-10-12")
        self.assertEqual([bill["bill_id"] for bill in result], ["new"])

    def test_all_skipped_downloads_nothing(self) -> None:
        result, _, get_pdf = self._run(skip_bill=lambda bill: True)

        get_pdf.assert_not_called()
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
