import logging
from typing import Optional

from connectors import BaseConnector

logger = logging.getLogger("omnicore.connectors.electronics")


class ArduinoLibrariesConnector(BaseConnector):
    name = "arduino-libs"
    BASE_URL = "https://downloads.arduino.cc/libraries/library_index.json"

    def download(self) -> list[dict]:
        logger.info("Downloading Arduino Libraries from %s", self.BASE_URL)
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        data = resp.json()
        libs = data.get("libraries", [])
        # Keep the latest release entry per library name for a compact, deduplicated catalog
        latest_by_name: dict[str, dict] = {}
        for item in libs:
            name = item.get("name")
            if name:
                latest_by_name[name] = item
        return list(latest_by_name.values())

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if r.get("name") and r.get("version")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "library_name": rec.get("name"),
                "version": rec.get("version"),
                "author": rec.get("author"),
                "maintainer": rec.get("maintainer"),
                "sentence": rec.get("sentence"),
                "paragraph": rec.get("paragraph"),
                "website": rec.get("website"),
                "category": rec.get("category"),
                "architectures": ", ".join(rec.get("architectures") or []),
                "types": ", ".join(rec.get("types") or []),
            }
            for rec in records
        ]


class IoTDeviceConnector(BaseConnector):
    """Official CircuitPython Open Hardware & IoT Boards Catalog (500+ real boards)."""

    name = "iot-devices"
    BASE_URL = "https://circuitpython.org/api/boards.json"

    def download(self) -> list[dict]:
        logger.info("Downloading CircuitPython Hardware/IoT Boards from %s", self.BASE_URL)
        resp = self._get(self.BASE_URL)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("board_id")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            features = rec.get("features") or []
            if not isinstance(features, list):
                features = [str(features)]
            normalised.append(
                {
                    "device_id": str(rec.get("board_id", "")),
                    "name": rec.get("title") or rec.get("board_id", ""),
                    "manufacturer": rec.get("manufacturer") or "",
                    "mcu": rec.get("mcu") or "",
                    "features": features,
                    "product_url": rec.get("board_url") or "",
                    "downloads_count": int(rec.get("downloads_count") or 0),
                }
            )
        return normalised


class RaspberryPiProjectsConnector(BaseConnector):
    """Official Raspberry Pi Open-Source Firmware, SDK & Hardware Documentation Repositories."""

    name = "raspi-projects"
    BASE_URL = "https://api.github.com/orgs/raspberrypi/repos"

    def download(self) -> list[dict]:
        logger.info("Downloading official Raspberry Pi organization repositories")
        resp = self._get(
            self.BASE_URL,
            params={"per_page": 100, "sort": "stars", "type": "public"},
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [r for r in records if isinstance(r, dict) and r.get("name") and not r.get("archived")]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "repo_id": rec.get("id"),
                "name": rec.get("name") or "",
                "full_name": rec.get("full_name") or "",
                "description": rec.get("description") or "",
                "language": rec.get("language") or "C",
                "stars": int(rec.get("stargazers_count") or 0),
                "forks": int(rec.get("forks_count") or 0),
                "topics": rec.get("topics") or [],
                "license": (rec.get("license") or {}).get("spdx_id") if rec.get("license") else None,
                "url": rec.get("html_url") or "",
                "updated_at": rec.get("updated_at") or "",
            }
            for rec in records
        ]


class ElectronicComponentsConnector(BaseConnector):
    """Official KiCad Electronic Schematic Symbol Library Families (GitLab API)."""

    name = "electronic-components"
    BASE_URL = "https://gitlab.com/api/v4/projects/kicad%2Flibraries%2Fkicad-symbols/repository/tree"

    def download(self) -> list[dict]:
        logger.info("Downloading KiCad official electronic component library families")
        records = []
        for page in (1, 2, 3):
            resp = self._get(self.BASE_URL, params={"per_page": 100, "page": page})
            resp.raise_for_status()
            items = resp.json()
            if not items:
                break
            records.extend(items)
            if len(items) < 100:
                break
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [
            r for r in records
            if isinstance(r, dict) and ".kicad_sym" in (r.get("name") or "")
        ]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        normalised = []
        for rec in records:
            raw_name = rec.get("name") or ""
            family = raw_name.replace(".kicad_symdir", "").replace(".kicad_sym", "")
            normalised.append(
                {
                    "library_id": rec.get("id") or "",
                    "family_name": family,
                    "filename": raw_name,
                    "entry_type": rec.get("type") or "",
                    "repo_path": rec.get("path") or "",
                    "source_project": "kicad/libraries/kicad-symbols",
                }
            )
        return normalised


class SemiconductorMarketConnector(BaseConnector):
    """World Bank High-Technology Exports Indicator (TX.VAL.TECH.MF.ZS)."""

    name = "semiconductor-market"
    BASE_URL = "https://api.worldbank.org/v2/country/all/indicator/TX.VAL.TECH.MF.ZS"

    def download(self) -> list[dict]:
        logger.info("Downloading World Bank high-tech exports data from %s", self.BASE_URL)
        records = []
        for page in (1, 2, 3):
            resp = self._get(
                self.BASE_URL,
                params={"format": "json", "per_page": 500, "page": page, "date": "2010:2024"},
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, list) or len(payload) < 2 or not payload[1]:
                break
            records.extend(payload[1])
            if len(payload[1]) < 500:
                break
        return records

    def validate(self, records: list[dict]) -> tuple[list[dict], list[str]]:
        valid = [
            r for r in records
            if r.get("value") is not None and (r.get("country") or {}).get("id")
        ]
        return valid, []

    def normalize(self, records: list[dict]) -> list[dict]:
        return [
            {
                "country_code": rec.get("countryiso3code") or "",
                "country_name": (rec.get("country") or {}).get("value") or "",
                "year": int(rec.get("date") or 0),
                "indicator": (rec.get("indicator") or {}).get("id") or "TX.VAL.TECH.MF.ZS",
                "high_tech_exports_pct": float(rec.get("value")),
            }
            for rec in records
        ]
