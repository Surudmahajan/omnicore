import logging
from datetime import datetime, timezone
from typing import Optional

from connectors import BaseConnector

logger = logging.getLogger("omnicore.connectors.healthcare")


class WHOConnector(BaseConnector):
    name = "who"
    BASE_URL = "https://ghoapi.azureedge.net/api"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.indicator_code = self.config.get("indicator_code", "WHOSIS_000001")

    def download(self) -> list[dict]:
        url = f"{self.BASE_URL}/{self.indicator_code}"
        logger.info("Downloading WHO data from %s", url)
        resp = self._get(url)
        resp.raise_for_status()
        return resp.json().get("value", [])[:2000]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if "SpatialDim" in r and "NumericValue" in r]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "country_code": rec.get("SpatialDim"),
                "year": rec.get("TimeDim"),
                "indicator": rec.get("IndicatorCode"),
                "value": rec.get("NumericValue"),
                "gender": rec.get("Dim1", "TOTAL"),
                "last_updated": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            for rec in records
        ]


class WorldBankHealthConnector(BaseConnector):
    name = "worldbank-health"
    BASE_URL = "https://api.worldbank.org/v2/country/all/indicator"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.indicator_code = self.config.get("indicator_code", "SP.POP.TOTL")

    def download(self) -> list[dict]:
        url = f"{self.BASE_URL}/{self.indicator_code}?format=json&per_page=2000"
        logger.info("Downloading World Bank health data from %s", url)
        resp = self._get(url)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
            return data[1]
        return []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if "country" in r and r.get("value") is not None]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "country_iso3": rec.get("countryiso3code"),
                "country_name": (rec.get("country") or {}).get("value"),
                "year": rec.get("date"),
                "indicator": (rec.get("indicator") or {}).get("value"),
                "value": rec.get("value"),
            }
            for rec in records
        ]


class DiseaseShConnector(BaseConnector):
    name = "disease-sh"
    BASE_URL = "https://disease.sh/v3/covid-19/countries"

    def download(self) -> list[dict]:
        logger.info("Downloading COVID-19 stats from disease.sh")
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if "country" in r and "cases" in r]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            info = rec.get("countryInfo") or {}
            updated = rec.get("updated")
            ts = (
                datetime.fromtimestamp(updated / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                if updated
                else None
            )
            normalised.append(
                {
                    "country": rec.get("country"),
                    "iso2": info.get("iso2"),
                    "iso3": info.get("iso3"),
                    "population": rec.get("population"),
                    "total_cases": rec.get("cases"),
                    "total_deaths": rec.get("deaths"),
                    "total_recovered": rec.get("recovered"),
                    "active_cases": rec.get("active"),
                    "cases_per_million": rec.get("casesPerOneMillion"),
                    "deaths_per_million": rec.get("deathsPerOneMillion"),
                    "last_updated": ts,
                }
            )
        return normalised


class HFMedicalDatasetConnector(BaseConnector):
    name = "hf-medical"
    BASE_URL = "https://datasets-server.huggingface.co/rows"

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.dataset_id = self.config.get("dataset_id", "keivalya/MedQuad-MedicalQnADataset")

    def download(self) -> list[dict]:
        from urllib.parse import quote_plus

        safe_id = quote_plus(self.dataset_id)
        url = f"{self.BASE_URL}?dataset={safe_id}&config=default&split=train&offset=0&length=100"
        logger.info("Downloading Medical QA from HuggingFace Datasets Server")
        resp = self._get(url)
        resp.raise_for_status()
        return resp.json().get("rows", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if "row" in r and isinstance(r["row"], dict)]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for idx, rec in enumerate(records, 1):
            row_data = rec.get("row", {})
            norm = {k.lower(): v for k, v in row_data.items()}
            norm.setdefault("id", idx)
            norm["dataset_source"] = self.dataset_id
            normalised.append(norm)
        return normalised


class HospitalConnector(BaseConnector):
    """Official US CMS Hospital General Information dataset (replaces placeholder mock)."""

    name = "hospitals"
    CMS_URL = "https://data.cms.gov/provider-data/api/1/datastore/query/xubh-q36u/0"

    def download(self) -> list[dict]:
        url = self.config.get("primary_url") or self.CMS_URL
        logger.info("Downloading hospital directory from %s", url)
        resp = self._get(url, params={"limit": 500, "offset": 0})
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [
            r for r in records
            if isinstance(r, dict) and (r.get("facility_name") or r.get("name"))
        ]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            normalised.append(
                {
                    "facility_id": str(rec.get("facility_id") or rec.get("provider_id") or ""),
                    "name": rec.get("facility_name") or rec.get("name") or "",
                    "address": rec.get("address") or "",
                    "city": rec.get("citytown") or rec.get("city") or "",
                    "state": rec.get("state") or "",
                    "zip_code": str(rec.get("zip_code") or ""),
                    "county": rec.get("countyparish") or "",
                    "hospital_type": rec.get("hospital_type") or "",
                    "ownership": rec.get("hospital_ownership") or "",
                    "emergency_services": str(rec.get("emergency_services") or ""),
                    "overall_rating": rec.get("hospital_overall_rating"),
                }
            )
        return normalised


class OurWorldInDataConnector(BaseConnector):
    name = "owid"
    BASE_URL = "https://raw.githubusercontent.com/owid/covid-19-data/master/public/data/latest/owid-covid-latest.json"

    def download(self) -> list[dict]:
        logger.info("Downloading epidemiological data from OWID")
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        data = resp.json()
        return list(data.values()) if isinstance(data, dict) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and "location" in r and r.get("continent")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "location": rec.get("location"),
                "continent": rec.get("continent"),
                "total_cases": rec.get("total_cases"),
                "new_cases": rec.get("new_cases"),
                "total_deaths": rec.get("total_deaths"),
                "new_deaths": rec.get("new_deaths"),
                "total_vaccinations": rec.get("total_vaccinations"),
                "people_vaccinated": rec.get("people_vaccinated"),
                "population": rec.get("population"),
                "last_updated_date": rec.get("last_updated_date"),
            }
            for rec in records
        ]
