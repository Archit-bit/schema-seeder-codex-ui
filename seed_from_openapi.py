#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import random
import sys
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib import parse, request
from urllib.error import HTTPError, URLError


JSONValue = Any


@dataclass
class RequestResult:
    status: int
    body: str


class SeedError(Exception):
    pass


class SchemaGenerator:
    def __init__(
        self,
        spec: dict[str, Any],
        rng: random.Random,
        optional_rate: float,
        array_items: int,
        use_examples: bool,
        max_depth: int = 4,
    ) -> None:
        self.spec = spec
        self.rng = rng
        self.optional_rate = optional_rate
        self.array_items = max(1, array_items)
        self.use_examples = use_examples
        self.max_depth = max_depth
        self.value_counter = 0
        self.integer_sequences: dict[str, int] = {}

    def generate(
        self,
        schema: dict[str, Any],
        field_name: str = "value",
        depth: int = 0,
        seen_refs: tuple[str, ...] = (),
    ) -> JSONValue:
        schema = self._resolve_schema(schema, seen_refs)
        if self.use_examples:
            example_value = self._pick_example(schema)
            if example_value is not None:
                return deepcopy(example_value)

        if depth >= self.max_depth:
            return self._fallback_for_depth(schema)

        nullable = bool(schema.get("nullable"))

        if "const" in schema:
            return schema["const"]

        enum_values = schema.get("enum")
        if enum_values:
            return deepcopy(self.rng.choice(enum_values))

        if "allOf" in schema:
            merged = {}
            for item in schema["allOf"]:
                resolved = self._resolve_schema(item, seen_refs)
                merged = self._merge_schema_dicts(merged, resolved)
            return self.generate(merged, field_name=field_name, depth=depth, seen_refs=seen_refs)

        if "anyOf" in schema or "oneOf" in schema:
            options = schema.get("anyOf") or schema.get("oneOf") or []
            non_null = [item for item in options if not self._schema_is_null(item)]
            if nullable and self.rng.random() < 0.15:
                return None
            chosen = self.rng.choice(non_null or options or [{}])
            return self.generate(chosen, field_name=field_name, depth=depth, seen_refs=seen_refs)

        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            non_null = [item for item in schema_type if item != "null"]
            if "null" in schema_type and self.rng.random() < 0.15:
                return None
            schema_type = non_null[0] if non_null else "null"

        if not schema_type:
            if "properties" in schema or "additionalProperties" in schema:
                schema_type = "object"
            elif "items" in schema:
                schema_type = "array"
            else:
                schema_type = "string"

        if nullable and self.rng.random() < 0.15:
            return None

        if schema_type == "object":
            return self._generate_object(schema, depth, seen_refs)
        if schema_type == "array":
            return self._generate_array(schema, field_name, depth, seen_refs)
        if schema_type == "integer":
            return self._generate_integer(schema, field_name)
        if schema_type == "number":
            return self._generate_number(schema, field_name)
        if schema_type == "boolean":
            return self._generate_boolean(field_name)
        if schema_type == "null":
            return None

        return self._generate_string(schema, field_name)

    def _generate_object(
        self,
        schema: dict[str, Any],
        depth: int,
        seen_refs: tuple[str, ...],
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))

        for prop_name, prop_schema in properties.items():
            prop_schema = self._resolve_schema(prop_schema, seen_refs)
            if prop_schema.get("readOnly"):
                continue

            include = prop_name in required
            if not include and properties:
                include = self.rng.random() < self.optional_rate

            if not include:
                continue

            result[prop_name] = self.generate(
                prop_schema,
                field_name=prop_name,
                depth=depth + 1,
                seen_refs=seen_refs,
            )

        additional = schema.get("additionalProperties")
        if additional and additional is not True and not result:
            result["extra_field"] = self.generate(
                additional,
                field_name="extra_field",
                depth=depth + 1,
                seen_refs=seen_refs,
            )

        if not result and properties:
            first_name = next(iter(properties))
            result[first_name] = self.generate(
                properties[first_name],
                field_name=first_name,
                depth=depth + 1,
                seen_refs=seen_refs,
            )

        return result

    def _generate_array(
        self,
        schema: dict[str, Any],
        field_name: str,
        depth: int,
        seen_refs: tuple[str, ...],
    ) -> list[Any]:
        items_schema = schema.get("items", {})
        min_items = schema.get("minItems", 1)
        max_items = schema.get("maxItems")
        size = max(min_items, self.array_items)
        if isinstance(max_items, int):
            size = min(size, max_items)
        size = max(1, size)
        return [
            self.generate(
                items_schema,
                field_name=self._singularize(field_name),
                depth=depth + 1,
                seen_refs=seen_refs,
            )
            for _ in range(size)
        ]

    def _generate_integer(self, schema: dict[str, Any], field_name: str) -> int:
        minimum = self._numeric_bound(schema, "minimum", "exclusiveMinimum", fallback=1)
        maximum = self._numeric_bound(schema, "maximum", "exclusiveMaximum", fallback=1000)
        if maximum < minimum:
            maximum = minimum

        lower_name = field_name.lower()
        if lower_name.endswith("id") or lower_name == "id":
            start = int(max(1, minimum))
            next_value = self.integer_sequences.get(lower_name, start - 1) + 1
            if next_value > int(maximum):
                next_value = int(maximum)
            self.integer_sequences[lower_name] = next_value
            return next_value
        if "priority" in lower_name:
            return self._bounded_choice(minimum, maximum, 1, 5)
        if "age" in lower_name:
            return self._bounded_choice(minimum, maximum, 18, 70)
        if any(token in lower_name for token in ("count", "total", "qty", "quantity")):
            return self._bounded_choice(minimum, maximum, 1, 25)
        return self.rng.randint(int(minimum), int(maximum))

    def _generate_number(self, schema: dict[str, Any], field_name: str) -> float:
        minimum = float(self._numeric_bound(schema, "minimum", "exclusiveMinimum", fallback=1.0))
        maximum = float(self._numeric_bound(schema, "maximum", "exclusiveMaximum", fallback=1000.0))
        if maximum < minimum:
            maximum = minimum

        lower_name = field_name.lower()
        if any(token in lower_name for token in ("price", "amount", "total", "cost")):
            value = self.rng.uniform(max(minimum, 1.0), min(maximum, 9999.0))
            return round(value, 2)

        return round(self.rng.uniform(minimum, maximum), 2)

    def _generate_boolean(self, field_name: str) -> bool:
        lower_name = field_name.lower()
        if lower_name.startswith("is_") or lower_name.startswith("has_"):
            return True
        if lower_name.startswith("is") or lower_name.startswith("has"):
            return True
        return self.rng.choice([True, False])

    def _generate_string(self, schema: dict[str, Any], field_name: str) -> str:
        fmt = schema.get("format", "")
        lower_name = field_name.lower()
        token = self._next_counter()

        if fmt == "email" or "email" in lower_name:
            return f"user{token}@example.com"
        if fmt in {"uri", "url", "httpurl"} or any(token in lower_name for token in ("url", "uri", "link")):
            slug = self._slugify(field_name)
            return f"https://example.com/{slug}/{token}"
        if fmt == "uuid":
            return str(uuid.uuid4())
        if fmt == "date":
            return (date.today() + timedelta(days=self.rng.randint(0, 30))).isoformat()
        if fmt == "date-time":
            dt = datetime.now(timezone.utc) + timedelta(minutes=self.rng.randint(0, 5000))
            return dt.isoformat()
        if fmt == "time":
            return f"{self.rng.randint(0, 23):02d}:{self.rng.randint(0, 59):02d}:{self.rng.randint(0, 59):02d}"
        if fmt == "ipv4":
            return f"10.{self.rng.randint(0, 255)}.{self.rng.randint(0, 255)}.{self.rng.randint(1, 254)}"
        if fmt == "ipv6":
            return "2001:db8::1"
        if fmt == "byte":
            return base64.b64encode(uuid.uuid4().bytes).decode("ascii")
        if fmt == "password":
            return f"Pass{token}!"

        if lower_name.endswith("name") or lower_name == "name":
            return f"Sample {field_name.replace('_', ' ').title()} {token}"
        if "title" in lower_name:
            return f"Sample Title {token}"
        if any(token in lower_name for token in ("description", "content", "message", "summary")):
            return f"Sample text for {field_name} {self._next_counter()}"
        if "category" in lower_name:
            return self.rng.choice(["backend", "frontend", "database", "devops"])
        if "status" in lower_name:
            return self.rng.choice(["pending", "active", "done"])
        if "phone" in lower_name or "mobile" in lower_name:
            return f"+1555{(token % 10_000_000):07d}"
        if "username" in lower_name:
            return f"user_{token}"

        min_length = schema.get("minLength", 3)
        max_length = schema.get("maxLength", 24)
        if max_length < min_length:
            max_length = min_length
        base = f"{self._slugify(field_name)}-{token}"
        if len(base) < min_length:
            base = base + ("x" * (min_length - len(base)))
        return base[:max_length]

    def _resolve_schema(
        self,
        schema: dict[str, Any],
        seen_refs: tuple[str, ...],
    ) -> dict[str, Any]:
        if "$ref" not in schema:
            return schema

        ref = schema["$ref"]
        if ref in seen_refs:
            return {}

        resolved = deepcopy(self._resolve_ref(ref))
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        return self._merge_schema_dicts(resolved, siblings)

    def _resolve_ref(self, ref: str) -> dict[str, Any]:
        if not ref.startswith("#/"):
            raise SeedError(f"Only local OpenAPI refs are supported, got {ref!r}")

        current: Any = self.spec
        for part in ref.lstrip("#/").split("/"):
            if part not in current:
                raise SeedError(f"Could not resolve OpenAPI ref {ref!r}")
            current = current[part]

        if not isinstance(current, dict):
            raise SeedError(f"Resolved ref {ref!r} is not a schema object")
        return current

    def _pick_example(self, schema: dict[str, Any]) -> Any | None:
        if "example" in schema:
            return schema["example"]
        if "default" in schema:
            return schema["default"]

        examples = schema.get("examples")
        if isinstance(examples, list) and examples:
            return examples[0]
        if isinstance(examples, dict) and examples:
            first = next(iter(examples.values()))
            if isinstance(first, dict) and "value" in first:
                return first["value"]
            return first

        return None

    def _fallback_for_depth(self, schema: dict[str, Any]) -> JSONValue:
        schema_type = schema.get("type")
        if schema_type == "object" or "properties" in schema:
            return {}
        if schema_type == "array" or "items" in schema:
            return []
        if schema_type == "integer":
            return 1
        if schema_type == "number":
            return 1.0
        if schema_type == "boolean":
            return True
        if schema_type == "null":
            return None
        return "sample"

    def _schema_is_null(self, schema: dict[str, Any]) -> bool:
        if schema.get("type") == "null":
            return True
        return schema.get("enum") == [None]

    def _numeric_bound(
        self,
        schema: dict[str, Any],
        inclusive_key: str,
        exclusive_key: str,
        fallback: int | float,
    ) -> int | float:
        if inclusive_key in schema:
            return schema[inclusive_key]
        if exclusive_key in schema:
            return schema[exclusive_key] + 1 if isinstance(fallback, int) else schema[exclusive_key] + 0.01
        return fallback

    def _bounded_choice(self, minimum: int | float, maximum: int | float, preferred_min: int, preferred_max: int) -> int:
        lower = int(max(minimum, preferred_min))
        upper = int(min(maximum, preferred_max))
        if upper < lower:
            upper = lower
        return self.rng.randint(lower, upper)

    def _merge_schema_dicts(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        merged = deepcopy(base)
        for key, value in override.items():
            if key == "required":
                existing = set(merged.get("required", []))
                merged["required"] = sorted(existing.union(value))
            elif key == "properties":
                properties = deepcopy(merged.get("properties", {}))
                properties.update(value)
                merged["properties"] = properties
            else:
                merged[key] = value
        return merged

    def _slugify(self, value: str) -> str:
        cleaned = "".join(char.lower() if char.isalnum() else "-" for char in value)
        while "--" in cleaned:
            cleaned = cleaned.replace("--", "-")
        return cleaned.strip("-") or "value"

    def _singularize(self, value: str) -> str:
        if value.endswith("ies"):
            return value[:-3] + "y"
        if value.endswith("s") and len(value) > 1:
            return value[:-1]
        return value

    def _next_counter(self) -> int:
        self.value_counter += 1
        return self.value_counter


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate fake request payloads from a FastAPI OpenAPI spec and POST them repeatedly.",
    )
    parser.add_argument(
        "--spec",
        default="http://127.0.0.1:8000/openapi.json",
        help="OpenAPI source URL or local JSON file path.",
    )
    parser.add_argument("--base-url", help="Base URL for requests. Usually inferred from the spec URL.")
    parser.add_argument("--path", required=True, help="OpenAPI path key, for example /users or /techstack.")
    parser.add_argument("--method", default="post", help="HTTP method to call. Default: post.")
    parser.add_argument("--count", type=int, default=1, help="How many requests to send.")
    parser.add_argument("--delay", type=float, default=0.0, help="Delay in seconds between requests.")
    parser.add_argument("--timeout", type=float, default=10.0, help="Request timeout in seconds.")
    parser.add_argument(
        "--array-items",
        type=int,
        default=2,
        help="Default number of items to generate for array fields.",
    )
    parser.add_argument(
        "--optional-rate",
        type=float,
        default=0.35,
        help="Chance to include each optional field. Range: 0.0 to 1.0.",
    )
    parser.add_argument(
        "--content-type",
        help="Force a request body content type, for example application/json.",
    )
    parser.add_argument(
        "--payload-json",
        help="Raw JSON payload to send directly. Can be an object or a list of objects.",
    )
    parser.add_argument(
        "--payload-file",
        help="Path to a JSON file containing either one payload object or a list of payload objects.",
    )
    parser.add_argument(
        "--path-param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Path parameter replacement, for example --path-param user_id=10.",
    )
    parser.add_argument(
        "--query-param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Query string parameter, for example --query-param dry_run=true.",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Additional header, repeat as needed.",
    )
    parser.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        metavar="FIELD=VALUE",
        help="Override generated fields using dotted paths, for example --set user.role=admin.",
    )
    parser.add_argument("--seed", type=int, help="Random seed for repeatable payload generation.")
    parser.add_argument(
        "--no-examples",
        action="store_true",
        help="Ignore example/default values from the OpenAPI spec.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print a generated payload and exit without sending requests.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop on the first non-2xx or non-3xx response.",
    )
    parser.add_argument(
        "--show-response-body",
        action="store_true",
        help="Print response bodies for failed requests.",
    )

    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be at least 1")
    if not 0.0 <= args.optional_rate <= 1.0:
        parser.error("--optional-rate must be between 0.0 and 1.0")
    return args


