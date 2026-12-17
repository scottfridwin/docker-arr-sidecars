#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only

import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import env, env_int
from .io_utils import load_json_text, parse_xml_config, read_json_file, xml_text
from .logging_utils import debug, fatal, info, log, trace, warning
from .state import get_state, set_state

_SENSITIVE_KEY_RE = re.compile(r"pass|secret|token|apikey|api_key|key", re.IGNORECASE)


def _redact_payload(payload):
    """Mask secret-ish values so API keys / download-client passwords never hit logs."""
    if not payload:
        return payload
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return "<unparseable payload redacted>"

    def _scrub(obj):
        if isinstance(obj, dict):
            sensitive_field = bool(_SENSITIVE_KEY_RE.search(str(obj.get("name", ""))))
            out = {}
            for key, value in obj.items():
                if _SENSITIVE_KEY_RE.search(key) or (key == "value" and sensitive_field):
                    out[key] = "***"
                else:
                    out[key] = _scrub(value)
            return out
        if isinstance(obj, list):
            return [_scrub(item) for item in obj]
        return obj

    return json.dumps(_scrub(data))


def get_arr_api_key() -> str:
    arr_api_key = get_state("arrApiKey")
    if arr_api_key:
        return arr_api_key

    root = parse_xml_config(env("ARR_CONFIG_PATH"))
    arr_api_key = xml_text(root, "Config", "ApiKey")
    if not arr_api_key:
        fatal("Failed to extract ApiKey from ARR_CONFIG_PATH")
    set_state("arrApiKey", arr_api_key)
    return arr_api_key


def normalize_url_base(value: str) -> str:
    if not value or value.lower() == "null":
        return ""
    cleaned = value.strip().strip("/")
    return f"/{cleaned}" if cleaned else ""


def get_arr_url() -> str:
    arr_url = get_state("arrUrl")
    if arr_url:
        return arr_url

    root = parse_xml_config(env("ARR_CONFIG_PATH"))
    arr_url_base = normalize_url_base(xml_text(root, "Config", "UrlBase"))

    arr_host = env("ARR_HOST").strip()
    if not arr_host:
        fatal("ARR_HOST is required")

    arr_port = env("ARR_PORT").strip()
    if not arr_port or arr_port.lower() == "null":
        arr_port = xml_text(root, "Config", "Port")
    if not arr_port or not arr_port.isdigit():
        fatal(f"Invalid or missing port value: '{arr_port}'")

    arr_url = f"http://{arr_host}:{arr_port}{arr_url_base}"
    set_state("arrUrl", arr_url)
    return arr_url


def http_request(method: str, url: str, payload: str | None = None):
    headers = {"X-Api-Key": get_arr_api_key()}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = payload.encode("utf-8")

    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Refusing non-HTTP URL: {url}")
    timeout = int(env("ARR_API_TIMEOUT", "60"))
    request_obj = Request(url, data=data, headers=headers, method=method)  # noqa: S310 - scheme checked above
    trace(f"HTTP request method='{method}', url='{url}', timeout={timeout}")
    try:
        with urlopen(request_obj, timeout=timeout) as response:  # noqa: S310 - scheme checked above
            body = response.read()
            trace(f"HTTP response from {url}: status={response.getcode()} body_length={len(body)}")
            return response.getcode(), body
    except HTTPError as exc:
        body = exc.read()
        trace(f"HTTPError for {method} {url} status={exc.code} message={exc.reason}")
        return exc.code, body
    except URLError as exc:
        trace(f"URLError for {method} {url}: {exc}")
        raise
    except OSError as exc:
        trace(f"OSError during HTTP request for {method} {url}: {exc}")
        raise


def get_functional_test_response(method: str, path: str):
    test_dir = Path(env("FUNCTIONALTESTDIR"))
    file_name = f"{method}_{path.replace('/', '_')}.json"
    response_file = test_dir / "ArrApiRequestResponses" / file_name
    if not response_file.is_file():
        fatal(f"Response file not found for functional test: {response_file}")
    return 200, response_file.read_text(encoding="utf-8")


