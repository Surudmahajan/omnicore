"""
OmniCore — Phase 3 Scale-Up Connectors (Update 2)
Six verified real-source, zero-key public connectors:
  - CISA KEV Vulnerabilities (Cybersecurity / IT)
  - Open-Meteo Global City Weather (Geography & Climate)
  - Frankfurter ECB FX Reference Rates (Economics & Finance)
  - TheSpaceDevs Upcoming Orbital Launches (Electronics / Aerospace)
  - OpenFDA Drug Enforcement Recalls (Healthcare)
  - EuropePMC AI-in-Medicine Literature (Healthcare)
"""
from datetime import datetime, timezone
import time

from connectors import BaseConnector


class CisaKevConnector(BaseConnector):
    """CISA Known Exploited Vulnerabilities Catalog (JSON CDN)."""
    name = "cisa-kev"
    URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"

    def download(self) -> list[dict]:
        resp = self._get(self.URL)
        resp.raise_for_status()
        vulns = resp.json().get("vulnerabilities", [])
        return vulns[:500]

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("cveID")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "cve_id": r.get("cveID", ""),
                "vendor_project": r.get("vendorProject", ""),
                "product": r.get("product", ""),
                "vulnerability_name": r.get("vulnerabilityName", ""),
                "date_added": r.get("dateAdded", ""),
                "due_date": r.get("dueDate", ""),
                "known_ransomware_use": r.get("knownRansomwareCampaignUse", "Unknown"),
                "short_description": (r.get("shortDescription") or "")[:300],
            }
            for r in records
        ]


class OpenMeteoWeatherConnector(BaseConnector):
    """Open-Meteo live weather snapshots across major global developer hubs."""
    name = "open-meteo"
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
        ("Sao Paulo", "Brazil", -23.5505, -46.6333),
        ("Dubai", "UAE", 25.2048, 55.2708),
        ("Paris", "France", 48.8566, 2.3522),
        ("Seoul", "South Korea", 37.5665, 126.9780),
    ]

    def download(self) -> list[dict]:
        lats = ",".join(str(c[2]) for c in self.CITIES)
        lons = ",".join(str(c[3]) for c in self.CITIES)
        resp = self._get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lats,
                "longitude": lons,
                "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        items = payload if isinstance(payload, list) else [payload]
        merged: list[dict] = []
        for idx, item in enumerate(items):
            if idx < len(self.CITIES) and isinstance(item, dict):
                city, country, lat, lon = self.CITIES[idx]
                cur = item.get("current") or {}
                merged.append(
                    {
                        "city": city,
                        "country": country,
                        "latitude": lat,
                        "longitude": lon,
                        "observed_at": cur.get("time", ""),
                        "temperature_c": cur.get("temperature_2m"),
                        "humidity_pct": cur.get("relative_humidity_2m"),
                        "wind_speed_kmh": cur.get("wind_speed_10m"),
                        "precipitation_mm": cur.get("precipitation"),
                    }
                )
        return merged

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("city")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "city": r.get("city", ""),
                "country": r.get("country", ""),
                "latitude": float(r.get("latitude") or 0.0),
                "longitude": float(r.get("longitude") or 0.0),
                "observed_at": r.get("observed_at", ""),
                "temperature_c": float(r["temperature_c"]) if r.get("temperature_c") is not None else None,
                "humidity_pct": int(r["humidity_pct"]) if r.get("humidity_pct") is not None else None,
                "wind_speed_kmh": float(r["wind_speed_kmh"]) if r.get("wind_speed_kmh") is not None else None,
                "precipitation_mm": float(r["precipitation_mm"]) if r.get("precipitation_mm") is not None else 0.0,
            }
            for r in records
        ]


class FrankfurterFxConnector(BaseConnector):
    """Frankfurter / European Central Bank daily official FX reference rates."""
    name = "frankfurter-fx"

    def download(self) -> list[dict]:
        records: list[dict] = []
        for base in ("USD", "EUR", "INR", "GBP"):
            resp = self._get("https://api.frankfurter.app/latest", params={"from": base})
            resp.raise_for_status()
            data = resp.json()
            rate_date = data.get("date", "")
            for target_ccy, rate_val in (data.get("rates") or {}).items():
                records.append(
                    {
                        "base_currency": base,
                        "quote_currency": target_ccy,
                        "rate": float(rate_val),
                        "rate_date": rate_date,
                    }
                )
            time.sleep(0.15)
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("quote_currency") and r.get("rate")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "base_currency": str(r.get("base_currency", "")),
                "quote_currency": str(r.get("quote_currency", "")),
                "rate": float(r.get("rate") or 0.0),
                "rate_date": str(r.get("rate_date", "")),
            }
            for r in records
        ]


class SpaceLaunchesConnector(BaseConnector):
    """TheSpaceDevs upcoming global orbital rocket launch manifest."""
    name = "space-launches"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://ll.thespacedevs.com/2.2.0/launch/upcoming/",
            params={"limit": 50},
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("name")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        out: list[dict] = []
        for r in records:
            pad = r.get("pad") or {}
            loc = pad.get("location") or {}
            mission = r.get("mission") or {}
            out.append(
                {
                    "launch_id": r.get("id", ""),
                    "name": r.get("name", ""),
                    "provider": (r.get("launch_service_provider") or {}).get("name", "Unknown"),
                    "rocket": ((r.get("rocket") or {}).get("configuration") or {}).get("name", ""),
                    "status": (r.get("status") or {}).get("abbrev", ""),
                    "net_utc": r.get("net", ""),
                    "pad_name": pad.get("name", ""),
                    "country_code": loc.get("country_code", ""),
                    "orbit": (mission.get("orbit") or {}).get("name", ""),
                }
            )
        return out


class OpenFdaRecallsConnector(BaseConnector):
    """US OpenFDA Drug Enforcement & Recall reports."""
    name = "openfda-recalls"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://api.fda.gov/drug/enforcement.json",
            params={"limit": 100},
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("recall_number")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "recall_number": r.get("recall_number", ""),
                "classification": r.get("classification", ""),
                "status": r.get("status", ""),
                "recalling_firm": r.get("recalling_firm", ""),
                "city": r.get("city", ""),
                "state": r.get("state", ""),
                "country": r.get("country", ""),
                "report_date": r.get("report_date", ""),
                "reason_for_recall": (r.get("reason_for_recall") or "")[:300],
            }
            for r in records
        ]


class EuropePmcConnector(BaseConnector):
    """EuropePMC open-access AI & oncology biomedical research papers."""
    name = "europepmc"

    def download(self) -> list[dict]:
        resp = self._get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={
                "query": "artificial intelligence medicine",
                "format": "json",
                "pageSize": 100,
                "sort": "CITED desc",
            },
        )
        resp.raise_for_status()
        return ((resp.json().get("resultList") or {}).get("result")) or []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("title")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "pmid": str(r.get("pmid") or r.get("id") or ""),
                "title": (r.get("title") or "")[:300],
                "journal": r.get("journalTitle", ""),
                "pub_year": int(r.get("pubYear") or 0),
                "cited_by_count": int(r.get("citedByCount") or 0),
                "is_open_access": str(r.get("isOpenAccess", "N")),
                "doi": r.get("doi", ""),
            }
            for r in records
        ]
