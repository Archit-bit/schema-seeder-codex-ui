#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error, request

import anyio
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEED_SCRIPT = PROJECT_ROOT / "seed_from_openapi.py"
DEFAULT_MODEL = "gpt-5.4"


app = FastAPI(title="Schema Seeder UI")


class SeedUIRequest(BaseModel):
    schema_text: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    host: str = "127.0.0.1"
    path: str | None = None
    count: int = Field(default=5, ge=1, le=50)
    model: str = DEFAULT_MODEL
    method: str = "post"
    dry_run: bool = False


@dataclass
class PathCandidate:
    path: str
    score: int
    reasons: list[str]


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return INDEX_HTML


@app.post("/api/seed")
async def generate_and_seed(payload: SeedUIRequest) -> dict[str, Any]:
    try:
        return await anyio.to_thread.run_sync(run_workflow, payload)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail=f"Seeder timed out: {exc}") from exc
    except Exception as exc:  # pragma: no cover - final safety net
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def run_workflow(payload: SeedUIRequest) -> dict[str, Any]:
    schema_text = payload.schema_text.strip()
    if not schema_text:
        raise ValueError("Paste a Pydantic schema first.")

    if not SEED_SCRIPT.exists():
        raise RuntimeError(f"Seeder script not found at {SEED_SCRIPT}")

    base_url = f"http://{payload.host}:{payload.port}"
    openapi_spec: dict[str, Any] | None = None
    detection_reason = "Path was provided manually."

    if payload.path and payload.path.strip():
        target_path = normalize_path(payload.path)
    else:
        openapi_spec = fetch_openapi_spec(base_url)
        target_path, detection_reason = detect_post_path(openapi_spec, schema_text)

    records = generate_records_with_codex(
        schema_text=schema_text,
        count=payload.count,
        target_path=target_path,
        model=payload.model,
    )

    seeder_result = run_seed_script(
        base_url=base_url,
        target_path=target_path,
        records=records,
        method=payload.method,
        dry_run=payload.dry_run,
    )

    return {
        "base_url": base_url,
        "path": target_path,
        "path_reason": detection_reason,
        "model": payload.model,
        "record_count": len(records),
        "records": records,
        "command": seeder_result["command"],
        "exit_code": seeder_result["exit_code"],
        "stdout": seeder_result["stdout"],
        "stderr": seeder_result["stderr"],
    }