def arr_task_status_check() -> None:
    # Bounded wait: a stuck/long unrelated task (e.g. ProcessMonitoredDownloads)
    # must not block config changes indefinitely; proceed after the timeout.
    deadline = time.monotonic() + env_int("ARR_TASK_WAIT_TIMEOUT", 120)
    alerted = False
    while True:
        arr_api_request("GET", "command")
        task_list = get_state("arrApiResponse")
        if not isinstance(task_list, list):
            fatal(f"{env('ARR_NAME')} API returned invalid task list for command")

        active = sum(1 for item in task_list if isinstance(item, dict) and item.get("status") == "started")
        if active >= 1:
            if time.monotonic() >= deadline:
                warning(f"{env('ARR_NAME')} still has {active} active task(s) after wait timeout; proceeding anyway")
                break
            if not alerted:
                alerted = True
                info(f"{env('ARR_NAME')} busy :: Waiting for {active} active {env('ARR_NAME')} tasks to complete...")
            time.sleep(2)
            continue
        break


def verify_arr_api_access() -> None:
    trace("Entering verifyArrApiAccess...")
    get_arr_api_key()
    get_arr_url()

    arr_url = get_state("arrUrl")
    arr_api_key = get_state("arrApiKey")
    if not arr_url or not arr_api_key:
        fatal("verifyArrApiAccess requires both URL and API key")

    supported_versions = [
        version.strip() for version in env("ARR_SUPPORTED_API_VERSIONS", "v3,v1").split(",") if version.strip()
    ]
    if not supported_versions:
        supported_versions = ["v3", "v1"]

    for version in supported_versions:
        if env("FUNCTIONALTESTDIR"):
            debug(f"Skipping actual API connectivity test in functional testing mode for version {version}")
            set_state("arrApiVersion", version)
            break

        test_url = f"{arr_url}/api/{version}/system/status"
        debug(f'Attempting connection to "{test_url}"...')

        # Bounded wait: never retry forever (that could hang AutoConfig and block the
        # persistent services from ever starting).
        deadline = time.monotonic() + env_int("ARR_API_READY_TIMEOUT", 300)
        while True:
            try:
                status_code, body = http_request("GET", test_url)
            except URLError as exc:
                if time.monotonic() >= deadline:
                    warning(f"{env('ARR_NAME')} still unreachable after timeout; giving up on {version}")
                    break
                warning(f"curl failed (unreachable) — retrying in 5s... ({exc})")
                time.sleep(5)
                continue

            if status_code == 200:
                parsed = load_json_text(body, "system/status response")
                instance_name = parsed.get("instanceName") if isinstance(parsed, dict) else ""
                set_state("arrApiVersion", version)
                debug(f"{env('ARR_NAME')} API {version} available (instance: {instance_name})")
                break
            if status_code == 000:
                if time.monotonic() >= deadline:
                    warning(f"{env('ARR_NAME')} still unreachable after timeout; giving up on {version}")
                    break
                warning(f"{env('ARR_NAME')} unreachable — retrying in 5s...")
                time.sleep(5)
                continue

            debug(f"{env('ARR_NAME')} returned HTTP {status_code} for v{version}")
            if body and "error" in body.lower():
                debug(f"API error response: {body[:300]}")
            break

        if get_state("arrApiVersion"):
            break

    if not get_state("arrApiVersion"):
        fatal(
            f"Unable to connect to {env('ARR_NAME')} with any supported API versions. "
            f"Supported: {env('ARR_SUPPORTED_API_VERSIONS')}"
        )

    debug(f"{env('ARR_NAME')} API access verified (URL: {arr_url}, Version: {get_state('arrApiVersion')})")
    trace("Exiting verifyArrApiAccess...")


