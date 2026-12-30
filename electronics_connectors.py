import gc
import json
import logging
import os
import tempfile
from typing import Iterator, Optional

from connectors import BaseConnector

logger = logging.getLogger("omnicore.connectors.electronics")


def _iter_json_array_from_file(file_path: str, array_key: str = "libraries") -> Iterator[dict]:
    """
    Stream-parse JSON object items inside `<array_key>: [...]` from a file on disk
    without loading the entire multi-megabyte JSON document into Python RAM.
    """
    decoder = json.JSONDecoder()
    buf = ""
    found_array = False
    chunk_size = 262_144  # 256 KB read buffer

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        while True:
            chunk = f.read(chunk_size)
            eof = chunk == ""
            buf += chunk

            if not found_array:
                key_idx = buf.find(f'"{array_key}"')
                if key_idx == -1:
                    if eof:
                        return
                    buf = buf[-(len(array_key) + 16):]
                    continue
                bracket_idx = buf.find("[", key_idx)
                if bracket_idx == -1:
                    if eof:
                        return
                    buf = buf[key_idx:]
                    continue
                buf = buf[bracket_idx + 1:]
                found_array = True

            pos = 0
            n = len(buf)
            while True:
                while pos < n and buf[pos] in " \t\r\n,":
                    pos += 1
                if pos >= n:
                    break
                if buf[pos] == "]":
                    return
                try:
                    item, next_pos = decoder.raw_decode(buf, pos)
                    if isinstance(item, dict):
                        yield item
                    pos = next_pos
                except json.JSONDecodeError:
                    # Need more bytes from file to finish this object
                    break

            buf = buf[pos:]
            if eof:
                return


class ArduinoLibrariesConnector(BaseConnector):
    name = "arduino-libs"
    BASE_URL = "https://downloads.arduino.cc/libraries/library_index.json"

    def download(self) -> list[dict]:
        logger.info("Downloading Arduino Libraries from %s", self.BASE_URL)
        tmp_path: Optional[str] = None
        latest_by_name: dict[str, dict] = {}
        try:
            with tempfile.NamedTemporaryFile("wb", delete=False, suffix=".json") as tmp:
                tmp_path = tmp.name
                with self._client.stream("GET", self.BASE_URL) as resp:
                    resp.raise_for_status()
                    for chunk in resp.iter_bytes(chunk_size=131_072):
                        if chunk:
                            tmp.write(chunk)

            # Stream-parse 1 release object at a time and retain only compact catalog fields
            for item in _iter_json_array_from_file(tmp_path, array_key="libraries"):
                name = item.get("name")
                if not name:
                    continue
                paragraph = item.get("paragraph")
                if isinstance(paragraph, str) and len(paragraph) > 300:
                    paragraph = paragraph[:297] + "..."
                sentence = item.get("sentence")
                if isinstance(sentence, str) and len(sentence) > 200:
                    sentence = sentence[:197] + "..."
                latest_by_name[name] = {
                    "name": name,
                    "version": item.get("version"),
                    "author": item.get("author"),
                    "maintainer": item.get("maintainer"),
                    "sentence": sentence,
                    "paragraph": paragraph,
                    "website": item.get("website"),
                    "category": item.get("category"),
                    "architectures": item.get("architectures") or [],
                    "types": item.get("types") or [],
                }
            return list(latest_by_name.values())
        finally:
            latest_by_name.clear()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            gc.collect()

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
