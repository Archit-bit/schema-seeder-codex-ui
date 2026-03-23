# Schema Seeder Codex UI

Local web UI for seeding existing FastAPI `POST` endpoints without adding bulk APIs.

You paste a Pydantic schema, point the tool at a local FastAPI app, and it:

1. Detects the matching `POST` route from `openapi.json` when possible
2. Uses your local `codex` CLI login to generate valid JSON records
3. Hands those records to a local seeder script
4. Posts them into your running backend

## What Is Included

- `schema_seeder_ui/app.py`
  - FastAPI web UI
  - Codex-backed record generation
  - path auto-detection from OpenAPI
- `seed_from_openapi.py`
  - reusable CLI seeder
  - OpenAPI-driven payload generation
  - direct payload posting via `--payload-json` or `--payload-file`

## Requirements

- Python 3.10+
- `codex` CLI installed and logged in
- A local FastAPI backend running with OpenAPI enabled

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## Start The UI

```bash
uvicorn schema_seeder_ui.app:app --host 127.0.0.1 --port 8505
```

Open:

```text
http://127.0.0.1:8505
```

## How To Use The UI

1. Start your FastAPI backend locally.
2. Open the UI at `http://127.0.0.1:8505`.
3. Paste your Pydantic schema.
4. Enter the backend host and port.
5. Leave `Path` empty to auto-detect from `openapi.json`, or fill it manually.
6. Click `Generate And Seed`.

If you want to preview without sending requests, enable `dry run` in the UI.

## Example

Schema:

```python
from pydantic import BaseModel, HttpUrl

class TechStack(BaseModel):
    id: int
    name: str
    category: str
    priority: int
    is_started: bool
    docs_url: HttpUrl
```

Backend:

```text
http://127.0.0.1:8090
```

The UI can detect `/techstack`, generate records through `codex exec`, and post them.

## How To Use The Seeder Script Directly

Preview generated payloads from OpenAPI:

```bash
python3 seed_from_openapi.py \
  --spec http://127.0.0.1:8090/openapi.json \
  --path /techstack \
  --dry-run
```

Post generated payloads from OpenAPI:

```bash
python3 seed_from_openapi.py \
  --spec http://127.0.0.1:8090/openapi.json \
  --path /techstack \
  --count 5
```

Post exact payloads from a file:

```bash
python3 seed_from_openapi.py \
  --base-url http://127.0.0.1:8090 \
  --path /techstack \
  --payload-file payloads.json
```

Example `payloads.json`:

```json
[
  {
    "id": 1,
    "name": "FastAPI",
    "category": "backend",
    "priority": 1,
    "is_started": true,
    "docs_url": "https://fastapi.tiangolo.com/"
  }
]
```

## Notes

- The UI does not require an API key field.
- It does require that your local `codex` CLI session is already authenticated.
- This is not offline. `codex exec` still contacts the Codex backend.
