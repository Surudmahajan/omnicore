# OmniCore Mini-SDKs (Ecosystem Ready)

Zero-dependency clients for connecting sibling apps in your ecosystem to either OmniCore Cloud (`https://omnicoreapi.onrender.com`) or a local `OmniCore.exe` instance (`http://127.0.0.1:<port>`).

## Python
```python
from omnicore_client import OmniCoreClient

client = OmniCoreClient(api_key="omni_...", base_url="https://omnicoreapi.onrender.com")
rows = client.query_data("world-countries", page=1, page_size=10)
```

## JavaScript (Node 18+ / ESM)
```js
import { OmniCoreClient } from "./omnicore.mjs";

const client = new OmniCoreClient({ apiKey: "omni_..." });
const rows = await client.queryData("cisa-kev-vulnerabilities", { page: 1, pageSize: 10 });
```

## Least-Privilege API Key Scopes
Mint scoped API keys via `POST /api/v1/auth/api-keys` with:
- `datasets:read`
- `buildpilot:use`
- `extractor:write`
- `mcp:access`
