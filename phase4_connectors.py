"""
OmniCore — Update 4 Phase 2 Scale-Up Connectors (55 Verified Public Sources)
Brings OmniCore from 45 to 100 real-source datasets across 11 domains,
with Parquet-safe primitive normalization and zero-key public endpoints.
"""
import csv
import io
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Optional

from connectors import BaseConnector


# ── Shared Configurable Base Families ────────────────────────────────────────

class _GitHubRepoSearchBase(BaseConnector):
    query: str = "stars:>5000"
    sort: str = "stars"
    per_page: int = 40

    def _headers(self) -> dict:
        hdrs = {"Accept": "application/vnd.github+json"}
        tok = os.getenv("GITHUB_TOKEN")
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        return hdrs

    def download(self) -> list[dict]:
        resp = self._get(
            "https://api.github.com/search/repositories",
            params={"q": self.query, "sort": self.sort, "order": "desc", "per_page": self.per_page},
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json().get("items", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("full_name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": int(r.get("id") or 0),
                "full_name": str(r.get("full_name") or ""),
                "description": str(r.get("description") or "")[:240],
                "language": str(r.get("language") or "Unknown"),
                "stars": int(r.get("stargazers_count") or 0),
                "forks": int(r.get("forks_count") or 0),
                "open_issues": int(r.get("open_issues_count") or 0),
                "url": str(r.get("html_url") or ""),
                "updated_at": str(r.get("updated_at") or ""),
            }
            for r in records
        ]


class GitHubSecurityToolsConnector(_GitHubRepoSearchBase):
    name = "gh-security-repos"
    query = "topic:cybersecurity stars:>1000"


class GitHubLlmReposConnector(_GitHubRepoSearchBase):
    name = "gh-llm-repos"
    query = "topic:llm stars:>2000"


class GitHubIoTReposConnector(_GitHubRepoSearchBase):
    name = "gh-iot-repos"
    query = "topic:esp32 stars:>500"


class GitHubRoboticsReposConnector(_GitHubRepoSearchBase):
    name = "gh-robotics-repos"
    query = "topic:robotics stars:>500"


class _GitHubAdvisoryBase(BaseConnector):
    ecosystem: Optional[str] = None

    def _headers(self) -> dict:
        hdrs = {"Accept": "application/vnd.github+json"}
        tok = os.getenv("GITHUB_TOKEN")
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        return hdrs

    def download(self) -> list[dict]:
        params: dict = {"per_page": 50}
        if self.ecosystem:
            params["ecosystem"] = self.ecosystem
        resp = self._get("https://api.github.com/advisories", params=params, headers=self._headers())
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("ghsa_id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            vulns = r.get("vulnerabilities") or []
            pkg = (vulns[0].get("package") or {}) if vulns and isinstance(vulns[0], dict) else {}
            out.append({
                "ghsa_id": str(r.get("ghsa_id") or ""),
                "cve_id": str(r.get("cve_id") or ""),
                "severity": str(r.get("severity") or "unknown"),
                "ecosystem": str(pkg.get("ecosystem") or self.ecosystem or "general"),
                "package_name": str(pkg.get("name") or ""),
                "summary": str(r.get("summary") or "")[:240],
                "published_at": str(r.get("published_at") or ""),
                "url": str(r.get("html_url") or ""),
            })
        return out


class GitHubAdvisoriesConnector(_GitHubAdvisoryBase):
    name = "gh-advisories"
    ecosystem = None


class GitHubNpmAdvisoriesConnector(_GitHubAdvisoryBase):
    name = "gh-advisories-npm"
    ecosystem = "npm"


class GitHubPipAdvisoriesConnector(_GitHubAdvisoryBase):
    name = "gh-advisories-pip"
    ecosystem = "pip"


class _FiscalDataBase(BaseConnector):
    endpoint_path: str = ""
    sort_field: str = "-record_date"

    def download(self) -> list[dict]:
        resp = self._get(
            f"https://api.fiscaldata.treasury.gov/services/api/fiscal_service/{self.endpoint_path}",
            params={"page[size]": 50, "sort": self.sort_field},
        )
        resp.raise_for_status()
        return resp.json().get("data", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("record_date")], []


class TreasuryPublicDebtConnector(_FiscalDataBase):
    name = "treasury-debt"
    endpoint_path = "v2/accounting/od/debt_to_penny"

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "record_date": str(r.get("record_date") or ""),
                "debt_held_public_usd": float(r.get("debt_held_public_amt") or 0),
                "intragov_holdings_usd": float(r.get("intragov_hold_amt") or 0),
                "total_public_debt_usd": float(r.get("tot_pub_debt_out_amt") or 0),
            }
            for r in records
        ]