def generate_records_with_codex(
    schema_text: str,
    count: int,
    target_path: str,
    model: str,
) -> list[dict[str, Any]]:
    prompt = (
        "Generate JSON request bodies for a FastAPI practice backend.\n"
        f"Target endpoint: POST {target_path}\n"
        f"Generate exactly {count} records.\n"
        "Return only valid JSON matching the provided output schema.\n"
        "Each item in the records array must be a JSON object serialized as a string.\n"
        "Use concrete realistic values, not placeholders.\n"
        "Use unique values for id, email, username, phone, slug, title, and URL-like fields when relevant.\n"
        "Make sure URLs, emails, and typed fields are valid for Pydantic validation.\n\n"
        "Pydantic schema:\n"
        f"{schema_text}\n"
    )

    output_schema = {
        "type": "object",
        "properties": {
            "records": {
                "type": "array",
                "minItems": count,
                "maxItems": count,
                "items": {
                    "type": "string",
                },
            }
        },
        "required": ["records"],
        "additionalProperties": False,
    }

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as schema_handle:
        json.dump(output_schema, schema_handle, ensure_ascii=False)
        schema_path = schema_handle.name

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as output_handle:
        output_path = output_handle.name

    command = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        schema_path,
        "-o",
        output_path,
        "-m",
        model,
        prompt,
    ]

    try:
        completed = subprocess.run(
            command,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "Codex generation failed."
            raise RuntimeError(detail)

        try:
            parsed = json.loads(Path(output_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            detail = completed.stdout.strip() or completed.stderr.strip() or "Codex output could not be parsed."
            raise RuntimeError(detail) from exc
    finally:
        Path(schema_path).unlink(missing_ok=True)
        Path(output_path).unlink(missing_ok=True)

    raw_records = parsed.get("records")
    if not isinstance(raw_records, list) or not raw_records:
        raise RuntimeError("Codex did not return a non-empty records array.")
    if len(raw_records) != count:
        raise RuntimeError(f"Codex returned {len(raw_records)} records, expected {count}.")

    records: list[dict[str, Any]] = []
    for index, item in enumerate(raw_records, start=1):
        if not isinstance(item, str):
            raise RuntimeError("Each generated record must be returned as a JSON string.")
        try:
            parsed_item = json.loads(item)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Record {index} was not valid JSON: {item}") from exc
        if not isinstance(parsed_item, dict):
            raise RuntimeError(f"Record {index} did not decode to a JSON object.")
        records.append(parsed_item)

    return records


def run_seed_script(
    base_url: str,
    target_path: str,
    records: list[dict[str, Any]],
    method: str,
    dry_run: bool,
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(records, handle, indent=2, ensure_ascii=False)
        payload_path = handle.name

    command = [
        sys.executable,
        str(SEED_SCRIPT),
        "--base-url",
        base_url,
        "--path",
        target_path,
        "--method",
        method,
        "--payload-file",
        payload_path,
        "--show-response-body",
    ]
    if dry_run:
        command.append("--dry-run")

    try:
        completed = subprocess.run(
            command,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        Path(payload_path).unlink(missing_ok=True)

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "Seeder script failed."
        raise ValueError(detail)

    display_command = list(command)
    if "--payload-file" in display_command:
        payload_index = display_command.index("--payload-file") + 1
        if payload_index < len(display_command):
            display_command[payload_index] = "<tempfile>"

    return {
        "command": " ".join(display_command),
        "exit_code": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


def fetch_openapi_spec(base_url: str) -> dict[str, Any]:
    try:
        with request.urlopen(f"{base_url}/openapi.json", timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        raise ValueError(f"Could not fetch {base_url}/openapi.json: HTTP {exc.code}") from exc
    except error.URLError as exc:
        raise ValueError(f"Could not fetch {base_url}/openapi.json: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{base_url}/openapi.json did not return valid JSON.") from exc

    if not isinstance(payload, dict):
        raise ValueError("OpenAPI document must be a JSON object.")
    return payload


def detect_post_path(spec: dict[str, Any], schema_text: str) -> tuple[str, str]:
    class_name = extract_class_name(schema_text)
    field_names = extract_field_names(schema_text)
    candidates: list[PathCandidate] = []

    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        operation = methods.get("post")
        if not isinstance(operation, dict):
            continue

        schema = get_request_schema(spec, operation)
        if schema is None:
            continue

        score = 0
        reasons: list[str] = []
        ref_name = schema.get("_schema_name")
        if class_name and ref_name and slugify(class_name) == slugify(ref_name):
            score += 100
            reasons.append(f"schema ref matches {class_name}")

        last_segment = path.strip("/").split("/")[-1] if path.strip("/") else ""
        if class_name and singularize(slugify(last_segment)) == singularize(slugify(class_name)):
            score += 35
            reasons.append("path name matches model name")

        property_names = set(schema.get("properties", {}).keys())
        overlap = len(property_names & field_names)
        if overlap:
            score += overlap * 6
            reasons.append(f"{overlap} field names overlap")

        if score > 0:
            candidates.append(PathCandidate(path=path, score=score, reasons=reasons))

    if not candidates:
        post_paths = [
            normalize_path(path)
            for path, methods in spec.get("paths", {}).items()
            if isinstance(methods, dict) and "post" in methods
        ]
        if len(post_paths) == 1:
            return post_paths[0], "Only one POST path exists in openapi.json."
        options = ", ".join(sorted(post_paths)) or "none"
        raise ValueError(f"Could not auto-detect a POST path. Fill the path manually. Options: {options}")

    candidates.sort(key=lambda item: item.score, reverse=True)
    if len(candidates) > 1 and candidates[0].score == candidates[1].score:
        tied = ", ".join(f"{candidate.path} ({'; '.join(candidate.reasons)})" for candidate in candidates[:3])
        raise ValueError(f"Path detection is ambiguous. Fill the path manually. Top matches: {tied}")

    winner = candidates[0]
    return normalize_path(winner.path), "; ".join(winner.reasons)


def get_request_schema(spec: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any] | None:
    request_body = operation.get("requestBody")
    if not isinstance(request_body, dict):
        return None

    content = request_body.get("content", {})
    if not isinstance(content, dict):
        return None

    for content_type in ("application/json", "application/x-www-form-urlencoded"):
        media = content.get(content_type)
        if not isinstance(media, dict):
            continue
        schema = media.get("schema")
        if not isinstance(schema, dict):
            continue
        resolved = resolve_schema(spec, schema)
        ref_name = schema.get("$ref", "").split("/")[-1] if "$ref" in schema else None
        resolved["_schema_name"] = ref_name
        return resolved
    return None


def resolve_schema(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" not in schema:
        return dict(schema)

    ref = schema["$ref"]
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return {}

    current: Any = spec
    for part in ref.lstrip("#/").split("/"):
        if not isinstance(current, dict) or part not in current:
            return {}
        current = current[part]

    if isinstance(current, dict):
        return dict(current)
    return {}


def extract_class_name(schema_text: str) -> str | None:
    match = re.search(r"class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*BaseModel\s*\)\s*:", schema_text)
    return match.group(1) if match else None


def extract_field_names(schema_text: str) -> set[str]:
    field_names: set[str] = set()
    for line in schema_text.splitlines():
        match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*[^=]+", line)
        if match:
            field_names.add(match.group(1))
    return field_names


def normalize_path(path: str) -> str:
    return "/" + path.strip().lstrip("/")


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def singularize(value: str) -> str:
    if value.endswith("ies"):
        return value[:-3] + "y"
    if value.endswith("s") and len(value) > 1:
        return value[:-1]
    return value


INDEX_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Schema Seeder UI</title>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&family=IBM+Plex+Mono:wght@400;500&display=swap');

    :root {
      --ink: #102029;
      --muted: #5a6a72;
      --paper: rgba(255, 251, 244, 0.92);
      --panel: rgba(255, 255, 255, 0.78);
      --line: rgba(16, 32, 41, 0.12);
      --accent: #f15a29;
      --accent-deep: #c63d14;
      --accent-soft: rgba(241, 90, 41, 0.14);
      --sea: #0f766e;
      --danger: #a61b1b;
      --shadow: 0 24px 60px rgba(16, 32, 41, 0.16);
      --radius: 24px;
    }

    * { box-sizing: border-box; }

    body {
      margin: 0;
      min-height: 100vh;
      font-family: "Space Grotesk", "Avenir Next", sans-serif;
      color: var(--ink);
      background:
        radial-gradient(circle at top left, rgba(241, 90, 41, 0.18), transparent 30%),
        radial-gradient(circle at top right, rgba(15, 118, 110, 0.22), transparent 28%),
        linear-gradient(135deg, #f7ead7 0%, #f1f6f5 55%, #fffdfa 100%);
      padding: 28px;
    }

    .shell {
      max-width: 1200px;
      margin: 0 auto;
      display: grid;
      gap: 24px;
    }

    .hero, .panel {
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      box-shadow: var(--shadow);
      backdrop-filter: blur(16px);
    }

    .hero {
      overflow: hidden;
      position: relative;
      padding: 28px;
    }

    .hero::after {
      content: "";
      position: absolute;
      inset: auto -5% -35% auto;
      width: 260px;
      height: 260px;
      background: radial-gradient(circle, rgba(241, 90, 41, 0.18), transparent 68%);
      transform: rotate(12deg);
      pointer-events: none;
    }

    .eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 10px;
      padding: 8px 14px;
      border-radius: 999px;
      background: rgba(16, 32, 41, 0.06);
      color: var(--muted);
      font-size: 0.86rem;
      letter-spacing: 0.04em;
      text-transform: uppercase;
    }

    h1 {
      margin: 18px 0 10px;
      font-size: clamp(2rem, 5vw, 4rem);
      line-height: 0.94;
      max-width: 10ch;
    }

    .hero p {
      max-width: 62ch;
      margin: 0;
      color: var(--muted);
      font-size: 1.02rem;
      line-height: 1.6;
    }

    .grid {
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) minmax(320px, 0.85fr);
      gap: 24px;
    }

    .panel {
      padding: 24px;
    }

    form {
      display: grid;
      gap: 18px;
    }

    .row {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }

    .row.triple {
      grid-template-columns: 1fr 1fr 1fr;
    }

    label {
      display: grid;
      gap: 8px;
      font-size: 0.92rem;
      color: var(--muted);
    }

    input, textarea, select {
      width: 100%;
      border: 1px solid rgba(16, 32, 41, 0.14);
      border-radius: 18px;
      padding: 14px 15px;
      font: inherit;
      color: var(--ink);
      background: var(--panel);
      transition: border-color 140ms ease, transform 140ms ease, box-shadow 140ms ease;
    }

    input:focus, textarea:focus, select:focus {
      outline: none;
      border-color: rgba(241, 90, 41, 0.68);
      box-shadow: 0 0 0 4px rgba(241, 90, 41, 0.14);
      transform: translateY(-1px);
    }

    textarea {
      min-height: 300px;
      resize: vertical;
      font-family: "IBM Plex Mono", monospace;
      font-size: 0.9rem;
      line-height: 1.55;
    }

    .hint {
      font-size: 0.82rem;
      color: var(--muted);
      line-height: 1.5;
    }

    .toggle {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 12px 14px;
      border-radius: 18px;
      background: rgba(16, 32, 41, 0.04);
    }

    .toggle input {
      width: 18px;
      height: 18px;
      margin: 0;
    }

    button {
      border: 0;
      border-radius: 999px;
      padding: 15px 22px;
      font: inherit;
      font-weight: 700;
      background: linear-gradient(135deg, var(--accent), #ff885c);
      color: white;
      cursor: pointer;
      box-shadow: 0 14px 28px rgba(241, 90, 41, 0.28);
      transition: transform 160ms ease, box-shadow 160ms ease, filter 160ms ease;
    }

    button:hover {
      transform: translateY(-1px);
      box-shadow: 0 18px 34px rgba(241, 90, 41, 0.32);
      filter: saturate(1.06);
    }

    button:disabled {
      cursor: wait;
      opacity: 0.75;
      transform: none;
    }

    .result {
      display: grid;
      gap: 14px;
    }

    .status {
      padding: 14px 16px;
      border-radius: 18px;
      background: rgba(15, 118, 110, 0.1);
      color: var(--sea);
      font-weight: 600;
      min-height: 53px;
    }

    .status.error {
      background: rgba(166, 27, 27, 0.1);
      color: var(--danger);
    }

    .card {
      border: 1px solid var(--line);
      border-radius: 22px;
      overflow: hidden;
      background: rgba(255, 255, 255, 0.72);
    }

    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 14px 16px;
      border-bottom: 1px solid var(--line);
      background: rgba(16, 32, 41, 0.03);
    }

    .card-header strong {
      font-size: 0.96rem;
    }

    .pill {
      padding: 6px 10px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent-deep);
      font-size: 0.78rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }

    pre {
      margin: 0;
      padding: 16px;
      overflow-x: auto;
      font-family: "IBM Plex Mono", monospace;
      font-size: 0.86rem;
      line-height: 1.55;
      background: rgba(16, 32, 41, 0.92);
      color: #f2f5f7;
    }

    .meta {
      display: grid;
      gap: 12px;
      padding: 4px 0 0;
    }

    .meta-row {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 0;
      border-bottom: 1px dashed rgba(16, 32, 41, 0.14);
      font-size: 0.95rem;
    }

    .meta-row:last-child {
      border-bottom: 0;
    }

    .meta-row span:first-child {
      color: var(--muted);
    }

    @media (max-width: 980px) {
      body { padding: 16px; }
      .grid { grid-template-columns: 1fr; }
      .row, .row.triple { grid-template-columns: 1fr; }
      h1 { max-width: 14ch; }
    }
  </style>
</head>
<body>
  <div class="shell">
    <section class="hero">
      <div class="eyebrow">Local FastAPI Seeder</div>
      <h1>Paste schema. Pick port. Seed records.</h1>
      <p>
        This UI uses your local <code>codex</code> CLI login to read the pasted Pydantic schema,
        generate concrete JSON records, then hand those records to the local seeder script so they
        get POSTed into your existing backend. No API key field and no new bulk endpoint required.
      </p>
    </section>

    <div class="grid">
      <section class="panel">
        <form id="seed-form">
          <div class="row triple">
            <label>
              Host
              <input id="host" name="host" value="127.0.0.1" />
            </label>
            <label>
              Port
              <input id="port" name="port" type="number" value="8090" min="1" max="65535" />
            </label>
            <label>
              Count
              <input id="count" name="count" type="number" value="5" min="1" max="50" />
            </label>
          </div>

          <div class="row">
            <label>
              Path
              <input id="path" name="path" placeholder="/techstack" />
              <span class="hint">Leave blank to auto-detect the POST route from <code>openapi.json</code>.</span>
            </label>
            <label>
              Model
              <input id="model" name="model" value="gpt-5.4" />
              <span class="hint">Uses your local <code>codex login</code> session.</span>
            </label>
          </div>

          <label>
            Pydantic Schema
            <textarea id="schema_text" name="schema_text" spellcheck="false">from pydantic import BaseModel, HttpUrl

class TechStack(BaseModel):
    id: int
    name: str
    category: str
    priority: int
    is_started: bool
    docs_url: HttpUrl</textarea>
          </label>

          <label class="toggle">
            <input id="dry_run" name="dry_run" type="checkbox" />
            Preview the generated records and request command without sending the POSTs
          </label>

          <button id="submit-btn" type="submit">Generate And Seed</button>
        </form>
      </section>

      <section class="panel result">
        <div id="status" class="status">Ready.</div>

        <div class="card">
          <div class="card-header">
            <strong>Run Summary</strong>
            <span class="pill">Result</span>
          </div>
          <div class="meta" id="summary" style="padding:16px;">
            <div class="meta-row"><span>Base URL</span><span>Not run yet</span></div>
            <div class="meta-row"><span>Path</span><span>Not run yet</span></div>
            <div class="meta-row"><span>Model</span><span>Not run yet</span></div>
            <div class="meta-row"><span>Records</span><span>Not run yet</span></div>
          </div>
        </div>

        <div class="card">
          <div class="card-header">
            <strong>Generated Records</strong>
            <span class="pill">JSON</span>
          </div>
          <pre id="records-output">[]</pre>
        </div>

        <div class="card">
          <div class="card-header">
            <strong>Seeder Output</strong>
            <span class="pill">CLI</span>
          </div>
          <pre id="cli-output">No run yet.</pre>
        </div>
      </section>
    </div>
  </div>

  <script>
    const form = document.getElementById("seed-form");
    const submitBtn = document.getElementById("submit-btn");
    const statusBox = document.getElementById("status");
    const summary = document.getElementById("summary");
    const recordsOutput = document.getElementById("records-output");
    const cliOutput = document.getElementById("cli-output");

    function setStatus(message, isError = false) {
      statusBox.textContent = message;
      statusBox.classList.toggle("error", isError);
    }

    function updateSummary(data) {
      summary.innerHTML = `
        <div class="meta-row"><span>Base URL</span><span>${escapeHtml(data.base_url ?? "-")}</span></div>
        <div class="meta-row"><span>Path</span><span>${escapeHtml(data.path ?? "-")}</span></div>
        <div class="meta-row"><span>Reason</span><span>${escapeHtml(data.path_reason ?? "-")}</span></div>
        <div class="meta-row"><span>Model</span><span>${escapeHtml(data.model ?? "-")}</span></div>
        <div class="meta-row"><span>Records</span><span>${escapeHtml(String(data.record_count ?? 0))}</span></div>
      `;
    }

    function escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
    }

    function stringifyError(detail) {
      if (typeof detail === "string") return detail;
      if (detail && typeof detail === "object") return JSON.stringify(detail, null, 2);
      return "Request failed.";
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();

      const body = {
        host: document.getElementById("host").value.trim() || "127.0.0.1",
        port: Number(document.getElementById("port").value),
        count: Number(document.getElementById("count").value),
        path: document.getElementById("path").value.trim() || null,
        model: document.getElementById("model").value.trim() || "gpt-5.4",
        schema_text: document.getElementById("schema_text").value,
        dry_run: document.getElementById("dry_run").checked,
        method: "post"
      };

      submitBtn.disabled = true;
      setStatus("Calling Codex and preparing records...");
      cliOutput.textContent = "Running...";
      recordsOutput.textContent = "[]";

      try {
        const response = await fetch("/api/seed", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body)
        });

        const data = await response.json();
        if (!response.ok) {
          throw new Error(stringifyError(data.detail));
        }

        updateSummary(data);
        recordsOutput.textContent = JSON.stringify(data.records, null, 2);
        cliOutput.textContent = [data.command, "", data.stdout, data.stderr].filter(Boolean).join("\\n");
        setStatus(data.exit_code === 0 ? "Seed run completed." : "Seed run finished with a non-zero exit code.", data.exit_code !== 0);
      } catch (error) {
        setStatus(error.message || "Request failed.", true);
        cliOutput.textContent = error.message || "Request failed.";
      } finally {
        submitBtn.disabled = false;
      }
    });
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("schema_seeder_ui.app:app", host="127.0.0.1", port=8505, reload=False)