def arr_api_request(method: str, path: str, payload: str | None = None, *, check_tasks: bool = True) -> None:
    if not get_state("arrUrl") or not get_state("arrApiKey") or not get_state("arrApiVersion"):
        debug("Need to retrieve arr connection details in order to perform API requests")
        verify_arr_api_access()

    arr_url = get_state("arrUrl")
    arr_api_version = get_state("arrApiVersion")
    full_url = f"{arr_url}/api/{arr_api_version}/{path}"

    if check_tasks and method.upper() != "GET":
        arr_task_status_check()

    if env("FUNCTIONALTESTDIR"):
        debug(f"Skipping actual API request in functional testing mode for {method} {path}")
        status_code, body = get_functional_test_response(method, path)
        if isinstance(body, str):
            body = body.encode("utf-8")
    else:
        if payload is not None:
            trace(
                f"Executing {env('ARR_NAME')} Api call: method '{method}', url: '{full_url}', "
                f"payload: {_redact_payload(payload)}"
            )
        else:
            trace(f"Executing {env('ARR_NAME')} Api call: method '{method}', url: '{full_url}'")
        while True:
            try:
                status_code, body = http_request(method.upper(), full_url, payload)
            except URLError:
                warning(f"{env('ARR_NAME')} unreachable — entering recovery loop...")
                recovery_deadline = time.monotonic() + env_int("ARR_API_READY_TIMEOUT", 300)
                while True:
                    if time.monotonic() >= recovery_deadline:
                        fatal(f"{env('ARR_NAME')} unreachable for {method} {path} after recovery timeout")
                    time.sleep(5)
                    recovery_url = f"{arr_url}/api/{arr_api_version}/system/status"
                    try:
                        recovery_code, recovery_body = http_request("GET", recovery_url)
                    except URLError:
                        continue
                    debug(
                        f"{env('ARR_NAME')} status request ({recovery_url}) returned {recovery_code} "
                        f"with body {recovery_body}"
                    )
                    if recovery_code == 200:
                        debug(f"{env('ARR_NAME')} connectivity restored, retrying previous request...")
                        break
                continue
            break

    set_state("arrApiReponseCode", status_code)
    parsed_body = None
    if body:
        parsed_body = load_json_text(body, f"API response for {method} {path}")
    set_state("arrApiResponse", parsed_body)
    log("TRACE", f"httpCode: {status_code}")
    if isinstance(body, bytes):
        body_summary = body[:512].decode("utf-8", errors="replace")
        if len(body) > 512:
            body_summary += f"... [truncated {len(body)} bytes]"
    else:
        body_summary = body if len(body) <= 512 else f"{body[:512]}... [truncated {len(body)} bytes]"
    log("TRACE", f"body: {body_summary}")

    if status_code in (200, 201, 202, 204):
        return

    fatal(f"{env('ARR_NAME')} API call failed (HTTP {status_code}) for {method} {path}")


def ids_equal(a, b) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    a_str = str(a).strip()
    b_str = str(b).strip()
    if a_str.isdigit() and b_str.isdigit():
        return int(a_str) == int(b_str)
    return a_str == b_str


SECRET_FIELD_NAMES = ("apikey", "password")


def is_masked_secret(name, response_value) -> bool:
    """Arr APIs echo secret fields (apiKey/password, etc.) back masked as '********'."""
    if not isinstance(response_value, str) or not response_value:
        return False
    if not isinstance(name, str):
        return False
    normalized = name.lower().replace(" ", "").replace("_", "")
    if not any(secret in normalized for secret in SECRET_FIELD_NAMES):
        return False
    return set(response_value) == {"*"}