class TreasuryAvgRatesConnector(_FiscalDataBase):
    name = "treasury-avg"
    endpoint_path = "v2/accounting/od/avg_interest_rates"

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "record_date": str(r.get("record_date") or ""),
                "security_type": str(r.get("security_type_desc") or ""),
                "security_desc": str(r.get("security_desc") or ""),
                "avg_interest_rate_pct": float(r.get("avg_interest_rate_amt") or 0),
            }
            for r in records
        ]


class TreasuryGoldReserveConnector(_FiscalDataBase):
    name = "treasury-gold"
    endpoint_path = "v2/accounting/od/gold_reserve"

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "record_date": str(r.get("record_date") or ""),
                "facility": str(r.get("facility_desc") or ""),
                "form": str(r.get("form_desc") or ""),
                "fine_troy_ounces": float(r.get("fine_troy_ounce_qty") or 0),
                "book_value_usd": float(r.get("book_value_amt") or 0),
            }
            for r in records
        ]


class _WorldBankIndicatorBase(BaseConnector):
    indicator: str = ""
    year: str = "2022"
    metric_label: str = "value"

    def download(self) -> list[dict]:
        resp = self._get(
            f"https://api.worldbank.org/v2/country/all/indicator/{self.indicator}",
            params={"format": "json", "date": self.year, "per_page": 100},
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload[1] if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("value") is not None], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "country_code": str(r.get("countryiso3code") or ""),
                "country_name": str((r.get("country") or {}).get("value") or ""),
                "year": int(r.get("date") or 0),
                "indicator": str((r.get("indicator") or {}).get("id") or self.indicator),
                "value": float(r["value"]),
            }
            for r in records
        ]


class WorldBankInternetConnector(_WorldBankIndicatorBase):
    name = "wb-internet"
    indicator = "IT.NET.USER.ZS"
    year = "2022"


class WorldBankRenewablesConnector(_WorldBankIndicatorBase):
    name = "wb-renewables"
    indicator = "EG.FEC.RNEW.ZS"
    year = "2021"


class _NagerHolidaysBase(BaseConnector):
    country_code: str = "US"

    def download(self) -> list[dict]:
        resp = self._get(f"https://date.nager.at/api/v3/PublicHolidays/2026/{self.country_code}")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("date")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "date": str(r.get("date") or ""),
                "local_name": str(r.get("localName") or ""),
                "name": str(r.get("name") or ""),
                "country_code": str(r.get("countryCode") or self.country_code),
                "global_holiday": bool(r.get("global", True)),
                "types": ",".join(r.get("types") or []),
            }
            for r in records
        ]


class NagerUsHolidaysConnector(_NagerHolidaysBase):
    name = "nager-holidays"
    country_code = "US"


class NagerGbHolidaysConnector(_NagerHolidaysBase):
    name = "nager-holidays-gb"
    country_code = "GB"


# ── Cybersecurity Connectors ──────────────────────────────────────────────────

class NvdCveConnector(BaseConnector):
    name = "nvd-cves"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://services.nvd.nist.gov/rest/json/cves/2.0",
            params={"resultsPerPage": 40},
        )
        resp.raise_for_status()
        return resp.json().get("vulnerabilities", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and isinstance(r.get("cve"), dict)], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for item in records:
            c = item["cve"]
            descs = c.get("descriptions") or []
            desc = next((d.get("value", "") for d in descs if d.get("lang") == "en"), "")
            metrics = c.get("metrics") or {}
            cvss_v31 = (metrics.get("cvssMetricV31") or [{}])[0]
            cvss_data = cvss_v31.get("cvssData") or {}
            out.append({
                "cve_id": str(c.get("id") or ""),
                "source_identifier": str(c.get("sourceIdentifier") or ""),
                "vuln_status": str(c.get("vulnStatus") or ""),
                "base_score": float(cvss_data.get("baseScore") or 0.0),
                "base_severity": str(cvss_data.get("baseSeverity") or "UNKNOWN"),
                "published": str(c.get("published") or ""),
                "description": str(desc)[:280],
            })
        return out


class EpssScoresConnector(BaseConnector):
    name = "epss-scores"

    def download(self) -> list[dict]:
        resp = self._get("https://api.first.org/data/v1/epss", params={"limit": 100})
        resp.raise_for_status()
        return resp.json().get("data", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("cve")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "cve": str(r.get("cve") or ""),
                "epss": float(r.get("epss") or 0.0),
                "percentile": float(r.get("percentile") or 0.0),
                "date": str(r.get("date") or ""),
            }
            for r in records
        ]