def main() -> int:
    args = parse_args()
    rng = random.Random(args.seed)
    normalized_path = normalize_path(args.path)
    direct_payloads = load_direct_payloads(args.payload_json, args.payload_file)

    spec: dict[str, Any] | None = None
    content_type: str
    schema: dict[str, Any] | None = None
    media_example: Any | None = None
    if direct_payloads is None:
        spec = load_json(args.spec)
        operation = get_operation(spec, normalized_path, args.method)
        content_type, schema, media_example = get_request_body_schema(operation, args.content_type)
    else:
        content_type = args.content_type or "application/json"
        if content_type not in {"application/json", "application/x-www-form-urlencoded"}:
            raise SeedError(
                "Direct payload mode currently supports only application/json and "
                "application/x-www-form-urlencoded"
            )

    base_url = resolve_base_url(args.base_url, args.spec, spec)
    path_params = parse_key_values(args.path_param, "path-param")
    query_params = parse_key_values(args.query_param, "query-param")
    headers = parse_key_values(args.header, "header")
    overrides = parse_overrides(args.overrides)
    url = build_url(base_url, normalized_path, path_params, query_params)

    generator = SchemaGenerator(
        spec=spec,
        rng=rng,
        optional_rate=args.optional_rate,
        array_items=args.array_items,
        use_examples=not args.no_examples,
    )

    payloads_to_send = prepare_payloads(
        direct_payloads=direct_payloads,
        generator=generator,
        schema=schema,
        path=normalized_path,
        media_example=media_example,
        overrides=overrides,
        count=args.count,
    )

    if args.dry_run:
        if len(payloads_to_send) == 1:
            print_request_preview(args.method, url, content_type, headers, payloads_to_send[0])
        else:
            print(f"{args.method.upper()} {url}")
            print(
                json.dumps(
                    {
                        "headers": {"Content-Type": content_type, **headers},
                        "payload_count": len(payloads_to_send),
                        "payload_preview": payloads_to_send[: min(3, len(payloads_to_send))],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        return 0

    success_count = 0
    total_requests = len(payloads_to_send)
    for index, payload in enumerate(payloads_to_send, start=1):
        result = send_request(
            url=url,
            method=args.method,
            content_type=content_type,
            headers=headers,
            payload=payload,
            timeout=args.timeout,
        )

        ok = 200 <= result.status < 400
        status_label = "OK" if ok else "ERR"
        print(f"[{index}/{total_requests}] {status_label} {result.status}")
        if ok:
            success_count += 1
        elif args.show_response_body and result.body:
            print(result.body)

        if args.fail_fast and not ok:
            break

        if args.delay > 0 and index < total_requests:
            time.sleep(args.delay)

    print(f"Finished: {success_count}/{total_requests} requests succeeded")
    return 0 if success_count == total_requests else 1


def load_json(source: str) -> dict[str, Any]:
    try:
        if source.startswith(("http://", "https://")):
            with request.urlopen(source, timeout=10) as response:
                data = response.read().decode("utf-8")
        else:
            with open(source, "r", encoding="utf-8") as handle:
                data = handle.read()
    except (OSError, URLError) as exc:
        raise SeedError(f"Unable to load OpenAPI document from {source!r}: {exc}") from exc

    try:
        loaded = json.loads(data)
    except json.JSONDecodeError as exc:
        raise SeedError(f"OpenAPI document at {source!r} is not valid JSON: {exc}") from exc

    if not isinstance(loaded, dict):
        raise SeedError("OpenAPI document must be a JSON object")
    return loaded


def get_operation(spec: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    paths = spec.get("paths", {})
    if path not in paths:
        known = ", ".join(sorted(paths.keys())[:10])
        suffix = "..." if len(paths) > 10 else ""
        raise SeedError(f"Path {path!r} not found in OpenAPI spec. Available examples: {known}{suffix}")

    operations = paths[path]
    operation = operations.get(method.lower())
    if not operation:
        available = ", ".join(sorted(operations.keys()))
        raise SeedError(f"Method {method.upper()} is not defined for {path!r}. Available methods: {available}")

    if not isinstance(operation, dict):
        raise SeedError(f"Invalid OpenAPI operation object for {method.upper()} {path}")
    return operation


def get_request_body_schema(
    operation: dict[str, Any],
    forced_content_type: str | None,
) -> tuple[str, dict[str, Any], Any | None]:
    request_body = operation.get("requestBody")
    if not request_body:
        raise SeedError("Selected operation has no requestBody in the OpenAPI spec")

    if "$ref" in request_body:
        raise SeedError("Referenced requestBody objects are not supported yet")

    content = request_body.get("content", {})
    if not content:
        raise SeedError("requestBody.content is empty")

    supported = [item for item in ("application/json", "application/x-www-form-urlencoded") if item in content]
    if forced_content_type:
        if forced_content_type not in content:
            available = ", ".join(content.keys())
            raise SeedError(f"Content type {forced_content_type!r} not found. Available: {available}")
        content_type = forced_content_type
    elif "application/json" in content:
        content_type = "application/json"
    elif supported:
        content_type = supported[0]
    else:
        available = ", ".join(content.keys())
        raise SeedError(
            "This script currently supports application/json and application/x-www-form-urlencoded "
            f"request bodies. Available types: {available}"
        )

    media = content[content_type]
    schema = media.get("schema")
    if not isinstance(schema, dict):
        raise SeedError(f"No schema found for content type {content_type}")

    media_example = pick_media_example(media)
    return content_type, schema, media_example


def pick_media_example(media: dict[str, Any]) -> Any | None:
    if "example" in media:
        return media["example"]

    examples = media.get("examples")
    if isinstance(examples, dict) and examples:
        first = next(iter(examples.values()))
        if isinstance(first, dict) and "value" in first:
            return first["value"]
        return first
    return None


def resolve_base_url(base_url: str | None, spec_source: str, spec: dict[str, Any] | None) -> str:
    if base_url:
        return base_url.rstrip("/")

    if spec:
        servers = spec.get("servers") or []
        if servers:
            server_url = servers[0].get("url")
            if server_url:
                parsed_server = parse.urlparse(server_url)
                if parsed_server.scheme and parsed_server.netloc:
                    return server_url.rstrip("/")
                if spec_source.startswith(("http://", "https://")):
                    parsed_source = parse.urlparse(spec_source)
                    origin = f"{parsed_source.scheme}://{parsed_source.netloc}"
                    return parse.urljoin(origin, server_url).rstrip("/")

    if spec_source.startswith(("http://", "https://")):
        parsed = parse.urlparse(spec_source)
        return f"{parsed.scheme}://{parsed.netloc}"

    raise SeedError("Could not infer a base URL from the OpenAPI source. Use --base-url explicitly.")


def parse_key_values(items: list[str], label: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SeedError(f"Invalid --{label} value {item!r}. Expected KEY=VALUE.")
        key, value = item.split("=", 1)
        parsed[key] = value
    return parsed


def parse_overrides(items: list[str]) -> list[tuple[list[str], Any]]:
    overrides: list[tuple[list[str], Any]] = []
    for item in items:
        if "=" not in item:
            raise SeedError(f"Invalid --set value {item!r}. Expected FIELD=VALUE.")
        path, raw_value = item.split("=", 1)
        overrides.append((path.split("."), parse_override_value(raw_value)))
    return overrides


def parse_override_value(raw_value: str) -> Any:
    lowered = raw_value.lower()
    if lowered in {"true", "false", "null"}:
        return json.loads(lowered)

    try:
        return json.loads(raw_value)
    except json.JSONDecodeError:
        return raw_value


def build_url(
    base_url: str,
    path_template: str,
    path_params: dict[str, str],
    query_params: dict[str, str],
) -> str:
    path_template = normalize_path(path_template)
    rendered_path = path_template
    for key, value in path_params.items():
        rendered_path = rendered_path.replace("{" + key + "}", parse.quote(str(value), safe=""))

    if "{" in rendered_path or "}" in rendered_path:
        raise SeedError(f"Path parameters are still unresolved in {rendered_path!r}. Use --path-param.")

    url = base_url.rstrip("/") + rendered_path
    if query_params:
        url += "?" + parse.urlencode(query_params)
    return url


def build_payload(
    generator: SchemaGenerator,
    schema: dict[str, Any],
    path: str,
    media_example: Any | None,
    overrides: list[tuple[list[str], Any]],
) -> Any:
    if media_example is not None:
        payload = deepcopy(media_example)
    else:
        field_name = path.rstrip("/").split("/")[-1] or "payload"
        payload = generator.generate(schema, field_name=field_name)

    for path_parts, value in overrides:
        apply_override(payload, path_parts, value)
    return payload


def load_direct_payloads(payload_json: str | None, payload_file: str | None) -> Any | None:
    if payload_json and payload_file:
        raise SeedError("Use only one of --payload-json or --payload-file")
    if not payload_json and not payload_file:
        return None

    try:
        if payload_json:
            payload = json.loads(payload_json)
        else:
            with open(payload_file, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        source = "--payload-json" if payload_json else payload_file
        raise SeedError(f"Unable to load payload data from {source!r}: {exc}") from exc

    if not isinstance(payload, (dict, list)):
        raise SeedError("Direct payload input must be either a JSON object or a list of JSON objects")
    return payload


def prepare_payloads(
    direct_payloads: Any | None,
    generator: SchemaGenerator,
    schema: dict[str, Any] | None,
    path: str,
    media_example: Any | None,
    overrides: list[tuple[list[str], Any]],
    count: int,
) -> list[Any]:
    if direct_payloads is not None:
        if isinstance(direct_payloads, dict):
            payload = deepcopy(direct_payloads)
            for path_parts, value in overrides:
                apply_override(payload, path_parts, value)
            return [deepcopy(payload) for _ in range(count)]

        payloads = [deepcopy(item) for item in direct_payloads]
        if not all(isinstance(item, dict) for item in payloads):
            raise SeedError("Each item in a direct payload list must be a JSON object")
        for payload in payloads:
            for path_parts, value in overrides:
                apply_override(payload, path_parts, value)

        if count == 1:
            return payloads
        if count > len(payloads):
            raise SeedError(
                f"--count={count} is larger than the number of payloads in the list ({len(payloads)})"
            )
        return payloads[:count]

    if schema is None:
        raise SeedError("Schema generation mode requires a request schema")

    return [
        build_payload(generator, schema, path, media_example, overrides)
        for _ in range(count)
    ]


def apply_override(payload: Any, path_parts: list[str], value: Any) -> None:
    if not path_parts:
        raise SeedError("Override path cannot be empty")
    if not isinstance(payload, dict):
        raise SeedError("Overrides currently require the generated payload root to be an object")

    current = payload
    for part in path_parts[:-1]:
        next_value = current.get(part)
        if next_value is None:
            next_value = {}
            current[part] = next_value
        if not isinstance(next_value, dict):
            raise SeedError(f"Cannot apply override through non-object field {part!r}")
        current = next_value
    current[path_parts[-1]] = value


def send_request(
    url: str,
    method: str,
    content_type: str,
    headers: dict[str, str],
    payload: Any,
    timeout: float,
) -> RequestResult:
    request_headers = {"Content-Type": content_type}
    request_headers.update(headers)

    if content_type == "application/json":
        body = json.dumps(payload).encode("utf-8")
    elif content_type == "application/x-www-form-urlencoded":
        if not isinstance(payload, dict):
            raise SeedError("Form-encoded payloads must be objects")
        body = parse.urlencode(flatten_form_payload(payload), doseq=True).encode("utf-8")
    else:
        raise SeedError(f"Unsupported content type {content_type!r}")

    req = request.Request(url=url, data=body, headers=request_headers, method=method.upper())
    try:
        with request.urlopen(req, timeout=timeout) as response:
            body_text = response.read().decode("utf-8", errors="replace")
            return RequestResult(status=response.status, body=body_text)
    except HTTPError as exc:
        body_text = exc.read().decode("utf-8", errors="replace")
        return RequestResult(status=exc.code, body=body_text)
    except URLError as exc:
        raise SeedError(f"Request to {url!r} failed: {exc}") from exc


def flatten_form_payload(payload: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for key, value in payload.items():
        form_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            items.extend(flatten_form_payload(value, prefix=form_key))
        elif isinstance(value, list):
            for entry in value:
                items.append((form_key, stringify_form_value(entry)))
        else:
            items.append((form_key, stringify_form_value(value)))
    return items


def stringify_form_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def print_request_preview(
    method: str,
    url: str,
    content_type: str,
    headers: dict[str, str],
    payload: Any,
) -> None:
    preview_headers = {"Content-Type": content_type}
    preview_headers.update(headers)
    print(f"{method.upper()} {url}")
    print(json.dumps({"headers": preview_headers, "payload": payload}, indent=2, ensure_ascii=False))


def normalize_path(path: str) -> str:
    return "/" + path.lstrip("/")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