def compare_values(key, payload_value, response_value, prefix=""):
    mismatches = []
    path = f"{prefix}.{key}" if prefix else key

    if key == "fields" and isinstance(payload_value, list):
        if not isinstance(response_value, list):
            return [f"Value mismatch: {path} (expected list of fields, got {type(response_value).__name__})"]
        for field in payload_value:
            if not isinstance(field, dict) or "name" not in field:
                return [f"Invalid field entry in payload at {path}"]
            name = field["name"]
            matches = [item for item in response_value if isinstance(item, dict) and item.get("name") == name]
            if not matches:
                mismatches.append(f"Missing field: {name}")
                continue
            for match in matches:
                if match.get("value") == field.get("value"):
                    continue
                if is_masked_secret(name, match.get("value")):
                    continue
                mismatches.append(
                    f"Value mismatch in field {name} (expected: {field.get('value')}, got: {match.get('value')})"
                )
        return mismatches

    if isinstance(payload_value, dict):
        if not isinstance(response_value, dict):
            return [f"Value mismatch: {path} (expected object, got {type(response_value).__name__})"]
        for subkey, subval in payload_value.items():
            mismatches.extend(compare_values(subkey, subval, response_value.get(subkey), path))
        return mismatches

    if isinstance(payload_value, list):
        if payload_value != response_value:
            return [f"Value mismatch: {path} (expected: {payload_value}, got: {response_value})"]
        return []

    if response_value != payload_value:
        if is_masked_secret(key, response_value):
            return []
        return [f"Value mismatch: {path} (expected: {payload_value}, got: {response_value})"]
    return []


def response_matches_payload(payload, response) -> bool:
    if payload is None or response is None:
        fatal("responseMatchesPayload called with empty payload or response")
    if not isinstance(payload, dict):
        return True
    if not isinstance(response, dict):
        fatal("responseMatchesPayload received a non-object response")
    mismatches = []
    for key, value in payload.items():
        mismatches.extend(compare_values(key, value, response.get(key)))

    if mismatches:
        trace("Found differences between payload and response:")
        for line in mismatches:
            trace(line)
        return False
    return True


def arr_api_attempt(method: str, url: str, payload: str) -> None:
    max_attempts = 5
    attempt = 1

    while True:
        arr_api_request(method, url, payload)
        resp = get_state("arrApiResponse")

        if isinstance(resp, (dict, list)):
            if response_matches_payload(json.loads(payload), resp):
                break
        else:
            if method.upper() == "PUT":
                debug(f"Empty or invalid response to PUT; fetching {url} to verify...")
                arr_api_request("GET", url)
                resp = get_state("arrApiResponse")
                if not isinstance(resp, (dict, list)):
                    fatal(f"Invalid JSON received from GET {url} during verification.")
                if response_matches_payload(json.loads(payload), resp):
                    break
            else:
                debug(f"Empty or invalid response to {method} at {url}; skipping verification for this attempt.")
                break

        if attempt >= max_attempts:
            fatal(f"{env('ARR_NAME')} response does not reflect requested changes for {url} after {attempt} attempts.")

        warning(f"{env('ARR_NAME')} response mismatch for {url}; retrying in 5s ({attempt}/{max_attempts})...")
        time.sleep(5)
        attempt += 1


def find_existing_resource(item, response):
    """Match an item against existing resources by id, falling back to name.

    *arr config JSON may reference an id that no longer matches the actual
    instance (e.g. a hardcoded id in a template file), but the resource may
    already exist there under the same name. Falling back to a name match
    avoids creating duplicate entries in that case.
    """
    item_id = item.get("id")
    for existing in response:
        if isinstance(existing, dict) and ids_equal(item_id, existing.get("id")):
            return existing

    item_name = item.get("name")
    if item_name is not None:
        for existing in response:
            if isinstance(existing, dict) and existing.get("name") == item_name:
                return existing
    return None