class CirclCveConnector(BaseConnector):
    name = "circl-cves"

    def download(self) -> list[dict]:
        resp = self._get("https://cve.circl.lu/api/last/40")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and (r.get("id") or r.get("cveMetadata"))], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            meta = r.get("cveMetadata") or {}
            cve_id = r.get("id") or meta.get("cveId") or ""
            cna = (r.get("containers") or {}).get("cna") or {}
            descs = cna.get("descriptions") or []
            desc = r.get("summary") or (descs[0].get("value") if descs and isinstance(descs[0], dict) else "")
            out.append({
                "cve_id": str(cve_id),
                "cvss": float(r.get("cvss") or 0.0),
                "published": str(r.get("Published") or meta.get("datePublished") or ""),
                "modified": str(r.get("Modified") or meta.get("dateUpdated") or ""),
                "summary": str(desc or "")[:280],
            })
        return out


# ── Climate & Environment Connectors ──────────────────────────────────────────

class NasaEonetConnector(BaseConnector):
    name = "nasa-eonet"

    def download(self) -> list[dict]:
        resp = self._get("https://eonet.gsfc.nasa.gov/api/v3/events", params={"limit": 50})
        resp.raise_for_status()
        return resp.json().get("events", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            cats = r.get("categories") or []
            geom = r.get("geometry") or []
            last_g = geom[-1] if geom and isinstance(geom[-1], dict) else {}
            coords = last_g.get("coordinates") or [None, None]
            lon = coords[0] if isinstance(coords, list) and len(coords) >= 2 and isinstance(coords[0], (int, float)) else None
            lat = coords[1] if isinstance(coords, list) and len(coords) >= 2 and isinstance(coords[1], (int, float)) else None
            out.append({
                "id": str(r.get("id") or ""),
                "title": str(r.get("title") or ""),
                "category": str(cats[0].get("title") if cats and isinstance(cats[0], dict) else "General"),
                "date": str(last_g.get("date") or ""),
                "longitude": float(lon) if lon is not None else None,
                "latitude": float(lat) if lat is not None else None,
                "link": str(r.get("link") or ""),
            })
        return out


class NoaaCo2Connector(BaseConnector):
    name = "noaa-co2"

    def download(self) -> list[dict]:
        resp = self._get("https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_mm_mlo.csv")
        resp.raise_for_status()
        lines = [ln for ln in resp.text.splitlines() if ln.strip() and not ln.startswith("#")]
        reader = csv.DictReader(io.StringIO("\n".join(lines)))
        return list(reader)[-120:]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("year")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "year": int(r.get("year") or 0),
                "month": int(r.get("month") or 0),
                "decimal_date": float(r.get("decimal date") or 0.0),
                "average_ppm": float(r.get("average") or 0.0),
                "deseasonalized_ppm": float(r.get("deseasonalized") or 0.0),
                "days": int(r.get("ndays") or 0),
            }
            for r in records
        ]


class _OpenMeteoMultiHubBase(BaseConnector):
    CITIES = [
        ("Mumbai", "India", 19.076, 72.8777),
        ("Bengaluru", "India", 12.9716, 77.5946),
        ("New Delhi", "India", 28.6139, 77.2090),
        ("San Francisco", "USA", 37.7749, -122.4194),
        ("New York", "USA", 40.7128, -74.0060),
        ("London", "UK", 51.5072, -0.1276),
        ("Berlin", "Germany", 52.5200, 13.4050),
        ("Tokyo", "Japan", 35.6762, 139.6503),
        ("Singapore", "Singapore", 1.3521, 103.8198),
        ("Sydney", "Australia", -33.8688, 151.2093),
        ("Toronto", "Canada", 43.6532, -79.3832),
        ("Dubai", "UAE", 25.2048, 55.2708),
    ]
    base_url: str = ""
    query_params: dict = {}

    def download(self) -> list[dict]:
        lats = ",".join(str(c[2]) for c in self.CITIES)
        lons = ",".join(str(c[3]) for c in self.CITIES)
        params = {"latitude": lats, "longitude": lons, **self.query_params}
        resp = self._get(self.base_url, params=params)
        resp.raise_for_status()
        payload = resp.json()
        items = payload if isinstance(payload, list) else [payload]
        out = []
        for idx, item in enumerate(items):
            if idx < len(self.CITIES) and isinstance(item, dict):
                city, country, lat, lon = self.CITIES[idx]
                out.append({"city": city, "country": country, "latitude": lat, "longitude": lon, "raw": item})
        return out

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("city")], []


class OpenMeteoAirQualityConnector(_OpenMeteoMultiHubBase):
    name = "open-meteo-aqi"
    base_url = "https://air-quality-api.open-meteo.com/v1/air-quality"
    query_params = {"current": "pm10,pm2_5,european_aqi"}

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            cur = r["raw"].get("current") or {}
            out.append({
                "city": r["city"],
                "country": r["country"],
                "observed_at": str(cur.get("time") or ""),
                "pm10": float(cur["pm10"]) if cur.get("pm10") is not None else None,
                "pm2_5": float(cur["pm2_5"]) if cur.get("pm2_5") is not None else None,
                "european_aqi": int(cur["european_aqi"]) if cur.get("european_aqi") is not None else None,
            })
        return out


