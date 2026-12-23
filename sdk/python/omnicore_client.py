"""
OmniCore Python Mini-SDK (Zero External Dependencies)
Drop into any Python project in your ecosystem to query datasets,
run BuildPilot blueprints, check billing quotas, or invoke MCP tools.
"""
import json
from typing import Any, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class OmniCoreError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(f"OmniCore API error ({status_code}): {message}")
        self.status_code = status_code
        self.message = message


class OmniCoreClient:
    """Lightweight client for OmniCore Cloud (Render) or Local Desktop runtime."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = "https://omnicoreapi.onrender.com",
        timeout: float = 20.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urlencode(clean)}"

        headers = {"Accept": "application/json"}
        data_bytes = None
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if json_body is not None:
            data_bytes = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.reason
            try:
                body = json.loads(exc.read().decode("utf-8"))
                detail = body.get("detail") or body.get("message") or str(body)
            except Exception:
                pass
            raise OmniCoreError(exc.code, str(detail)) from exc

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def list_datasets(self, domain: Optional[str] = None, search: Optional[str] = None, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self._request("GET", "/api/v1/datasets", params={"domain": domain, "search": search, "page": page, "page_size": page_size})

    def get_dataset(self, slug: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/datasets/{slug}")

    def query_data(self, slug: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/datasets/{slug}/data", params={"page": page, "page_size": page_size})

    def buildpilot(self, project_idea: str) -> dict[str, Any]:
        return self._request("POST", "/api/v1/buildpilot/analyze", json_body={"input": project_idea})

    def query_my_dataset(self, slug: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/my-datasets/{slug}/data", params={"page": page, "page_size": page_size})

    def mcp_call(self, method: str, params: Optional[dict[str, Any]] = None, req_id: int = 1) -> dict[str, Any]:
        return self._request("POST", "/mcp", json_body={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