def resolve_profile_format_items(profile: dict, custom_formats: list) -> dict:
    """Point a quality profile's formatItems at the live custom format ids, matched by name.

    Custom format ids are assigned by the *arr when a format is created, so a profile file can't rely on them.
    Formats that exist but are not listed get score 0, because the *arr requires every format in a profile.
    """
    items = profile.get("formatItems")
    if items is None:
        return profile
    if not isinstance(items, list):
        fatal(f"Quality profile '{profile.get('name')}' formatItems must be an array")

    ids_by_name = {}
    for custom_format in custom_formats:
        if isinstance(custom_format, dict) and custom_format.get("name") is not None:
            ids_by_name[custom_format["name"]] = custom_format.get("id")

    resolved = []
    listed = set()
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        if name is None:
            fatal(f"Quality profile '{profile.get('name')}' has a format item without a name")
        if name in listed:
            fatal(f"Quality profile '{profile.get('name')}' lists custom format '{name}' more than once")
        if name not in ids_by_name:
            fatal(f"Quality profile '{profile.get('name')}' scores unknown custom format '{name}'")
        listed.add(name)
        resolved.append({**item, "format": ids_by_name[name]})

    for name, format_id in ids_by_name.items():
        if name not in listed:
            resolved.append({"format": format_id, "name": name, "score": 0})

    return {**profile, "formatItems": resolved}


def update_arr_config(json_file: str, api_path: str, setting_name: str) -> None:
    json_data = read_json_file(json_file)
    debug(f"Configuring {env('ARR_NAME')} {setting_name} Settings")

    if isinstance(json_data, list):
        debug("Detected JSON array, sending one PUT/POST per element...")
        arr_api_request("GET", api_path)
        response = get_state("arrApiResponse")

        if response is None:
            fatal(f"Empty API response when fetching existing resources at {api_path}")
        if not isinstance(response, list):
            fatal(f"Expected array response when fetching existing resources at {api_path}")

        custom_formats = None
        if api_path == "qualityprofile":
            arr_api_request("GET", "customformat")
            custom_formats = get_state("arrApiResponse")
            if not isinstance(custom_formats, list):
                fatal("Expected array response when fetching custom formats for quality profiles")

        for item in json_data:
            if not isinstance(item, dict):
                fatal("Each array element in JSON config must be an object")
            if custom_formats is not None:
                item = resolve_profile_format_items(item, custom_formats)
            item_id = item.get("id")
            if item_id is None:
                fatal("Element has no 'id' property.")
            existing_match = find_existing_resource(item, response)
            if existing_match is not None:
                resolved_id = existing_match.get("id")
                if not ids_equal(item_id, resolved_id):
                    trace(
                        f"Element id={item_id} not found; matched existing "
                        f"resource '{item.get('name')}' by name (id={resolved_id}) instead"
                    )
                url = f"{api_path}/{resolved_id}"
                payload_item = dict(item)
                payload_item["id"] = resolved_id
                payload = json.dumps(payload_item)
                trace(f"Updating existing element (id={resolved_id}) at {url}")
                trace(f"Payload: {payload}")
                arr_api_attempt("PUT", url, payload)
            else:
                payload = json.dumps({k: v for k, v in item.items() if k != "id"})
                trace(f"Resource id={item_id} not found; creating new entry via POST")
                trace(f"Payload: {payload}")
                arr_api_attempt("POST", api_path, payload)
    else:
        if not isinstance(json_data, dict):
            fatal(f"Expected JSON object config at {json_file}")

        debug("Detected JSON object, fetching existing settings before PUT...")
        arr_api_request("GET", api_path)
        response = get_state("arrApiResponse")

        if response is None:
            fatal(f"Empty API response when fetching existing settings at {api_path}")
        if not isinstance(response, dict):
            fatal(f"Expected object response when fetching existing settings at {api_path}")

        payload_data = {key: value for key, value in response.items() if value is not None}
        if api_path == "config/host":
            for key in ("username", "password", "passwordConfirmation", "apiKey"):
                if key not in json_data:
                    payload_data.pop(key, None)
        payload_data.update(json_data)
        payload = json.dumps(payload_data)
        arr_api_attempt("PUT", api_path, payload)