class OpenMeteoUvOzoneConnector(_OpenMeteoMultiHubBase):
    name = "open-meteo-uv"
    base_url = "https://air-quality-api.open-meteo.com/v1/air-quality"
    query_params = {"current": "uv_index,dust,carbon_monoxide,ozone"}

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            cur = r["raw"].get("current") or {}
            out.append({
                "city": r["city"],
                "country": r["country"],
                "observed_at": str(cur.get("time") or ""),
                "uv_index": float(cur["uv_index"]) if cur.get("uv_index") is not None else None,
                "dust": float(cur["dust"]) if cur.get("dust") is not None else None,
                "carbon_monoxide": float(cur["carbon_monoxide"]) if cur.get("carbon_monoxide") is not None else None,
                "ozone": float(cur["ozone"]) if cur.get("ozone") is not None else None,
            })
        return out


class OpenMeteoMarineConnector(_OpenMeteoMultiHubBase):
    name = "open-meteo-marine"
    CITIES = [
        ("Mumbai Coast", "India", 18.92, 72.80),
        ("San Francisco Bay", "USA", 37.80, -122.52),
        ("New York Harbor", "USA", 40.55, -73.95),
        ("Tokyo Bay", "Japan", 35.40, 139.85),
        ("Singapore Strait", "Singapore", 1.22, 103.85),
        ("Sydney Harbour", "Australia", -33.85, 151.30),
        ("Dubai Coast", "UAE", 25.25, 55.20),
        ("English Channel", "UK", 50.80, 0.25),
    ]
    base_url = "https://marine-api.open-meteo.com/v1/marine"
    query_params = {"current": "wave_height,wave_direction,wave_period"}

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            cur = r["raw"].get("current") or {}
            out.append({
                "location": r["city"],
                "country": r["country"],
                "observed_at": str(cur.get("time") or ""),
                "wave_height_m": float(cur["wave_height"]) if cur.get("wave_height") is not None else None,
                "wave_direction_deg": int(cur["wave_direction"]) if cur.get("wave_direction") is not None else None,
                "wave_period_s": float(cur["wave_period"]) if cur.get("wave_period") is not None else None,
            })
        return out


class OpenMeteoFloodConnector(_OpenMeteoMultiHubBase):
    name = "open-meteo-flood"
    base_url = "https://flood-api.open-meteo.com/v1/flood"
    query_params = {"daily": "river_discharge", "forecast_days": 3}

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            daily = r["raw"].get("daily") or {}
            times = daily.get("time") or []
            vals = daily.get("river_discharge") or []
            out.append({
                "city": r["city"],
                "country": r["country"],
                "date": str(times[0] if times else ""),
                "river_discharge_m3s": float(vals[0]) if vals and vals[0] is not None else None,
            })
        return out


class UkCarbonIntensityConnector(BaseConnector):
    name = "uk-carbon"

    def download(self) -> list[dict]:
        resp = self._get("https://api.carbonintensity.org.uk/regional")
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if data and isinstance(data[0], dict):
            return data[0].get("regions", [])
        return []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("regionid") is not None], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            inten = r.get("intensity") or {}
            out.append({
                "region_id": int(r.get("regionid") or 0),
                "short_name": str(r.get("shortname") or ""),
                "forecast_gco2_kwh": int(inten.get("forecast") or 0),
                "index": str(inten.get("index") or ""),
            })
        return out


class GbifSpeciesConnector(BaseConnector):
    name = "gbif-species"

    def download(self) -> list[dict]:
        resp = self._get("https://api.gbif.org/v1/species/search", params={"q": "threatened", "limit": 50})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("key")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "key": int(r.get("key") or 0),
                "scientific_name": str(r.get("scientificName") or ""),
                "canonical_name": str(r.get("canonicalName") or ""),
                "kingdom": str(r.get("kingdom") or ""),
                "family": str(r.get("family") or ""),
                "rank": str(r.get("rank") or ""),
                "taxonomic_status": str(r.get("taxonomicStatus") or ""),
            }
            for r in records
        ]


# ── Space & Astronomy Connectors ──────────────────────────────────────────────

