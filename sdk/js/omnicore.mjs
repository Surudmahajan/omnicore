/**
 * OmniCore JavaScript / ESM Mini-SDK (Zero Dependencies — Node 18+ & Browser)
 * Connects any JS/TS app in your ecosystem to OmniCore Cloud or Local Desktop.
 */
export class OmniCoreError extends Error {
  constructor(statusCode, message) {
    super(`OmniCore API error (${statusCode}): ${message}`);
    this.statusCode = statusCode;
  }
}

export class OmniCoreClient {
  constructor({ apiKey = null, baseUrl = "https://omnicoreapi.onrender.com" } = {}) {
    this.apiKey = apiKey;
    this.baseUrl = baseUrl.replace(/\/+$/, "");
  }

  async _request(method, path, { params = null, body = null } = {}) {
    const url = new URL(`${this.baseUrl}${path}`);
    if (params) {
      for (const [k, v] of Object.entries(params)) {
        if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
      }
    }
    const headers = { Accept: "application/json" };
    if (this.apiKey) headers.Authorization = `Bearer ${this.apiKey}`;
    if (body !== null) headers["Content-Type"] = "application/json";

    const res = await fetch(url.toString(), {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new OmniCoreError(res.status, data.detail || data.message || res.statusText);
    }
    return data;
  }

  health() {
    return this._request("GET", "/health");
  }

  listDatasets({ domain = null, search = null, page = 1, pageSize = 20 } = {}) {
    return this._request("GET", "/api/v1/datasets", {
      params: { domain, search, page, page_size: pageSize },
    });
  }

  getDataset(slug) {
    return this._request("GET", `/api/v1/datasets/${slug}`);
  }

  queryData(slug, { page = 1, pageSize = 20 } = {}) {
    return this._request("GET", `/api/v1/datasets/${slug}/data`, {
      params: { page, page_size: pageSize },
    });
  }

  buildpilot(projectIdea) {
    return this._request("POST", "/api/v1/buildpilot/analyze", {
      body: { input: projectIdea },
    });
  }

  queryMyDataset(slug, { page = 1, pageSize = 20 } = {}) {
    return this._request("GET", `/api/v1/my-datasets/${slug}/data`, {
      params: { page, page_size: pageSize },
    });
  }

  mcpCall(method, params = {}, id = 1) {
    return this._request("POST", "/mcp", {
      body: { jsonrpc: "2.0", id, method, params },
    });
  }
}
