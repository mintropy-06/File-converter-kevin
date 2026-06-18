# Office → PDF Converter

A small self-hosted microservice that converts office documents to PDF using
**LibreOffice headless**. Single endpoint, Dockerized, designed to be called
from automation tools like n8n.

## Endpoints

| Method | Path       | Description                                              |
|--------|------------|----------------------------------------------------------|
| POST   | `/convert` | Multipart file upload → PDF download (or base64 JSON).   |
| GET    | `/health`  | Liveness check → `{"status": "ok"}`.                     |

**Supported input formats:** `.xls .xlsx .doc .docx .ppt .pptx .csv .odt .ods .odp`

Unsupported extensions return **HTTP 400**. Conversion failures (including the
120 s timeout) return **HTTP 500** with the LibreOffice stderr in the detail.

## Build

```bash
docker build -t office-to-pdf .
```

## Run

```bash
# Basic
docker run -d --name office-to-pdf -p 8000:8000 office-to-pdf

# With an API key required on /convert
docker run -d --name office-to-pdf -p 8000:8000 \
  -e API_KEY=super-secret-key \
  office-to-pdf
```

### Environment variables

| Variable          | Default    | Purpose                                                       |
|-------------------|------------|---------------------------------------------------------------|
| `API_KEY`         | *(unset)*  | If set, `/convert` requires a matching `X-API-Key` header. If unset, the check is skipped. |
| `CONVERT_TIMEOUT` | `120`      | Subprocess timeout (seconds) for a single conversion.         |
| `SOFFICE_BIN`     | `soffice`  | Path/name of the LibreOffice binary.                          |

On startup the service runs one throwaway conversion to **pre-warm**
LibreOffice, so the first real request isn't slow.

## Test

```bash
# Health
curl http://127.0.0.1:8000/health
# -> {"status":"ok"}

# Convert and download the resulting PDF, preserving the base filename.
curl -X POST http://127.0.0.1:8000/convert \
  -F "file=@/path/to/report.xlsx" \
  -o report.pdf

# With an API key
curl -X POST http://127.0.0.1:8000/convert \
  -H "X-API-Key: super-secret-key" \
  -F "file=@/path/to/report.xlsx" \
  -o report.pdf

# Unsupported type -> 400
curl -i -X POST http://127.0.0.1:8000/convert -F "file=@notes.txt"
```

### Base64 response mode

Pass `response_mode=base64` (query param) to get JSON instead of a binary
download. The PDF comes back base64-encoded — easier to handle in some n8n
workflows than a binary body.

```bash
curl -X POST "http://127.0.0.1:8000/convert?response_mode=base64" \
  -F "file=@/path/to/report.xlsx"
# -> {"filename":"report.pdf","content_type":"application/pdf","data":"JVBERi0..."}
```

## Calling this from n8n (Hostinger VPS notes)

A few deployment gotchas worth knowing:

- **Use the raw IPv4 address, not a hostname.** Docker publishes ports on IPv4
  only by default. If n8n calls a hostname that resolves to IPv6 (e.g.
  `localhost` → `::1`), you'll get `connection refused`. Point the HTTP Request
  node at the explicit IPv4 address, e.g. `http://1.2.3.4:8000/convert` (or
  `http://127.0.0.1:8000/convert` if n8n runs on the same host).

- **Raise the HTTP Request node timeout.** Conversions can take a while. Set the
  node timeout to **at least 120,000 ms** so it doesn't abort before the
  service's own 120 s subprocess timeout.

- **Binary vs. base64.** For binary download mode, configure the HTTP Request
  node to receive the response as a file/binary. If that's awkward in your
  workflow, use `?response_mode=base64` and decode the `data` field with a
  *Convert to File* (Move Binary Data) node — n8n handles base64 JSON cleanly.

- **API key.** If you set `API_KEY`, add an `X-API-Key` header in the n8n node
  matching the value.

## Notes on robustness / concurrency

- Each request gets its own UUID-named temp directory, removed after the
  response is sent (via a Starlette background task for the file download, or
  immediately after encoding for base64 mode).
- Each conversion uses a **unique LibreOffice user profile**
  (`-env:UserInstallation`) to avoid shared-profile corruption, *and*
  conversions are serialized with an async lock as a second safety net.
- The container runs a single uvicorn worker; scale by running more containers
  behind a load balancer rather than adding workers.