class NasaExoplanetsConnector(BaseConnector):
    name = "nasa-exoplanets"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://exoplanetarchive.ipac.caltech.edu/TAP/sync",
            params={
                "query": "select pl_name,hostname,discoverymethod,disc_year,pl_orbper,pl_rade,sy_dist from pscomppars where rownum<=80",
                "format": "json",
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("pl_name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "planet_name": str(r.get("pl_name") or ""),
                "host_star": str(r.get("hostname") or ""),
                "discovery_method": str(r.get("discoverymethod") or ""),
                "discovery_year": int(r["disc_year"]) if r.get("disc_year") is not None else None,
                "orbital_period_days": float(r["pl_orbper"]) if r.get("pl_orbper") is not None else None,
                "radius_earth": float(r["pl_rade"]) if r.get("pl_rade") is not None else None,
                "distance_pc": float(r["sy_dist"]) if r.get("sy_dist") is not None else None,
            }
            for r in records
        ]


class NasaSbdbConnector(BaseConnector):
    name = "nasa-sbdb"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://ssd-api.jpl.nasa.gov/sbdb_query.api",
            params={"fields": "full_name,spkid,pha,H,epoch", "limit": 60},
        )
        resp.raise_for_status()
        payload = resp.json()
        fields = payload.get("fields") or []
        rows = payload.get("data") or []
        return [dict(zip(fields, row)) for row in rows if isinstance(row, list)]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("full_name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "full_name": str(r.get("full_name") or "").strip(),
                "spkid": str(r.get("spkid") or ""),
                "pha": str(r.get("pha") or "N"),
                "abs_magnitude_h": float(r["H"]) if r.get("H") is not None else None,
                "epoch": float(r["epoch"]) if r.get("epoch") is not None else None,
            }
            for r in records
        ]


class NasaCadConnector(BaseConnector):
    name = "nasa-cad"

    def download(self) -> list[dict]:
        resp = self._get("https://ssd-api.jpl.nasa.gov/cad.api", params={"limit": 60})
        resp.raise_for_status()
        payload = resp.json()
        fields = payload.get("fields") or []
        rows = payload.get("data") or []
        return [dict(zip(fields, row)) for row in rows if isinstance(row, list)]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("des")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "designation": str(r.get("des") or ""),
                "close_approach_date": str(r.get("cd") or ""),
                "dist_au": float(r.get("dist") or 0.0),
                "v_rel_kms": float(r.get("v_rel") or 0.0),
                "h_mag": float(r["h"]) if r.get("h") is not None else None,
            }
            for r in records
        ]


class SpaceDevsPastLaunchesConnector(BaseConnector):
    name = "spacedevs-past"

    def download(self) -> list[dict]:
        resp = self._get("https://ll.thespacedevs.com/2.2.0/launch/previous/", params={"limit": 30})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": str(r.get("id") or ""),
                "name": str(r.get("name") or ""),
                "status": str((r.get("status") or {}).get("name") or ""),
                "net": str(r.get("net") or ""),
                "provider": str((r.get("launch_service_provider") or {}).get("name") or ""),
                "pad": str(((r.get("pad") or {}).get("location") or {}).get("name") or ""),
            }
            for r in records
        ]


class SpaceDevsAstronautsConnector(BaseConnector):
    name = "spacedevs-astro"

    def download(self) -> list[dict]:
        resp = self._get("https://ll.thespacedevs.com/2.2.0/astronaut/", params={"limit": 30})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": int(r.get("id") or 0),
                "name": str(r.get("name") or ""),
                "nationality": str(r.get("nationality") or ""),
                "agency": str((r.get("agency") or {}).get("name") or ""),
                "status": str((r.get("status") or {}).get("name") or ""),
                "flights_count": int(r.get("flights_count") or 0),
            }
            for r in records
        ]


class SpaceDevsStationsConnector(BaseConnector):
    name = "spacedevs-stations"

    def download(self) -> list[dict]:
        resp = self._get("https://ll.thespacedevs.com/2.2.0/spacestation/", params={"limit": 25})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": int(r.get("id") or 0),
                "name": str(r.get("name") or ""),
                "status": str((r.get("status") or {}).get("name") or ""),
                "orbit": str(r.get("orbit") or ""),
                "founded": str(r.get("founded") or ""),
                "description": str(r.get("description") or "")[:240],
            }
            for r in records
        ]


class CelesTrakWeatherConnector(BaseConnector):
    name = "celestrak-weather"

    def download(self) -> list[dict]:
        resp = self._get("https://celestrak.org/NORAD/elements/gp.php", params={"GROUP": "weather", "FORMAT": "json"})
        resp.raise_for_status()
        data = resp.json()
        return data[:80] if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("OBJECT_NAME")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "object_name": str(r.get("OBJECT_NAME") or ""),
                "norad_cat_id": int(r.get("NORAD_CAT_ID") or 0),
                "inclination": float(r.get("INCLINATION") or 0.0),
                "mean_motion": float(r.get("MEAN_MOTION") or 0.0),
                "epoch": str(r.get("EPOCH") or ""),
            }
            for r in records
        ]


