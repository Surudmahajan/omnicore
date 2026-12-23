"""
OmniCore — Economics & Macro Public Connectors
Real, zero-API-key economic & fiscal datasets from World Bank & US Treasury Fiscal Data.
"""
import logging
from typing import Optional

from connectors import BaseConnector

logger = logging.getLogger("omnicore.connectors.economics")


class USTreasuryRatesConnector(BaseConnector):
    """Official US Treasury Reporting Rates of Exchange (Fiscal Data API)."""

    name = "treasury-rates"
    BASE_URL = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
        "v1/accounting/od/rates_of_exchange"
    )

    def download(self) -> list[dict]:
        logger.info("Downloading US Treasury exchange rates")
        resp = self._get(
            self.BASE_URL,
            params={"page[size]": 500, "sort": "-record_date"},
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("country_currency_desc") and r.get("exchange_rate")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            try:
                rate = float(rec.get("exchange_rate"))
            except (TypeError, ValueError):
                continue
            normalised.append(
                {
                    "record_date": rec.get("record_date") or "",
                    "country": rec.get("country") or "",
                    "currency": rec.get("currency") or "",
                    "country_currency_desc": rec.get("country_currency_desc") or "",
                    "exchange_rate": rate,
                    "effective_date": rec.get("effective_date") or "",
                }
            )
        return normalised