class NoaaSolarCycleConnector(BaseConnector):
    name = "swpc-solar"

    def download(self) -> list[dict]:
        resp = self._get("https://services.swpc.noaa.gov/json/solar-cycle/observed-solar-cycle-indices.json")
        resp.raise_for_status()
        data = resp.json()
        return data[-120:] if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("time-tag")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "time_tag": str(r.get("time-tag") or ""),
                "ssn": float(r.get("ssn") or 0.0),
                "smoothed_ssn": float(r.get("smoothed_ssn") or 0.0),
                "f10_7": float(r.get("f10.7") or 0.0),
            }
            for r in records
        ]


class NoaaGeomagneticKpConnector(BaseConnector):
    name = "swpc-kp"

    def download(self) -> list[dict]:
        resp = self._get("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json")
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list) or not rows:
            return []
        if isinstance(rows[0], dict):
            return rows
        if len(rows) >= 2 and isinstance(rows[0], list):
            headers = rows[0]
            return [dict(zip(headers, r)) for r in rows[1:] if isinstance(r, list)]
        return []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("time_tag")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "time_tag": str(r.get("time_tag") or ""),
                "kp": float(r.get("Kp") or 0.0),
                "a_running": float(r.get("a_running") or 0.0),
                "station_count": int(r.get("station_count") or 0),
            }
            for r in records
        ]


# ── Education & Research Connectors ───────────────────────────────────────────

class HipolabsUniversitiesConnector(BaseConnector):
    name = "hipolabs-unis"

    def download(self) -> list[dict]:
        resp = self._get("http://universities.hipolabs.com/search", params={"limit": 100})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "name": str(r.get("name") or ""),
                "country": str(r.get("country") or ""),
                "alpha_two_code": str(r.get("alpha_two_code") or ""),
                "domain": str((r.get("domains") or [""])[0]),
                "web_page": str((r.get("web_pages") or [""])[0]),
            }
            for r in records
        ]


class _OpenAlexEntityBase(BaseConnector):
    entity_path: str = "institutions"
    sort_by: str = "cited_by_count:desc"

    def download(self) -> list[dict]:
        resp = self._get(
            f"https://api.openalex.org/{self.entity_path}",
            params={"per-page": 50, "sort": self.sort_by},
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("display_name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": str(r.get("id") or ""),
                "display_name": str(r.get("display_name") or ""),
                "country_code": str(r.get("country_code") or ""),
                "works_count": int(r.get("works_count") or 0),
                "cited_by_count": int(r.get("cited_by_count") or 0),
                "homepage_url": str(r.get("homepage_url") or ""),
            }
            for r in records
        ]


class OpenAlexInstitutionsConnector(_OpenAlexEntityBase):
    name = "openalex-inst"
    entity_path = "institutions"


class OpenAlexAuthorsConnector(_OpenAlexEntityBase):
    name = "openalex-authors"
    entity_path = "authors"


class OpenAlexSourcesConnector(_OpenAlexEntityBase):
    name = "openalex-sources"
    entity_path = "sources"


class OpenAlexConceptsConnector(_OpenAlexEntityBase):
    name = "openalex-concepts"
    entity_path = "concepts"
    sort_by = "works_count:desc"


class CrossrefFundersConnector(BaseConnector):
    name = "crossref-funders"

    def download(self) -> list[dict]:
        resp = self._get("https://api.crossref.org/funders", params={"rows": 50})
        resp.raise_for_status()
        return (resp.json().get("message") or {}).get("items", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": str(r.get("id") or ""),
                "name": str(r.get("name") or ""),
                "location": str(r.get("location") or ""),
                "work_count": int(r.get("work-count") or 0),
                "uri": str(r.get("uri") or ""),
            }
            for r in records
        ]


class DoajJournalsConnector(BaseConnector):
    name = "doaj-journals"

    def download(self) -> list[dict]:
        resp = self._get("https://doaj.org/api/search/journals/open", params={"pageSize": 30})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            bib = r.get("bibjson") or {}
            pub = bib.get("publisher") or {}
            out.append({
                "id": str(r.get("id") or ""),
                "title": str(bib.get("title") or ""),
                "publisher": str(pub.get("name") if isinstance(pub, dict) else pub or ""),
                "country": str(pub.get("country") if isinstance(pub, dict) else ""),
                "languages": ",".join(bib.get("language") or []),
            })
        return out


class ArxivPhysicsConnector(BaseConnector):
    name = "arxiv-physics"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://export.arxiv.org/api/query",
            params={"search_query": "cat:physics.gen-ph", "max_results": 30},
        )
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = []
        for entry in root.findall("atom:entry", ns):
            title = entry.findtext("atom:title", "", ns)
            summary = entry.findtext("atom:summary", "", ns)
            eid = entry.findtext("atom:id", "", ns)
            published = entry.findtext("atom:published", "", ns)
            authors = [a.findtext("atom:name", "", ns) for a in entry.findall("atom:author", ns)]
            entries.append({
                "id": eid.strip(),
                "title": " ".join(title.split()),
                "authors": ", ".join(authors[:5]),
                "published": published.strip(),
                "summary": " ".join(summary.split())[:280],
            })
        return entries

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("title")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return records


# ── Government & Public Data Connectors ───────────────────────────────────────

class FedRegisterDocsConnector(BaseConnector):
    name = "fed-register"

    def download(self) -> list[dict]:
        resp = self._get("https://www.federalregister.gov/api/v1/documents.json", params={"per_page": 40})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("document_number")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "document_number": str(r.get("document_number") or ""),
                "title": str(r.get("title") or "")[:240],
                "type": str(r.get("type") or ""),
                "publication_date": str(r.get("publication_date") or ""),
                "html_url": str(r.get("html_url") or ""),
            }
            for r in records
        ]


class FedRegisterAgenciesConnector(BaseConnector):
    name = "fed-agencies"

    def download(self) -> list[dict]:
        resp = self._get("https://www.federalregister.gov/api/v1/agencies.json")
        resp.raise_for_status()
        data = resp.json()
        return data[:100] if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": int(r.get("id") or 0),
                "name": str(r.get("name") or ""),
                "short_name": str(r.get("short_name") or ""),
                "slug": str(r.get("slug") or ""),
                "url": str(r.get("url") or ""),
            }
            for r in records
        ]


class Nyc311Connector(BaseConnector):
    name = "nyc-311"

    def download(self) -> list[dict]:
        resp = self._get("https://data.cityofnewyork.us/resource/erm2-nwe9.json", params={"$limit": 50})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("unique_key")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "unique_key": str(r.get("unique_key") or ""),
                "created_date": str(r.get("created_date") or ""),
                "agency": str(r.get("agency") or ""),
                "complaint_type": str(r.get("complaint_type") or ""),
                "borough": str(r.get("borough") or ""),
                "status": str(r.get("status") or ""),
            }
            for r in records
        ]


# ── IT / Finance / Geography / Healthcare / Sports Additions ──────────────────

class JsrPackagesConnector(BaseConnector):
    name = "jsr-packages"

    def download(self) -> list[dict]:
        resp = self._get("https://api.jsr.io/packages", params={"limit": 50})
        resp.raise_for_status()
        return resp.json().get("items", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "scope": str(r.get("scope") or ""),
                "name": str(r.get("name") or ""),
                "description": str(r.get("description") or "")[:240],
                "latest_version": str(r.get("latestVersion") or ""),
                "score": int(r.get("score") or 0),
                "updated_at": str(r.get("updatedAt") or ""),
            }
            for r in records
        ]


class HomebrewFormulaeConnector(BaseConnector):
    name = "homebrew-formulae"

    def download(self) -> list[dict]:
        resp = self._get("https://formulae.brew.sh/api/analytics/install/30d.json")
        resp.raise_for_status()
        items = resp.json().get("items", [])
        return items[:100]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("formula")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "number": int(r.get("number") or 0),
                "formula": str(r.get("formula") or ""),
                "count": int(str(r.get("count") or "0").replace(",", "")),
                "percent": float(r.get("percent") or 0.0),
            }
            for r in records
        ]


class PackagistPopularConnector(BaseConnector):
    name = "packagist-popular"

    def download(self) -> list[dict]:
        resp = self._get("https://packagist.org/explore/popular.json")
        resp.raise_for_status()
        return resp.json().get("packages", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "name": str(r.get("name") or ""),
                "description": str(r.get("description") or "")[:240],
                "downloads": int(r.get("downloads") or 0),
                "favers": int(r.get("favers") or 0),
                "url": str(r.get("url") or ""),
            }
            for r in records
        ]


class OpenBreweryConnector(BaseConnector):
    name = "openbrewery"

    def download(self) -> list[dict]:
        resp = self._get("https://api.openbrewerydb.org/v1/breweries", params={"per_page": 50})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("name")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "id": str(r.get("id") or ""),
                "name": str(r.get("name") or ""),
                "brewery_type": str(r.get("brewery_type") or ""),
                "city": str(r.get("city") or ""),
                "state": str(r.get("state_province") or ""),
                "country": str(r.get("country") or ""),
            }
            for r in records
        ]


class ClinicalTrialsConnector(BaseConnector):
    name = "clinicaltrials"

    def download(self) -> list[dict]:
        resp = self._get("https://clinicaltrials.gov/api/v2/studies", params={"pageSize": 30})
        resp.raise_for_status()
        return resp.json().get("studies", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and isinstance(r.get("protocolSection"), dict)], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            ps = r["protocolSection"]
            ident = ps.get("identificationModule") or {}
            status_m = ps.get("statusModule") or {}
            cond_m = ps.get("conditionsModule") or {}
            out.append({
                "nct_id": str(ident.get("nctId") or ""),
                "title": str(ident.get("briefTitle") or "")[:240],
                "overall_status": str(status_m.get("overallStatus") or ""),
                "conditions": ", ".join(cond_m.get("conditions") or [])[:200],
            })
        return out


class OpenFdaEventsConnector(BaseConnector):
    name = "openfda-events"

    def download(self) -> list[dict]:
        resp = self._get("https://api.fda.gov/drug/event.json", params={"limit": 30})
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("safetyreportid")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        out = []
        for r in records:
            pat = r.get("patient") or {}
            reac = (pat.get("reaction") or [{}])[0]
            drugs = (pat.get("drug") or [{}])[0]
            out.append({
                "safety_report_id": str(r.get("safetyreportid") or ""),
                "receive_date": str(r.get("receivedate") or ""),
                "serious": str(r.get("serious") or ""),
                "medicinal_product": str(drugs.get("medicinalproduct") or ""),
                "reaction": str(reac.get("reactionmeddrapt") or ""),
            })
        return out


class _F1StandingsBase(BaseConnector):
    """Shared Jolpica Ergast F1 standings connector with off-season fallback."""

    endpoint: str = ""
    list_key: str = ""

    def _fetch_standings(self, season: str) -> tuple[list[dict], Optional[str]]:
        resp = self._get(f"https://api.jolpi.ca/ergast/f1/{season}/{self.endpoint}.json")
        resp.raise_for_status()
        table = (resp.json().get("MRData") or {}).get("StandingsTable") or {}
        return table.get("StandingsLists") or [], table.get("season")

    def download(self) -> list[dict]:
        lists, api_season = self._fetch_standings("current")
        if not lists:
            # New calendar year rolls `current` over before round 1; fall back to prior completed season.
            base_year = int(api_season) if str(api_season or "").isdigit() else datetime.now(timezone.utc).year
            for prev_year in (base_year - 1, base_year - 2):
                lists, _ = self._fetch_standings(str(prev_year))
                if lists:
                    break
        return lists[0].get(self.list_key, []) if lists else []


class F1DriverStandingsConnector(_F1StandingsBase):
    name = "f1-drivers"
    endpoint = "driverStandings"
    list_key = "DriverStandings"

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("Driver")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "position": int(r.get("position") or 0),
                "driver": f"{(r.get('Driver') or {}).get('givenName', '')} {(r.get('Driver') or {}).get('familyName', '')}".strip(),
                "nationality": str((r.get("Driver") or {}).get("nationality") or ""),
                "constructor": str(((r.get("Constructors") or [{}])[0]).get("name") or ""),
                "points": float(r.get("points") or 0.0),
                "wins": int(r.get("wins") or 0),
            }
            for r in records
        ]


class F1ConstructorStandingsConnector(_F1StandingsBase):
    name = "f1-constructors"
    endpoint = "constructorStandings"
    list_key = "ConstructorStandings"

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("Constructor")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "position": int(r.get("position") or 0),
                "constructor": str((r.get("Constructor") or {}).get("name") or ""),
                "nationality": str((r.get("Constructor") or {}).get("nationality") or ""),
                "points": float(r.get("points") or 0.0),
                "wins": int(r.get("wins") or 0),
            }
            for r in records
        ]


class CoinGeckoMarketsConnector(BaseConnector):
    name = "coingecko-mkts"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://api.coingecko.com/api/v3/coins/markets",
            params={"vs_currency": "usd", "per_page": 50, "page": 1},
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "rank": int(r.get("market_cap_rank") or 0),
                "id": str(r.get("id") or ""),
                "symbol": str(r.get("symbol") or "").upper(),
                "name": str(r.get("name") or ""),
                "price_usd": float(r.get("current_price") or 0.0),
                "market_cap_usd": float(r.get("market_cap") or 0.0),
                "change_24h_pct": float(r.get("price_change_percentage_24h") or 0.0),
            }
            for r in records
        ]


class CoinPaprikaConnector(BaseConnector):
    name = "coinpaprika"

    def download(self) -> list[dict]:
        resp = self._get("https://api.coinpaprika.com/v1/tickers", params={"limit": 50})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        return [r for r in records if isinstance(r, dict) and r.get("id")], []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "rank": int(r.get("rank") or 0),
                "id": str(r.get("id") or ""),
                "symbol": str(r.get("symbol") or ""),
                "name": str(r.get("name") or ""),
                "price_usd": float(((r.get("quotes") or {}).get("USD") or {}).get("price") or 0.0),
                "volume_24h_usd": float(((r.get("quotes") or {}).get("USD") or {}).get("volume_24h") or 0.0),
            }
            for r in records
        ]
