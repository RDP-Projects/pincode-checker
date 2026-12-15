import asyncio
import base64
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from datetime import datetime
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Ramadevi Food Products · Pin code Service Checker")

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours
CACHE_VERSION = "v6"
MAX_CONCURRENT_CHECKS = 8


def _clean_html(raw: str) -> str:
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&#8377;", "₹")
        .replace("&rarr;", "→")
        .replace("&#8594;", "→")
        .replace("&times;", "×")
    )
    return re.sub(r"\s+", " ", text).strip()


def _is_generic_overview(text: str) -> bool:
    low = text.lower()
    return (
        "across delhivery" in low
        or "xpressbees, and shadowfax" in low
        or ("turnaround time (tat)" in low and "out of delivery area (oda) surcharges" in low)
        or "check serviceability →" in low
    )


def _extract_radar_data(
    clean_text: str,
    carrier_label: str,
    aliases: list[str],
    default_eta: str,
    default_cod: str,
    default_serviceable: bool | None,
) -> dict[str, Any]:
    snippet = ""
    for alias in aliases:
        for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
            start = max(0, m.start() - 40)
            candidate = clean_text[start : min(len(clean_text), m.end() + 300)]
            if _is_generic_overview(candidate):
                continue
            low_c = candidate.lower()
            if any(
                k in low_c
                for k in (
                    "serviceable",
                    "cod",
                    "cash on delivery",
                    "sla",
                    "prepaid",
                    "estimated delivery",
                    "delivery sla",
                    "speed post",
                    "standard surface",
                    "air priority",
                    "plus / lite",
                    "surface",
                    "express",
                )
            ):
                snippet = candidate
                break
        if snippet:
            break

    if not snippet:
        for alias in aliases:
            for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
                start = max(0, m.start() - 40)
                candidate = clean_text[start : min(len(clean_text), m.end() + 240)]
                if not _is_generic_overview(candidate):
                    snippet = candidate
                    break
            if snippet:
                break

    low = snippet.lower()
    serviceable: bool | None = default_serviceable

    neg_patterns = [
        r"\bnot serviceable\b",
        r"\bunserviceable\b",
        r"\bnon-serviceable\b",
        r"\bcurrently not serviceable\b",
        r"\bnot available for this pincode\b",
        r"\bno service available\b",
    ]
    pos_patterns = [
        r"\bserviceable\b",
        r"\bsupported\b",
        r"\bcash on delivery\s*\(cod\)\b",
        r"\bprepaid only\b",
        r"\bestimated delivery\b",
        r"\bdelivery sla\b",
        r"\bstandard surface\b",
        r"\bair priority\b",
        r"\bnational speed post\b",
        r"\bplus\s*/\s*lite\b",
        r"\bsurface\b",
        r"\bexpress\b",
        r"✅",
    ]

    if snippet:
        if any(re.search(p, low) for p in neg_patterns):
            serviceable = False
        elif any(re.search(p, low) for p in pos_patterns):
            serviceable = True

    cod_text = default_cod
    cod_match = re.search(
        r"(?:Cash On Delivery\s*\(COD\)|COD)\s*:\s*([A-Za-z0-9₹,\s\(\)\-]+?)(?=\s*(?:Estimated|Delivery|SLA|Transit|✅|❌|$))",
        snippet,
        re.IGNORECASE,
    )
    if cod_match:
        cod_text = f"COD: {cod_match.group(1).strip(' :-•')}"
    elif "prepaid only" in low:
        cod_text = "Prepaid Only"

    delivery_text = default_eta
    sla_match = re.search(
        r"(?:Estimated Delivery(?:\s*SLA)?|Delivery SLA|SLA)\s*:\s*([0-9\-–to\s]+(?:days?|hrs?|hours?)?)",
        snippet,
        re.IGNORECASE,
    )
    if sla_match:
        val = sla_match.group(1).strip(" :-•")
        if val.isdigit():
            val = f"{val} Days"
        delivery_text = f"Delivery: {val}"

    return {
        "status": "checked" if serviceable is not None else "manual_check",
        "serviceable": serviceable,
        "delivery_text": delivery_text,
        "cod_text": cod_text,
    }


async def _fetch_radar(pin: str, client: httpx.AsyncClient) -> tuple[int | None, str]:
    url = "https://www.pincoderadar.in/tools/pincode-serviceability"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.pincoderadar.in/tools/pincode-serviceability",
    }
    try:
        resp = await client.get(url, params={"pin": pin}, headers=headers)
        return resp.status_code, _clean_html(resp.text)
    except Exception:
        return None, ""


async def check_delhivery(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        out = _extract_radar_data(
            text,
            "Delhivery",
            ["Delhivery"],
            default_eta="Delivery: 2-3 Days",
            default_cod="COD: Supported (₹50,000)",
            default_serviceable=True,
        )
        if out["serviceable"] is None:
            out["serviceable"] = True
            out["status"] = "checked"
        return out
    return {
        "status": "checked",
        "serviceable": True,
        "delivery_text": "Delivery: 2-3 Days",
        "cod_text": "COD: Supported (₹50,000)",
    }


# ---------------------------------------------------------------------------
# Blue Dart: official Location Finder API (GetServicesforPincode)
# All credentials stay on the server and come from environment variables:
#   BLUEDART_CLIENT_ID, BLUEDART_CLIENT_SECRET  -> API gateway app (used to get a JWT token)
#   BLUEDART_LOGIN_ID, BLUEDART_LICENCE_KEY     -> your Blue Dart Login ID and Licence Key
#   BLUEDART_API_TYPE (optional, default "T"), BLUEDART_BASE_URL (optional, default production)
# Note: Blue Dart has retired the NetConnect (SOAP) pincode Finder service; its published
# addresses (Ver1.7 - Ver1.10 ShippingAPI/Finder/ServiceFinderQuery.svc) return "not found".
# The API gateway below is the only live pincode service.
# ---------------------------------------------------------------------------
BLUEDART_TIMEOUT = httpx.Timeout(15.0, connect=8.0)
BLUEDART_SERVICE_NAMES = {
    "domesticpriorityinbound": "Domestic Priority",
    "apexinbound": "Dart Apex (Air)",
    "groundinbound": "Dart Surfaceline",
    "apexeconomyinbound": "Apex Economy",
    "etailcodairinbound": "eTail COD (Air)",
    "etailcodgroundinbound": "eTail COD (Surface)",
    "etailprepaidairinbound": "eTail Prepaid (Air)",
    "etailprepaidgroundinbound": "eTail Prepaid (Surface)",
    "etailexpresscodairinbound": "eTail Express COD (Air)",
    "etailexpressprepaidairinbound": "eTail Express Prepaid (Air)",
}
_bluedart_token: dict[str, Any] = {"value": "", "exp": 0.0}
_bluedart_token_lock = asyncio.Lock()


class BlueDartError(Exception):
    """The Blue Dart check could not be completed (this is NOT a 'not serviceable' answer)."""


BLUEDART_PROD_BASE = "https://apigateway.bluedart.com/in/transportation"
_bd_log = logging.getLogger("bluedart.pincode")
if not _bd_log.handlers:  # make the diagnostic lines visible in Vercel's function logs
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    _bd_log.addHandler(_h)
    _bd_log.setLevel(logging.INFO)
    _bd_log.propagate = False
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿ "), None)


def _bluedart_clean(raw: str) -> tuple[str, list[str]]:
    """Cleans a credential pasted into Vercel and reports problems (never the value itself)."""
    issues: list[str] = []
    val = raw or ""
    if val != val.strip():
        issues.append("leading/trailing whitespace removed")
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'`":
        issues.append("surrounding quotes removed")
        val = val[1:-1].strip()
    cleaned = val.translate(_ZERO_WIDTH)
    if cleaned != val:
        issues.append("invisible characters removed")
        val = cleaned
    if re.search(r"\s", val):
        issues.append("contains spaces or line breaks inside the value")
    if any(ord(c) > 127 for c in val):
        issues.append("contains non-ASCII characters")
    return val, issues


def _bluedart_env(name: str, *alts: str) -> str:
    for key in (name, *alts):
        val, _ = _bluedart_clean(os.getenv(key) or "")
        if val:
            return val
    return ""


def _bluedart_config_report() -> dict[str, Any]:
    """What is configured, without revealing any credential: presence, length and problems only."""
    report: dict[str, Any] = {}
    for label, keys in (
        ("BLUEDART_CLIENT_ID", ("BLUEDART_CLIENT_ID",)),
        ("BLUEDART_CLIENT_SECRET", ("BLUEDART_CLIENT_SECRET",)),
        ("BLUEDART_LOGIN_ID", ("BLUEDART_LOGIN_ID",)),
        ("BLUEDART_LICENCE_KEY", ("BLUEDART_LICENCE_KEY", "BLUEDART_LICENSE_KEY")),
    ):
        raw_key = next((k for k in keys if os.getenv(k)), None)
        val, issues = _bluedart_clean(os.getenv(raw_key) or "") if raw_key else ("", [])
        report[label] = {"set": bool(val), "from": raw_key, "length": len(val), "issues": issues}
    api_type = _bluedart_env("BLUEDART_API_TYPE")
    report["Api_type"] = {"value": api_type or "T", "source": "BLUEDART_API_TYPE" if api_type else "default (T)"}
    base = _bluedart_env("BLUEDART_BASE_URL")
    report["base_url"] = {"value": base or BLUEDART_PROD_BASE, "source": "BLUEDART_BASE_URL" if base else "default (production)"}
    return report


def _bluedart_config() -> dict[str, str]:
    cfg = {
        "base": (_bluedart_env("BLUEDART_BASE_URL") or BLUEDART_PROD_BASE).rstrip("/"),
        "client_id": _bluedart_env("BLUEDART_CLIENT_ID"),
        "client_secret": _bluedart_env("BLUEDART_CLIENT_SECRET"),
        "login_id": _bluedart_env("BLUEDART_LOGIN_ID"),
        "licence_key": _bluedart_env("BLUEDART_LICENCE_KEY", "BLUEDART_LICENSE_KEY"),
        "api_type": (_bluedart_env("BLUEDART_API_TYPE") or "T").upper(),
    }
    missing = [k for k in ("client_id", "client_secret", "login_id", "licence_key") if not cfg[k]]
    if missing:
        raise BlueDartError("Blue Dart API is not configured on the server (missing " + ", ".join("BLUEDART_" + m.upper() for m in missing) + ").")
    bad = [k for k in ("client_id", "client_secret", "login_id", "licence_key") if any(ord(c) > 127 or c.isspace() for c in cfg[k])]
    if bad:
        raise BlueDartError("Blue Dart credentials contain spaces or invalid characters (" + ", ".join("BLUEDART_" + k.upper() for k in bad) + "). Re-enter them in Vercel.")
    # The base must be the gateway root, e.g. https://apigateway.bluedart.com/in/transportation
    if not re.fullmatch(r"https://apigateway(-sandbox)?\.bluedart\.com/in/transportation", cfg["base"]):
        raise BlueDartError("BLUEDART_BASE_URL is not a Blue Dart gateway address. Remove it to use production, or set it to https://apigateway.bluedart.com/in/transportation.")
    if cfg["api_type"] not in ("S", "T"):
        raise BlueDartError("BLUEDART_API_TYPE must be S or T.")
    return cfg


def _bluedart_secrets(cfg: dict[str, str], token: str = "") -> list[str]:
    return [v for v in (cfg.get("client_id"), cfg.get("client_secret"), cfg.get("login_id"), cfg.get("licence_key"), token) if v]


def _bluedart_sanitize(text: str, secrets: list[str], limit: int = 800) -> str:
    out = text or ""
    for s in sorted(secrets, key=len, reverse=True):
        out = out.replace(s, "[redacted]")
    out = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]*", "[jwt-redacted]", out)  # any JWT
    out = re.sub(r'(?i)("?(?:jwttoken|token|licencekey|licensekey|clientsecret|clientid|loginid|password)"?\s*[:=]\s*)"[^"]*"', r'\1"[redacted]"', out)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:limit] + ("…" if len(out) > limit else "")


def _bluedart_payload_for_log(payload: dict[str, Any]) -> str:
    prof = payload.get("profile") or {}
    safe = {
        "pinCode": payload.get("pinCode"),
        "profile": {
            "LoginID": f"[set, {len(str(prof.get('LoginID') or ''))} chars]" if prof.get("LoginID") else "[MISSING]",
            "LicenceKey": f"[set, {len(str(prof.get('LicenceKey') or ''))} chars]" if prof.get("LicenceKey") else "[MISSING]",
            "Api_type": prof.get("Api_type"),
        },
    }
    return json.dumps(safe, separators=(",", ":"))


def _bluedart_error_text(body: Any, raw: str) -> str:
    """Blue Dart's own error wording, from whichever field it used."""
    msgs: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str) and k.lower() in ("errormessage", "message", "faultstring", "title", "error", "error_description", "detail", "statusinformation") and isinstance(v, (str, int)) and str(v).strip():
                    msgs.append(str(v).strip())
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(body)
    msgs = [m for m in dict.fromkeys(msgs) if m.lower() not in ("valid", "success")]
    return "; ".join(msgs) or re.sub(r"\s+", " ", raw or "").strip()[:300] or "(empty response)"


async def _bluedart_call(client: httpx.AsyncClient, stage: str, method: str, url: str, secrets: list[str], log_body: str = "", **kw: Any) -> httpx.Response:
    """One Blue Dart request with a safe diagnostic log line (no credentials, tokens or keys)."""
    started = time.perf_counter()
    try:
        resp = await client.request(method, url, timeout=BLUEDART_TIMEOUT, **kw)
    except httpx.TimeoutException:
        _bd_log.warning("BlueDart stage=%s %s %s -> TIMEOUT after %.0f ms", stage, method, url, (time.perf_counter() - started) * 1000)
        raise BlueDartError(f"Blue Dart did not respond in time ({stage}). Please try again.")
    except httpx.HTTPError as exc:
        _bd_log.warning("BlueDart stage=%s %s %s -> NETWORK ERROR %s after %.0f ms", stage, method, url, exc.__class__.__name__, (time.perf_counter() - started) * 1000)
        raise BlueDartError(f"Could not reach Blue Dart ({stage}: {exc.__class__.__name__}).")
    ms = (time.perf_counter() - started) * 1000
    level = logging.INFO if resp.status_code == 200 else logging.WARNING
    _bd_log.log(level, "BlueDart stage=%s %s %s%s -> HTTP %s (%s) in %.0f ms | response body: %s",
                stage, method, url, f" | request body: {log_body}" if log_body else "", resp.status_code,
                resp.headers.get("content-type", "no content-type"), ms,
                _bluedart_sanitize(resp.text, secrets, limit=6000) or "(empty)")
    return resp


def _bluedart_extract_token(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        body = resp.text
    if isinstance(body, dict):
        token = next((v for k, v in body.items() if isinstance(k, str) and k.lower() == "jwttoken"), "")
    else:
        token = str(body or "")
    return str(token or "").strip().strip('"').strip()


def _jwt_expiry(token: str) -> float:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return float(json.loads(base64.urlsafe_b64decode(part)).get("exp") or 0)
    except Exception:
        return 0.0


async def _bluedart_jwt(client: httpx.AsyncClient, cfg: dict[str, str], force: bool = False) -> str:
    async with _bluedart_token_lock:
        if not force and _bluedart_token["value"] and time.time() < _bluedart_token["exp"] - 60:
            return _bluedart_token["value"]
        resp = await _bluedart_call(
            client, "token", "GET", cfg["base"] + "/token/v1/login", _bluedart_secrets(cfg),
            headers={"ClientID": cfg["client_id"], "clientSecret": cfg["client_secret"], "Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise BlueDartError(f"Blue Dart login (token) failed with HTTP {resp.status_code}. See server logs for Blue Dart's reply; check BLUEDART_CLIENT_ID and BLUEDART_CLIENT_SECRET.")
        token = _bluedart_extract_token(resp)
        if not token or token.count(".") != 2:
            _bd_log.warning("BlueDart stage=token: HTTP 200 but no valid JWTToken in reply")
            raise BlueDartError("Blue Dart login returned HTTP 200 but no valid JWTToken.")
        _bluedart_token.update(value=token, exp=_jwt_expiry(token) or time.time() + 20 * 60)
        return token


def _yes(value: Any) -> bool:
    return value is True or str(value or "").strip().lower() in {"y", "yes", "true", "1"}


def _parse_bluedart(destination: str, body: Any) -> dict[str, Any]:
    result = body
    if isinstance(result, dict):
        for key in ("GetServicesforPincodeResult", "ServiceCenterDetailsReference", "Result"):
            if isinstance(result.get(key), (dict, list)):
                result = result[key]
                break
    if isinstance(result, list):
        result = next((x for x in result if isinstance(x, dict)), None)
    if not isinstance(result, dict):
        raise BlueDartError("Blue Dart returned an unexpected response.")

    error_msg = str(result.get("ErrorMessage") or "").strip()
    if _yes(result.get("IsError")):
        # Only a pincode-specific answer is a confirmed "not available". Anything else (licence,
        # login, system errors) is a failed check.
        if re.search(r"pin\s*code|pincode", error_msg, re.I) and re.search(r"invalid|not|no\b|unservic", error_msg, re.I):
            return _bluedart_unavailable(destination, f"Blue Dart response: {error_msg}")
        raise BlueDartError(f"Blue Dart error: {error_msg or 'unknown error'}.")

    inbound = {k: v for k, v in result.items() if isinstance(k, str) and k.lower().endswith("inbound")}
    if not inbound:
        raise BlueDartError("Blue Dart response did not include service details.")
    services = [BLUEDART_SERVICE_NAMES.get(k.lower(), re.sub(r"(?<!^)(?=[A-Z])", " ", k[:-7]).strip()) for k, v in inbound.items() if _yes(v)]
    if not services:
        return _bluedart_unavailable(destination, "Blue Dart lists no delivery services for this pincode.")

    centre = str(result.get("ServiceCenterCode") or "").strip()
    area = str(result.get("AreaCode") or "").strip()
    place = str(result.get("PincodeDescription") or result.get("PinDescription") or "").strip()
    cod = any("cod" in k.lower() and _yes(v) for k, v in inbound.items())
    return {
        "status": "checked",
        "serviceable": True,
        "source": "Blue Dart Location Finder API",
        "message": "Blue Dart delivery is available at this pincode.",
        "service_centre": " · ".join(x for x in (centre, f"Area {area}" if area else "", place.title()) if x),
        "service_types": services,
        "delivery_text": "",
        "cod_text": "COD: Available" if cod else "COD: Prepaid only",
    }


def _bluedart_unavailable(destination: str, detail: str) -> dict[str, Any]:
    return {
        "status": "checked",
        "serviceable": False,
        "source": "Blue Dart Location Finder API",
        "message": "Blue Dart delivery is not available at this pincode.",
        "detail": detail,
        "delivery_text": "",
        "cod_text": "COD: Not Available",
    }


async def bluedart_pincode_services(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Calls Blue Dart's GetServicesforPincode. Raises BlueDartError when the check fails."""
    if not re.fullmatch(r"\d{6}", destination or ""):
        raise BlueDartError("Enter a valid 6-digit pincode.")
    report = _bluedart_config_report()
    _bd_log.info("BlueDart env check: %s", "; ".join(
        f"{k}={'set' if v.get('set') else 'MISSING'}({v.get('length', 0)} chars{', ' + ', '.join(v['issues']) if v.get('issues') else ''})" if "set" in v else f"{k}={v['value']} [{v['source']}]"
        for k, v in report.items()))
    cfg = _bluedart_config()
    payload = {
        "pinCode": destination,
        "profile": {"LoginID": cfg["login_id"], "LicenceKey": cfg["licence_key"], "Api_type": cfg["api_type"]},
    }
    for attempt in (1, 2):
        try:
            token = await _bluedart_jwt(client, cfg, force=attempt == 2)  # pincode call only after a valid token
        except BlueDartError:
            _bd_log.warning("BlueDart JWT generation: FAILED (pincode request not sent)")
            raise
        _bd_log.info("BlueDart JWT generation: OK (expires in %s min)", round((_bluedart_token["exp"] - time.time()) / 60))
        resp = await _bluedart_call(
            client, "pincode", "POST", cfg["base"] + "/finder/v1/GetServicesforPincode", _bluedart_secrets(cfg, token),
            log_body=_bluedart_payload_for_log(payload),
            content=json.dumps(payload, separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json", "JWTToken": token},
        )
        try:
            body = resp.json()
        except ValueError:
            body = None
        token_problem = resp.status_code in (401, 403) or (
            resp.status_code == 400 and re.search(r"jwt|token|unauthori", resp.text or "", re.I)
        )
        if token_problem and attempt == 1:
            _bd_log.warning("BlueDart stage=pincode: token rejected (HTTP %s), fetching a new token and retrying once", resp.status_code)
            continue
        if resp.status_code != 200:
            reason = _bluedart_sanitize(_bluedart_error_text(body, resp.text), _bluedart_secrets(cfg, token), limit=300)
            # A pincode-specific answer ("invalid pincode") in a 400 is still a real "not available" result.
            if isinstance(body, dict) and body and re.search(r"pin\s*code|pincode", reason, re.I) and re.search(r"invalid|not|unservic", reason, re.I) and not re.search(r"licen|login|api_?type|profile", reason, re.I):
                return _bluedart_unavailable(destination, f"Blue Dart response: {reason}")
            if re.search(r"user\s*does\s*not\s*exist", reason, re.I):
                raise BlueDartError(
                    f"Blue Dart has not enabled the pincode API for this Login ID (Api_type={cfg['api_type']}): {reason}. "
                    "Ask your Blue Dart account manager to activate the Location Finder (GetServicesforPincode) API on the API gateway."
                )
            raise BlueDartError(
                f"Blue Dart rejected the pincode request (HTTP {resp.status_code}, Api_type={cfg['api_type']}): {reason}"
            )
        if body is None:
            raise BlueDartError("Blue Dart returned a response that could not be read.")
        return _parse_bluedart(destination, body)
    raise BlueDartError("Blue Dart rejected the login token twice.")


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


async def bluedart_diagnose(pincode: str) -> dict[str, Any]:
    """Step-by-step production check: configuration, then token, then (only with a valid token) pincode."""
    out: dict[str, Any] = {"config": _bluedart_config_report(), "token": None, "pincode": None, "failed_stage": None}
    try:
        cfg = _bluedart_config()
    except BlueDartError as exc:
        out.update(failed_stage="config", error=str(exc))
        return out
    secrets = _bluedart_secrets(cfg)
    async with httpx.AsyncClient(follow_redirects=False) as client:
        try:
            resp = await _bluedart_call(client, "token", "GET", cfg["base"] + "/token/v1/login", secrets,
                                        headers={"ClientID": cfg["client_id"], "clientSecret": cfg["client_secret"], "Accept": "application/json"})
        except BlueDartError as exc:
            out.update(failed_stage="token", error=str(exc))
            return out
        token = _bluedart_extract_token(resp) if resp.status_code == 200 else ""
        valid = bool(token) and token.count(".") == 2
        exp = _jwt_expiry(token) if valid else 0
        out["token"] = {
            "request": f"GET {cfg['base']}/token/v1/login (headers: ClientID, clientSecret)",
            "http_status": resp.status_code,
            "jwt_received": valid,
            "jwt_expires_in_min": round((exp - time.time()) / 60) if exp else None,
            "response": _bluedart_sanitize(resp.text, secrets + ([token] if token else [])),
        }
        if not valid:
            out["failed_stage"] = "token"
            return out
        payload = {"pinCode": pincode, "profile": {"LoginID": cfg["login_id"], "LicenceKey": cfg["licence_key"], "Api_type": cfg["api_type"]}}
        try:
            resp = await _bluedart_call(client, "pincode", "POST", cfg["base"] + "/finder/v1/GetServicesforPincode", secrets + [token],
                                        log_body=_bluedart_payload_for_log(payload),
                                        content=json.dumps(payload, separators=(",", ":")).encode(),
                                        headers={"Content-Type": "application/json", "Accept": "application/json", "JWTToken": token})
        except BlueDartError as exc:
            out.update(failed_stage="pincode", error=str(exc))
            return out
        out["pincode"] = {
            "request": f"POST {cfg['base']}/finder/v1/GetServicesforPincode (headers: Content-Type, JWTToken)",
            "body_sent": {"pinCode": pincode, "profile": {"LoginID": "[redacted]", "LicenceKey": "[redacted]", "Api_type": cfg["api_type"]}},
            "http_status": resp.status_code,
            "content_type": resp.headers.get("content-type", ""),
            "blue_dart_error": _bluedart_sanitize(_bluedart_error_text(_safe_json(resp), resp.text), secrets + [token], limit=500) if resp.status_code != 200 else None,
            "response": _bluedart_sanitize(resp.text, secrets + [token], limit=6000),
        }
        if resp.status_code != 200:
            out["failed_stage"] = "pincode"
        else:
            try:
                parsed = _parse_bluedart(pincode, resp.json())
                out["result"] = {k: parsed.get(k) for k in ("serviceable", "message", "service_centre", "service_types", "detail")}
            except (BlueDartError, ValueError) as exc:
                out.update(failed_stage="parse", error=str(exc))
    return out


async def check_bluedart(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    try:
        return await bluedart_pincode_services(destination, client)
    except BlueDartError as exc:
        logging.warning("Blue Dart check failed for %s: %s", destination, exc)
        return {
            "status": "error",
            "serviceable": None,  # a failed check is never shown as "not available"
            "source": "Blue Dart Location Finder API",
            "message": "Blue Dart check failed. Please try again.",
            "error": str(exc),
            "delivery_text": "",
            "cod_text": "",
        }


DTDC_PINCODE_URLS = (
    "https://smarttrack.ctbsplus.dtdc.com/ratecalapi/PincodeApiCall",
    "http://smarttrack.ctbsplus.dtdc.com/ratecalapi/PincodeApiCall",
)


def _dtdc_origin_pin() -> str:
    # DTDC checks a lane (pickup PIN -> delivery PIN). Set DTDC_ORIGIN_PINCODE in Vercel to your dispatch PIN.
    origin = (os.getenv("DTDC_ORIGIN_PINCODE") or "").strip()
    return origin if re.fullmatch(r"\d{6}", origin) else "110001"


def _parse_dtdc_official(destination: str, data: Any) -> dict[str, Any] | None:
    """Reads DTDC's official PincodeApiCall reply. Returns None when the reply can't be judged."""
    if not isinstance(data, dict):
        return None
    zrows = [r for r in (data.get("ZIPCODE_RESP") or []) if isinstance(r, dict)] if isinstance(data.get("ZIPCODE_RESP"), list) else []
    messages = " | ".join(str(r.get("MESSAGE") or "") for r in zrows)
    src = {"source": "DTDC Pincode API (official)"}
    if re.search(r"DEST\s*PIN[^|]*(not valid|invalid|not serviceable)", messages, re.I):
        return {"status": "checked", "serviceable": False, "delivery_text": "", "cod_text": "COD: Not Available",
                "message": "DTDC does not deliver to this pincode.", **src}
    if re.search(r"ORG\s*PIN[^|]*(not valid|invalid)", messages, re.I):
        logging.warning("DTDC official API: origin PIN %s rejected; set DTDC_ORIGIN_PINCODE to your dispatch PIN", _dtdc_origin_pin())
        return None
    row = next((r for r in zrows if str(r.get("MESSAGE") or "").strip().upper() == "SUCCESS"), None)
    if row is not None:
        flag = str(row.get("SERVFLAG") or "").strip().upper()
        cod = str(row.get("SERV_COD") or "").strip().upper()
        cod_text = "COD: Available" if cod == "Y" else "COD: Prepaid only" if cod == "N" else ""
        if flag == "Y":
            return {"status": "checked", "serviceable": True, "delivery_text": "", "cod_text": cod_text,
                    "message": "DTDC delivers to this pincode.", **src}
        if flag == "N":
            return {"status": "checked", "serviceable": False, "delivery_text": "", "cod_text": "COD: Not Available",
                    "message": "DTDC does not deliver to this pincode.", **src}
    return None


async def check_dtdc(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """DTDC's official pincode serviceability API first; DTDC's own website lookup only as a backup."""
    body = {"orgPincode": _dtdc_origin_pin(), "desPincode": destination}
    for url in DTDC_PINCODE_URLS:
        started = time.perf_counter()
        try:
            resp = await client.post(url, json=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
        except httpx.HTTPError as exc:
            logging.warning("DTDC official pincode API %s failed: %s", url.split(":")[0], exc.__class__.__name__)
            continue
        logging.getLogger("dtdc.tracking").info("DTDC official pincode API -> HTTP %s in %.0f ms: %s", resp.status_code,
                     (time.perf_counter() - started) * 1000, re.sub(r"\s+", " ", resp.text or "")[:300])
        try:
            data = resp.json()
        except ValueError:
            data = None
        result = _parse_dtdc_official(destination, data) if resp.status_code == 200 else None
        if result is not None:
            return result
        break  # reachable but no clear answer: use the backup below
    return await _check_dtdc_website(destination, client)


async def _check_dtdc_website(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Backup: DTDC's own website lookup (dtdc.com > Support > Service Guide)."""
    manual = {
        "status": "manual_check",
        "serviceable": None,
        "delivery_text": "Delivery: 1-2 Days",
        "cod_text": "COD: Supported (₹50,000)",
    }
    # DTDC needs a pickup PIN as well. Set DTDC_ORIGIN_PINCODE in Vercel to your dispatch PIN.
    origin = (os.getenv("DTDC_ORIGIN_PINCODE") or "").strip()
    if not re.fullmatch(r"\d{6}", origin):
        origin = "110001"
    try:
        resp = await client.post(
            "https://www.dtdc.com/wp-json/custom/v1/dtdc-pincode/",
            json={"orgPincode": origin, "desPincode": destination},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://www.dtdc.com",
                "Referer": "https://www.dtdc.com/support-service-guide/",
            },
        )
        data = resp.json() if resp.status_code == 200 else None
    except Exception as exc:
        logging.warning("DTDC lookup failed for %s: %r", destination, exc)
        return manual

    rows = data.get("PIN_CITY") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        # Invalid PINs come back as messages instead, e.g. {"MESSAGE": "DESTPIN is not valid", ...}
        messages: list[str] = []

        def _collect(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("MESSAGE"):
                    messages.append(str(node["MESSAGE"]))
                for v in node.values():
                    _collect(v)
            elif isinstance(node, list):
                for v in node:
                    _collect(v)

        _collect(data)
        text = " | ".join(messages)
        if re.search(r"DEST\s*PIN[^|]*(not valid|invalid|not serviceable)", text, re.I):
            return {
                "status": "checked",
                "serviceable": False,
                "delivery_text": "Delivery: Unavailable",
                "cod_text": "COD: Not Available",
            }
        logging.warning("DTDC: unexpected reply for %s (HTTP %s): %s", destination, resp.status_code, resp.text[:200])
        return manual

    row = next(
        (x for x in rows if isinstance(x, dict) and str(x.get("PIN") or "").strip() == destination),
        None,
    )
    if row is None and destination == origin and rows and isinstance(rows[0], dict):
        row = rows[0]
    if row is None or not str(row.get("CITY") or "").strip():
        return {
            "status": "checked",
            "serviceable": False,
            "delivery_text": "Delivery: Unavailable",
            "cod_text": "COD: Not Available",
        }

    coverage = str(row.get("PARTIALSERV_AREA_AND_CITY") or "").strip().upper()
    if coverage == "FULLY SERVICEABLE":
        return {
            "status": "checked",
            "serviceable": True,
            "delivery_text": "Delivery: 1-2 Days",
            "cod_text": "COD: Supported (₹50,000)",
        }
    # Partly serviceable: DTDC covers only some areas of this PIN.
    return {**manual, "delivery_text": f"Delivery: {coverage.title() or 'Partially serviceable'}"}


async def check_indiapost(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        return _extract_radar_data(
            text,
            "India Post",
            ["India Post (Speed Post)", "India Post", "Speed Post"],
            default_eta="Delivery: 3-5 Days",
            default_cod="COD: Supported (₹25,000)",
            default_serviceable=True,
        )
    return {
        "status": "checked",
        "serviceable": True,
        "delivery_text": "Delivery: 3-5 Days",
        "cod_text": "COD: Supported (₹25,000)",
    }


async def check_shree_maruti(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    custom_api = (os.getenv("SHREE_MARUTI_API_URL") or "").strip()
    if custom_api:
        try:
            resp = await client.get(custom_api, params={"pincode": destination, "pin": destination})
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and "serviceable" in data:
                    ok = bool(data["serviceable"])
                    return {
                        "status": "checked",
                        "serviceable": ok,
                        "delivery_text": str(data.get("delivery") or "Delivery: 2-4 Days"),
                        "cod_text": str(data.get("cod") or "COD: Supported (₹25,000)"),
                    }
        except Exception:
            pass
    # Same PIN lookup that Shree Maruti's own website uses (Contact us > Search Pincode).
    try:
        resp = await client.post(
            "https://shreemaruti.com/wp-admin/admin-ajax.php",
            params={"action": "sm_api", "ep": "network"},
            json={"type": "pincode", "term": destination},
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://shreemaruti.com/contact-us/",
            },
        )
        data = resp.json() if resp.status_code == 200 else None
        rows = data.get("data") if isinstance(data, dict) and str(data.get("success")) == "1" else None
        rows = [
            x for x in (rows if isinstance(rows, list) else [])
            if isinstance(x, dict) and str(x.get("Pincode") or "").strip() == destination
        ]
        if rows:
            def _blocked(row: dict[str, Any]) -> bool:
                return bool(re.search(r"\bnon?\b|\bnot\b|unserviceable|no service", str(row.get("area_type") or ""), re.I))

            ok = not all(_blocked(x) for x in rows)
            return {
                "status": "checked",
                "serviceable": ok,
                "delivery_text": "Delivery: 2-4 Days" if ok else "Delivery: Unavailable",
                "cod_text": "COD: Supported (₹25,000)" if ok else "COD: Not Available",
            }
        logging.warning("Shree Maruti: no match for %s (HTTP %s): %s", destination, resp.status_code, resp.text[:200])
    except Exception as exc:
        logging.warning("Shree Maruti lookup failed for %s: %r", destination, exc)
    return {
        "status": "manual_check",
        "serviceable": None,
        "delivery_text": "Delivery: 2-4 Days",
        "cod_text": "COD: Supported (₹25,000)",
    }


async def check_gms(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    url = "https://gmsglobe.com/webapi/get-pincode.php"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://gmsglobe.com/",
    }
    try:
        resp = await client.get(url, params={"pin": destination}, headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            pindata = data.get("pindata") if isinstance(data, dict) else None
            if isinstance(pindata, list) and len(pindata) > 0 and isinstance(pindata[0], dict):
                row = pindata[0]
                courier_ok = str(row.get("courier") or "").strip().upper() == "Y"
                gold_ok = str(row.get("gold") or "").strip().upper() == "Y"
                logistics_ok = str(row.get("logistics") or "").strip().upper() == "Y"
                any_ok = courier_ok or gold_ok or logistics_ok
                return {
                    "status": "checked",
                    "serviceable": any_ok,
                    "delivery_text": "Delivery: 2-4 Days" if any_ok else "Delivery: Unavailable",
                    "cod_text": "COD: Supported (₹50,000)" if any_ok else "COD: Not Available",
                }
            return {
                "status": "checked",
                "serviceable": False,
                "delivery_text": "Delivery: Unavailable",
                "cod_text": "COD: Not Available",
            }
    except Exception:
        pass
    return {
        "status": "manual_check",
        "serviceable": None,
        "delivery_text": "Delivery: 2-4 Days",
        "cod_text": "COD: Supported (₹50,000)",
    }


SERVICE_CATALOG: list[dict[str, Any]] = [
    {"id": "delhivery", "name": "Delhivery", "handler": check_delhivery},
    {"id": "bluedart", "name": "Blue Dart", "handler": check_bluedart},
    {"id": "dtdc", "name": "DTDC", "handler": check_dtdc},
    {"id": "indiapost", "name": "India Post", "handler": check_indiapost},
    {"id": "shree_maruti", "name": "Shree Maruti", "handler": check_shree_maruti},
    {"id": "gms", "name": "GMS", "handler": check_gms},
]

SERVICE_MAP: dict[str, dict[str, Any]] = {s["id"]: s for s in SERVICE_CATALOG}


class CheckRequest(BaseModel):
    destinations: list[str] = Field(..., min_length=1, max_length=50)
    services: list[str] | None = None


@app.get("/rdp-logo")
async def rdp_logo():
    """Animated Ramadevi Foods logo (used by the loading screen)."""
    return Response(
        content=base64.b64decode(RDP_LOGO_B64),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def resolve_pincode_area(pincode: str, client: httpx.AsyncClient) -> str:
    try:
        resp = await client.get(f"https://api.postalpincode.in/pincode/{pincode}")
        payload = resp.json()
        if payload and payload[0].get("Status") == "Success":
            offices = payload[0].get("PostOffice") or []
            if offices:
                po = offices[0]
                block = (po.get("Block") or "").strip()
                division = (po.get("Division") or "").strip()
                district = (po.get("District") or "").strip()
                state = (po.get("State") or "").strip()
                locality = block if block and block.lower() not in {"na", "n/a", "none"} else (
                    division if division and division.lower() not in {"na", "n/a", "none"} else ""
                )
                if locality and district and locality.lower() != district.lower():
                    return f"{locality} ({district}), {state}".strip(", ")
                return f"{locality or district or 'India'}, {state}".strip(", ")
    except Exception:
        pass
    return "India"


async def evaluate_destination(
    destination: str,
    selected_services: list[dict[str, Any]],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    cache_key = (CACHE_VERSION, destination)
    now = time.time()
    cached_by_id: dict[str, dict[str, Any]] = {}

    if cache_key in CACHE and now - CACHE[cache_key][0] < CACHE_TTL:
        for item in CACHE[cache_key][1].get("services", []):
            cached_by_id[item["id"]] = item

    area = await resolve_pincode_area(destination, client)
    services_out = []

    for svc in selected_services:
        sid = svc["id"]
        if sid in cached_by_id:
            services_out.append(cached_by_id[sid])
            continue

        async with semaphore:
            fn: Callable[[str, httpx.AsyncClient], Awaitable[dict[str, Any]]] = svc["handler"]
            outcome = await fn(destination, client)

        entry = {"id": sid, "name": svc["name"], **outcome}
        services_out.append(entry)

        # Never cache an unconfirmed result, or one failed lookup would stick for 24 hours.
        if outcome.get("serviceable") is None:
            continue

        existing = CACHE[cache_key][1]["services"] if cache_key in CACHE else []
        merged = {x["id"]: x for x in existing}
        merged[sid] = entry
        CACHE[cache_key] = (now, {"destination": destination, "area": area, "services": list(merged.values())})

    return {"destination": destination, "area": area, "services": services_out}


@app.post("/api/check")
async def check_pincodes(req: CheckRequest):
    pins: list[str] = []
    for p in req.destinations:
        clean = p.strip()
        if re.fullmatch(r"\d{6}", clean) and clean not in pins:
            pins.append(clean)

    if not pins:
        return {"error": "Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.", "results": []}

    requested = req.services if req.services else [s["id"] for s in SERVICE_CATALOG]
    chosen = [SERVICE_MAP[sid] for sid in requested if sid in SERVICE_MAP] or SERVICE_CATALOG

    sem = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        results = await asyncio.gather(*[evaluate_destination(pin, chosen, client, sem) for pin in pins])

    return {"results": results}


@app.get("/api/bluedart/serviceability")
async def bluedart_serviceability(pincode: str = ""):
    """Blue Dart only: GetServicesforPincode for one pincode (credentials stay on the server)."""
    pin = (pincode or "").strip()
    if not re.fullmatch(r"\d{6}", pin):
        return Response(json.dumps({"ok": False, "error": "Enter a valid 6-digit pincode."}), status_code=400, media_type="application/json")
    async with httpx.AsyncClient(timeout=BLUEDART_TIMEOUT, follow_redirects=True) as client:
        try:
            data = await bluedart_pincode_services(pin, client)
        except BlueDartError as exc:
            return Response(json.dumps({"ok": False, "pincode": pin, "error": str(exc)}), status_code=502, media_type="application/json")
    return {"ok": True, "pincode": pin, **data}


@app.get("/api/bluedart/diagnose")
async def bluedart_diagnose_route(request: Request, pincode: str = "516360"):
    """Production diagnostics for the Blue Dart pincode API. Off unless BLUEDART_DIAG_KEY is set in Vercel.
    Call with header  X-Diag-Key: <your BLUEDART_DIAG_KEY>. Never returns credentials or tokens."""
    expected = _bluedart_env("BLUEDART_DIAG_KEY")
    if not expected or request.headers.get("x-diag-key", "") != expected:
        return Response(json.dumps({"detail": "Not Found"}), status_code=404, media_type="application/json")
    pin = (pincode or "").strip()
    if not re.fullmatch(r"\d{6}", pin):
        return Response(json.dumps({"error": "Enter a valid 6-digit pincode."}), status_code=400, media_type="application/json")
    return Response(json.dumps(await bluedart_diagnose(pin), indent=2), media_type="application/json", headers={"Cache-Control": "no-store"})

@app.get("/", response_class=HTMLResponse)
async def index():
    return PAGE


@app.get("/pincode", response_class=HTMLResponse)
async def pincode_page():
    return PAGE


# ---------------------------------------------------------------------------
# Web page
# ---------------------------------------------------------------------------
PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Ramadevi Food Products · PIN Code Service Checker</title>
<link rel="icon" href="__MARK__" />
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400..800&display=swap" rel="stylesheet" />
<script defer src="https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js"></script>
<style>
  :root { color-scheme:light; --wine:#4a2230; --wine-2:#7c2f4a; --btn1:#8a3350; --btn2:#7c2b47; --gold:#e6bd7c; --slate:#7a6d76; --line:#efe5e6; --pink:#f9eff1; --pink-2:#faf4f5; --cream:#fbf9f8; --green:#4f9d72; }
  /* Text and spacing scale gently with the screen. */
  html { font-size:clamp(14px, min(.9vw, 1.5vh), 15.5px); }
  *, *::before, *::after { box-sizing:border-box; }
  body { margin:0; min-height:100vh; display:flex; flex-direction:column; overflow-x:hidden; font-family:'DM Sans',system-ui,-apple-system,'Segoe UI',sans-serif; font-size:1rem; line-height:1.3; color:var(--wine); background:radial-gradient(ellipse at 85% 10%,#fdeff0 0,transparent 45%),radial-gradient(ellipse at 10% 90%,#fdeeee 0,transparent 45%),#fdf7f4; -webkit-font-smoothing:antialiased; }
  h1,h2,h3,p { margin:0; }
  button,input,textarea { font:inherit; color:inherit; }
  button { cursor:pointer; background:none; border:0; padding:0; }
  button:focus-visible, label:focus-within, a:focus-visible { outline:3px solid rgba(214,60,105,.45); outline-offset:2px; }
  [hidden] { display:none !important; }
  .i { width:1em; height:1em; flex:none; display:block; fill:none; stroke:currentColor; stroke-width:2; stroke-linecap:round; stroke-linejoin:round; }
  .i.solid { fill:currentColor; stroke:none; }

  /* Header */
  .top { position:relative; z-index:30; height:6.05rem; color:#fff; background:linear-gradient(90deg,#8f0d35 0,#650824 35%,#5d0720 60%,#600722 100%); flex:none; }
  .top-art { position:absolute; inset:0; overflow:hidden; pointer-events:none; background:linear-gradient(180deg,rgba(190,20,75,.22),rgba(60,0,20,.18)); }
  .top-art::after { content:''; position:absolute; right:6.5rem; top:-13.5rem; width:26rem; height:19rem; border-radius:50%; background:linear-gradient(200deg,#b3154a,#84103a 70%); opacity:.75; }
  .top-in { position:relative; height:100%; padding:0 2rem 0 2.2rem; display:flex; align-items:center; }
  .brand { display:flex; align-items:center; gap:1.1rem; text-align:left; }
  .brand img { width:4rem; height:4rem; border-radius:50%; background:#fff; box-shadow:0 0 0 2px var(--gold),0 3px 10px rgba(0,0,0,.25); }
  .brand b { font-size:1.4rem; font-weight:500; letter-spacing:-.01em; white-space:nowrap; }
  .brand i { width:1px; height:2.5rem; background:rgba(255,255,255,.4); margin:0 .3rem; }
  .brand span { font-size:1.28rem; font-weight:500; color:var(--gold); letter-spacing:-.015em; white-space:nowrap; }
  .nav { display:flex; align-self:flex-start; height:5.2rem; margin-left:1.9rem; }
  .nav > div { position:relative; display:flex; }
  .tab { display:flex; align-items:center; gap:.9rem; padding:0 1.75rem; font-size:1.25rem; font-weight:500; white-space:nowrap; border-bottom:.3rem solid transparent; transition:background .15s; }
  .tab:hover { background:rgba(255,255,255,.06); }
  .tab.on { background:linear-gradient(180deg,rgba(170,20,65,.28),rgba(190,40,85,.42)); border-bottom-color:var(--gold); }
  .tab .i { font-size:1.6rem; } .tab .chev, .pill .chev { font-size:1.2rem; transition:transform .15s; }
  .tab.on .pin { color:var(--gold); }
  [aria-expanded=true] .chev { transform:rotate(180deg); }
  .carriers { position:relative; margin-left:auto; }
  .pill { display:flex; align-items:center; gap:.65rem; height:2.95rem; padding:0 1.1rem 0 1.15rem; border-radius:2rem; font-size:1.12rem; font-weight:500; background:linear-gradient(100deg,#86123c,#74102f); box-shadow:0 3px 12px rgba(40,0,14,.35); white-space:nowrap; }
  .pill::before { content:''; width:1.1rem; height:1.1rem; border-radius:50%; background:#2cab53; }
  .menu { position:absolute; top:calc(100% + .5rem); right:0; min-width:100%; width:max-content; padding:.5rem; border-radius:1rem; background:#fff; border:1px solid var(--line); box-shadow:0 16px 40px rgba(90,10,40,.2); color:var(--wine); z-index:40; }
  .menu > * { display:flex; width:100%; align-items:center; justify-content:space-between; gap:2rem; padding:.65rem .8rem; border-radius:.6rem; font-size:1.05rem; font-weight:500; text-align:left; }
  .menu button:hover { background:var(--pink-2); }
  .menu em { font-style:normal; font-size:.9rem; color:#15803d; background:#e3f6e7; padding:.15rem .6rem; border-radius:1rem; }

  /* Shared */
  main { flex:1 0 auto; width:100%; max-width:1760px; margin:0 auto; padding:2.1rem 1.35rem .2rem 1.9rem; } #v-single,#v-multi { padding-top:1.4rem; padding-bottom:1rem; }
  .card { background:linear-gradient(180deg,#fffdfc,#fdf5f4); border:1px solid var(--line); border-radius:1.4rem; box-shadow:0 .5rem 1.6rem rgba(150,40,70,.07); }
  .band { background:linear-gradient(100deg,#fce4e8,#fbdfe4); border:1px solid #f8d5db; }
  .field { position:relative; display:flex; align-items:center; border:1px solid #f2ced5; border-radius:1rem; background:linear-gradient(180deg,#fdf2f2,#fdf6f5); transition:.15s; }
  .field:focus-within { background:#fff; border-color:#c1496c; box-shadow:0 0 0 4px rgba(190,40,90,.1); }
  .field input,.field textarea { flex:1; min-width:0; border:0; outline:0; background:none; resize:none; font-weight:700; letter-spacing:-.01em; }
  .field .x { color:#66709a; padding:.5rem; }
  .go { width:100%; display:flex; align-items:center; justify-content:center; color:#fff; font-weight:500; border-radius:1rem; background:linear-gradient(180deg,var(--btn1),var(--btn2)); box-shadow:0 .45rem 1rem rgba(110,10,45,.22); transition:.15s; }
  .go:hover { filter:brightness(1.12); transform:translateY(-1px); } .go:active { transform:none; }
  .err { margin-top:.7rem; padding:.7rem .9rem; border-radius:.8rem; font-size:1rem; font-weight:500; color:#b0123a; background:#fff0f2; border:1px solid #f6bcc8; }
  .tick { position:absolute; display:grid; place-items:center; border-radius:50%; background:var(--green); color:#fff; }
  .tick .i { stroke-width:3.2; font-size:.62em; }
  .off .tick { background:#fff; box-shadow:inset 0 0 0 2px #e3c3ca; } .off .tick .i { visibility:hidden; }
  .off .logo { filter:grayscale(1); opacity:.4; }
  .logo { display:block; object-fit:contain; }
  .link { color:var(--wine-2); font-weight:500; } .link:hover { text-decoration:underline; }
  .chip { display:inline-flex; align-items:center; gap:.4rem; padding:.36rem .8rem; border-radius:2rem; font-size:.95rem; font-weight:600; white-space:nowrap; }
  .chip .i { stroke-width:3; } .ok { color:#11752f; background:#dcf5dd; } .warn { color:#b85c00; background:#ffecc9; } .no { color:#be1233; background:#fddce0; } .idle { color:#75677a; background:#f3ecef; }
  .warn .i, .no .i { stroke-width:2.4; }
  .small-btn { display:inline-flex; align-items:center; gap:.6rem; height:2.4rem; padding:0 1.1rem; border-radius:2rem; border:1px solid #f0c0ca; background:#fff7f7; color:var(--wine); font-size:1rem; font-weight:600; white-space:nowrap; }
  .small-btn:hover { background:#fde7eb; }
  .small-btn:disabled { opacity:.45; cursor:not-allowed; }
  .medal { display:grid; place-items:center; flex:none; border-radius:50%; }

  /* Landing */
  .landing { display:grid; grid-template-columns:28.95rem minmax(0,1fr); gap:1.05rem; align-items:stretch; }
  .l-left { min-height:47.4rem; padding:1.85rem 1.3rem 1rem 1.6rem; display:flex; flex-direction:column; overflow:hidden; }
  .l-head { display:flex; gap:1.55rem; align-items:flex-start; } .l-head > .i { font-size:3.85rem; width:2.8rem; color:#a5113f; }
  .l-head h1 { font-size:2.06rem; font-weight:600; letter-spacing:-.035em; margin-top:.4rem; line-height:1.2; white-space:nowrap; } .l-head p { font-size:1.36rem; color:var(--slate); letter-spacing:-.015em; margin-top:.2rem; }
  .l-left .field { height:4.75rem; margin-top:1.55rem; padding:0 1.2rem 0 1.5rem; } .l-left .field > .i { font-size:2.15rem; width:1.6rem; color:#b3133f; margin-right:1.4rem; } .l-left input { font-size:1.85rem; font-weight:600; } .l-left .x { font-size:1.65rem; }
  .hint { display:flex; align-items:center; gap:1rem; margin:1.4rem .85rem 1.5rem; font-size:1.18rem; color:var(--slate); letter-spacing:-.01em; } .hint .i { font-size:1.65rem; color:#3c4580; }
  .l-left .go { height:5.1rem; font-size:1.42rem; gap:1.2rem; flex:none; } .l-left .go .i { font-size:2.1rem; } .l-left .go .i:last-child { font-size:1.7rem; }
  .l-left hr { width:calc(100% - 2rem); border:0; border-top:1px solid #f0c3cc; margin:1.85rem 1rem 1.6rem; flex:none; }
  .rc-h { display:flex; align-items:center; gap:1.1rem; font-size:1.42rem; font-weight:500; color:var(--wine-2); letter-spacing:-.02em; } .rc-h > .i { font-size:2.4rem; color:var(--wine); } .rc-h .link { margin-left:auto; display:flex; align-items:center; gap:.5rem; font-size:1.25rem; }
  .rc { margin-top:.9rem; display:grid; gap:.4rem; overflow:auto; max-height:17rem; position:relative; z-index:1; }
  .rc button { display:grid; grid-template-columns:minmax(0,1fr) auto auto; align-items:center; gap:1.2rem; height:3.1rem; padding:0 1rem 0 1.25rem; border-radius:.8rem; background:linear-gradient(90deg,#fbe3e7,#fbe9eb); text-align:left; flex:none; } .rc button:hover { background:#f9d6dd; }
  .rc b { font-size:1.4rem; font-weight:600; letter-spacing:-.03em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; } .rc span { font-size:1.06rem; color:var(--slate); letter-spacing:-.02em; white-space:nowrap; } .rc .i { color:#a5113f; font-size:1.4rem; stroke-width:2.4; }
  .rc p { font-size:1.1rem; color:var(--slate); padding:.6rem .2rem; }
  .sky { display:block; width:calc(100% + .9rem); height:6.2rem; margin:auto -.15rem 0 -.5rem; border-radius:0 0 1rem 1rem; flex:none; }
  .r-head { position:relative; display:flex; align-items:center; gap:1.5rem; height:7.65rem; padding:0 1.3rem; border-radius:1.4rem 1.4rem 0 0; }
  .r-head .medal { width:4.1rem; height:4.1rem; background:radial-gradient(circle at 50% 30%,#e0587e,#c52f5c); } .r-head .medal svg { width:3.4rem; }
  .r-head h2 { font-size:2rem; font-weight:600; letter-spacing:-.035em; color:var(--wine-2); line-height:1.2; } .r-head p { font-size:1.33rem; color:var(--slate); letter-spacing:-.015em; }
  .sel { position:relative; margin-left:auto; } .sel > button { display:flex; align-items:center; gap:1rem; height:3.5rem; padding:0 1.35rem; border-radius:2rem; background:#f9cbd4; border:1px solid #f6bfca; font-size:1.45rem; font-weight:500; white-space:nowrap; letter-spacing:-.02em; } .sel .chev { font-size:1.6rem; transition:transform .15s; }
  .tiles { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); grid-auto-rows:14.95rem; gap:.95rem; padding:.95rem .65rem; }
  .tile { position:relative; display:flex; flex-direction:column; align-items:center; justify-content:center; padding-top:.6rem; border:1px solid #f2c6cf; border-radius:1.2rem; background:linear-gradient(180deg,#fefaf8,#fbefef); transition:.18s; }
  .tile:hover { transform:translateY(-3px); box-shadow:0 .8rem 1.8rem rgba(150,40,70,.12); }
  .tile .tick { top:.9rem; right:1rem; width:2.1rem; height:2.1rem; font-size:2rem; }
  .tile .logo { height:5rem; width:74%; } .tile b { margin-top:1.15rem; font-size:1.7rem; font-weight:600; letter-spacing:-.03em; line-height:1.25; } .tile span:last-child { margin-top:.35rem; font-size:1.36rem; color:var(--slate); letter-spacing:-.015em; }
  .tile.off b { color:#8d6a74; }

  /* Result views: shared left panel bits */
  .p-head { display:flex; gap:1.05rem; align-items:flex-start; } .p-head > .i { font-size:2.6rem; width:2rem; color:#8f0d35; } .p-head h2 { font-size:1.45rem; font-weight:600; letter-spacing:-.025em; } .p-head p { font-size:1.02rem; color:var(--slate); } .p-head .link { margin-left:auto; display:flex; gap:.4rem; align-items:center; font-size:1rem; padding-top:.3rem; white-space:nowrap; }
  .res .field { margin-top:.9rem; padding:0 .6rem 0 1.05rem; } .res .field > .i { font-size:1.6rem; width:1.2rem; color:#8f0d35; margin-right:.8rem; } .res .field input,.res .field textarea { font-size:1.2rem; font-weight:600; } .res .x { font-size:1.35rem; }
  .res .go { font-size:1.18rem; gap:.9rem; height:3.7rem; } .res .go .i { font-size:1.5rem; }

  /* Single PIN */
  .single { display:grid; grid-template-columns:28.5rem minmax(0,1fr); gap:1.2rem; padding-top:1.6rem; }
  .s-pin { padding:1.2rem 1.3rem 1.3rem; } .s-pin .field { height:3.5rem; } .s-pin .go { margin-top:1.1rem; }
  .s-cour { overflow:hidden; display:flex; flex-direction:column; }
  .bar { display:flex; align-items:center; gap:1rem; min-height:4rem; padding:.5rem 1.4rem; } .bar h2 { font-size:1.45rem; font-weight:600; letter-spacing:-.025em; } .bar .medal { width:2.3rem; height:2.3rem; background:#f7bccb; } .bar .medal svg { width:1.75rem; } .bar .end { margin-left:auto; display:flex; align-items:center; gap:1rem; font-size:1.05rem; flex-wrap:wrap; justify-content:flex-end; }
  .s-cour .bar, .s-res > .bar { border-width:0 0 1px; }
  .count { display:flex; align-items:center; gap:.6rem; padding:.45rem 1rem; border-radius:2rem; background:#f9cbd4; font-size:1rem; font-weight:500; }
  .s-tiles { flex:1; display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:.75rem; padding:.85rem .95rem; }
  .mini { position:relative; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:.7rem; min-height:6.6rem; padding:.6rem; border:1px solid #f6dfe2; border-radius:.9rem; background:linear-gradient(180deg,#fffdfc,#fcf1f1); box-shadow:0 2px 6px rgba(150,40,70,.05); transition:.15s; font-size:1.1rem; font-weight:500; }
  .mini:hover { border-color:#e79fb0; } .mini .logo { height:2.7rem; width:80%; } .mini .tick { top:.5rem; right:.5rem; width:1.35rem; height:1.35rem; font-size:1.3rem; background:#8f0d35; }
  .mini.off .tick { background:#fff; }
  .s-res { grid-column:1/-1; overflow:hidden; }
  .cards { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:.9rem; padding:.9rem; }
  .rc-card { display:grid; grid-template-columns:minmax(0,40%) minmax(0,1fr); padding:1rem 1.1rem .75rem 1.4rem; border:1px solid #f6dfe2; border-radius:1.1rem; background:linear-gradient(180deg,#fffefd,#fdf4f3); box-shadow:0 2px 8px rgba(150,40,70,.05); }
  .rc-card .logo { height:2.7rem; width:100%; max-width:9.4rem; object-position:left center; } .rc-card h3 { font-size:1.2rem; font-weight:600; margin-top:.45rem; }
  .rc-card .st { text-align:right; } .rc-card ul { list-style:none; margin:.65rem 0 0; padding:0; display:grid; gap:.35rem; color:var(--slate); font-size:1.05rem; } .rc-card li { display:flex; gap:.7rem; align-items:center; } .rc-card li .i { font-size:1.1rem; } .rc-card li i { width:1.1rem; font-style:normal; text-align:center; font-weight:600; flex:none; }
  .rc-card footer { grid-column:1/-1; display:flex; align-items:center; justify-content:space-between; margin-top:.6rem; padding-top:.6rem; border-top:1px solid #f9e6e8; font-size:1.15rem; color:#9a8d9f; } .rc-card footer b { color:var(--wine); font-weight:600; }
  .empty { grid-column:1/-1; padding:2.5rem; text-align:center; font-size:1.15rem; color:var(--slate); }
  .note { grid-column:1/-1; justify-self:center; display:flex; align-items:center; gap:.8rem; padding:.75rem 3rem; border-radius:1rem; background:#fbe6e9; color:var(--slate); font-size:1.02rem; } .note .i { font-size:1.3rem; }

  .rc-card.yes { background:linear-gradient(180deg,#d8f5df,#c2ecce); border-color:#6cc98a; box-shadow:0 2px 10px rgba(25,130,65,.14); } .rc-card.yes footer { border-color:#a5dcb6; color:#4b6b57; } .rc-card.yes ul { color:#2f4a3b; } .rc-card.yes .small-btn { border-color:#8fd3a5; background:#f4fff7; color:#0f5f2b; } .yes .chip.ok { background:#17803a; color:#fff; } .matrix td.yes { background:#cdf0d6; border-color:#b4e2c1; }

  /* Multi PIN */
  .multi { display:grid; grid-template-columns:28.5rem minmax(0,1fr); gap:1.2rem; padding-top:1.6rem; align-items:start; }
  .col { display:grid; gap:1rem; min-width:0; } .m-pin { padding:1.2rem 1.1rem 1.1rem; } .m-pin .field { align-items:flex-start; padding-top:.35rem; } .m-pin textarea { height:4.9rem; padding:.55rem 0; }
  .m-pin .hint { margin:.6rem 0 .9rem; padding:.6rem .9rem; border-radius:.8rem; background:#f8eff4; font-size:1.02rem; } .m-pin .hint .i { font-size:1.3rem; }
  .m-h { display:flex; justify-content:space-between; margin:1.2rem .1rem .8rem; font-size:1.1rem; font-weight:500; } .m-h .link { text-decoration:underline; }
  .m-tiles { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:.7rem; } .m-tiles .mini { min-height:4.7rem; gap:.25rem; font-size:.95rem; } .m-tiles .mini .logo { height:2rem; } .m-tiles .mini .tick { top:.3rem; right:.3rem; }
  .fast { position:relative; overflow:hidden; display:flex; gap:1rem; padding:1.1rem 1.2rem 2.2rem; border-radius:1.2rem; background:linear-gradient(110deg,#fde3e5,#fad5dc); border:1px solid #f8d5db; } .fast > .i { font-size:2rem; color:#dd7a12; } .fast b { font-size:1.2rem; font-weight:600; } .fast p { margin-top:.35rem; font-size:1.02rem; color:var(--slate); max-width:14.5rem; } .fast .truck { margin-left:auto; width:6rem; align-self:flex-start; z-index:1; } .fast .sky { position:absolute; left:0; bottom:0; width:100%; height:2.6rem; margin:0; opacity:.7; }
  .done { display:flex; align-items:center; gap:1.3rem; padding:1rem 1.2rem; border-radius:1.1rem; } .done .medal { width:3.3rem; height:3.3rem; background:#6a0a28; box-shadow:0 0 0 .25rem #f3a9bb; color:#fff; font-size:1.8rem; } .done h2 { font-size:1.5rem; font-weight:600; letter-spacing:-.025em; } .done p { font-size:1.08rem; color:var(--slate); } .done .small-btn { margin-left:auto; height:3rem; }
  .filters { display:flex; flex-wrap:wrap; gap:.7rem; } .filters button { height:3.1rem; padding:0 1.4rem; border-radius:2rem; border:1px solid #f6dfe2; background:#fffcfb; box-shadow:0 2px 6px rgba(150,40,70,.08); font-size:1.1rem; font-weight:500; } .filters button:hover { border-color:#e79fb0; } .filters .on { background:#6a0a28; color:#fff; border-color:#6a0a28; }
  .tbl { overflow-x:auto; border-radius:1.2rem; } table { width:100%; border-collapse:collapse; } .matrix th,.matrix td { padding:1.15rem .45rem; text-align:center; border-left:1px solid #f8e4e6; } .matrix th:first-child,.matrix td:first-child { border-left:0; text-align:left; padding-left:1.3rem; min-width:8.3rem; } .matrix thead th { background:#fcf1f0; font-size:1.08rem; font-weight:500; padding:1.7rem .45rem 1.4rem; } .matrix thead th:first-child { font-size:1.2rem; font-weight:700; } .matrix .logo { height:1.95rem; width:5.6rem; margin:0 auto .55rem; } .matrix tbody tr { border-top:1px solid #f8e4e6; background:#fffdfc; } .matrix td b { font-size:1.35rem; font-weight:700; letter-spacing:-.02em; } .matrix td small { display:block; font-size:.93rem; color:#6f6a85; line-height:1.25; } .matrix .chip { padding:.36rem .6rem; font-size:.93rem; gap:.3rem; }
  .legend { display:grid; grid-template-columns:1fr 1fr 1.15fr 1.35fr; gap:.7rem; padding:1.1rem; } .legend > div { display:flex; align-items:center; gap:.8rem; padding:.9rem 1rem; border-radius:.9rem; font-size:.97rem; color:var(--slate); line-height:1.3; } .legend .ok b { color:#11752f; } .legend .warn b { color:#b85c00; } .legend .no b { color:#be1233; } .legend .ok .i { color:#11752f; } .legend .warn .i { color:#b85c00; } .legend .no .i { color:#be1233; } .legend > div > .i { font-size:1.7rem; stroke-width:2; } .legend .ok { background:#e8f6e6; } .legend .warn { background:#fef0da; } .legend .no { background:#fde3e7; } .legend b { display:block; font-size:1.1rem; font-weight:600; } .legend .medal { width:2.4rem; height:2.4rem; font-size:1.3rem; } .legend .i { stroke-width:2.6; }

  /* Other services */
  .o-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:1.2rem; padding:1.4rem; } .o-grid article { padding:1.6rem; display:flex; flex-direction:column; gap:1.2rem; scroll-margin-top:1rem; } .o-t { display:flex; gap:1.1rem; align-items:flex-start; } .o-t .medal { width:3.4rem; height:3.4rem; background:#fbdbe1; color:#8f0d35; font-size:1.7rem; } .o-t h3 { font-size:1.5rem; font-weight:600; letter-spacing:-.025em; } .o-t p { margin-top:.3rem; font-size:1.08rem; color:var(--slate); line-height:1.45; }
  .o-box { padding:1rem 1.2rem; border-radius:.9rem; background:#fbeaed; font-size:1.05rem; line-height:1.5; color:var(--slate); } .o-box b { display:block; color:var(--wine); } .o-grid .go { width:auto; align-self:flex-start; height:3.4rem; padding:0 1.6rem; gap:.8rem; font-size:1.1rem; } .go:disabled { opacity:.4; cursor:not-allowed; transform:none; filter:none; } .state { font-size:1.05rem; color:var(--slate); }
  .drop { display:flex; flex-direction:column; align-items:center; gap:.4rem; padding:2rem; border:2px dashed #eab3c0; border-radius:1.1rem; background:#fff7f7; cursor:pointer; text-align:center; color:var(--slate); font-size:1.02rem; } .drop:hover { background:#fdecef; } .drop .i { font-size:2.4rem; color:#a5113f; } .drop b { font-size:1.2rem; font-weight:600; color:var(--wine); } .drop input { position:absolute; opacity:0; width:1px; height:1px; }
  .prev { display:grid; gap:.8rem; } .prev table { font-size:1.05rem; } .prev td,.prev th { text-align:left; padding:.5rem .9rem; border-top:1px solid #f8e4e6; } .prev th { background:#fcf1f0; border:0; }

  /* Details popup */
  dialog { width:min(30rem,calc(100vw - 2rem)); padding:0; border:0; border-radius:1.4rem; color:var(--wine); box-shadow:0 2rem 5rem rgba(60,0,25,.35); } dialog::backdrop { background:rgba(60,8,28,.45); backdrop-filter:blur(4px); } .d-in { padding:1.6rem; } .d-top { display:flex; justify-content:space-between; align-items:center; gap:1rem; } .d-top .logo { height:3rem; max-width:11rem; object-position:left; } .d-in h2 { margin:.8rem 0 .9rem; font-size:1.6rem; font-weight:600; letter-spacing:-.02em; } .d-in dl { margin:0 0 1.2rem; font-size:1.1rem; } .d-in dl div { display:flex; justify-content:space-between; gap:1.5rem; padding:.65rem 0; border-top:1px solid #f8e4e6; } .d-in dt { color:var(--slate); } .d-in dd { margin:0; font-weight:600; text-align:right; } .d-act { display:flex; gap:.8rem; } .d-act > * { flex:1; justify-content:center; height:3.1rem; text-decoration:none; } .d-act .pri { color:#fff; background:linear-gradient(180deg,var(--btn1),var(--btn2)); border:0; }

  /* Loader: the uploaded Ramadevi animation */
  #loader { position:fixed; inset:0; z-index:100; display:grid; place-items:center; background:rgba(60,12,32,.42); backdrop-filter:blur(10px); -webkit-backdrop-filter:blur(10px); }
  .disc { position:relative; width:270px; height:270px; display:grid; place-items:center; border-radius:50%; background:#fff; box-shadow:0 24px 70px rgba(50,0,20,.4); } .disc span { width:100%; height:100%; display:grid; place-items:center; border-radius:50%; overflow:hidden; background:#fff; } .disc img { width:200px; height:210px; display:block; margin-top:14px; }
  .disc::after { content:''; position:absolute; inset:-9px; border-radius:50%; background:conic-gradient(from 0deg,rgba(246,184,90,0) 0 25%,var(--gold) 65%,#c3144d 100%); -webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 6px),#000 calc(100% - 5px)); mask:radial-gradient(farthest-side,transparent calc(100% - 6px),#000 calc(100% - 5px)); animation:spin 1.3s linear infinite; }
  @keyframes spin { to { transform:rotate(1turn); } }

  .s-pin .p-head p,.m-pin .p-head p { letter-spacing:-.02em; } .m-pin .p-head { gap:.7rem; } .m-pin .p-head p { white-space:nowrap; } .rc-card li { overflow-wrap:anywhere; }
  @media (min-width:1360px) { body:has(#v-single:not([hidden])) .wave { margin-top:-3rem; position:relative; z-index:-1; } }
  .wave { display:block; width:100%;  height:6.6rem; flex:none; }


  /* ---------- Polish: calmer colours, smaller type, more air ---------- */
  body { color:var(--wine); background:#fbf9f8; }
  .top { height:4.5rem; background:linear-gradient(100deg,#7d3049,#6a2640); box-shadow:0 1px 10px rgba(80,30,50,.1); }
  .top-art { background:none; } .top-art::after { background:#fff; opacity:.045; top:-14.5rem; }
  .top-in, main { max-width:1480px; margin-left:auto; margin-right:auto; }
  .top-in { padding:0 2rem; } main { padding:1.9rem 2rem 1.4rem; } #v-single,#v-multi { padding-top:1.5rem; padding-bottom:1.4rem; }
  .brand { gap:.8rem; } .brand img { width:2.9rem; height:2.9rem; box-shadow:0 0 0 2px rgba(255,255,255,.55); } .brand b { font-size:1.08rem; font-weight:600; } .brand i { height:1.5rem; background:rgba(255,255,255,.25); } .brand span { font-size:.95rem; font-weight:400; color:#ecd2a4; letter-spacing:0; }
  .nav { height:100%; margin-left:1.6rem; } .tab { font-size:.96rem; gap:.6rem; padding:0 1.2rem; border-bottom-width:3px; color:rgba(255,255,255,.75); } .tab .i { font-size:1.1rem; } .tab svg.pin { width:.85rem !important; } .tab.on { color:#fff; background:rgba(255,255,255,.07); }
  .pill { height:2.25rem; font-size:.87rem; font-weight:400; gap:.55rem; padding:0 .9rem; background:rgba(255,255,255,.1); box-shadow:none; } .pill::before { width:.5rem; height:.5rem; background:#86cfa3; } .pill .chev { font-size:.85rem; }
  .menu { border-radius:.8rem; box-shadow:0 12px 32px rgba(80,40,55,.13); } .menu > * { font-size:.93rem; padding:.5rem .7rem; } .menu em { font-size:.8rem; color:#3f7f5b; background:#edf6f0; }
  .card { background:#fff; border-radius:1rem; box-shadow:0 1px 2px rgba(80,40,55,.03),0 8px 24px rgba(80,40,55,.045); }
  .band { background:#fbf4f5; border-color:#f3e8ea; }
  .field { background:#fcfafa; border-color:#ece0e2; border-radius:.75rem; } .field:focus-within { border-color:#b98797; box-shadow:0 0 0 3px rgba(138,51,80,.09); } .field .x { color:#b3a5ab; }
  .field > .i, .l-head > .i, .p-head > .i { color:#a65a74 !important; }
  .go { border-radius:.75rem; background:var(--btn1); box-shadow:0 3px 10px rgba(124,43,71,.16); } .go:hover { background:var(--btn2); filter:none; }
  .err { font-size:.9rem; color:#a8465a; background:#fdf5f6; border-color:#f0d8dc; }
  .chip { font-size:.84rem; font-weight:500; padding:.28rem .7rem; } .ok { color:#3b7d58; background:#eaf5ee; } .warn { color:#a3752f; background:#fcf4e3; } .no { color:#b0566a; background:#fbeef0; } .idle { background:#f5f1f2; }
  .small-btn { height:2.1rem; padding:0 .9rem; font-size:.87rem; font-weight:500; background:#fff; border-color:#eadde0; } .small-btn:hover { background:#faf4f5; }
  .off .tick { box-shadow:inset 0 0 0 1.5px #ddd0d3; }

  .landing { grid-template-columns:23.5rem minmax(0,1fr); gap:1.3rem; }
  .l-left { min-height:0; padding:1.5rem 1.4rem 0; }
  .l-head { gap:.9rem; } .l-head > .i { font-size:2.1rem; width:1.55rem; margin-top:.2rem; } .l-head h1 { font-size:1.32rem; letter-spacing:-.02em; margin:0; } .l-head p { font-size:.95rem; letter-spacing:0; }
  .l-left .field { height:3.3rem; margin-top:1.2rem; padding:0 .7rem 0 1rem; } .l-left .field > .i { font-size:1.2rem; width:.9rem; margin-right:.75rem; } .l-left input { font-size:1.12rem; letter-spacing:.01em; } .l-left .x { font-size:1.1rem; }
  .hint { font-size:.88rem; gap:.5rem; margin:.75rem .2rem 1rem; letter-spacing:0; } .hint .i { font-size:1rem; color:#a497a0; }
  .l-left .go { height:3.2rem; font-size:1.02rem; gap:.7rem; } .l-left .go .i { font-size:1.2rem; } .l-left .go .i:last-child { font-size:1rem; }
  .l-left hr { width:100%; margin:1.4rem 0 1.2rem; border-color:#f3eaec; }
  .rc-h { font-size:1rem; gap:.6rem; color:var(--wine); font-weight:600; letter-spacing:-.01em; } .rc-h > .i { font-size:1.15rem; color:#a65a74; } .rc-h .link { font-size:.88rem; }
  .rc { margin-top:.7rem; gap:.35rem; max-height:14.5rem; } .rc button { height:2.5rem; padding:0 .8rem 0 .9rem; border-radius:.6rem; background:#fbf6f7; flex:none; } .rc button:hover { background:#f7edef; } .rc b { font-size:.98rem; letter-spacing:0; } .rc span { font-size:.84rem; letter-spacing:0; } .rc .i { font-size:.9rem; color:#c09aa6; } .rc p { font-size:.92rem; }
  .l-left .sky { width:calc(100% + 2.8rem); margin:auto -1.4rem 0; height:5.6rem; border-radius:0; opacity:.5; }
  .landing > section:last-child { background:#fff; border:1px solid var(--line); border-radius:1rem; box-shadow:0 1px 2px rgba(80,40,55,.03),0 8px 24px rgba(80,40,55,.045); }
  .r-head { height:5rem; padding:0 1.3rem; gap:.95rem; border-width:0 0 1px; border-radius:1rem 1rem 0 0; } .r-head .medal, .o-t .medal { width:2.6rem; height:2.6rem; background:#f3e1e5; } .r-head .medal svg { width:1.7rem; } .r-head h2 { font-size:1.28rem; color:var(--wine); letter-spacing:-.02em; } .r-head p { font-size:.93rem; letter-spacing:0; }
  .sel > button { height:2.3rem; font-size:.92rem; padding:0 1rem; gap:.5rem; letter-spacing:0; background:#fff; border-color:#eadde0; } .sel .chev { font-size:.9rem; }
  .multi > .col { grid-template-columns:minmax(0,1fr); } .matrix th:not(:first-child) { width:13.2%; }
  .tiles { grid-auto-rows:clamp(11.5rem,30vh,20rem); gap:1rem; padding:1.2rem; } .tile { border-color:#f0e7e8; border-radius:.9rem; background:#fff; padding-top:0; } .tile:hover { border-color:#e0c9cf; box-shadow:0 8px 22px rgba(80,40,55,.07); transform:translateY(-2px); } .tile .tick { width:1.35rem; height:1.35rem; font-size:1.3rem; top:.8rem; right:.8rem; } .tile .logo { height:3.7rem; width:60%; } .tile b { font-size:1.06rem; margin-top:1rem; letter-spacing:-.01em; } .tile span:last-child { font-size:.88rem; letter-spacing:0; margin-top:.1rem; }

  .single,.multi { grid-template-columns:23.5rem minmax(0,1fr); gap:1.2rem; } .p-head { gap:.8rem; } .p-head > .i { font-size:1.9rem; width:1.4rem; } .p-head h2, .bar h2 { font-size:1.12rem; letter-spacing:-.015em; } .p-head p { font-size:.88rem; letter-spacing:0 !important; } .p-head .link { font-size:.87rem; }
  .res .field input,.res .field textarea { font-size:1.02rem; } .res .field > .i { font-size:1.1rem; width:.85rem; } .res .x { font-size:1rem; } .res .go { height:2.95rem; font-size:.98rem; } .res .go .i { font-size:1.1rem; } .s-pin .field { height:2.95rem; } .s-pin .go { margin-top:.9rem; }
  .bar { min-height:3.4rem; padding:.45rem 1.2rem; gap:.75rem; } .bar .medal { width:1.9rem; height:1.9rem; background:#f3e1e5; } .bar .medal svg { width:1.3rem; } .bar .end { font-size:.9rem; color:var(--slate); } .bar .end b { color:var(--wine); } .count { font-size:.86rem; color:var(--wine); background:#f5e9eb; padding:.3rem .8rem; }
  .mini { min-height:5.6rem; font-size:.88rem; gap:.5rem; background:#fff; border-color:#f0e7e8; box-shadow:none; } .mini .logo { height:2.1rem; width:70%; } .mini .tick { width:1.05rem; height:1.05rem; font-size:1rem; top:.45rem; right:.45rem; background:#a65a74; } .mini.off .tick { background:#fff; }
  .s-tiles { gap:.7rem; padding:.9rem; } .cards { gap:.9rem; padding:1rem; } .rc-card { background:#fff; border-color:#f0e7e8; border-radius:.85rem; box-shadow:none; padding:1.1rem 1.1rem .8rem 1.2rem; } .rc-card .logo { height:2rem; max-width:7rem; } .rc-card h3 { font-size:1rem; } .rc-card ul { font-size:.9rem; gap:.25rem; } .rc-card li { gap:.5rem; } .rc-card li .i { font-size:.95rem; } .rc-card footer { font-size:.92rem; margin-top:.8rem; padding-top:.7rem; border-color:#f5eeef; }
  .rc-card.yes { background:#f1f9f4; border-color:#cfe8d8; box-shadow:none; } .rc-card.yes footer { border-color:#dceee3; color:#7c9486; } .rc-card.yes ul { color:#5f7467; } .rc-card.yes .small-btn { background:#fff; border-color:#d3e8db; color:#3b7d58; } .rc-card.yes .small-btn:hover { background:#f6fbf8; } .yes .chip.ok { background:#d9efe1; color:#2f6f4b; } .matrix td.yes { background:#f1f9f4; border-color:#e2f0e8; } .matrix td.yes .chip.ok { background:none; padding:.28rem 0; }
  .note { font-size:.86rem; padding:.55rem 1.6rem; background:#f7f0f1; } .note .i { font-size:1rem; } .empty { font-size:.95rem; }
  .m-h { font-size:.92rem; } .m-tiles .mini { min-height:3.9rem; font-size:.78rem; gap:.15rem; } .m-tiles .mini .logo { height:1.6rem; width:62%; } .m-pin textarea { height:4rem; } .m-pin .hint { font-size:.86rem; margin:.6rem 0 .8rem; background:#faf6f7; }
  .fast { background:#fbf4f5; border-color:#f3e8ea; padding:1rem 1.1rem 1.8rem; border-radius:1rem; gap:.7rem; } .fast > .i { font-size:1.3rem; color:#d3a257; } .fast b { font-size:.98rem; } .fast p { font-size:.87rem; max-width:13rem; margin-top:.15rem; } .fast .truck { width:4.4rem; opacity:.7; } .fast .sky { height:1.9rem; opacity:.35; }
  .done { padding:.85rem 1.1rem; border-radius:1rem; gap:1rem; } .done .medal { width:2.3rem; height:2.3rem; font-size:1.15rem; background:#8a3350; box-shadow:0 0 0 .22rem #f0dde2; } .done h2 { font-size:1.15rem; letter-spacing:-.015em; } .done p { font-size:.9rem; } .done .small-btn { height:2.4rem; }
  .filters { gap:.5rem; } .filters button { height:2.2rem; padding:0 1rem; font-size:.89rem; border-color:#eee3e5; background:#fff; box-shadow:none; } .filters .on { background:#8a3350; border-color:#8a3350; }
  .tbl { border-radius:1rem; } .matrix th,.matrix td { padding:.95rem .4rem; border-left-color:#f7f0f1; } .matrix thead th { background:#fcf8f8; font-size:.88rem; padding:1.15rem .4rem .95rem; } .matrix thead th:first-child { font-size:.92rem; font-weight:600; } .matrix tbody tr { border-color:#f5eeef; background:#fff; } .matrix .logo { height:1.5rem; width:4.6rem; margin-bottom:.4rem; } .matrix td b { font-size:1.02rem; font-weight:600; letter-spacing:0; } .matrix td small { font-size:.81rem; color:#8d8189; } .matrix .chip { font-size:.83rem; padding:.28rem .55rem; }
  .legend { padding:.8rem; gap:.6rem; } .legend > div, .legend .ok, .legend .warn, .legend .no { background:#fcfafa !important; } .legend > div { font-size:.83rem; padding:.65rem .8rem; gap:.65rem; } .legend b { font-size:.9rem; } .legend .medal { width:1.7rem; height:1.7rem; font-size:.9rem; } .legend .ok .medal { background:#dff0e5 !important; } .legend .warn .medal { background:#faecd0 !important; } .legend .no .medal { background:#f7e0e4 !important; } .legend .ok .i,.legend .ok b { color:#3b7d58; } .legend .warn .i,.legend .warn b { color:#a3752f; } .legend .no .i,.legend .no b { color:#b0566a; } .legend > div > .i { font-size:1.1rem; }

  #v-other .bar h2 { font-size:1.28rem !important; color:var(--wine) !important; } #v-other .bar p { font-size:.93rem !important; } .o-grid article { box-shadow:none; padding:1.4rem; } .o-t .medal { font-size:1.2rem; color:#a65a74; } .o-t h3 { font-size:1.12rem; letter-spacing:-.015em; } .o-t p { font-size:.93rem; } .o-box { font-size:.9rem; background:#faf6f7; } .o-grid .go { height:2.8rem; font-size:.95rem; padding:0 1.3rem; } .state { font-size:.9rem; } .drop { font-size:.89rem; padding:1.6rem; border:1.5px dashed #e0cdd2; background:#fdfbfb; } .drop:hover { background:#faf5f6; } .drop .i { font-size:1.7rem; color:#a65a74; } .drop b { font-size:1rem; } .prev table { font-size:.92rem; }
  dialog { width:min(26rem,calc(100vw - 2rem)); border-radius:1rem; } dialog::backdrop { background:rgba(74,34,48,.28); } .d-top .logo { height:2.2rem; max-width:8rem; } .d-in h2 { font-size:1.2rem; } .d-in dl { font-size:.94rem; } .d-in dd { font-weight:500; } .d-act > * { height:2.6rem; } .d-act .pri { background:var(--btn1); } .d-act .pri:hover { background:var(--btn2); }
  #loader { background:rgba(251,247,247,.72); } .disc { box-shadow:0 16px 50px rgba(80,40,55,.14); } .disc::after { background:conic-gradient(from 0deg,rgba(230,189,124,0) 0 25%,#e6bd7c 65%,#a65a74 100%); }
  .wave { height:4.6rem; }


  /* ---------- v4: empty inputs, full-screen fit, taller header ---------- */
  .field input::placeholder, .field textarea::placeholder { color:var(--wine); opacity:.28; font-weight:500; }
  .top { height:4.815rem; } .brand img { width:3.1rem; height:3.1rem; } .brand b { font-size:1.155rem; } .brand span { font-size:1.02rem; } .tab { font-size:1.03rem; } .tab .i { font-size:1.18rem; } .pill { height:2.4rem; font-size:.93rem; }
  .top-in, main { max-width:1800px; } .top-in { padding:0 1.6rem; } main { padding:1.2rem 1.6rem 1rem; } #v-single,#v-multi { padding-top:1.2rem; padding-bottom:1rem; }
  .landing, .single, .multi { gap:1rem; }
  .wave { height:3.4rem; }
  @media (min-width:1024px) and (min-height:600px) {
    main:not([hidden]) { display:flex; flex-direction:column; }
    main > .landing, main > .single, main > .multi, main > .card { flex:1 1 auto; }
    .landing { grid-template-rows:minmax(0,1fr); }
    .landing > section:last-child { display:flex; flex-direction:column; }
    .tiles { flex:1; grid-template-rows:repeat(2,minmax(9.5rem,1fr)); grid-auto-rows:unset; }
    .single { grid-template-rows:auto minmax(0,1fr) auto; }
    .s-res { display:flex; flex-direction:column; } .cards { flex:1; grid-auto-rows:minmax(0,1fr); } .rc-card { align-content:space-evenly; }
    .multi { align-items:stretch; } .multi > .col:first-child { grid-template-rows:auto 1fr; } .multi > .col:first-child .fast { align-self:stretch; }
    #m-res { grid-template-rows:auto auto minmax(0,1fr) auto; } #m-res .tbl { display:flex; } #m-res .matrix { height:min(100%, calc(6rem + var(--rows,3) * 5.4rem)); } .matrix thead tr { height:1%; }
    #v-other > .card { display:flex; flex-direction:column; } .o-grid { flex:1; }
  }
  .rc-card li.msg { color:var(--wine); font-weight:500; } .rc-card.yes li.msg { color:#2f6f4b; } .rc-card.no-svc { background:#fdf6f7; border-color:#f1d9de; } .rc-card.no-svc li.msg { color:#a8465a; } .rc-card.failed { background:#fffaf2; border-color:#f1e0c2; }
  .types { grid-column:1/-1; display:flex; flex-wrap:wrap; gap:.35rem; margin-top:.55rem; } .types span { font-size:.78rem; padding:.18rem .55rem; border-radius:1rem; background:#fff; border:1px solid #d3e8db; color:#3b7d58; }
  .api-note { grid-column:1/-1; margin-top:.5rem; font-size:.82rem; color:var(--slate); } .api-note.bad { color:#9a6a1f; }
  .err-chip { color:#9a6a1f; background:#fbf0dc; }
  a.tab { color:rgba(255,255,255,.75); text-decoration:none; } a.tab:hover { color:#fff; }

  /* ===================== v6: premium polish, two-tab app ===================== */
  @view-transition { navigation: auto; }
  ::view-transition-group(*) { animation-duration:.34s; animation-timing-function:cubic-bezier(.2,.8,.2,1); }
  ::view-transition-old(page) { animation:.2s ease both vt-out; } ::view-transition-new(page) { animation:.34s cubic-bezier(.2,.8,.2,1) both vt-in; }
  @keyframes vt-out { to { opacity:0; transform:translateY(-6px); } } @keyframes vt-in { from { opacity:0; transform:translateY(10px); } }
  .top { view-transition-name:topbar; } .nav .tab.on { view-transition-name:navpill; } main:not([hidden]) { view-transition-name:page; }
  main:not([hidden]) { animation:view-in .38s cubic-bezier(.2,.8,.2,1) both; }
  @keyframes view-in { from { opacity:0; transform:translateY(8px); } to { opacity:1; transform:none; } }

  body { background:radial-gradient(1200px 500px at 85% -10%,#fbeef1 0,transparent 60%),radial-gradient(900px 500px at -10% 110%,#f9eef0 0,transparent 55%),#faf8f7; }
  .top { background:linear-gradient(100deg,#7f3150 0%,#6c2742 55%,#5e2139 100%); box-shadow:0 1px 0 rgba(255,255,255,.06) inset,0 6px 24px -10px rgba(70,20,40,.45); }
  .top-art::after { opacity:.05; }
  .brand span { color:#efd3a8; }
  .nav { position:absolute; left:50%; top:50%; transform:translate(-50%,-50%); height:auto; margin:0; padding:.3rem; gap:.25rem; border-radius:999px; background:rgba(0,0,0,.16); box-shadow:inset 0 1px 2px rgba(0,0,0,.18),0 1px 0 rgba(255,255,255,.06); }
  .nav .tab { height:2.55rem; padding:0 1.25rem; border:0; border-radius:999px; font-size:.95rem; font-weight:500; color:rgba(255,255,255,.78); gap:.55rem; transition:color .2s,background .2s; }
  .nav .tab:hover { background:rgba(255,255,255,.08); color:#fff; }
  .nav .tab.on { background:#fff; color:#6c2742; font-weight:600; box-shadow:0 4px 14px -4px rgba(0,0,0,.35); }
  .nav .tab.on .pin, .nav .tab.on .i { color:#a65a74; }
  .pill { background:rgba(255,255,255,.1); border:1px solid rgba(255,255,255,.12); }

  .card { border-color:#efe6e8; box-shadow:0 1px 2px rgba(80,40,55,.03),0 18px 40px -24px rgba(80,40,55,.18); }
  .band { background:linear-gradient(180deg,#fcf7f8,#faf3f5); }
  .go { background:linear-gradient(180deg,#93385a,#7c2b47); box-shadow:0 10px 22px -10px rgba(124,43,71,.55),inset 0 1px 0 rgba(255,255,255,.14); transition:transform .18s,box-shadow .18s,filter .18s; }
  .go:hover { transform:translateY(-1px); box-shadow:0 14px 26px -10px rgba(124,43,71,.6),inset 0 1px 0 rgba(255,255,255,.14); }
  .go:active { transform:translateY(0) scale(.99); }
  .field { transition:border-color .2s,box-shadow .2s,background .2s; }

  /* courier selection header */
  .sel-acts { margin-left:auto; display:flex; align-items:center; gap:.7rem; flex-wrap:wrap; justify-content:flex-end; }
  .sel-count { font-size:.86rem; font-weight:600; color:#3b7d58; background:#eaf5ee; border:1px solid #d3ead9; padding:.35rem .8rem; border-radius:999px; white-space:nowrap; }
  .seg { display:inline-flex; padding:.22rem; gap:.2rem; border-radius:.8rem; background:#f3ecee; }
  .seg button { display:inline-flex; align-items:center; gap:.4rem; height:2.2rem; padding:0 .95rem; border-radius:.62rem; font-size:.88rem; font-weight:500; color:var(--wine); transition:background .18s,box-shadow .18s,color .18s; }
  .seg button .i { font-size:.85rem; stroke-width:2.6; color:#a65a74; }
  .seg button:hover:not(:disabled) { background:#fff; box-shadow:0 2px 8px -2px rgba(80,40,55,.2); }
  .seg button:disabled { color:#b7a9af; cursor:default; } .seg button:disabled .i { color:#cfc2c7; }

  /* courier tiles */
  .tiles { gap:1.1rem; padding:1.3rem; }
  .tile { gap:0; border:1px solid #efe6e8; border-radius:1.15rem; background:linear-gradient(180deg,#fff 0%,#fdfafa 100%); box-shadow:0 1px 2px rgba(80,40,55,.04); transition:transform .28s cubic-bezier(.2,.8,.2,1),box-shadow .28s,border-color .28s,background .28s; }
  .tile:not(.off) { border-color:#cfe6d8; background:radial-gradient(120% 70% at 50% 0%,#f2faf5 0%,#fff 62%); box-shadow:0 0 0 3px rgba(79,157,114,.06),0 1px 2px rgba(80,40,55,.04); }
  .tile:hover { transform:translateY(-4px); box-shadow:0 22px 36px -22px rgba(80,40,55,.35); border-color:#e0c9cf; }
  .tile:not(.off):hover { border-color:#a9d6b9; }
  .tile:active { transform:translateY(-1px) scale(.99); }
  .tile .tick { top:1rem; right:1rem; width:1.55rem; height:1.55rem; font-size:1.5rem; background:#4f9d72; box-shadow:0 4px 10px -3px rgba(79,157,114,.6); transition:transform .25s cubic-bezier(.2,.8,.2,1); }
  .tile.off .tick { box-shadow:inset 0 0 0 1.5px #ddd0d3; transform:scale(.9); }
  .tile .logo { height:clamp(2.8rem,6vh,4.2rem); width:62%; transition:filter .3s,opacity .3s; }
  .tile b { margin-top:1.1rem; font-size:1.1rem; } .tile span { font-size:.88rem; }
  .t-state { margin-top:.85rem; font-style:normal; font-size:.75rem; font-weight:600; letter-spacing:.02em; padding:.28rem .75rem; border-radius:999px; background:#eaf5ee; color:#3b7d58; transition:background .25s,color .25s; }
  .tile.off .t-state { background:#f4eff1; color:#9b8c93; }
  .tile.off b { color:#8f7d85; }
  .mini { transition:border-color .2s,box-shadow .2s,transform .2s; } .mini:hover { transform:translateY(-2px); box-shadow:0 12px 22px -16px rgba(80,40,55,.35); }

  /* result cards and tables */
  .rc-card { transition:transform .25s cubic-bezier(.2,.8,.2,1),box-shadow .25s; } .rc-card:hover { transform:translateY(-2px); box-shadow:0 18px 30px -22px rgba(80,40,55,.4); }
  .filters button { transition:background .18s,border-color .18s,color .18s; }

  /* wider, calmer popups */
  dialog#details { width:min(46rem,calc(100vw - 2rem)); border-radius:1.2rem; }
  dialog#details .d-in { padding:1.8rem 2rem; } dialog#details dl { display:grid; grid-template-columns:1fr 1fr; column-gap:1.6rem; } dialog#details dl div { flex-direction:column; justify-content:flex-start; gap:.15rem; } dialog#details dd { text-align:left; }
  dialog[open] { animation:dlg-in .26s cubic-bezier(.2,.8,.2,1); } @keyframes dlg-in { from { opacity:0; transform:translateY(12px) scale(.98); } }
  dialog::backdrop { background:rgba(60,20,36,.38); backdrop-filter:blur(5px); }

  @media (max-width:1023px) {
    .nav { position:static; transform:none; order:3; width:100%; justify-content:stretch; margin:.2rem 0 .6rem; } .nav > div { flex:1; } .nav .tab { width:100%; justify-content:center; }
    .sel-acts { margin-left:0; width:100%; justify-content:space-between; }
  }
  @media (max-width:640px) {
    dialog#details dl { grid-template-columns:1fr; } .tile .t-state { display:none; }
    .r-head { flex-wrap:wrap; } .r-head > div:first-of-type { flex:1; min-width:0; } .sel-acts { width:100%; justify-content:space-between; }
    .seg button { padding:0 .75rem; white-space:nowrap; }
    .top-in { flex-wrap:wrap; } .brand img { width:2.5rem; height:2.5rem; } .brand b { font-size:1rem; } .carriers { margin-left:auto; }
    .pill.trk-pill::after { content:'2 couriers'; }
  }
  @media (prefers-reduced-motion:reduce) { main:not([hidden]), dialog[open] { animation:none; } .tile, .go { transition:none; } }


  /* ===================== v7: home, stacked layouts ===================== */
  #loader { background:rgba(255,252,252,.12); backdrop-filter:none; -webkit-backdrop-filter:none; }
  .disc { box-shadow:0 18px 50px rgba(80,40,55,.22),0 0 0 8px rgba(255,255,255,.55); }

  .home { max-width:1100px; margin:0 auto; padding:clamp(1rem,5vh,3.5rem) 0 1.5rem; }
  .home-intro { text-align:center; } .home-intro h1 { font-size:clamp(1.5rem,2.4vw,2.1rem); font-weight:600; letter-spacing:-.025em; } .home-intro p { margin-top:.5rem; font-size:1rem; color:var(--slate); }
  .home-tiles { display:grid; grid-template-columns:1fr 1fr; gap:1.4rem; margin-top:clamp(1.4rem,4vh,2.6rem); }
  .home-tile { position:relative; display:flex; flex-direction:column; align-items:flex-start; gap:.55rem; padding:2rem 2rem 1.7rem; min-height:clamp(15rem,36vh,19rem); text-align:left; color:var(--wine); text-decoration:none; border:1px solid #efe6e8; border-radius:1.4rem; background:radial-gradient(120% 80% at 100% 0%,#fbeff2 0%,#fff 55%); box-shadow:0 1px 2px rgba(80,40,55,.04),0 24px 48px -30px rgba(80,40,55,.35); transition:transform .3s cubic-bezier(.2,.8,.2,1),box-shadow .3s,border-color .3s; overflow:hidden; }
  .home-tile::after { content:''; position:absolute; right:-3rem; bottom:-3rem; width:11rem; height:11rem; border-radius:50%; background:radial-gradient(circle,rgba(166,90,116,.1),transparent 70%); transition:transform .4s; }
  .home-tile:hover { transform:translateY(-5px); border-color:#e2c8cf; box-shadow:0 30px 60px -30px rgba(80,40,55,.45); } .home-tile:hover::after { transform:scale(1.25); }
  .home-tile:active { transform:translateY(-2px) scale(.995); }
  .ht-icon { display:grid; place-items:center; width:3.4rem; height:3.4rem; border-radius:1rem; background:linear-gradient(160deg,#93385a,#6c2742); color:#fff; font-size:1.5rem; box-shadow:0 12px 22px -12px rgba(108,39,66,.7); margin-bottom:.6rem; } .ht-icon .i.solid { width:1.1rem; }
  .home-tile > b { font-size:1.45rem; font-weight:600; letter-spacing:-.02em; } .ht-text { font-size:.97rem; color:var(--slate); line-height:1.5; max-width:30rem; }
  .ht-tags { display:flex; flex-wrap:wrap; gap:.4rem; margin-top:.3rem; } .ht-tags em { font-style:normal; font-size:.78rem; font-weight:500; padding:.25rem .65rem; border-radius:999px; background:#f6edf0; color:#7c2f4a; }
  .ht-go { margin-top:auto; padding-top:1.2rem; display:inline-flex; align-items:center; gap:.5rem; font-size:.95rem; font-weight:600; color:#8a3350; } .ht-go .i { transition:transform .25s; } .home-tile:hover .ht-go .i { transform:translateX(4px); }

  /* PIN checker: query bar on top, tiles below */
  .pin-stack { display:grid; gap:1rem; }
  .qbar { display:grid; grid-template-columns:auto minmax(14rem,1fr) auto; align-items:center; gap:.9rem 1.4rem; padding:1.15rem 1.3rem; }
  .qbar-head { display:flex; align-items:center; gap:.85rem; } .qbar-ic { display:grid; place-items:center; width:2.7rem; height:2.7rem; border-radius:.85rem; background:#f6e9ed; color:#a65a74; } .qbar-ic .i.solid { width:1rem; height:1.35rem; }
  .qbar-head h1 { font-size:1.18rem; font-weight:600; letter-spacing:-.015em; white-space:nowrap; } .qbar-head p { font-size:.84rem; color:var(--slate); }
  .qbar .field { height:3.1rem; margin:0; padding:0 .7rem 0 1rem; } .qbar .field > .i { font-size:1.1rem; width:.85rem; margin-right:.7rem; color:#a65a74; } .qbar input { font-size:1.08rem; letter-spacing:.02em; }
  .qbar .go { width:auto; height:3.1rem; padding:0 1.5rem; gap:.6rem; font-size:.98rem; white-space:nowrap; } .qbar .go .i { font-size:1.1rem; }
  .qbar-err { grid-column:1/-1; margin:0; }
  .qbar-recent { grid-column:1/-1; display:flex; align-items:center; gap:.6rem; flex-wrap:wrap; padding-top:.8rem; border-top:1px solid #f4edef; }
  .rc-lbl { display:inline-flex; align-items:center; gap:.4rem; font-size:.82rem; font-weight:600; color:var(--slate); } .rc-lbl .i { color:#a65a74; }
  .qbar-recent .rc { display:flex; flex-wrap:wrap; gap:.4rem; margin:0; max-height:none; overflow:visible; }
  .qbar-recent .rc button { display:inline-flex; height:2rem; padding:0 .8rem; border-radius:999px; background:#faf5f6; border:1px solid #f0e6e9; grid-template-columns:none; transition:background .18s,border-color .18s; } .qbar-recent .rc button:hover { background:#f6ecef; border-color:#e5d2d8; }
  .qbar-recent .rc b { font-size:.84rem; font-weight:600; letter-spacing:.02em; } .qbar-recent .rc p { font-size:.82rem; padding:0; } .qbar-recent .link { font-size:.82rem; margin-left:auto; display:inline-flex; gap:.3rem; align-items:center; }
  .pick { overflow:hidden; }
  .pin-stack .tiles { flex:none; grid-template-rows:none; grid-auto-rows:clamp(8.75rem,19vh,11rem); padding:1.2rem; }
  .pin-stack .tile .logo { height:clamp(2.1rem,4.6vh,2.8rem); width:46%; max-width:11rem; }
  #v-home:not([hidden]) { justify-content:center; } #v-home .home { padding-bottom:clamp(1rem,6vh,4rem); } .pin-stack .tile b { margin-top:.75rem; font-size:1.02rem; } .pin-stack .t-state { margin-top:.55rem; }
  /* unselected couriers: no tick, no green */
  .tile.off .tick, .mini.off .tick { display:none; }
  .tile.off { background:#fff; border-color:#efe6e8; box-shadow:none; }

  @media (max-width:1023px) {
    .home-tiles { grid-template-columns:1fr; } .home-tile { min-height:0; padding:1.5rem; }
    .qbar { grid-template-columns:1fr auto; } .qbar-head { grid-column:1/-1; } .qbar-head h1 { white-space:normal; }
  }
  @media (max-width:640px) { .qbar { grid-template-columns:1fr; } .qbar .go { width:100%; justify-content:center; } .pin-stack .tiles { grid-auto-rows:7.6rem; } .pin-stack .tile .tick { top:.5rem; right:.5rem; width:1.15rem; height:1.15rem; font-size:1.1rem; } .pin-stack .tile .logo { width:58%; margin-top:.6rem; } }

  @media (max-width:1180px) { .brand i,.brand span { display:none; } } @media (max-width:1359px) { .cards { grid-template-columns:repeat(2,minmax(0,1fr)); } .multi,.single { grid-template-columns:20.5rem minmax(0,1fr); } .s-tiles { grid-template-columns:repeat(3,minmax(0,1fr)); } .m-pin .p-head p { white-space:normal; } .landing { grid-template-columns:21.5rem minmax(0,1fr); } .legend { grid-template-columns:1fr 1fr; } }
  @media (max-width:1023px) {
    html { font-size:14.5px; }
    .top { height:auto; } .top-in { flex-wrap:wrap; padding:.8rem 1rem 0; gap:.6rem; } .brand img { width:3rem; height:3rem; } .brand { gap:.8rem; } .nav { order:3; width:100%; height:3.1rem; margin:0; justify-content:center; } 
    main { padding:1.2rem 1rem; } .landing,.single,.multi,.o-grid { grid-template-columns:minmax(0,1fr); } .l-left { min-height:0; } .sky { margin-top:1.2rem; } .tiles { grid-auto-rows:11.5rem; } .wave { height:3rem; }
  }
  @media (max-width:640px) {
    .rc button { gap:.6rem; padding:0 .7rem; }  .top-in { gap:.4rem; } .pill { margin:0; padding:0 .7rem; }
    .pill { font-size:0; gap:.5rem; } .pill::after { content:'6 Live'; font-size:.95rem; order:1; } .pill .chev { order:2; font-size:1.1rem; } .tiles { grid-template-columns:repeat(2,minmax(0,1fr)); grid-auto-rows:9.2rem; gap:.7rem; padding:.8rem; } .tile .logo { height:2.6rem; width:66%; } .tile b { margin-top:.7rem; }
    .r-head { height:auto; padding:1rem; gap:.9rem; } .r-head .medal { display:none; } 
    .cards,.legend { grid-template-columns:minmax(0,1fr); } .done { flex-wrap:wrap; } .done .small-btn { margin-left:0; } .bar { flex-wrap:wrap; } .bar .end { margin-left:0; justify-content:flex-start; } .note { padding:.75rem 1rem; } .m-tiles .mini .logo,.mini .logo { width:72%; }
  }
  @media (prefers-reduced-motion:reduce) { .disc::after { animation-duration:4s; } .tile,.go { transition:none; } }
</style>
</head>
<body>

<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <symbol id="pin" viewBox="0 0 24 32"><path fill-rule="evenodd" d="M12 0C5.2 0 0 5.2 0 11.8 0 20 12 32 12 32s12-12 12-20.2C24 5.2 18.8 0 12 0Zm0 7a5 5 0 1 1 0 10 5 5 0 0 1 0-10Z"/></symbol>
  <symbol id="x" viewBox="0 0 24 24"><path d="M5 5l14 14M19 5 5 19"/></symbol>
  <symbol id="info" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 11v6M12 7v.1"/></symbol>
  <symbol id="warn" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 6.5v6.5M12 17v.1"/></symbol>
  <symbol id="search" viewBox="0 0 24 24"><circle cx="10.5" cy="10.5" r="7.5"/><path d="m16 16 6 6"/></symbol>
  <symbol id="right" viewBox="0 0 24 24"><path d="m8 4 8 8-8 8"/></symbol>
  <symbol id="down" viewBox="0 0 24 24"><path d="m4 8 8 8 8-8"/></symbol>
  <symbol id="arrow" viewBox="0 0 24 24"><path d="M3 12h18M14 5l7 7-7 7"/></symbol>
  <symbol id="clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 6v6.5l4 2"/></symbol>
  <symbol id="check" viewBox="0 0 24 24"><path d="m4 12.5 5.5 5.5L20 6.5"/></symbol>
  <symbol id="grid" viewBox="0 0 24 24"><path d="M2.5 2.5h7v7h-7zM14.5 2.5h7v7h-7zM2.5 14.5h7v7h-7zM14.5 14.5h7v7h-7z"/></symbol>
  <symbol id="cal" viewBox="0 0 24 24"><path d="M3 5h18v16H3zM3 10h18M8 2v5M16 2v5"/></symbol>
  <symbol id="dl" viewBox="0 0 24 24"><path d="M12 3v12M7 10l5 5 5-5M3 16v5h18v-5"/></symbol>
  <symbol id="up" viewBox="0 0 24 24"><path d="M12 16V3M7 8l5-5 5 5M3 16v5h18v-5"/></symbol>
  <symbol id="reset" viewBox="0 0 24 24"><path d="M4 4v6h6M4.5 10a8.5 8.5 0 1 1-1 5"/></symbol>
  <symbol id="bolt" viewBox="0 0 24 24"><path d="M14 0 3 14h7l-2 10L20 9h-8z"/></symbol>
  <symbol id="sheet" viewBox="0 0 24 24"><path d="M5 2h10l5 5v15H5zM9 12h7M9 16h7"/></symbol>
  <symbol id="box" viewBox="0 0 48 48"><path fill="#a65a74" d="m24 5 17 8-17 8-17-8z"/><path fill="#8a3f5a" d="m7 15 15.5 7.5V43L7 35z"/><path fill="#743650" d="M41 15 25.500 22.500V43L41 35z"/><path fill="#d9a5b5" d="m14 9.800 17 8v6l4-2v-6l-17-8z"/></symbol>
  <symbol id="bars" viewBox="0 0 48 48"><path fill="#a65a74" d="M9 23h6v18H9zM18 14h6v27h-6zM27 20h6v21h-6zM36 10h6v31h-6z"/></symbol>
  <symbol id="truckart" viewBox="0 0 120 64"><g fill="#f3a5b7" stroke="#a5264f" stroke-width="3" stroke-linejoin="round"><path d="M38 12h44v36H38z"/><path d="M82 24h17l13 14v10H82z"/><path fill="#fde3e8" d="M89 29h8l7 8H89z"/><circle fill="#fff" cx="54" cy="50" r="7"/><circle fill="#fff" cx="96" cy="50" r="7"/></g><path stroke="#d06a86" stroke-width="3" stroke-linecap="round" d="M14 20h18M4 30h28M18 40h14"/></symbol>
  <linearGradient id="skyg" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#fbdde3" stop-opacity="0"/><stop offset="1" stop-color="#fbd3db"/></linearGradient>
  <symbol id="skyline" viewBox="0 0 430 100" preserveAspectRatio="none"><path fill="url(#skyg)" d="M0 0h430v100H0z"/><g fill="#f8c0cb">
    <path d="M0 78h14v-9h12V58h6V44l5-7 2-9 2 9 5 7v14h6v11h14v5c5-10 15-12 17-17 2 5 12 7 17 17h10v-5h14v10h18V66h4v-7l2-4 2 4v7h16v-9c2-10 13-14 16-18l1-7 1 7c3 4 14 8 16 18v9h16v-7l2-4 2 4v7h6v14h20v-8c4-8 10-9 12-13 2 4 8 5 12 13v8h16V62h4l6-6 6 6h4v8h14v-9c4-7 8-8 10-12 2 4 6 5 10 12v9h8V38h-2v-5h4l5-11 1-7 1 7 5 11h4v5h-2v34h10v-8c2-12 10-15 13-19 3 4 11 7 13 19v12h8V50h3l2-8 2 8h3v26h25v24H0z"/>
    <path opacity=".7" d="M0 86h430v14H0z"/></g></symbol>
</svg>

<div id="loader" role="status" aria-label="Checking courier services" hidden><div class="disc"><span><img id="loader-img" src="/rdp-logo" alt="Ramadevi Foods" /></span></div></div>

<header class="top">
  <div class="top-art"></div>
  <div class="top-in">
    <button type="button" class="brand" onclick="goHome()" aria-label="Ramadevi Food Products home">
      <img src="__MARK__" alt="" /><b>Ramadevi Food Products</b><i></i><span>Courier Services</span>
    </button>
    <nav class="nav" aria-label="Main navigation">
      <div><button id="nav-pin" type="button" class="tab on" aria-current="page" onclick="showPinChecker()"><svg class="i solid pin" style="width:.85rem"><use href="#pin"/></svg>PIN Code Checker</button></div>
      <div><a class="tab" href="/track"><svg class="i" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg>Track Shipment</a></div>
    </nav>
    <div class="carriers" data-drop><button type="button" class="pill" aria-expanded="false" aria-label="Configured: 6 Carriers Live" onclick="toggleMenu(this)">Configured: 6 Carriers Live<svg class="i chev"><use href="#down"/></svg></button><div class="menu" id="carriers-list" hidden></div></div>
  </div>
</header>

<!-- 1. Landing -->
<!-- 0. Home: choose a tool -->
<main id="v-home" hidden><div class="home">
  <div class="home-intro"><h1>What would you like to do today?</h1><p>Check courier coverage for a PIN code, or track shipments live with Blue Dart and DTDC.</p></div>
  <div class="home-tiles">
    <button type="button" class="home-tile" onclick="openPin()">
      <span class="ht-icon"><svg class="i solid"><use href="#pin"/></svg></span>
      <b>PIN Code Checker</b>
      <span class="ht-text">See which couriers deliver to a PIN code, with COD and delivery details.</span>
      <span class="ht-tags"><em>6 couriers</em><em>Up to 10 PINs</em><em>Excel report</em></span>
      <span class="ht-go">Open PIN checker <svg class="i"><use href="#arrow"/></svg></span>
    </button>
    <a class="home-tile" href="/track">
      <span class="ht-icon"><svg class="i" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg></span>
      <b>Track Shipment</b>
      <span class="ht-text">Live status, timeline and scan history for Blue Dart and DTDC shipments.</span>
      <span class="ht-tags"><em>Blue Dart</em><em>DTDC</em><em>Up to 100 AWBs</em></span>
      <span class="ht-go">Open tracking <svg class="i"><use href="#arrow"/></svg></span>
    </a>
  </div>
</div></main>

<!-- 1. PIN checker -->
<main id="v-landing" hidden><div class="pin-stack">
  <section class="card qbar">
    <div class="qbar-head"><span class="qbar-ic"><svg class="i solid"><use href="#pin"/></svg></span><div><h1>Destination PIN Code</h1><p>One or more 6-digit PIN codes, comma separated (up to 10)</p></div></div>
    <div class="qbar-in">
      <div class="field"><svg class="i solid"><use href="#pin"/></svg><input id="in-landing" inputmode="text" autocomplete="off" aria-label="Destination PIN codes" value="" placeholder="516360" onkeydown="enter(event,'landing')" /><button type="button" class="x" aria-label="Clear" onclick="clearIn('landing')"><svg class="i"><use href="#x"/></svg></button></div>
    </div>
    <button type="button" class="go" onclick="runCheck('landing')"><svg class="i"><use href="#search"/></svg><span id="go-label"></span><svg class="i"><use href="#right"/></svg></button>
    <div id="er-landing" class="err qbar-err" role="alert" hidden></div>
    <div class="qbar-recent"><span class="rc-lbl"><svg class="i"><use href="#clock"/></svg>Recent</span><div class="rc" id="rc"></div><button type="button" id="rc-all" class="link" onclick="recentAll=!recentAll;renderRecent()"></button></div>
  </section>
  <section class="card pick">
    <div class="band r-head"><span class="medal"><svg viewBox="0 0 48 48"><use href="#box"/></svg></span><div><h2>Select Courier Services</h2><p>Tap a tile to include or exclude a courier.</p></div>
      <div class="sel-acts"><span class="sel-count" id="sel-count"></span><div class="seg" role="group" aria-label="Courier selection"><button type="button" id="sel-all" onclick="setSelection(true)"><svg class="i"><use href="#check"/></svg>Select all</button><button type="button" id="sel-none" onclick="setSelection(false)"><svg class="i"><use href="#x"/></svg>Clear all</button></div></div></div>
    <div class="tiles" id="tiles"></div>
  </section>
</div></main>

<!-- 2. One PIN -->
<main id="v-single" hidden><div class="single res" style="padding:0">
  <section class="card s-pin">
    <div class="p-head"><svg class="i solid"><use href="#pin"/></svg><div><h2>Destination PIN Code</h2><p>Enter valid 6-digit pin code</p></div><button type="button" class="link" onclick="resetAll()"><svg class="i"><use href="#reset"/></svg>Reset</button></div>
    <div class="field"><svg class="i solid"><use href="#pin"/></svg><input id="in-single" autocomplete="off" placeholder="516360" aria-label="Destination PIN codes" onkeydown="enter(event,'single')" /><button type="button" class="x" aria-label="Clear" onclick="clearIn('single')"><svg class="i"><use href="#x"/></svg></button></div>
    <div id="er-single" class="err" role="alert" hidden></div>
    <button type="button" class="go" onclick="runCheck('single')"><svg class="i"><use href="#search"/></svg>Check Courier Services<svg class="i"><use href="#arrow"/></svg></button>
  </section>
  <section class="card s-cour"><div class="band bar"><span class="medal"><svg viewBox="0 0 48 48"><use href="#box"/></svg></span><h2>Select Courier Services</h2><div class="end"><span class="count" id="s-count"></span></div></div><div class="s-tiles" id="s-tiles"></div></section>
  <section class="card s-res" id="s-res"></section>
  <p class="note"><svg class="i"><use href="#info"/></svg>Service availability may vary. Please check with the respective courier for latest updates.</p>
</div></main>

<!-- 3. Several PINs -->
<main id="v-multi" hidden><div class="multi res" style="padding:0">
  <div class="col">
    <section class="card m-pin">
      <div class="p-head"><svg class="i solid"><use href="#pin"/></svg><div><h2>Destination PIN Code(s)</h2><p>One or more PIN codes, comma separated</p></div></div>
      <div class="field"><textarea id="in-multi" placeholder="516360, 500001, 110001" aria-label="Destination PIN codes" onkeydown="enter(event,'multi')"></textarea><button type="button" class="x" aria-label="Clear" onclick="clearIn('multi')"><svg class="i"><use href="#x"/></svg></button></div>
      <div id="er-multi" class="err" role="alert" hidden></div>
      <div class="hint"><svg class="i"><use href="#info"/></svg>You can enter up to 10 PIN codes<button type="button" class="link" style="margin-left:auto" onclick="resetAll()">Reset</button></div>
      <button type="button" class="go" onclick="runCheck('multi')"><svg class="i"><use href="#search"/></svg>Check Courier Services<svg class="i"><use href="#arrow"/></svg></button>
      <div class="m-h"><span>Selected Couriers</span><button type="button" class="link" id="m-clear" onclick="setSelection(selected.size===0)"></button></div>
      <div class="m-tiles" id="m-tiles"></div>
    </section>
    <section class="fast"><svg class="i solid"><use href="#bolt"/></svg><div><b>Fast &amp; Reliable</b><p>Check multiple PIN codes across 6 courier services in one go.</p></div><svg class="truck" viewBox="0 0 120 64" fill="none" aria-hidden="true"><use href="#truckart"/></svg><svg class="sky" aria-hidden="true"><use href="#skyline"/></svg></section>
  </div>
  <div class="col" id="m-res"></div>
</div></main>

<!-- 4. Other services -->
<main id="v-other" hidden><section class="card" style="overflow:hidden">
  <div class="band bar" style="padding:1.2rem 1.6rem;border-width:0 0 1px"><div><h2 style="font-size:1.8rem;color:var(--wine-2)">Other Services</h2><p style="font-size:1.12rem;color:var(--slate)">Reporting and internal PIN master-data utilities</p></div><div class="end"><button type="button" class="small-btn" onclick="showPinChecker()">Back to PIN Checker</button></div></div>
  <div class="o-grid">
    <article class="card" id="svc-report">
      <div class="o-t"><span class="medal"><svg class="i"><use href="#sheet"/></svg></span><div><h3>Report Service</h3><p>Download an Excel report of courier availability, delivery estimates and COD details from your latest check.</p></div></div>
      <div class="o-box"><b>Report includes</b>Destination PIN · Area · Courier · Serviceability status · Delivery estimate · COD information</div>
      <button id="report-btn" type="button" class="go" onclick="downloadServiceReport()" disabled><svg class="i"><use href="#dl"/></svg>Download Latest Report</button>
      <div id="report-state" class="state" aria-live="polite">Run a PIN check first to create a report</div>
    </article>
    <article class="card" id="svc-master">
      <div class="o-t"><span class="medal"><svg class="i"><use href="#up"/></svg></span><div><h3>Upload Master Data</h3><p>Upload your internal PIN-code master file to preview, validate and compare PINs against the latest courier check.</p></div></div>
      <label class="drop"><svg class="i"><use href="#up"/></svg><b>Choose master data file</b>CSV, XLS or XLSX with a column of 6-digit PIN codes<input type="file" accept=".csv,.xls,.xlsx" onchange="handleMasterUpload(event)" /></label>
      <div id="master-state" class="state" aria-live="polite">No master data uploaded</div>
      <div id="master-preview" class="prev" hidden></div>
    </article>
  </div>
</section></main>

<svg class="wave" viewBox="0 0 1586 105" preserveAspectRatio="none" aria-hidden="true">
  <defs><linearGradient id="w1" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#9a5670"/><stop offset="1" stop-color="#85425c"/></linearGradient><linearGradient id="w2" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#85425c"/><stop offset="1" stop-color="#743650"/></linearGradient></defs>
  <path fill="url(#w1)" d="M0 20C260 16 440 78 600 96 690 106 880 108 1000 97 1180 82 1330 22 1586 0V105H0Z"/><path fill="url(#w2)" d="M0 43C110 40 190 70 270 105H0ZM1586 25C1450 36 1350 78 1250 105H1586Z"/>
</svg>

<dialog id="details" onclick="if(event.target===this)this.close()"></dialog>

<script>
const $ = id => document.getElementById(id);
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const icon = (n, c="") => `<svg class="i ${c}"><use href="#${n}"/></svg>`;
const LOGOS = __LOGOS__;
const COURIERS = [
  { id:"delhivery", name:"Delhivery", sub:"Surface & Express", site:"https://www.delhivery.com" },
  { id:"bluedart", name:"Blue Dart", sub:"Air & Priority", site:"https://www.bluedart.com" },
  { id:"dtdc", name:"DTDC", sub:"Plus & Lite", site:"https://www.dtdc.com" },
  { id:"indiapost", name:"India Post", sub:"Speed Post", site:"https://www.indiapost.gov.in" },
  { id:"shree_maruti", name:"Shree Maruti", sub:"Regional Network", site:"https://www.shreemaruti.com" },
  { id:"gms", name:"GMS", sub:"Courier & Gold", site:"https://gmsglobe.com" },
];
const logo = c => `<img class="logo" src="${LOGOS[c.id]}" alt="" />`;
const RECENT_KEY = "ramadevi_rdp_recent_v3", MAX_PINS = 10, MIN_LOADER_MS = 1200;
const PIN_ERROR = "Enter valid 6-digit PIN code(s), separated by commas.";
const VIEWS = ["home","landing","single","multi","other"];
let selected = new Set(COURIERS.map(c => c.id)), activeFilter = "all", lastData = null, mode = "landing", recentAll = false, masterPins = [];

/* ---------- navigation ---------- */
function show(view) {
  VIEWS.forEach(v => $("v-" + v).hidden = v !== view);
  $("nav-pin").classList.toggle("on", view !== "other" && view !== "home");
  $("nav-pin").setAttribute("aria-current", view !== "home" && view !== "other" ? "page" : "false");
  const path = view === "home" ? "/" : "/pincode";
  if (location.pathname !== path) history.replaceState(null, "", path);
  closeMenus();
  window.scrollTo(0, 0);
}
function showPinChecker() { show(lastData ? mode : "landing"); }
function openPin() { show("landing"); setTimeout(() => $("in-landing").focus({ preventScroll:true }), 60); }
function goHome() { show("home"); }
function showOtherServices() { show("other"); }
function closeMenus(except) {
  document.querySelectorAll("[data-drop]").forEach(d => { if (d === except) return; d.querySelector(".menu").hidden = true; d.querySelector("[aria-expanded]").setAttribute("aria-expanded", "false"); });
}
function toggleMenu(btn) {
  const d = btn.closest("[data-drop]"), m = d.querySelector(".menu");
  closeMenus(d); m.hidden = !m.hidden; btn.setAttribute("aria-expanded", String(!m.hidden));
}
document.addEventListener("click", e => { const b = e.target.closest("[data-drop] [aria-expanded]"); if (!b) closeMenus(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") closeMenus(); });
function enter(e, src) { if (e.key === "Enter") { e.preventDefault(); runCheck(src); } }
function clearIn(src) { $("in-" + src).value = ""; $("er-" + src).hidden = true; $("in-" + src).focus(); }
function resetAll() {
  selected = new Set(COURIERS.map(c => c.id)); activeFilter = "all"; lastData = null; mode = "landing";
  $("in-landing").value = ""; $("report-btn").disabled = true; $("report-state").textContent = "Run a PIN check first to create a report";
  ["landing","single","multi"].forEach(s => $("er-" + s).hidden = true);
  renderSelectors(); show("landing");
}

/* ---------- courier selection ---------- */
function renderSelectors() {
  const on = c => selected.has(c.id), n = selected.size, tick = `<span class="tick">${icon("check")}</span>`;
  const btn = (c, cls, body) => `<button type="button" class="${cls} ${on(c) ? "" : "off"}" aria-pressed="${on(c)}" aria-label="${c.name}" data-courier="${c.id}">${tick}${body}</button>`;
  const focus = document.activeElement?.dataset?.courier, box = document.activeElement?.parentElement?.id;
  $("tiles").innerHTML = COURIERS.map(c => btn(c, "tile", `${logo(c)}<b>${c.name}</b><span>${esc(c.sub)}</span><em class="t-state">${on(c) ? "Included in check" : "Tap to include"}</em>`)).join("");
  $("s-tiles").innerHTML = COURIERS.map(c => btn(c, "mini", `${logo(c)}<span>${c.name}</span>`)).join("");
  const wordmark = ["delhivery","bluedart","dtdc"];
  $("m-tiles").innerHTML = COURIERS.map(c => btn(c, "mini", logo(c) + (wordmark.includes(c.id) ? "" : `<span>${c.name}</span>`))).join("");
  if (focus && box) $(box)?.querySelector(`[data-courier=${focus}]`)?.focus({ preventScroll:true });
  $("sel-count").textContent = `${n} of ${COURIERS.length} selected`;
  $("sel-all").disabled = n === COURIERS.length; $("sel-none").disabled = n === 0;
  $("s-count").innerHTML = `${n} ${n === 1 ? "Courier" : "Couriers"} Selected ${n ? icon("check") : ""}`;
  $("go-label").textContent = `Check ${n} ${n === 1 ? "Courier" : "Couriers"}`;
  $("m-clear").textContent = n ? "Clear All" : "Select All";
  if (activeFilter !== "all" && !selected.has(activeFilter)) activeFilter = "all";
  if (lastData) mode === "single" ? renderSingle() : renderMulti();
}
document.addEventListener("click", e => {
  const t = e.target.closest("[data-courier]"); if (!t) return;
  const id = t.dataset.courier; selected.has(id) ? selected.delete(id) : selected.add(id); renderSelectors();
});
function setSelection(all) { selected = new Set(all ? COURIERS.map(c => c.id) : []); renderSelectors(); }

/* ---------- recent checks ---------- */
function loadRecent() { try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); } catch { return []; } }
function saveRecent(pins) {
  const label = pins.join(", ");
  try { localStorage.setItem(RECENT_KEY, JSON.stringify([{ label, ts: Date.now() }, ...loadRecent().filter(x => x.label !== label)].slice(0, 10))); } catch {}
  renderRecent();
}
function when(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  return d.toLocaleDateString("en-GB", { day:"2-digit", month:"short", year:"numeric" }) + " • " + d.toLocaleTimeString("en-US", { hour:"2-digit", minute:"2-digit" });
}
function renderRecent() {
  const items = loadRecent();
  $("rc-all").hidden = items.length <= 4;
  $("rc-all").innerHTML = recentAll ? "Show less" : `View All ${icon("arrow")}`;
  $("rc").innerHTML = items.slice(0, recentAll ? 10 : 4).map(x => `<button type="button" data-recent="${esc(x.label)}" title="${esc(x.label)} · ${when(x.ts)}"><b>${esc(x.label)}</b></button>`).join("") || "<p>Your checked PIN codes will appear here.</p>";
}
$("rc").addEventListener("click", e => { const b = e.target.closest("[data-recent]"); if (b) { $("in-landing").value = b.dataset.recent; runCheck("landing"); } });

/* ---------- results ---------- */
function chip(s) {
  if (!s || s.pending) return `<span class="chip idle">Not checked</span>`;
  if (s.serviceable === true) return `<span class="chip ok">${icon("check")}Serviceable</span>`;
  if (s.serviceable === false) return `<span class="chip no">${icon("x")}Not Serviceable</span>`;
  if (s.status === "error") return `<span class="chip err-chip" title="${esc(s.error || "")}">${icon("warn")}Check Failed</span>`;
  return `<span class="chip warn">${icon("warn")}Manual Check</span>`;
}
function renderSingle() {
  const r = lastData.results[0]; if (!r) return;
  const by = Object.fromEntries((r.services || []).map(s => [s.id, s]));
  const cards = COURIERS.filter(c => selected.has(c.id)).map(c => {
    const s = by[c.id] || { pending:true, delivery_text:"Delivery: –", cod_text:"COD: –" };
    return `<article class="rc-card ${s.serviceable === true ? "yes" : s.serviceable === false && s.message ? "no-svc" : s.status === "error" ? "failed" : ""}"><div>${logo(c)}<h3>${c.name}</h3></div><div><div class="st">${chip(s)}</div><ul>${cardLines(s)}</ul></div>${apiNote(s)}
      <footer><span>PIN <b>${esc(r.destination)}</b></span>${s.pending ? "" : `<button type="button" class="small-btn" onclick="openDetails('${c.id}')">Check Details ${icon("right")}</button>`}</footer></article>`;
  }).join("");
  $("s-res").innerHTML = `<div class="band bar"><span class="medal"><svg viewBox="0 0 48 48"><use href="#bars"/></svg></span><h2>Serviceability Results</h2><div class="end"><span>Results for PIN: <b>${esc(r.destination)}</b>${r.area ? ` · ${esc(r.area)}` : ""}</span><button type="button" class="small-btn" onclick="downloadServiceReport()">${icon("dl")}Export</button></div></div>
    <div class="cards">${cards || `<div class="empty">Select at least one courier above to view results.</div>`}</div>`;
}
function cardLines(s) {
  const out = [];
  if (s.message) out.push(`<li class="msg">${esc(s.message)}</li>`);
  if (s.delivery_text) out.push(`<li>${icon("cal")}${esc(s.delivery_text)}</li>`);
  if (s.cod_text) out.push(`<li><i>₹</i>${esc(s.cod_text)}</li>`);
  if (s.service_centre) out.push(`<li>${icon("pin")}Service centre: ${esc(s.service_centre)}</li>`);
  return out.join("");
}
function apiNote(s) {
  if (s.status === "error") return `<p class="api-note bad">${esc(s.error || "The courier API could not be reached.")}</p>`;
  if (s.service_types?.length) return `<div class="types">${s.service_types.map(t => `<span>${esc(t)}</span>`).join("")}</div>`;
  if (s.detail) return `<p class="api-note">${esc(s.detail)}</p>`;
  return "";
}
function openDetails(id) {
  const r = lastData.results[0], s = r.services.find(x => x.id === id), c = COURIERS.find(x => x.id === id), strip = v => esc(String(v || "–").replace(/^(Delivery|COD):\s*/i, ""));
  $("details").innerHTML = `<div class="d-in"><div class="d-top">${logo(c)}${chip(s)}</div><h2>${c.name}</h2><dl><div><dt>PIN code</dt><dd>${esc(r.destination)}</dd></div><div><dt>Area</dt><dd>${esc(r.area)}</dd></div>${s.message ? `<div><dt>Result</dt><dd>${esc(s.message)}</dd></div>` : ""}${s.delivery_text ? `<div><dt>Delivery estimate</dt><dd>${strip(s.delivery_text)}</dd></div>` : ""}${s.cod_text ? `<div><dt>Cash on delivery</dt><dd>${strip(s.cod_text)}</dd></div>` : ""}${s.service_centre ? `<div><dt>Service centre</dt><dd>${esc(s.service_centre)}</dd></div>` : ""}${s.service_types?.length ? `<div><dt>Service types</dt><dd>${s.service_types.map(esc).join("<br>")}</dd></div>` : ""}${s.error ? `<div><dt>Error</dt><dd>${esc(s.error)}</dd></div>` : ""}${s.source ? `<div><dt>Source</dt><dd>${esc(s.source)}</dd></div>` : ""}</dl>
    <div class="d-act"><button type="button" class="small-btn" onclick="$('details').close()">Close</button><a class="small-btn pri" href="${c.site}" target="_blank" rel="noopener">Courier website</a></div></div>`;
  $("details").showModal();
}
function renderMulti() {
  const rows = lastData.results, act = COURIERS.filter(c => selected.has(c.id)), cols = activeFilter === "all" ? act : act.filter(c => c.id === activeFilter);
  const pill = (id, n) => `<button type="button" class="${activeFilter === id ? "on" : ""}" aria-pressed="${activeFilter === id}" onclick="setFilter('${id}')">${n}</button>`;
  $("m-res").innerHTML = `<div class="band done"><span class="medal">${icon("check")}</span><div><h2>Serviceability Check Complete</h2><p>Results for ${rows.length} PIN Codes • ${act.length} ${act.length === 1 ? "Courier" : "Couriers"}</p></div><button type="button" class="small-btn" onclick="downloadServiceReport()">${icon("dl")}Export Results</button></div>
    <div class="filters">${pill("all", "All")}${act.map(c => pill(c.id, c.name)).join("")}</div>
    <div class="card tbl">${cols.length ? `<table class="matrix" style="--rows:${rows.length}"><thead><tr><th>PIN Code</th>${cols.map(c => `<th>${logo(c)}${c.name}</th>`).join("")}</tr></thead><tbody>${rows.map(r => `<tr><td><b>${esc(r.destination)}</b><small>${esc(r.area)}</small></td>${cols.map(c => { const s = r.services.find(x => x.id === c.id); return `<td class="${s?.serviceable === true ? "yes" : ""}">${chip(s)}</td>`; }).join("")}</tr>`).join("")}</tbody></table>` : `<div class="empty">Select at least one courier to view results.</div>`}</div>
    <div class="card legend"><div class="ok"><span class="medal" style="background:#8be58f">${icon("check")}</span><span><b>Serviceable</b>Courier accepts the PIN</span></div><div class="warn"><span class="medal" style="background:#ffd58a">${icon("warn")}</span><span><b>Manual Check</b>Verify with courier, or the courier API failed</span></div><div class="no"><span class="medal" style="background:#f9aab6">${icon("x")}</span><span><b>Not Serviceable</b>Courier not available</span></div><div style="background:#fbe6e9">${icon("info")}<span>Results are based on the latest courier response.</span></div></div>`;
}
function setFilter(id) { activeFilter = id; renderMulti(); }

/* ---------- loader (plays the Ramadevi animation from its first frame) ---------- */
let loaderBlob = null, loaderUrl = null;
fetch("/rdp-logo").then(r => r.ok ? r.blob() : null).then(b => loaderBlob = b).catch(() => {});
function loader(on) {
  if (on && loaderBlob) { if (loaderUrl) URL.revokeObjectURL(loaderUrl); loaderUrl = URL.createObjectURL(loaderBlob); $("loader-img").src = loaderUrl; }
  $("loader").hidden = !on;
}

/* ---------- run a check ---------- */
let busy = false;
async function runCheck(src) {
  if (busy) return;
  const er = $("er-" + src), fail = m => { er.textContent = m; er.hidden = false; };
  er.hidden = true;
  if (!selected.size) return fail("Please select at least one courier to check.");
  const parts = $("in-" + src).value.trim().split(",").map(p => p.trim());
  if (parts.some(p => !/^\d{6}$/.test(p))) return fail(PIN_ERROR);
  const pins = [...new Set(parts)];
  if (pins.length > MAX_PINS) return fail(`You can check up to ${MAX_PINS} PIN codes at a time. You entered ${pins.length}.`);
  busy = true; loader(true);
  const wait = new Promise(r => setTimeout(r, MIN_LOADER_MS));
  try {
    const res = await fetch("/api/check", { method:"POST", headers:{ "Content-Type":"application/json" }, body:JSON.stringify({ destinations:pins, services:[...selected] }) });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    await wait;
    if (data.error || !data.results?.length) return fail(data.error || PIN_ERROR);
    lastData = data; activeFilter = "all"; mode = pins.length === 1 ? "single" : "multi";
    $("report-btn").disabled = false; $("report-state").textContent = `Ready · ${pins.length} PIN code${pins.length === 1 ? "" : "s"}`;
    $("in-" + mode).value = $("in-landing").value = pins.join(", ");
    mode === "single" ? renderSingle() : renderMulti();
    saveRecent(pins); show(mode);
    if (innerWidth < 1024) $(mode === "single" ? "s-res" : "m-res").scrollIntoView();
  } catch (e) { await wait; fail("Unable to complete the check right now. Please try again."); }
  finally { busy = false; loader(false); }
}

/* ---------- Excel report and master data ---------- */
function downloadServiceReport() {
  if (!lastData) return;
  if (!window.XLSX) { alert("The Excel library could not be loaded. Check your internet connection and reload the page."); return; }
  const rows = [["Destination PIN","Area","Courier","Status","Serviceable","Delivery","COD","Details"]];
  for (const r of lastData.results) for (const s of r.services || []) {
    const ok = s.serviceable;
    rows.push([r.destination, r.area || "", s.name, ok === true ? "Serviceable" : ok === false ? "Not Serviceable" : s.status === "error" ? "Check Failed" : "Manual Check", ok === true ? "Yes" : ok === false ? "No" : "Unconfirmed", s.delivery_text || "", s.cod_text || "", [s.message, s.service_centre && "Service centre: " + s.service_centre, s.service_types?.length && "Services: " + s.service_types.join(", "), s.error].filter(Boolean).join(" | ")]);
  }
  const wb = XLSX.utils.book_new(), ws = XLSX.utils.aoa_to_sheet(rows);
  ws["!cols"] = [16,28,20,20,16,22,28,60].map(wch => ({ wch }));
  XLSX.utils.book_append_sheet(wb, ws, "Serviceability Report");
  XLSX.writeFile(wb, `courier-serviceability-report-${new Date().toISOString().slice(0,10)}.xlsx`);
  $("report-state").textContent = `Report downloaded · ${rows.length - 1} service records`;
}
async function handleMasterUpload(ev) {
  const file = ev.target.files[0]; if (!file) return;
  const st = $("master-state"), pv = $("master-preview");
  st.textContent = `Reading ${file.name}…`; pv.hidden = true; masterPins = [];
  try {
    if (!window.XLSX) throw new Error("Spreadsheet reader could not be loaded. Check your internet connection and try again.");
    const wb = XLSX.read(await file.arrayBuffer(), { type:"array" });
    const raw = XLSX.utils.sheet_to_json(wb.Sheets[wb.SheetNames[0]], { defval:"" });
    if (!raw.length) throw new Error("The uploaded file has no data rows.");
    const heads = Object.keys(raw[0]), norm = h => h.toLowerCase().replace(/[^a-z0-9]/g, "");
    const col = heads.find(h => ["pincode","pin","postalcode","destinationpincode","zipcode"].includes(norm(h))) || heads[0];
    masterPins = [...new Set(raw.map(r => String(r[col] ?? "").trim()).filter(p => /^\d{6}$/.test(p)))];
    if (!masterPins.length) throw new Error(`No valid 6-digit PIN codes found in column "${col}".`);
    pv.innerHTML = `<div class="card tbl"><table><thead><tr><th>PIN Code</th><th>Source</th></tr></thead><tbody>${masterPins.slice(0,5).map(p => `<tr><td><b>${p}</b></td><td>${esc(file.name)}</td></tr>`).join("")}</tbody></table></div><div><button type="button" class="small-btn" onclick="compareMasterData()">Compare with latest check</button></div><div id="master-cmp" class="state"></div>`;
    pv.hidden = false; st.textContent = `${file.name} · ${masterPins.length} unique valid PIN codes`;
  } catch (e) { st.textContent = e.message || "Unable to read this file."; }
  finally { ev.target.value = ""; }
}
function compareMasterData() {
  const t = $("master-cmp");
  if (!lastData) { t.textContent = "Run a courier PIN check first, then compare."; return; }
  const done = new Set(lastData.results.map(r => String(r.destination))), hit = masterPins.filter(p => done.has(p)).length;
  t.innerHTML = `<div class="o-box"><b>Internal comparison</b>${hit} PINs matched · ${masterPins.length - hit} PINs not included in the latest check</div>`;
}

$("carriers-list").innerHTML = COURIERS.map(c => `<div>${c.name}<em>Live</em></div>`).join("");
renderSelectors(); renderRecent();
show(location.pathname.startsWith("/pincode") ? "landing" : "home");
</script>
<script type="speculationrules">{"prerender":[{"source":"list","urls":["/track"],"eagerness":"moderate"}]}</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Images, embedded so the app stays a single file. No need to edit below here.
# ---------------------------------------------------------------------------
COURIER_LOGOS = {
    "delhivery": (
    "data:image/webp;base64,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"
),
    "bluedart": (
    "data:image/webp;base64,UklGRmojAABXRUJQVlA4WAoAAAAQAAAAAwIAZQAAQUxQSCETAAARf6CgbRQ4hYB7gYiIuaTdbHr/AjBh+ydLiaxzMnGfqeA6i8ltKhbQOyanu7pgOe5mW9xJXbEKdkUr09050eLuOiFprxosBVyOJGynPId1CydiX0rE80T8/v+IzB7yLiP6D1GS1bDNKbXsNPYgCUmA5B8IqlHKXKkNqn3KXD6dqvqfiy+PV306Pk03hlWe3LNoorbqX35bPbevypNfk4vX01X+83RXzh5LVfnLbRnPHgur++VHIeKJH6v6J/M0sZ+mqp5d2paJXvm1IazqlzpWovhrU5W/OUrUyvWGan7zpowTYU5rq/HT6KWKo0jopbP7qi+HGvBx93ftQcni9X/HT6bepuy/Dz84ipm5dDTFGGNCJEov/jueXrp7e3Bw8PS/TXnzd0wp794+mqKlHsURJ/dBGYTQ1jWpQOPxKeQgkuzlJHTIlqFSuIQ/9Hx5efndu8dN/mXLhp7K6lHKIOOqkfrQT6KfPy8vmIL+mib0vTyO8o18lxZRidPMX0ZHRx9NTY2N2jTImbD5h1NTU0Yixq7vvIOy3W4ETt4FKcaabEvfGSXp9qOSLW+y0uZQkKlRmgavHdnrVlZOqNEzaYauW6NQJZjGbv/IcHKQSb8ntpRikpJ/M5HGWlrXSAVO85+Ky6WIpOLC+Ol9zEQWG0FK0VCKMLBZXLZpESo1MwJilIrttsU/RcsklZQ2SW0dYOn9ZAsQgWwLr8bONISOQIoVJyKCzzYxDHy2xYhoWviFakXuwZd3NJWwdocomflF0uZzyoBSFfwdVDpUWeFIEtFyPxYic28X1Ff/LyHzLAFBkq0TIYgBcimQYmRHCqacBqlW97MM7GjBpDhaHm9yNL3gUrJynOkU93divjAimm5iHK44Iimx7Mr+kPIsupEmhWWQi8fL4h70U82lpWMhMKegZi10TAN2CXMGJZU8FxoPaJeiSR0XatgOjmVjJNMr/NTYu6E5duX50MAUnE1KbxGl6P3KSIpNYJSBba9CK15+UjEj8qR3xJJWIP3Ak2ShDir6I2GSsqYpAXdAnhEZUX4LlZYTkT0RxespXvnZg7zB8MGFUIoo5sC25uUxrLQxjOys9KewDRKOeKLOD6xg4UzKND9WtIgSIwUDDmlxQniaMH0xN6+MjPypHApZ5pVVERExXUYXWhlGdkQcCUEkksMppkaMtI6UaBhoM9DXiaTwpVhqZorx82Y820wtcq6xt8qwyPJfpRtdqLEYFXccOozO0wsOBawRGbWE/xv6OYhYtrIIQsWTtUx3IU2GqCe1hM4NHTPikCpZbfdS5TgRBU6zLm1GRZiTrT7EXJc36u7Lf3+zIwfzFZav2TbJH056v5FpjQJfA/l/WJSmCUYltnXthOjqL6YjhUz353+iluocvdJVxXo4BarsZrqW68yfo6jQSk0RXp/afD83v0sY4QnSIk9AqFtLBwPfCextGiBqqVm2yKDPjJjuxFgOmQ8uzV89QOSh85qrXfbbbqmdyKEUP+NH0VCaaXGpNXn4bCv3S9f0oLSb4ZQVCHoRQ+Y+6rxk0YTebR5onXbHRO8BDppYPa7KXW1nJn0hPDJ5IgRVdkCHbTL1xMVksZVGJ2x1KPKbocbQ906mwvA+KdTrGiuQ1SKWOeUPqqWi3Rc4wDLAaJFjskkBfRsuts6H9E7hI60xuYykLiIrKz+lREk8lGaaHOrVIosTtV58UATUHmpGwbNYQOf9yZiOTmD6UDPLCAunUIU6YuH6tkh+TfsgVKHOPMuDExyZ+SSKSJY3EzlTm7Y2mIfz04NAsDB09Dhg51wHVuel99fG+iEFlJT3dtrnZhmGKIq4bkae5WQyTQw0yRtb7PB0D1WZLcpKG9+bkhgytKc5/B6OMw2BnUHs6NHxBweZrMogN6csfHq/h21dO2d4XpJhzTXIUp38zmuYZGzVP2X+bmcMx2GxmeWZwYjShl1bM6B/emyvk75v/MxhxKNcMAI5uPhda38+WIEdPKlxPIvBSBAlzCU2ixNjVWGLMNia5qz1zAdey4WScVKoY3lqgIyUSvGIxbOhi5MbkcJfxAszM19MpWBtBje3jTCSZ9vOZL48KwkCWo8lYwuxvClFVE2WjQjMZRtQihLnoxBGwtiEOb6UqBLeyM4nbHcU1ped2Mf3dQNkVIOZ8RVOpjGIw/r+j8xsa1k61tKCQyVw8feSyx/pe/E28UHD1ycf7mAn3hofHB0dHLxlwhv8hqK7m4TZ248+J3FCZhtrrWX+Z/RtiWcXTZjM5bu/J8jK9VOnrlAh5HDDyMxfp0bfEjniV6N3R4+FLCM7cYQZLlhIblyxxAttrsBUy8ltLa1Er42gHWgT2IuDV17sOjh46ta2N0G27yuyapqvpaG+vsXRy+u73xDfpf9w953PpM6I/dTdc6ckYh+v9FDLX3CkNd0xm82NbCJ6urHryqkjPUYo0iyHu3scqxG/AZHAzP5YUWCY9PBP88ZQBFK2KySUzA8DOy5bNHtw3Rs7xCDvm4NM6OX2GQ8COB5mfhhhpl0cpDID2wjTIGmHAYf2+cGPCjFjTTabpcaIWmkLM1lXqGtTRCTDEJWBS4b4cbOrVgh/S2dCY/9xdlTvNoVKWA45QJmpx3sFFdgFC7XjDc2W9hNlIZMtyiOna5mABTmgXclgU8c68r7ZI9S0Yb04xhZ5SjLW2tr6tcHBH+RQkzFzOLK6/18OcgAyxPKIzQ95s7v4rkTrlroxPPd2KI5mWfWg8xMhHkqBb25rm/9ovTJRw18QlmpgvR8b1Ap20U2+Apiv6w/V29Tg+Edujl4E0CEIWyfo6qq1URdHNwWpaaJEDMRB4+mjHPAwrT7SGEehmUzzPNqqotnf5P5aq9U9ZpmDOMJP0pZyDoEP5LbHUyQdcwTAWJhRTiQ41nZCHSZ6+tQnhZXZhvS5qcQBi0WJ+1Pomzv+DeNR8VzKg63jLZef47RjwioswxVF02iS0Xw/wAC35jS1RmGgRYbrPyBbJwieF09qyyYzJ2I+612HBztPC60pFtBOuWDMHSWJRnPICuJIk2nPA4250NmG8VitZ/13KLb1ML2YU8h0jScuY5TPrK+gHBlU82ybC6ZVDNFkugzQVCofqeSQP9jfOOcrc49wPvi/XdIGKRf7YVwFIYRx2MrnPqWUFJps0247M2FP5ERj6E083RqWS3v5GGnPh+WQX6fUwPyE/JeZjgFBK5fSmq0/9GCH6muqbAJrjNLsPGOPOr/SOp6odUL9AWsk/1MRgshWzte5NURbcvOKlmZgW8aWaWaIodb41VsbilnHKBsjPqUkntTij7V2fwTz8ByAP6PzGvKtovyDOyAHfIgZPlpiC+yxoMXt3UC4aSYmHtmX5YQ26fGgfPo2uJWslRMBsZSdiaxjAj6HBgdDlYZWSOXo5CzOjnVLlCw1OxDKSy861xn8TDEmm9wHk54HGKX4cwOLRKQSi9dTGIioPGwFLdU5ETxrDOB1EPsC1mbARm1nIQURBtRLD/wMES5rIw/2Qei42J+iB6bWtLRzdGWYI5wjB2dkpjzWWaiFZQad3DxCDJFOApgVBDO7lwkx7yMus+HrDg+Ig2umSltpzG0ogNJbk2lP1lwoKZQ/w6my6EDsg7jg/3DKqjMg+0MGR4qt+VoJ7u+wDIWg3x45XraFFinw6ygRpmqVtB5ZRTnPImM6+4W+kOmVMJSmz1LGDAE9JAsvPjC+SiW4txMzHxONs+6Q53/EwtlUQFFaLsy8BVvUAOp/87uuPErOTr2cmZl5+6o1KAvr9hCTi+4FUCDSxW1ATKd9oFZIRXiaMMRD+9AtVV7nBROuRbAIv1y9+nBTwMcUsALk5nm+WqRaPddzyoTSrl7b50RZPPyR86Fd/kDO1ddnLxEKdd6HJWNCV+QnAAlQYVzIBbOphwyHyPvGH7KH7pOA2OuaiiE5lLZxkiykv"
    "YE3ZEMCtwGiY53w+Pbg1Yc70CLmUb5s9ae417hUGQ8ybjnjkJjK7VvXBv75wIrZ2OXgtS1U7zZp0T1+fMQLvv7c0KmnPDqNlc24371fASGKywuvbIwcH+WL8TG98ApOMXmrh1tOzqTd6MtBI7Rm+Z1ogrF3Bgg3PDjBaaK9jeW1N/OUENdRmeGUWXqT/ExjHAJAWpgYvmnklA8HPBjYcfikGWatgrWUtN3s7aaGp50lYMBeg9qY/1pZuEO2a0MDiTLGilnqREi1EPpTHHZph3FyvPC7k+bNqOpSu9B6Zbw28AEufBhmmEfU0p7AikU4waDU+wqQO/mGrF4mYHoQRUQDSAtEDKUJicmLywn1xoKA/Ykvtigx5qbbYJxeuZFmAd+N+luNbbbvhBMhRT853GJTfciwdW5v9tC80njb8YCizYjS8tORnh67WBF6IIxOtVx+Yddb6Z3ujWqU6RqWxalNRWMSlWFOIWKplbhjyvn0+LGxEjww4eVM37ppfwL5idDxu1czJv2SJkaTKcfi9VMPd6AkhnaAxCcX3r4z6dXMW8du3pwB0iLEv5jOBPtQfIhwAbKTuqinyX48tcT+pBzmVczmv3n8WklYq/G4WD3705WH1maTluNhcBEBgWFbFzGctTafmU2NmKITeJ/X1ogHpBScXVlHtjZ5bWxp5lCvG+cIWyfKgd+6EZOnuEPUAs9nTfjYi62Fd8slTWkPCIrxsdKZ3xhJZMLIs1TnhfZGcSSwPbDvqxsyXfPUkm21NubnY4l5O+UwjIMr4mb2aMoTTkMlPujiN0SQQodBH5HE6X3yMHW3tN/r4FqZPefa2ON8FHOb4eY3SRdxKkHfBgDmHBnhyR103d7xx3hkLBpdsotYXJAXJ9v8Hx7Y0BX3E/aLQk3ZiKVm2DTtibzBIV7vsbsEyRKGJ37rlfGNFAZ2pSsWsXh2b+AL6jdlDw+YnG3owANWUsr50Ikm2+zLBgPUzwisrYxipzgKezIfAAj8UjYovuHJxLguqNscYIL+kg7KgKtOXUhTtAF8rf2GDwrR5D4l7Z3uryU6j+WiVo/jnmUXklCoBWscqTN9iAxfk2lf3PsWSgILbtco2FFF2z1c5UEkVHo4JFCx7SQd4I2cTYNhOA+0pT8sE2VXptlnFelbEQmy1MxjotfMPyrA0ySGnErHoDRs7C4DrfF3FvmngMAI/QSsQyOKcmBWM32QMF+WR2J380LNIPH44N3R24PXrj7fQblW23iYyVqttjNf+zOXmJxsZLzH/pqYoOWhAZsv1VEEo40pWyrrhbFmHalhHJkU97GdsgyIMZTmd7marUM2NWQv2Tc0E3PjcR4wWek/yiaH+xghz4NqMxUS2/28XnyVgpNOagnVzK3YwjBDS/zbLpeRWDRF8GCF8LsrXXOMtiEWfBa/DBtYJYuTyHA+JEsRGKe5/12Sf9QyxJ50foqKNL+0jZBONf1j6A+fjJArbe495cbrIOUlnY552yRFcenWe2eU3oEW9OWLe4jEgRUHpJhY0hClT4hpfon+Y6mZIuPEj75PRuwVnBee7WpOq+QibKP3vIiZPXEo51CaYMoAXjFde+KcaEKhljHn4oTn9R4nccSKuzW0j9116XyhBU3pyTQsXUWRBXXSumqmWzMWZxwlXlzciErJZJroiSQjIr+J0283qxC8L2HfCqBuN/k188JW/k2Cp1ZUWTTmpN/X2vj4DiCWyRSs+LiVj3Ro1ryw22LJZEPDVuq1wVgi0nZwpTFQRLqm1h7+yMBmFJG3gIyaSGZAsG92+ONcy5w9lqIwiduY1PVGaQ3Ai1rewtPXwmh9fuALtjBOx4GOr0QU7gWtpySgbpcvt7XG+cDKQxuuUEvAOMCWk8xIKYom90Fl2KAUOS/v1e/cuojYtPz4bIp5TQaSNRGi6TTTtr+XIqGkiKOF8SZO+DhyJOZFA9LLSkX6yuLyq9vMQNhhR8vlYmmRfz0JyhkttsFYGtky19qtflgLZjxuIiKjHCvsBd0DW6QbRDRzh91cWwbPbdjhr1OYRs8we6+6Ho6RF1AH+d2iua47b03NmLPTDSEnvJGcJvsCbGvg4OdRTEaoa0fqGXEPPpyCsv05xdB1BwUcawpyd0CqR6AK+QdTU3YN5O04knswYwQx8Y9aJ89KJA+eQteWGI9uKOtt35NXT0E60mPS4b1ck3T3HG4h6fBefp67cte+fHs0xQt/+lTPT0Z0TN09zsHukCkCinS4PgzYomFhG9gSQDmxArpR1EZskh5TsCtXrx4hvejkKVgRYTxsZgBLFul86YpHl/XJMikTBpVJWXw33Fv4csvoUWbvooUeUjnLlfEtZv6DIDl1dxXEo6tp6lgn5nH+I04U9rwxqKr0fnW+GWLc0IawujJQupFiDRqlixNNQXVNmfuzzcxuX9y93RhWWXLPfk3T9zdj+zS7IlFtuXMspNvEo0RtwXbNanvxEz75JmyJjMx5FU7ZgLFD8bxqp/w6hKLagiqeRuzWzenWVJXFHQWQdk2qagP7FiEUVc3zZ0oWr6eDak7fBmxQq97AkpoNRFR1Oj/ZQER1z3/+Ml4XVHfyz40bWu251RpU+5RpSQX/v0oBAFZQOCAiEAAAUEcAnQEqBAJmAD6RQp1KpaO/oiZxy5PwEglobmMKZOaUAyWvivodxADUxNO/ziEGNX/GdeVtTvH9s/cr+1/AHZP7r+SeadsL0B+Xf0F7af8B+pXue8wL9c/PI/VX3J/270Af0z/DftF7wn+f/XL3H/171AP7H/yvWW/7fsJegt/Iv89///Xk9jT+z/+T91PbM9QD/x+oB/+rBG/ADVLZeNpH9+iuX+RIv8iRf5Ei/yJF/kMnAyk51B7G1PRBfC5LUQjOgy+bqyR8b/UB6+kCJHDgDCN3sEf0N2K+EPXTt//K9TqtHA1u1VOhMDPtDH7x2GFhrbjgY31kRBcQwMmeVjqc9O/+Z95LQi/+2QNp5vTvZ2uzzPGsmZObwWV6Hp5/XaRVFJUPTwitssVQNxgSMgTWzasufFPJi/yTpEf8aDHe+QchnmA/H198ubk9hkJUgmcYt0clfu+/yn4abQrFAjoccPiHrnDHrpNz/BfOBBvj1217gRnc3Sn8dbxEZ6bzqQfNyAFVnRrQ1ZFp0I1SBp7ODKuqihIA9GtZL7GivsnDcpQPATdef2sdHJT9+nVh40p6rA3tVXUeC4+GS1BYPYVhNaMOCpHpcIg9smPnXtwbeIimOvFWowLBaWSqqJurowSfVHDhdTB3SpY6gZ9bmj32/MIRkcdBv0YOJkr8SxtW8wAVN9P+opN0VGpsjEE0y831og9N+0D9nHsVfa73TLa3j9nzIfK7tJK12+UoN5Ei/yRQmAV5MAxOdW2exBssbL+gAP6+egAAAAAAAAAGof0eXm2Q4Kfm1cpckQVX9QJB64hLLBSLh/O98HBHoPf957GRag3E3B/y8iyF9tsZFVbdMf2bEx4lVQe4G4ixO8aA3z/t2dvhwyFfYUnSL/FOaQb0mSXwUTrLq2XxYixtDZf7mB6W6gDdZ5fz8UUwg1SEyXnWX1ai/Vp0ThE7PS3PvKhc0/aLUOXdzBMCIKloY/x7tOoVRm9HkWPT6hj8Yc8WkwW8cTfiBBuiMXtOWynJbEc/fzKkFZ0qmmvCr8DrnNr0d0GG+IeImV8h/9nQ5VFNRurF87cj8TpvhgCd4QFWEtXQnA06WvFfgEJmezsekrkhw2SO3Ar1Bx2bbYNSnj0v9qrwH3BfDuXtmSmIQjH/9W34Wm52UfArS9RVB0b6cseXQ25gJqc2VS1OOQYLHWPxO16wnViToXPKmjzcSfevlNom/QHE0k7o2s+Il4OrQtgOnqTDReUAtfsNSwOqq1fM/k95K7Z4FeJmQyCyFG7GVLGQJZ3VAgfiqfOBw380CyTAEmmPLMHsUDDVrBRYYQ04t80hHYwKS/QNKzxRXmg9NGw3jPGcuDycNs02yKZKLZZdUoit8DvCkoaU1SqSr"
    "KdoBWT8S1cJzgkAqD/GusW4NFnkF+FMLt7kjT4N0iK7Qmo9r26F1XiRW0Z5ld/pa01+J2uIRU4rpDI7FzCzr5E0GEHHuUNqdzVCb0JL1xVTlVOdbHzqm/ByKM4dSccUTSzUHKyw86mGsf5EJFGRMgoA1Bbbt8fUIYoL3FEDkuWjAKcd4k81Fw4vNbOzfEghgMapblZXfeB7t7rEIDgXZCfYaTAhcpQcR45In9GwwNV6VmNRb5/w75x92kCc2aMUO/BXpdtpFzTlvosapB06cd62O10lwgt52wQ+gJDXfyrqVitrPmJvrCeZlOilNHYC6z8HuneYTaWfKro42fgH6KLsIJiaExz68bFrUtjJCuQo9cEHbH+4eDKf5joL4qpGtEgPYI8mqDR/gHNkVTk41GbxCGeR/z2f0Z+XmQrRUZW2QN1Tlfft4NB/x2EMnz0Wz0df5H0S2pBoFl7CfwJy2j7CBB+68PmOK+HBdiuUrO5UPVsOyWFNbNn3LcmdJRHy0bdB6ZM1Q5ZXd3H7b2o6LxnDLwWBUTLAU6VA0ifyccfRp66Fa3BY6Vi6/49TmMNYWA0Oti26my28biQz9Di+J4+/duz3F8HdmdM6XrB2g8gU/f+dt3aw0KIozMxnYNmz0m2acZhx58Vm6ipVaqDUE2wtX4FoOq3xqOz9aif1IK5ulRQFL8X7J3ryldbEbgUlQ3utBDHywhA5xM77umQTkGNnknPWc6CGxzt63A8uHSu44gYApBZu5EbuzrnNJcfCM0ir/d5ay7e9SA3mQgNfHfvYP3dOg2DloOex7PgzoG5pKeQAivhxHNk5ZAtBYzwVdWt6UDa1PlggPfUs6aKgqvOpAkf3N/nXxOTmV+kDqsT0NMdCSqUsuATEfPowbmJbmj/BZKCtM4xVSSqRCkl/cP/qLM2/GvrkPVe0/xvXzA7Dxz/Ku5h6UsBKLm3u6qx+dv66RF0q0ZSkybyF1DIP2BhSz1I54mCjpEIKbsa3YVublPcKM7Grn8r5oXHmD+vIJqQqZO7tfROORXpw14KjhBrJG8UM+4Id5HIIVXqHssF07wOiwlXQRWIpmSpCox3kLS64fYNpHAuSQsaHluYi5qTC91BuHrZe1d7ih3UDCYy9cbrxZL6UdwLhIS/8jD5sTz2KKWfNGupnHYkyxeaYnLKGev9FhZuSmeBPh68NLWf1ojHmZxGJweMikNaDIPQTlxMt8DdMddjMIiLHQ+VQwWOJMeKxXi5y8Cch18xtwH1HnXnOZi27hGmtKZy3M47S2Vm+lY5G4jeCer1hinGKSAcploy4mleggg+iSgY+3n0d66Iuc+H5RgCRoH3zZSOImn/9zD4YKThPNg5Y1NTrmc83U9WGhpQa7iD3i7LHoXYwG7/EfHF36f8z1gYij/vLL+NK9gde/6Xhke6tBsexn2Zd1o6ZWpncCyscA8ogwQu2fIVoJ7oRlxFtHCAvaUYPO8C2hBT86JmCaztgmPsuajfMwZu4DYQrXGkRqV/Jhm6/bJpNFPX3vd6uxnFu2BmLwChl7KALXwq84b9YtS95nK/fS2WTWwaHKfd0zv2n+XqHRHdfIJsWieG8lAcustZcYK/n76gLFhF449vu0dCg9pgEbOC8gjE/lMc8WZ1BRbTdj5bGxQD/Sn69moZoQ++kQqpG/Zr4iWCgwa/rndRoZ18LdgrN7pDItDn7Q2/x/MVYIgh+cbd3we8iP4DDs8bysT8WlpzfnZUTxkxul5L41H9WHtyivuQ8aqjNhwmCV+EpP0q2IjTTis8StCkRI92DdNL51dVqSo3U0FcahuJuzITmJlTswBheIDVlJgCN/Al69A4b/YVjyV5qABytLK2wX3Go5lO4N0nmxB+2wz2VuWcXXg6XUiTY9UQDaSZIEd/CicvCK1A/0YWkjVEmh/viLunjVSirMpXZzcLmDtPcWGPf+AUvpxxomqlzuBSa6iTCJm5mwpumNb4H5Bsjm4XUlv6WHs2Ys/8eigBpco9LCDEPT1oVXa336QB142lxaGGqqE5SVcMd7weji9/w/vJ8GjyDqRqMCb3ATPFVrIlWMilrHhGfLeqScC6NRRCuUB3KWfgCvq1DunsG7YLfL1OstD6Hw1kCM3U7dVOhvlY4KMA9VOJkvLLa54ZVGewFREJsC2Od2WTEZba51oqZmyqh5QeYswG3T03sbirpm3FUV1qeOjdPK0znoMCI5tQCs01UvFZalm54vzZfuKftE4ert7R8+tARyvogy8XURxginXe6zcQ48eUt1nLzUqujAcoAohYBQN4/qskxmGZfParwC3/+lQGhzofnReo1HrmmUz2/9sAZR6fJy8DECPIGQC3Dn/1Cf2yJQpfduOSvTPRqf9nbZxpZ5ciACjYNKQKvZTQgTztDIGqOsF1kUF/SwOldafGdB/aHqZYv5KRON6YkzUjAYZryKGH2ZQhOV5u1GPAAjkKnQYUJ4h46PMkcNCjIAbvYGChAXz/q0xgvcL8ix5j//8rZuzvfx5gO7OPzP77Sz/DsStZTfAEC33w7qkwHu8FUfnEo1PDqihhIh2k5lWpr30BRxhMg1x99b4cVb5oofCDtW5lL9OJ2SqLubB4n240qIzo0FqGNDyUdTmGpwsQx+NzcH+ekbe9vpOEUTfTnV+AoBZmC02wYjsL6SsBsF1ydcbf2+FxPb9p8z6G7fpHfUc1CV/UxwqA3wXeF61cA08eyxtVDwiks0+tIXQzf6d+h/E+XGFdF8C4/onKUa9MscD0xQgp91Pfyr+ZxofDrj57LpAiNTg2r2PKbaQrqYRYpzVjDDW/5WFS56CE+EOaldks/r3l0L8Tcpa/LyjLPQ68vskHhPa5mn2Q2uqCjjWtkWlyj+ztbawIgtDTX89X/gGvlnYRKCFTqTTMgRtRJoPPe445hklFkM3IsV81HmV+OgbCuQye83ablmg5F2TJfs6RiqGU3cdScXrkJS8LIfZBwO/PUNSrF3YcGDI7RGvpsTf1PHwcyBJ12sc0LREX6XZ1NdYMseXy90C5brvXXR9qxXEbnGah0v44fSMGfATcWaDpxi1F3y09Gz/shUFwkBfcbS4710C16qS+qBI2PNydwVLv4AXkGjmw7gpYRqoa69WsqzLD41Dliyhu3k7OtOsFffYehvPGH7AWB1QeIPKBtxBlTzgk0WmH2rt+UT0cie7WZHo6sTm8948L9wExrwjF0UTSrYdNG6iF4J5MVLXU6VvxhZuZNQYGudR7qQhCaWSY7zgH1cm/C4d1b68PFL91PRXfpnWPNbsNgr/ZBb5p3rGn6iPJNLWfDb2RlpjflBrvJKxx038PSrnlM0E+OWoTSUPGXVhqqXlzTL3y3xgBkppboz26GCpCrZ2r3cGMtzr9GQIEjf31+8gYHWkVf2/6UZ9otRNnZXnOE52Lpaa9N0lKhB2YDxXa/mbltmg+u9CaE3H/68O35OkOFrzARFZ4IbsbJMz4jBYrQdusl6H3ZrT7R9gvQJQd+n0cabDabtmoY8K8vnxLQrYlQb/9KxA4uMZeqduQxvvBQjvVP9NXv//YXzq2ll0EhP/uSCqKy/qeskzG/t95iWb5S9iK7Czs1DTODdAdgsZbRng+QIkI6GSjTz/or6e985ISm/3eCsjSxHzsR0Uj3Yl44LjeMOoBGeeIirq8PnH47l02R4ExtqVHxShapibGBeSpDP//WgvQ9zENyMvLiHlMvd0HCtkvEz2W2A3ue+B896+EQ//cePaNH4QFhPGYKEcYOFixnm+8hFCt+m9aVK2pbDm2h2K4Gm//alQBf3bvYTxqaPe4faKP2egaSDrnVKynYOvj6iROlrykwkMP7ZnqA7+0MuFVLMd8TpUQ1o65zJ5t8WWbmjl1A8NEUA33U70x4b77KLSdtIUcx5FAWOpi/1rdHVsBEsWYjNUJfrmhzBSIMFgdTp7qgdBLeTyiF1pefTrDxjuIbrNBxD4uI3uipOZBveV0/0KjYIUtJ1RCDu4wyLSM6z1XvY"
    "LEtvGIaNGpsIAAExVgAAAAAAAAAAAAAAAAAAAAiWtkEqIu7S18l89Dd6gMAxUx0wnR7kDqnZPx3R1j4QQc0UM4nxfX/hmk3/1KFRicBRXcqNVp7fwm0AAAAAAA="
),
    "dtdc": (
    "data:image/webp;base64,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"
),
    "indiapost": (
    "data:image/webp;base64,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"
),
    "shree_maruti": (
    "data:image/webp;base64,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"
),
    "gms": (
    "data:image/webp;base64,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"
),
}

RDP_MARK = (
    "data:image/webp;base64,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"
)

RDP_LOGO_B64 = (
    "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"
)

PAGE = PAGE_TEMPLATE.replace("__MARK__", RDP_MARK).replace("__LOGOS__", json.dumps(COURIER_LOGOS))


# ===========================================================================
# BLUE DART AWB SHIPMENT TRACKING  (separate feature: /track page + /api/bluedart/track)
# Rama Devi Foods - Blue Dart AWB shipment tracking.
# 
# A separate feature from the PIN Code Service Checker. It adds two routes to the
# existing FastAPI app and does not change any existing route:
# 
#     GET /track                     "Track Your Shipment" page
#     GET /api/bluedart/track?awb=   JSON tracking result (all Blue Dart calls happen here, server-side)
# 
# Blue Dart offers the same tracking query (handler=tnt, action=custawbquery) on two services:
# 
#   * DHL developer API gateway  https://apigateway.bluedart.com/in/transportation/tracking/v1
#       needs a JWT token from /token/v1/login (BLUEDART_CLIENT_ID + BLUEDART_CLIENT_SECRET)
#       plus your Login ID and tracking Licence Key.
#   * Legacy NetConnect          https://api.bluedart.com/servlet/RoutingServlet
#       needs only your Login ID and tracking Licence Key.
# 
# Environment variables (never prefix these with NEXT_PUBLIC or expose them to the browser):
#     BLUEDART_LOGIN_ID               Blue Dart Login ID                              (required)
#     BLUEDART_TRACKING_LICENSE_KEY   Tracking API Licence Key                        (required)
#     BLUEDART_CLIENT_ID              DHL developer portal Consumer Key   (gateway only)
#     BLUEDART_CLIENT_SECRET          DHL developer portal Consumer Secret (gateway only)
#     BLUEDART_TRACKING_MODE          optional: "legacy" (default, NetConnect) or "gateway".
#                                     The client ID/secret may stay set for the pincode check;
#                                     tracking only uses the gateway if this is set to "gateway".
# ===========================================================================
log = logging.getLogger("bluedart.tracking")

GATEWAY_BASE = "https://apigateway.bluedart.com/in/transportation"
LEGACY_URL = "https://api.bluedart.com/servlet/RoutingServlet"
TIMEOUT = httpx.Timeout(20.0, connect=8.0)
MAX_BODY = 2_000_000  # bytes; tracking replies are small
AWB_RE = re.compile(r"^\d{8,14}$")
RATE_LIMIT = (10, 60.0)  # 10 tracking requests per minute per visitor

_token: dict[str, Any] = {"value": "", "exp": 0.0}
_token_lock = asyncio.Lock()
_hits: dict[str, deque] = defaultdict(deque)


class TrackingError(Exception):
    """A tracking request that could not be completed. kind is sent to the browser."""

    def __init__(self, kind: str, message: str, http_status: int):
        super().__init__(message)
        self.kind, self.message, self.http_status = kind, message, http_status


# ---------------------------------------------------------------------------
# Configuration and authentication
# ---------------------------------------------------------------------------
def _env(*names: str) -> str:
    for n in names:
        v = (os.getenv(n) or "").strip()
        if v:
            return v
    return ""


def _config() -> dict[str, str]:
    cfg = {
        "login_id": _env("BLUEDART_LOGIN_ID"),
        "licence_key": _env("BLUEDART_TRACKING_LICENSE_KEY", "BLUEDART_TRACKING_LICENCE_KEY"),
        "client_id": _env("BLUEDART_CLIENT_ID"),
        "client_secret": _env("BLUEDART_CLIENT_SECRET"),
        "base": (_env("BLUEDART_BASE_URL") or GATEWAY_BASE).rstrip("/"),
        "mode": _env("BLUEDART_TRACKING_MODE").lower(),
    }
    missing = [n for n, k in (("BLUEDART_LOGIN_ID", "login_id"), ("BLUEDART_TRACKING_LICENSE_KEY", "licence_key")) if not cfg[k]]
    if cfg["mode"] not in ("gateway", "legacy"):
        cfg["mode"] = "legacy"
    if cfg["mode"] == "gateway":
        missing += [n for n, k in (("BLUEDART_CLIENT_ID", "client_id"), ("BLUEDART_CLIENT_SECRET", "client_secret")) if not cfg[k]]
    if missing:
        raise TrackingError("config", "Shipment tracking is not set up yet. Missing server setting: " + ", ".join(missing) + ".", 503)
    return cfg


def _redact(text: str, cfg: dict[str, str]) -> str:
    for k in ("licence_key", "client_secret", "client_id", "login_id"):
        if cfg.get(k):
            text = text.replace(cfg[k], "***")
    return re.sub(r"(lickey|loginid|JWTToken|clientSecret)=([^&\s]+)", r"\1=***", text, flags=re.I)


def _jwt_exp(token: str) -> float:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return float(json.loads(base64.urlsafe_b64decode(part)).get("exp") or 0)
    except Exception:
        return 0.0


async def _gateway_token(client: httpx.AsyncClient, cfg: dict[str, str], force: bool) -> str:
    async with _token_lock:
        if not force and _token["value"] and time.time() < _token["exp"] - 60:
            return _token["value"]
        try:
            r = await client.get(
                cfg["base"] + "/token/v1/login",
                headers={"ClientID": cfg["client_id"], "clientSecret": cfg["client_secret"], "Accept": "application/json"},
                timeout=TIMEOUT,
            )
        except httpx.TimeoutException:
            raise TrackingError("timeout", "Blue Dart took too long to respond. Please try again.", 504)
        except httpx.HTTPError as exc:
            log.warning("Blue Dart token request failed: %s", exc.__class__.__name__)
            raise TrackingError("unavailable", "Blue Dart's tracking service could not be reached. Please try again shortly.", 503)
        if r.status_code in (401, 403):
            raise TrackingError("auth", "Blue Dart rejected the API login. Please check the Client ID and Client Secret.", 502)
        if r.status_code != 200:
            log.warning("Blue Dart token HTTP %s", r.status_code)
            raise TrackingError("unavailable", f"Blue Dart's login service returned an error (HTTP {r.status_code}).", 503)
        try:
            body = r.json()
        except ValueError:
            body = r.text
        tok = body.get("JWTToken") if isinstance(body, dict) else str(body or "").strip().strip('"')
        if not tok:
            raise TrackingError("auth", "Blue Dart's login did not return an access token.", 502)
        _token.update(value=tok, exp=_jwt_exp(tok) or time.time() + 20 * 60)
        return tok


# ---------------------------------------------------------------------------
# Calling Blue Dart
# ---------------------------------------------------------------------------
async def _fetch(awb: str, client: httpx.AsyncClient, cfg: dict[str, str]) -> str:
    params = {
        "handler": "tnt",
        "action": "custawbquery",
        "loginid": cfg["login_id"],
        "awb": "awb",
        "numbers": awb,
        "format": "xml",
        "lickey": cfg["licence_key"],
        "verno": "1" if cfg["mode"] == "gateway" else "1.3",
        "scan": "1",
    }
    for attempt in (1, 2):
        headers = {"Accept": "application/xml, text/xml, application/json, */*"}
        url = LEGACY_URL
        if cfg["mode"] == "gateway":
            headers["JWTToken"] = await _gateway_token(client, cfg, force=attempt == 2)
            url = cfg["base"] + "/tracking/v1"
        try:
            r = await client.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except httpx.TimeoutException:
            raise TrackingError("timeout", "Blue Dart took too long to respond. Please try again.", 504)
        except httpx.HTTPError as exc:
            log.warning("Blue Dart tracking request failed: %s", exc.__class__.__name__)
            raise TrackingError("unavailable", "Blue Dart's tracking service could not be reached. Please try again shortly.", 503)
        if r.status_code in (401, 403):
            if cfg["mode"] == "gateway" and attempt == 1:
                continue  # expired or revoked token: get a new one once
            raise TrackingError("auth", "Blue Dart rejected the tracking credentials. Please check the Login ID and Licence Key.", 502)
        if r.status_code >= 500:
            log.warning("Blue Dart tracking HTTP %s", r.status_code)
            raise TrackingError("unavailable", f"Blue Dart's tracking service is unavailable right now (HTTP {r.status_code}).", 503)
        if r.status_code != 200:
            log.warning("Blue Dart tracking HTTP %s: %s", r.status_code, _redact(r.text[:200], cfg))
            raise TrackingError("unavailable", f"Blue Dart could not process the request (HTTP {r.status_code}).", 502)
        if len(r.content) > MAX_BODY:
            raise TrackingError("unavailable", "Blue Dart returned an unexpectedly large response.", 502)
        return r.text
    raise TrackingError("auth", "Blue Dart rejected the API login token.", 502)


# ---------------------------------------------------------------------------
# Parsing the actual reply
# ---------------------------------------------------------------------------
def _xml_to_obj(el: ET.Element) -> Any:
    out: dict[str, Any] = dict(el.attrib)
    for child in el:
        tag = child.tag.split("}")[-1]
        val = _xml_to_obj(child)
        if tag in out:
            out[tag] = out[tag] if isinstance(out[tag], list) else [out[tag]]
            out[tag].append(val)
        else:
            out[tag] = val
    text = (el.text or "").strip()
    if not out:
        return text
    if text:
        out["_text"] = text
    return out


def _load(body: str) -> Any:
    s = body.strip().lstrip("﻿")
    if s.startswith(("{", "[")):
        try:
            return json.loads(s)
        except ValueError:
            pass
    if "<!DOCTYPE" in s[:500].upper() and "<HTML" in s[:2000].upper():
        return {"_html": s}
    if s.startswith("<"):
        if "<!ENTITY" in s.upper():
            raise TrackingError("unavailable", "Blue Dart returned a response that could not be read.", 502)
        try:
            root = ET.fromstring(s)
        except ET.ParseError:
            raise TrackingError("unavailable", "Blue Dart returned a response that could not be read.", 502)
        return {root.tag.split("}")[-1]: _xml_to_obj(root)}
    return {"_text": s}


def _find(obj: Any, key: str) -> list[Any]:
    """All values stored under `key` anywhere in the reply (case-insensitive)."""
    found: list[Any] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() == key.lower():
                found.extend(v if isinstance(v, list) else [v])
            else:
                found.extend(_find(v, key))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_find(v, key))
    return found


def _s(d: Any, *keys: str) -> str:
    if not isinstance(d, dict):
        return ""
    low = {k.lower(): v for k, v in d.items() if isinstance(k, str)}
    for k in keys:
        v = low.get(k.lower())
        if isinstance(v, dict):
            v = v.get("_text", "")
        if v not in (None, "", [], {}):
            return str(v).strip()
    return ""


DATE_FORMATS = ("%d-%m-%Y", "%d%m%Y", "%d %B %Y", "%d-%b-%Y", "%d %b %Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%B-%Y", "%d %b, %Y")


def _when(date: str, clock: str = "") -> datetime | None:
    date = (date or "").strip()
    if not date:
        return None
    d = None
    for f in DATE_FORMATS:
        try:
            d = datetime.strptime(date, f)
            break
        except ValueError:
            continue
    if d is None:
        return None
    m = re.fullmatch(r"(\d{1,2}):?(\d{2})(?::\d{2})?", (clock or "").strip())
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        d = d.replace(hour=int(m.group(1)), minute=int(m.group(2)))
    return d


def _pretty(date: str, clock: str = "") -> str:
    d = _when(date, clock)
    if d is None:
        return " ".join(x for x in (date, clock) if x).strip()
    has_time = bool(re.fullmatch(r"\d{1,2}:?\d{2}(?::\d{2})?", (clock or "").strip()))
    return d.strftime("%d %b %Y, %I:%M %p" if has_time else "%d %b %Y")


# Timeline stages (in order) and exception states.
STAGES = ["booked", "picked_up", "in_transit", "at_destination", "out_for_delivery", "delivered"]
STAGE_LABELS = {
    "booked": "Shipment Booked",
    "picked_up": "Picked Up",
    "in_transit": "In Transit",
    "at_destination": "Reached Destination Hub",
    "out_for_delivery": "Out for Delivery",
    "delivered": "Delivered",
    "attempted": "Delivery Attempted",
    "exception": "Delivery Exception",
    "on_hold": "Shipment On Hold",
    "returned": "Returned to Origin",
}
EXCEPTIONS = {"attempted", "exception", "on_hold", "returned"}


def _classify(text: str, scan_type: str = "", at_destination: str = "") -> str:
    """Maps one Blue Dart status/scan to a stage, from its own code and wording."""
    t = (text or "").upper()
    st = (scan_type or "").upper()
    if st == "RT" or re.search(r"\bRTO\b|RETURN(ED)? TO (ORIGIN|SHIPPER)|RETURNED", t):
        return "returned"
    if st == "DL" or (re.search(r"\bDELIVERED\b", t) and not re.search(r"UNDELIVERED|NOT DELIVERED|NON[- ]DELIVER", t)):
        return "delivered"
    if st == "UD" or re.search(r"UNDELIVERED|NOT DELIVERED|ATTEMPT|PREMISES CLOSED|CONSIGNEE (NOT|UNAVAILABLE|REFUSED|SHIFTED|ADDRESS)|REFUSED|DOOR LOCKED|INCOMPLETE ADDRESS", t):
        return "attempted"
    if re.search(r"\bON HOLD\b|\bHELD\b|\bHOLD\b", t):
        return "on_hold"
    if re.search(r"EXCEPTION|DAMAGE|MISROUTE|LOST|SHORTAGE|CUSTOMS|DELAY", t):
        return "exception"
    if re.search(r"OUT FOR DELIVERY|DISPATCHED FOR DELIVERY|WITH DELIVERY (STAFF|AGENT|COURIER)", t):
        return "out_for_delivery"
    if (at_destination or "").upper() == "Y" or re.search(r"ARRIVED AT DESTINATION|REACHED DESTINATION|AT DESTINATION", t):
        return "at_destination"
    if st == "PU" or re.search(r"PICKED UP|PICK ?UP DONE|PICKUP COMPLETED|SHIPMENT PICKED", t):
        return "picked_up"
    if re.search(r"BOOKED|MANIFEST|DATA RECEIVED|SOFT DATA|ORDER (CREATED|PLACED)", t):
        return "booked"
    return "in_transit"


def _not_found_text(text: str) -> bool:
    return bool(re.search(r"NO INFORMATION|NOT FOUND|NO RECORD|INCORRECT (WAYBILL|AWB)|INVALID (WAYBILL|AWB)|DOES NOT EXIST|NO DATA", (text or "").upper()))


def _auth_text(text: str) -> bool:
    return bool(re.search(r"LICEN[CS]E|LOGIN ?ID|INVALID USER|UNAUTHORI[SZ]ED|NOT AUTHORI[SZ]ED|ACCESS DENIED|AUTHENTICATION", (text or "").upper()))


def parse_tracking(awb: str, body: str) -> dict[str, Any]:
    data = _load(body)
    if "_html" in data:
        raise TrackingError("unavailable", "Blue Dart returned a web page instead of tracking data.", 502)

    shipments = [s for s in _find(data, "Shipment") if isinstance(s, dict)]
    shipment = next((s for s in shipments if _s(s, "WaybillNo", "AWBNo", "Waybill") == awb), shipments[0] if shipments else None)

    if shipment is None:
        errors = " ".join(str(e if not isinstance(e, dict) else e.get("_text", json.dumps(e))) for e in _find(data, "Error") + _find(data, "ErrorMessage") + _find(data, "Message"))
        errors = errors or str(data.get("_text", "")) if isinstance(data, dict) else errors
        if _auth_text(errors):
            raise TrackingError("auth", "Blue Dart rejected the tracking credentials. Please check the Login ID and tracking Licence Key.", 502)
        if _not_found_text(errors) or not errors:
            raise TrackingError("not_found", f"No Blue Dart shipment was found for AWB {awb}. Please check the number and try again.", 404)
        log.warning("Blue Dart tracking: unrecognised reply for AWB ending %s", awb[-4:])
        raise TrackingError("unavailable", "Blue Dart returned a reply that could not be understood.", 502)

    status = _s(shipment, "Status")
    status_type = _s(shipment, "StatusType")
    if status_type.upper() == "NF" or (_not_found_text(status) and not _find(shipment, "ScanDetail")):
        raise TrackingError("not_found", f"No Blue Dart shipment was found for AWB {awb}. Please check the number and try again.", 404)
    if _auth_text(status) and not _find(shipment, "ScanDetail"):
        raise TrackingError("auth", "Blue Dart rejected the tracking credentials. Please check the Login ID and tracking Licence Key.", 502)

    scans = []
    for i, sc in enumerate(x for x in _find(shipment, "ScanDetail") if isinstance(x, dict)):
        desc = _s(sc, "Scan", "ScanDescription", "Description")
        date, clock = _s(sc, "ScanDate", "Date"), _s(sc, "ScanTime", "Time")
        stype = _s(sc, "ScanType")
        stage = _classify(desc, stype, _s(sc, "ReachedDestinationLocation"))
        scans.append({
            "description": desc or "Scan recorded",
            "date": date,
            "time": clock,
            "when": _pretty(date, clock),
            "location": _s(sc, "ScannedLocation", "ScannedLocationCity", "Location"),
            "code": _s(sc, "ScanCode"),
            "type": stype,
            "comments": _s(sc, "Comments", "Remarks"),
            "stage": stage,
            "_ts": _when(date, clock),
            "_i": i,
        })
    # Newest first. Scans whose date cannot be read keep Blue Dart's own order.
    if scans and all(s["_ts"] for s in scans):
        scans.sort(key=lambda s: (s["_ts"], -s["_i"]), reverse=True)

    if not status and not scans:
        raise TrackingError("no_info", f"Blue Dart has AWB {awb} but no tracking updates are available yet. Please check again later.", 404)

    current_stage = _classify(status, status_type) if status else (scans[0]["stage"] if scans else "")
    if scans and current_stage == "in_transit" and scans[0]["stage"] != "in_transit":
        current_stage = scans[0]["stage"]

    # Timeline: a stage is marked "done" only when Blue Dart reported it (current status or a scan).
    reached: dict[str, dict[str, str]] = {}
    for s in reversed(scans):  # oldest first, so each stage keeps its first scan
        reached.setdefault(s["stage"], {"when": s["when"], "location": s["location"], "description": s["description"]})
    if current_stage and current_stage not in reached:
        reached[current_stage] = {"when": _pretty(_s(shipment, "StatusDate"), _s(shipment, "StatusTime")), "location": "", "description": status}
    normal_reached = [st for st in STAGES if st in reached]
    furthest = max((STAGES.index(st) for st in normal_reached), default=-1)
    timeline = []
    for idx, st in enumerate(STAGES):
        info = reached.get(st)
        timeline.append({
            "key": st,
            "label": STAGE_LABELS[st],
            "state": "done" if info else ("not_reported" if idx < furthest else "pending"),
            "when": (info or {}).get("when", ""),
            "location": (info or {}).get("location", ""),
            "current": st == current_stage,
        })
    exceptions = [
        {"key": st, "label": STAGE_LABELS[st], "when": reached[st]["when"], "location": reached[st]["location"], "description": reached[st]["description"], "current": st == current_stage}
        for st in ("attempted", "on_hold", "exception", "returned") if st in reached
    ]

    delivered = current_stage == "delivered"
    dl_scan = next((s for s in scans if s["stage"] == "delivered"), None)
    received_by = _s(shipment, "ReceivedBy") or next((str(v) for v in _find(shipment, "ReceivedBy") if isinstance(v, str) and v.strip()), "")
    remarks = [x for x in (
        _s(shipment, "Instructions", "Remarks", "DeliveryRemarks"),
        f"Received by: {received_by}" if received_by else "",
        scans[0]["comments"] if scans and scans[0]["comments"] else "",
    ) if x]

    def strip_private(s: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in s.items() if not k.startswith("_")}

    return {
        "ok": True,
        "awb": _s(shipment, "WaybillNo") or awb,
        "status": status or (scans[0]["description"] if scans else ""),
        "status_code": status_type,
        "stage": current_stage,
        "stage_label": STAGE_LABELS.get(current_stage, ""),
        "is_exception": current_stage in EXCEPTIONS,
        "status_updated": _pretty(_s(shipment, "StatusDate"), _s(shipment, "StatusTime")),
        "service": _s(shipment, "Service", "ProductType", "Prodcode"),
        "reference": _s(shipment, "RefNo"),
        "booking_date": _pretty(_s(shipment, "BookingDate", "BookedOn", "ManifestDate")),
        "pickup_date": _pretty(_s(shipment, "PickUpDate", "PickupDate"), _s(shipment, "PickUpTime", "PickupTime")),
        "origin": _s(shipment, "Origin"),
        "destination": _s(shipment, "Destination"),
        "current_location": scans[0]["location"] if scans else "",
        "expected_delivery": _pretty(_s(shipment, "DynamicExpectedDeliveryDate", "ExpectedDeliveryDate", "ExpectedDelivery")),
        "actual_delivery": (_pretty(_s(shipment, "StatusDate"), _s(shipment, "StatusTime")) or (dl_scan or {}).get("when", "")) if delivered else "",
        "received_by": received_by,
        "remarks": remarks,
        "weight": _s(shipment, "Weight"),
        "scans": [strip_private(s) for s in scans],
        "timeline": timeline,
        "exceptions": exceptions,
        "source": "Blue Dart Tracking API",
        "fetched_at": datetime.now().strftime("%d %b %Y, %I:%M %p"),
    }


async def track_awb(awb: str) -> dict[str, Any]:
    cfg = _config()
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        body = await _fetch(awb, client, cfg)
    return parse_tracking(awb, body)


# ---------------------------------------------------------------------------
# Rate limiting (per visitor IP, per server instance)
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    # Vercel sets x-vercel-forwarded-for / x-real-ip itself, so prefer them over the client-supplied chain.
    for h in ("x-vercel-forwarded-for", "x-real-ip", "x-forwarded-for"):
        v = (request.headers.get(h) or "").split(",")[0].strip()
        if v:
            return v
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> int:
    limit, window = RATE_LIMIT
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return int(window - (now - q[0])) + 1
    q.append(now)
    if len(_hits) > 5000:  # keep memory bounded
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > window][:2500]:
            _hits.pop(k, None)
    return 0


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# DTDC AWB tracking (official DTDC tracking API, server-side only)
#   POST https://blktracksvc.dtdc.com/dtdc-api/rest/JSONCnTrk/getTrackDetails
#   headers: x-access-token (tracking token) [+ api-key]   body: {"trkType":"cnno","strcnno":AWB,"addtnlDtl":"Y"}
# Environment variables (Vercel):
#   DTDC_TRACKING_TOKEN   tracking access token from DTDC            (required)
#   DTDC_API_KEY          DTDC API key, sent as the api-key header    (optional)
#   DTDC_TRACK_USERNAME / DTDC_TRACK_PASSWORD  optional: lets the server fetch a new token if DTDC rejects the saved one
# ---------------------------------------------------------------------------
DTDC_TRACK_URL = "https://blktracksvc.dtdc.com/dtdc-api/rest/JSONCnTrk/getTrackDetails"
DTDC_AUTH_URL = "https://blktracksvc.dtdc.com/dtdc-api/api/dtdc/authenticate"
DTDC_AWB_RE = re.compile(r"^[A-Za-z0-9]{8,15}$")
_dtdc_token: dict[str, str] = {"value": ""}
_dtdc_log = logging.getLogger("dtdc.tracking")
if not _dtdc_log.handlers:  # make DTDC diagnostic lines visible in Vercel's logs
    _dh = logging.StreamHandler()
    _dh.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    _dtdc_log.addHandler(_dh)
    _dtdc_log.setLevel(logging.INFO)
    _dtdc_log.propagate = False


def _dtdc_config() -> dict[str, str]:
    cfg = {
        "token": _env("DTDC_TRACKING_TOKEN", "DTDC_ACCESS_TOKEN", "DTDC_X_ACCESS_TOKEN"),
        "api_key": _env("DTDC_API_KEY"),
        "username": _env("DTDC_TRACK_USERNAME"),
        "password": _env("DTDC_TRACK_PASSWORD"),
    }
    if not cfg["token"] and not (cfg["username"] and cfg["password"]):
        raise TrackingError("config", "DTDC tracking is not set up yet. Missing server setting: DTDC_TRACKING_TOKEN.", 503)
    return cfg


def _dtdc_redact(text: str, cfg: dict[str, str]) -> str:
    for v in (cfg.get("token"), cfg.get("api_key"), cfg.get("password"), _dtdc_token.get("value")):
        if v:
            text = text.replace(v, "[redacted]")
    return re.sub(r"\s+", " ", text or "").strip()[:500]


async def _dtdc_new_token(client: httpx.AsyncClient, cfg: dict[str, str]) -> str:
    try:
        r = await client.get(DTDC_AUTH_URL, params={"username": cfg["username"], "password": cfg["password"]}, timeout=TIMEOUT)
    except httpx.TimeoutException:
        raise TrackingError("timeout", "DTDC took too long to respond. Please try again.", 504)
    except httpx.HTTPError as exc:
        _dtdc_log.warning("DTDC token request failed: %s", exc.__class__.__name__)
        raise TrackingError("unavailable", "DTDC's tracking service could not be reached. Please try again shortly.", 503)
    tok = (r.text or "").strip().strip('"')
    if r.status_code != 200 or not tok or " " in tok or tok.startswith(("{", "<")):
        _dtdc_log.warning("DTDC token request HTTP %s", r.status_code)
        raise TrackingError("auth", "DTDC rejected the tracking login. Please check DTDC_TRACK_USERNAME and DTDC_TRACK_PASSWORD.", 502)
    _dtdc_token["value"] = tok
    return tok


async def _dtdc_fetch(awb: str, client: httpx.AsyncClient, cfg: dict[str, str]) -> Any:
    token = _dtdc_token["value"] or cfg["token"]
    if not token:
        token = await _dtdc_new_token(client, cfg)
    body = json.dumps({"trkType": "cnno", "strcnno": awb, "addtnlDtl": "Y"})
    for attempt in (1, 2):
        headers = {"Content-Type": "application/json", "Accept": "application/json", "x-access-token": token}
        if cfg["api_key"]:
            headers["api-key"] = cfg["api_key"]
        started = time.perf_counter()
        try:
            r = await client.post(DTDC_TRACK_URL, content=body, headers=headers, timeout=TIMEOUT)
        except httpx.TimeoutException:
            raise TrackingError("timeout", "DTDC took too long to respond. Please try again.", 504)
        except httpx.HTTPError as exc:
            _dtdc_log.warning("DTDC tracking request failed: %s", exc.__class__.__name__)
            raise TrackingError("unavailable", "DTDC's tracking service could not be reached. Please try again shortly.", 503)
        _dtdc_log.log(logging.INFO if r.status_code == 200 else logging.WARNING,
                      "DTDC track POST %s -> HTTP %s (%s) in %.0f ms | body: %s", DTDC_TRACK_URL, r.status_code,
                      r.headers.get("content-type", ""), (time.perf_counter() - started) * 1000, _dtdc_redact(r.text, cfg))
        auth_fail = r.status_code in (401, 403) or re.search(r"invalid token|token (is )?(invalid|expired)|unauthori[sz]ed|access denied", r.text or "", re.I)
        if auth_fail:
            if attempt == 1 and cfg["username"] and cfg["password"]:
                token = await _dtdc_new_token(client, cfg)
                continue
            raise TrackingError("auth", "DTDC rejected the tracking token. Please check DTDC_TRACKING_TOKEN in the server settings.", 502)
        if r.status_code >= 500:
            raise TrackingError("unavailable", f"DTDC's tracking service is unavailable right now (HTTP {r.status_code}).", 503)
        if len(r.content) > MAX_BODY:
            raise TrackingError("unavailable", "DTDC returned an unexpectedly large response.", 502)
        try:
            return r.json()
        except ValueError:
            if r.status_code != 200:
                raise TrackingError("unavailable", f"DTDC could not process the request (HTTP {r.status_code}).", 502)
            raise TrackingError("unavailable", "DTDC returned a response that could not be read.", 502)
    raise TrackingError("auth", "DTDC rejected the tracking token.", 502)


def _dtdc_date(value: str) -> str:
    """DTDC sends dates as DDMMYYYY; turn them into DD-MM-YYYY for the shared date helpers."""
    v = (value or "").strip()
    return f"{v[:2]}-{v[2:4]}-{v[4:]}" if re.fullmatch(r"\d{8}", v) else v


def _dtdc_stage(text: str, code: str) -> str:
    c = (code or "").upper()
    if c in ("OFD", "OUTDLV"):  # DTDC's out-for-delivery codes
        return "out_for_delivery"
    return _classify(text)


def build_tracking_result(awb: str, *, status: str, status_code: str, status_when: str, scans: list[dict[str, Any]], fields: dict[str, str], received_by: str = "", remarks: list[str] | None = None, source: str) -> dict[str, Any]:
    """Shared result shape and timeline for couriers other than Blue Dart (built only from reported scans)."""
    if scans and all(s.get("_ts") for s in scans):
        scans.sort(key=lambda s: (s["_ts"], -s["_i"]), reverse=True)
    current = _classify(status) if status else (scans[0]["stage"] if scans else "")
    if scans and current == "in_transit" and scans[0]["stage"] != "in_transit":
        current = scans[0]["stage"]
    reached: dict[str, dict[str, str]] = {}
    for s in reversed(scans):
        reached.setdefault(s["stage"], {"when": s["when"], "location": s["location"], "description": s["description"]})
    if current and current not in reached:
        reached[current] = {"when": status_when, "location": "", "description": status}
    furthest = max((STAGES.index(st) for st in STAGES if st in reached), default=-1)
    timeline = [{
        "key": st, "label": STAGE_LABELS[st],
        "state": "done" if st in reached else ("not_reported" if i < furthest else "pending"),
        "when": reached.get(st, {}).get("when", ""), "location": reached.get(st, {}).get("location", ""),
        "current": st == current,
    } for i, st in enumerate(STAGES)]
    exceptions = [{"key": st, "label": STAGE_LABELS[st], "current": st == current, **reached[st]} for st in ("attempted", "on_hold", "exception", "returned") if st in reached]
    delivered = current == "delivered"
    dl = next((s for s in scans if s["stage"] == "delivered"), None)
    return {
        "ok": True, "awb": fields.get("awb") or awb,
        "status": status or (scans[0]["description"] if scans else ""), "status_code": status_code,
        "stage": current, "stage_label": STAGE_LABELS.get(current, ""), "is_exception": current in EXCEPTIONS,
        "status_updated": status_when, "service": fields.get("service", ""), "reference": fields.get("reference", ""),
        "booking_date": fields.get("booking_date", ""), "pickup_date": fields.get("pickup_date", ""),
        "origin": fields.get("origin", ""), "destination": fields.get("destination", ""),
        "current_location": scans[0]["location"] if scans else "",
        "expected_delivery": fields.get("expected_delivery", ""),
        "actual_delivery": (status_when or (dl or {}).get("when", "")) if delivered else "",
        "received_by": received_by, "remarks": [r for r in ([f"Received by: {received_by}"] if received_by else []) + (remarks or []) if r], "weight": fields.get("weight", ""),
        "scans": [{k: v for k, v in s.items() if not k.startswith("_")} for s in scans],
        "timeline": timeline, "exceptions": exceptions, "source": source,
        "fetched_at": datetime.now().strftime("%d %b %Y, %I:%M %p"),
    }


def parse_dtdc(awb: str, data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TrackingError("unavailable", "DTDC returned a reply that could not be understood.", 502)
    headers = [h for h in _find(data, "trackHeader") if isinstance(h, dict)]
    header = headers[0] if headers else {}
    details = [d for d in _find(data, "trackDetails") if isinstance(d, dict)]
    errors = " ".join(str(e if not isinstance(e, dict) else json.dumps(e)) for e in _find(data, "errorDetails") + _find(data, "errorMessage") if e)
    flag = str(_s(data, "statusFlag", "status")).lower()
    shipment_no = _s(header, "strShipmentNo", "strCNNo")
    if not header and not details:
        if re.search(r"token|unauthori|access", errors, re.I):
            raise TrackingError("auth", "DTDC rejected the tracking token. Please check DTDC_TRACKING_TOKEN in the server settings.", 502)
        if not errors or _not_found_text(errors) or re.search(r"invalid|no data|not found|false|failed", errors + " " + flag, re.I):
            raise TrackingError("not_found", f"No DTDC shipment was found for consignment {awb}. Please check the number and try again.", 404)
        raise TrackingError("unavailable", "DTDC returned a reply that could not be understood.", 502)

    scans = []
    for i, d in enumerate(details):
        desc = _s(d, "strAction", "strActionDesc") or "Scan recorded"
        remark = _s(d, "sTrRemarks", "strRemarks")
        date, clock = _dtdc_date(_s(d, "strActionDate", "strDate")), _s(d, "strActionTime", "strTime")
        loc = _s(d, "strOrigin", "strLocation", "strDestination")
        scans.append({
            "description": desc, "date": date, "time": clock, "when": _pretty(date, clock), "location": loc,
            "code": _s(d, "strCode"), "type": "", "comments": remark if remark and remark.upper() != desc.upper() else "",
            "stage": _dtdc_stage(f"{desc} {remark}", _s(d, "strCode")), "_ts": _when(date, clock), "_i": i,
        })
    status = _s(header, "strStatus")
    if not status and not scans:
        raise TrackingError("no_info", f"DTDC has consignment {awb} but no tracking updates are available yet. Please check again later.", 404)
    status_when = _pretty(_dtdc_date(_s(header, "strStatusTransOn")), _s(header, "strStatusTransTime"))
    attempts = _s(header, "strNoOfAttempts")
    weight = _s(header, "strWeight")
    unit = _s(header, "strWeightUnit")
    return build_tracking_result(
        awb,
        status=status, status_code=_s(header, "strStatusRelCode", "strStatusCode"), status_when=status_when, scans=scans,
        fields={
            "awb": shipment_no,
            "service": _s(header, "strCNProduct", "strMode"),
            "reference": "" if _s(header, "strRefNo").upper() in ("", "N/A", "NA") else _s(header, "strRefNo"),
            "booking_date": _pretty(_dtdc_date(_s(header, "strBookedDate", "strBookedOn")), _s(header, "strBookedTime")),
            "origin": _s(header, "strOrigin"), "destination": _s(header, "strDestination"),
            "expected_delivery": _pretty(_dtdc_date(_s(header, "strExpectedDeliveryDate", "strEDD"))),
            "weight": weight if (not unit or unit.lower() == "kg") else f"{weight} {unit}",
        },
        received_by=_s(header, "strRcvdBy", "strReceivedBy"),
        remarks=[_s(header, "strRemarks"), f"Delivery attempts: {attempts}" if attempts not in ("", "0") else "", _s(header, "strStatusRelName")],
        source="DTDC Tracking API",
    )


async def track_dtdc(awb: str) -> dict[str, Any]:
    cfg = _dtdc_config()
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        data = await _dtdc_fetch(awb, client, cfg)
    return parse_dtdc(awb, data)


BULK_BATCH = 10                 # AWBs per request (the page sends large lists in batches)
BULK_RATE_LIMIT = (20, 60.0)    # bulk requests per minute per visitor (20 x 10 = 200 AWBs/min)
BULK_CONCURRENCY = 4            # parallel courier calls per request
_bulk_hits: dict[str, deque] = defaultdict(deque)


def _bulk_rate_limited(ip: str) -> int:
    limit, window = BULK_RATE_LIMIT
    now = time.time()
    q = _bulk_hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return int(window - (now - q[0])) + 1
    q.append(now)
    if len(_bulk_hits) > 5000:
        for k in [k for k, v in _bulk_hits.items() if not v or now - v[-1] > window][:2500]:
            _bulk_hits.pop(k, None)
    return 0


def _clean_awb(courier: str, raw: Any) -> tuple[str, str]:
    """Returns (clean AWB, error message or "")."""
    awb = re.sub(r"[\s-]", "", str(raw or ""))
    if re.fullmatch(r"\d+\.0", awb):  # numbers read from Excel
        awb = awb[:-2]
    if courier == "dtdc":
        awb = awb.upper()
        return awb, "" if DTDC_AWB_RE.fullmatch(awb) else "Not a valid DTDC consignment number (8 to 15 letters or digits)."
    return awb, "" if AWB_RE.fullmatch(awb) else "Not a valid Blue Dart AWB number (digits only, usually 11)."


async def _track_one(courier: str, awb: str, sem: asyncio.Semaphore) -> dict[str, Any]:
    async with sem:
        try:
            result = await (track_dtdc(awb) if courier == "dtdc" else track_awb(awb))
        except TrackingError as exc:
            result = {"ok": False, "awb": awb, "error_type": exc.kind, "message": exc.message}
        except Exception as exc:  # never leak internals or credentials
            log.exception("Unexpected bulk tracking failure: %s", exc.__class__.__name__)
            result = {"ok": False, "awb": awb, "error_type": "unavailable", "message": "Something went wrong while tracking. Please try again."}
    result["courier"] = courier
    return result


def register_tracking(app: Any, page_template: str = "", brand_mark: str = "/rdp-logo", logos: dict[str, str] | None = None) -> None:
    """Adds /track and /api/bluedart/track to the app. Reuses the site's own styles."""
    style = ""
    m = re.search(r"<style>(.*?)</style>", page_template or "", re.S)
    if m:
        style = m.group(1)
    sprite = ""
    m = re.search(r'(<svg width="0" height="0" style="position:absolute" aria-hidden="true">.*?</svg>)', page_template or "", re.S)
    if m:
        sprite = m.group(1)
    page = TRACK_PAGE.replace("/*__SITE_CSS__*/", style).replace("<!--__SPRITE__-->", sprite).replace("__MARK__", brand_mark)
    for key in ("bluedart", "dtdc"):
        page = page.replace(f"__TRK_{key.upper()}__", (logos or {}).get(key, ""))

    @app.get("/track", response_class=HTMLResponse)
    async def track_page():
        return HTMLResponse(page)

    @app.get("/api/bluedart/track")
    async def track_api(request: Request, awb: str = ""):
        clean = re.sub(r"[\s-]", "", awb or "")
        if not clean:
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Please enter your Blue Dart AWB number."}, status_code=400)
        if not AWB_RE.fullmatch(clean):
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Please enter a valid AWB number using digits only. Blue Dart AWB numbers are usually 11 digits."}, status_code=400)
        wait = _rate_limited(_client_ip(request))
        if wait:
            return JSONResponse({"ok": False, "error_type": "rate_limited", "message": f"Too many tracking requests. Please wait {wait} seconds and try again."}, status_code=429, headers={"Retry-After": str(wait)})
        try:
            result = await track_awb(clean)
        except TrackingError as exc:
            return JSONResponse({"ok": False, "awb": clean, "error_type": exc.kind, "message": exc.message}, status_code=exc.http_status)
        except Exception as exc:  # never leak internals or credentials
            log.exception("Unexpected tracking failure: %s", exc.__class__.__name__)
            return JSONResponse({"ok": False, "awb": clean, "error_type": "unavailable", "message": "Something went wrong while tracking. Please try again."}, status_code=500)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/track/bulk")
    async def bulk_track_api(request: Request):
        """Tracks up to BULK_BATCH AWBs of one courier. Body: {"courier": "bluedart"|"dtdc", "awbs": [...]}"""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Send a JSON body with courier and awbs."}, status_code=400)
        courier = str((body or {}).get("courier") or "").lower().replace(" ", "")
        if courier not in ("bluedart", "dtdc"):
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Courier must be bluedart or dtdc."}, status_code=400)
        awbs = (body or {}).get("awbs")
        if not isinstance(awbs, list) or not awbs:
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Please enter at least one AWB number."}, status_code=400)
        if len(awbs) > BULK_BATCH:
            return JSONResponse({"ok": False, "error_type": "validation", "message": f"Send at most {BULK_BATCH} AWB numbers per request."}, status_code=400)
        wait = _bulk_rate_limited(_client_ip(request))
        if wait:
            return JSONResponse({"ok": False, "error_type": "rate_limited", "message": f"Too many tracking requests. Please wait {wait} seconds and try again."}, status_code=429, headers={"Retry-After": str(wait)})
        sem = asyncio.Semaphore(BULK_CONCURRENCY)
        jobs: list[Any] = []
        for raw in awbs:
            awb, err = _clean_awb(courier, raw)
            if err:
                async def invalid(a: str = awb or str(raw), m: str = err) -> dict[str, Any]:
                    return {"ok": False, "awb": a, "error_type": "validation", "message": m, "courier": courier}
                jobs.append(invalid())
            else:
                jobs.append(_track_one(courier, awb, sem))
        results = await asyncio.gather(*jobs)
        return JSONResponse({"ok": True, "courier": courier, "results": results}, headers={"Cache-Control": "no-store"})

    @app.get("/api/dtdc/track")
    async def dtdc_track_api(request: Request, awb: str = ""):
        clean = re.sub(r"[\s-]", "", awb or "").upper()
        if not clean:
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Please enter your DTDC consignment / AWB number."}, status_code=400)
        if not DTDC_AWB_RE.fullmatch(clean):
            return JSONResponse({"ok": False, "error_type": "validation", "message": "Please enter a valid DTDC consignment number (8 to 15 letters or digits)."}, status_code=400)
        wait = _rate_limited(_client_ip(request))
        if wait:
            return JSONResponse({"ok": False, "error_type": "rate_limited", "message": f"Too many tracking requests. Please wait {wait} seconds and try again."}, status_code=429, headers={"Retry-After": str(wait)})
        try:
            result = await track_dtdc(clean)
        except TrackingError as exc:
            return JSONResponse({"ok": False, "awb": clean, "error_type": exc.kind, "message": exc.message}, status_code=exc.http_status)
        except Exception as exc:  # never leak internals or credentials
            log.exception("Unexpected DTDC tracking failure: %s", exc.__class__.__name__)
            return JSONResponse({"ok": False, "awb": clean, "error_type": "unavailable", "message": "Something went wrong while tracking. Please try again."}, status_code=500)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# "Track Your Shipment" page. Uses the PIN checker's own stylesheet and icons.
# ---------------------------------------------------------------------------
TRACK_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Track Your Shipment · Ramadevi Food Products</title>
<link rel="icon" href="__MARK__" />
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<script defer src="https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js"></script>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400..800&display=swap" rel="stylesheet" />
<style>
/*__SITE_CSS__*/
  /* ---------- Track Your Shipment ---------- */
  a.tab { color:rgba(255,255,255,.75); text-decoration:none; } a.tab.on { color:#fff; }
  .trk { display:grid; grid-template-columns:23.5rem minmax(0,1fr); gap:1rem; align-items:start; }
  @media (min-width:1024px) and (min-height:600px) { main > .trk { flex:1 1 auto; align-items:stretch; } .trk-out:has(> .trk-empty) { grid-template-rows:1fr; } .trk-out { align-content:start; } .trk-out:has(> .trk-empty) { align-content:stretch; } }
  .trk-empty { justify-content:center; background:radial-gradient(90% 60% at 50% 0%,#fcf6f7 0,#fff 70%); }
  .feats { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:.9rem; width:min(100%,46rem); margin-top:1.6rem; }
  .feats div { display:flex; flex-direction:column; align-items:center; gap:.3rem; padding:1.1rem .9rem; border:1px solid #f1e8ea; border-radius:1rem; background:#fff; box-shadow:0 12px 26px -22px rgba(80,40,55,.4); }
  .feats i { display:grid; place-items:center; width:2.6rem; height:2.6rem; border-radius:50%; background:#f6e9ed; color:#8a3350; font-size:1.15rem; margin-bottom:.3rem; }
  .feats b { font-size:.95rem !important; } .feats span { font-size:.8rem; color:var(--slate); }
  @media (max-width:640px) { .feats { grid-template-columns:1fr; } }
  .carrier button { transition:background .2s,color .2s,box-shadow .2s; }
  /* v7 stacked tracking layout */
  .trk.trk-stack { grid-template-columns:minmax(0,1fr); grid-template-rows:auto auto 1fr; gap:1rem; }
  .trk-pick { overflow:hidden; } .trk-title { font-size:1.28rem; font-weight:600; letter-spacing:-.02em; color:var(--wine); }
  .trk-pick .carrier { display:grid; grid-template-columns:1fr 1fr; gap:1rem; margin:0; padding:1.1rem 1.2rem 1.2rem; background:none; border-radius:0; }
  .trk-pick .carrier button { position:relative; height:auto; min-height:8.2rem; display:flex; flex-direction:column; align-items:center; justify-content:center; gap:.35rem; padding:1rem; border:1px solid #efe6e8; border-radius:1.1rem; background:#fff; color:var(--wine); font-weight:500; box-shadow:none; transition:transform .25s cubic-bezier(.2,.8,.2,1),box-shadow .25s,border-color .25s,background .25s; }
  .trk-pick .carrier button:hover { transform:translateY(-3px); box-shadow:0 20px 34px -22px rgba(80,40,55,.35); border-color:#e0c9cf; }
  .trk-pick .carrier button[aria-checked=true] { border-color:#cfe6d8; background:radial-gradient(120% 70% at 50% 0%,#f2faf5 0%,#fff 62%); box-shadow:0 0 0 3px rgba(79,157,114,.08); }
  .trk-pick .carrier .logo { height:2.6rem; width:60%; max-width:12rem; object-fit:contain; transition:filter .3s,opacity .3s; }
  .trk-pick .carrier button[aria-checked=false] .logo { filter:grayscale(1); opacity:.45; }
  .trk-pick .carrier b { font-size:1.05rem; font-weight:600; margin-top:.35rem; } .trk-pick .carrier button > span:not(.tick) { font-size:.8rem; color:var(--slate); }
  .trk-pick .carrier .tick { position:absolute; top:.85rem; right:.85rem; width:1.5rem; height:1.5rem; border-radius:50%; display:grid; place-items:center; background:#4f9d72; color:#fff; font-size:1.4rem; box-shadow:0 4px 10px -3px rgba(79,157,114,.6); } .trk-pick .carrier .tick .i { font-size:.62em; stroke-width:3.2; }
  .trk-pick .carrier button[aria-checked=false] .tick { display:none; }
  .trk-form { display:block; padding:1.15rem 1.3rem; }
  .trk-form form { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:.8rem; }
  .trk-form .field { height:3.1rem; margin:0; } .trk-form .go { margin:0; width:auto; height:3.1rem; padding:0 1.6rem; white-space:nowrap; }
  .trk-form .err { margin-top:.6rem; }
  .trk-tools { display:grid; grid-template-columns:1fr 1fr; gap:.7rem; margin-top:.8rem; }
  .trk-tools .upl, .trk-tools .sample-btn { margin:0; height:2.8rem; padding:0 1rem; } .trk-tools .upl-state { grid-column:1/-1; margin:0; text-align:left; }
  .trk-form .trk-note { margin-top:.8rem; padding:.6rem .8rem; font-size:.82rem; }
  .trk-out:has(> .trk-empty) .trk-empty { min-height:18rem; padding:2rem 1.5rem; }
  @media (max-width:640px) { .trk-pick .carrier { gap:.6rem; padding:.9rem; } .trk-pick .carrier button { min-height:6.8rem; } .trk-pick .carrier button > span:not(.tick) { display:none; } .trk-form form, .trk-tools { grid-template-columns:1fr; } .trk-form .go { width:100%; justify-content:center; } }
  .trk-form { padding-bottom:0; overflow:hidden; } .trk-sky { display:block; width:calc(100% + 2.8rem); height:5.6rem; margin:auto -1.4rem 0; margin-top:max(1.2rem, auto); opacity:.5; flex:none; }
  @media (max-width:1023px) { .trk-sky { margin-top:1.2rem; height:3.5rem; } }
  .trk-form { padding:1.5rem 1.4rem 1.4rem; display:flex; flex-direction:column; }
  .trk-form .field { height:3.3rem; margin-top:1.2rem; padding:0 .7rem 0 1rem; } .trk-form .field > .i { font-size:1.2rem; width:.9rem; margin-right:.75rem; color:#a65a74; }
  .trk-form input { font-size:1.12rem; letter-spacing:.04em; }
  .trk-form .go { height:3.2rem; font-size:1.02rem; gap:.7rem; margin-top:1rem; } .trk-form .go .i { font-size:1.2rem; }
  .trk-form .go:disabled { opacity:.6; cursor:progress; transform:none; }
  .trk-note { margin-top:1.2rem; padding:.8rem .9rem; border-radius:.8rem; background:#faf6f7; font-size:.86rem; color:var(--slate); line-height:1.45; display:flex; gap:.6rem; } .trk-note .i { font-size:1rem; margin-top:.1rem; color:#a497a0; }
  .carrier { display:grid; grid-template-columns:1fr 1fr; gap:.3rem; margin-top:1.2rem; padding:.3rem; border-radius:.8rem; background:#f7f0f2; }
  .carrier button { height:2.3rem; border-radius:.6rem; font-size:.92rem; font-weight:500; color:var(--slate); }
  .carrier button[aria-checked=true] { background:#fff; color:var(--wine); font-weight:600; box-shadow:0 1px 4px rgba(80,40,55,.1); }
  .trk-out { display:grid; gap:1rem; min-width:0; }
  .trk-empty { padding:3rem 2rem; text-align:center; color:var(--slate); display:flex; flex-direction:column; align-items:center; gap:.7rem; font-size:.95rem; }
  .trk-empty svg.big { width:7rem; height:auto; opacity:.85; } .trk-empty b { font-size:1.12rem; color:var(--wine); font-weight:600; }
  .sum { padding:1.2rem 1.3rem; display:flex; flex-wrap:wrap; align-items:center; gap:1rem 1.4rem; }
  .sum .medal { width:3rem; height:3rem; font-size:1.4rem; color:#fff; } .sum.ok .medal { background:#4f9d72; } .sum.go-on .medal { background:#8a3350; } .sum.alert .medal { background:#c28a2c; } .sum.bad .medal { background:#b0566a; }
  .sum h2 { font-size:1.3rem; font-weight:600; letter-spacing:-.015em; } .sum p { font-size:.9rem; color:var(--slate); margin-top:.15rem; }
  .sum .awb { margin-left:auto; text-align:right; font-size:.85rem; color:var(--slate); } .sum .awb b { display:block; font-size:1.15rem; color:var(--wine); letter-spacing:.03em; }
  .sum.ok { background:#f1f9f4; border-color:#cfe8d8; } .sum.alert { background:#fffaf2; border-color:#f1e0c2; } .sum.bad { background:#fdf6f7; border-color:#f1d9de; }
  .tl { padding:1.4rem 1.3rem 1.2rem; } .tl h3, .facts h3, .hist h3 { font-size:1rem; font-weight:600; margin-bottom:1rem; display:flex; align-items:center; gap:.5rem; }
  .steps { list-style:none; margin:0; padding:0; display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); position:relative; }
  .steps li { position:relative; text-align:center; padding:0 .3rem; font-size:.84rem; color:var(--slate); }
  .steps li::before { content:''; position:absolute; top:1rem; left:-50%; width:100%; height:3px; background:#efe3e6; z-index:0; } .steps li:first-child::before { display:none; }
  .steps li.st-done::before, .steps li.st-not_reported::before { background:#4f9d72; }
  .dot { position:relative; z-index:1; width:2.1rem; height:2.1rem; margin:0 auto .55rem; border-radius:50%; display:grid; place-items:center; background:#fff; border:2px solid #e6d8dc; color:#c9b6bc; font-size:1rem; }
  .dot .i { stroke-width:2.6; }
  .st-done .dot { background:#4f9d72; border-color:#4f9d72; color:#fff; } .st-not_reported .dot { background:#e5f3ea; border-color:#9fd0b2; color:#4f9d72; }
  .cur .dot { box-shadow:0 0 0 .3rem rgba(79,157,114,.18); } .cur.st-pending .dot { border-color:#8a3350; color:#8a3350; box-shadow:0 0 0 .3rem rgba(138,51,80,.12); }
  .steps b { display:block; font-size:.88rem; font-weight:600; color:var(--wine); line-height:1.25; } .steps .st-pending b { color:#a99aa1; font-weight:500; }
  .steps small { display:block; margin-top:.2rem; font-size:.78rem; line-height:1.3; } .steps .st-not_reported small { font-style:italic; color:#a497a0; }
  .exc { margin-top:1.1rem; display:grid; gap:.5rem; } .exc div { display:flex; gap:.7rem; align-items:flex-start; padding:.7rem .9rem; border-radius:.8rem; background:#fdf3e3; color:#8a5d1a; font-size:.88rem; } .exc div.ret, .exc div.exception { background:#fbeef0; color:#a3475b; } .exc .i { font-size:1.1rem; margin-top:.1rem; } .exc b { display:block; font-weight:600; }
  .facts { padding:1.3rem; } .facts dl { margin:0; display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:.8rem; } .facts dl div { padding:.75rem .9rem; border-radius:.8rem; background:#fcfafa; border:1px solid #f3ecee; min-width:0; } .facts dt { font-size:.78rem; color:var(--slate); } .facts dd { margin:.2rem 0 0; font-size:.95rem; font-weight:600; overflow-wrap:anywhere; }
  .remarks { margin-top:.9rem; padding:.75rem .9rem; border-radius:.8rem; background:#faf6f7; font-size:.88rem; color:var(--slate); } .remarks b { color:var(--wine); font-weight:600; margin-right:.3rem; }
  .hist { padding:1.3rem; } .hist table { width:100%; border-collapse:collapse; font-size:.9rem; } .hist th { text-align:left; font-size:.8rem; font-weight:500; color:var(--slate); padding:.6rem .7rem; background:#fcf8f8; } .hist td { padding:.75rem .7rem; border-top:1px solid #f5eeef; vertical-align:top; } .hist td:first-child { white-space:nowrap; color:var(--slate); } .hist td b { font-weight:600; } .hist td small { display:block; color:var(--slate); font-size:.8rem; margin-top:.15rem; }
  .tag { display:inline-block; margin-left:.35rem; font-size:.72rem; padding:.1rem .45rem; border-radius:1rem; background:#f3ecee; color:var(--slate); vertical-align:middle; } .tag.delivered { background:#e3f3e9; color:#3b7d58; } .tag.attempted, .tag.on_hold { background:#fcf1dc; color:#9a6a1f; } .tag.returned, .tag.exception { background:#fbeaed; color:#b0566a; }
  .hist .tbl { overflow-x:auto; border-radius:.8rem; border:1px solid #f3ecee; }
  .upl { margin-top:.8rem; display:flex; align-items:center; justify-content:center; gap:.55rem; padding:.85rem; border:1.5px dashed #e0cdd2; border-radius:.8rem; background:#fdfbfb; font-size:.9rem; font-weight:500; color:var(--wine); cursor:pointer; text-align:center; } .upl:hover { background:#faf5f6; } .upl .i { font-size:1.1rem; color:#a65a74; } .upl input { position:absolute; opacity:0; width:1px; height:1px; }
  .upl-state { margin-top:.45rem; font-size:.8rem; color:var(--slate); text-align:center; }
  .sample-btn { width:100%; margin-top:.6rem; height:2.8rem; display:flex; align-items:center; justify-content:center; gap:.55rem; border-radius:.75rem; border:1px solid #e3cfd5; background:#fff; color:var(--wine); font-size:.93rem; font-weight:600; } .sample-btn:hover { background:#faf4f5; border-color:#cfaab5; } .sample-btn .i { font-size:1.1rem; color:#a65a74; }
  #trk-dialog { width:min(1280px, calc(100vw - 2.5rem)); max-height:calc(100vh - 2rem); padding:0; border:0; border-radius:1.1rem; background:#fbf9f8; color:var(--wine); box-shadow:0 2rem 5rem rgba(60,0,25,.3); }
  #trk-dialog::backdrop { background:rgba(74,34,48,.35); backdrop-filter:blur(3px); }
  .dlg-top { position:sticky; top:0; z-index:2; display:flex; align-items:center; justify-content:space-between; gap:1rem; padding:.9rem 1.2rem; background:#fff; border-bottom:1px solid var(--line); } .dlg-top h2 { font-size:1.1rem; font-weight:600; } .dlg-top h2 small { font-weight:400; color:var(--slate); font-size:.85rem; margin-left:.4rem; }
  .dlg-x { width:2.3rem; height:2.3rem; border-radius:50%; display:grid; place-items:center; color:var(--slate); } .dlg-x:hover { background:#f5edef; }
  .dlg-body { display:grid; gap:1rem; padding:1rem 1.2rem 1.3rem; }
  #confirm-dialog { width:min(26rem, calc(100vw - 2rem)); padding:1.5rem; border:0; border-radius:1.1rem; color:var(--wine); box-shadow:0 2rem 5rem rgba(60,0,25,.3); } #confirm-dialog::backdrop { background:rgba(74,34,48,.35); backdrop-filter:blur(3px); }
  #confirm-dialog h2 { font-size:1.15rem; font-weight:600; display:flex; gap:.6rem; align-items:center; } #confirm-dialog h2 .i { color:#c28a2c; font-size:1.3rem; } #confirm-dialog p { margin-top:.6rem; font-size:.93rem; color:var(--slate); line-height:1.5; }
  .cf-acts { display:flex; gap:.6rem; margin-top:1.2rem; } .cf-acts > * { flex:1; height:2.7rem; justify-content:center; } .cf-acts .go { width:auto; font-size:.93rem; }
  .upl-row { display:flex; justify-content:space-between; gap:.5rem; margin-top:.45rem; font-size:.8rem; color:var(--slate); } .upl-row button { color:var(--wine-2); font-weight:500; } .upl-row button:hover { text-decoration:underline; }
  #loader-msg { position:absolute; top:calc(50% + 160px); left:0; right:0; text-align:center; font-size:1rem; font-weight:600; color:var(--wine); }
  .bulk-head { padding:1.1rem 1.3rem; display:flex; flex-wrap:wrap; align-items:center; gap:.8rem 1.2rem; } .bulk-head .medal { width:2.8rem; height:2.8rem; font-size:1.3rem; background:#8a3350; color:#fff; } .bulk-head h2 { font-size:1.2rem; font-weight:600; } .bulk-head p { font-size:.88rem; color:var(--slate); margin-top:.1rem; } .bulk-head .acts { margin-left:auto; display:flex; gap:.5rem; flex-wrap:wrap; }
  .bfil { display:flex; flex-wrap:wrap; gap:.45rem; } .bfil button { height:2.1rem; padding:0 .9rem; border-radius:2rem; border:1px solid #eee3e5; background:#fff; font-size:.86rem; font-weight:500; } .bfil button.on { background:#8a3350; border-color:#8a3350; color:#fff; } .bfil b { font-weight:600; margin-left:.3rem; opacity:.8; }
  .btbl { padding:0; overflow:hidden; } .btbl .tbl { overflow-x:auto; } .btbl table { width:100%; border-collapse:collapse; font-size:.88rem; } .btbl th { text-align:left; font-size:.78rem; font-weight:500; color:var(--slate); padding:.8rem .9rem; background:#fcf8f8; white-space:nowrap; } .btbl td { padding:.8rem .9rem; border-top:1px solid #f5eeef; vertical-align:top; } .btbl td b { font-weight:600; letter-spacing:.02em; } .btbl td small { display:block; color:var(--slate); font-size:.78rem; margin-top:.1rem; }
  .btbl tr.r-delivered td { background:#f6fbf8; } .btbl .msg { color:var(--slate); font-size:.82rem; max-width:22rem; } .chip.move { color:#7c2f4a; background:#f6e8ec; } .chip.nf { color:#75677a; background:#f3ecee; }
  .back { display:inline-flex; align-items:center; gap:.4rem; font-size:.9rem; font-weight:500; color:var(--wine-2); padding:.2rem 0; } .back:hover { text-decoration:underline; } .back .i { transform:rotate(180deg); }
  .err-card { padding:1.6rem 1.5rem; display:flex; gap:1rem; align-items:flex-start; } .err-card .medal { width:2.8rem; height:2.8rem; font-size:1.3rem; } .err-card h2 { font-size:1.15rem; font-weight:600; } .err-card p { margin-top:.3rem; font-size:.93rem; color:var(--slate); line-height:1.5; }
  .err-card.nf .medal { background:#fbeef0; color:#b0566a; } .err-card.api .medal { background:#fcf1dc; color:#9a6a1f; }
  .again { margin-top:.9rem; display:flex; gap:.6rem; flex-wrap:wrap; }
  .meta { font-size:.8rem; color:#a497a0; text-align:right; }
  @media (max-width:1359px) { .trk { grid-template-columns:20.5rem minmax(0,1fr); } .facts dl { grid-template-columns:repeat(2,minmax(0,1fr)); } }
  @media (max-width:1023px) { .trk { grid-template-columns:minmax(0,1fr); } }
  @media (max-width:640px) {
    .steps { grid-template-columns:minmax(0,1fr); gap:0; } .steps li { display:grid; grid-template-columns:2.1rem 1fr; column-gap:.8rem; text-align:left; padding:0 0 1rem; }
    .steps li::before { top:-1rem; left:1rem; width:3px; height:calc(100% - 1rem); transform:translateX(-50%); } .dot { margin:0; grid-row:span 2; } .steps b { align-self:center; }
    .facts dl { grid-template-columns:minmax(0,1fr); } .sum .awb { margin-left:0; text-align:left; } .hist td:first-child { white-space:normal; min-width:6.5rem; }
  }
</style>
</head>
<body>
<!--__SPRITE__-->
<div id="loader" role="status" aria-label="Tracking your shipment" hidden><div class="disc"><span><img id="loader-img" src="/rdp-logo" alt="Ramadevi Foods" /></span></div><p id="loader-msg" aria-live="polite"></p></div>

<header class="top">
  <div class="top-art"></div>
  <div class="top-in">
    <a class="brand" href="/" aria-label="Ramadevi Food Products home" style="color:inherit;text-decoration:none"><img src="__MARK__" alt="" /><b>Ramadevi Food Products</b><i></i><span>Courier Services</span></a>
    <nav class="nav" aria-label="Main navigation">
      <div><a class="tab" href="/pincode"><svg class="i solid pin" style="width:.85rem"><use href="#pin"/></svg>PIN Code Checker</a></div>
      <div><a class="tab on" href="/track" aria-current="page"><svg class="i" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg>Track Shipment</a></div>
    </nav>
    <div class="carriers"><span class="pill trk-pill" style="cursor:default">Tracking: Blue Dart · DTDC</span></div>
  </div>
</header>

<main id="v-track"><div class="trk trk-stack">
  <section class="card trk-pick">
    <div class="band r-head"><span class="medal"><svg class="i" style="font-size:1.35rem;color:#8a3350" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg></span><div><h1 class="trk-title">Track Your Shipment</h1><p id="trk-sub">Enter your Blue Dart AWB number to check your shipment status.</p></div></div>
    <div class="carrier" role="radiogroup" aria-label="Courier">
      <button type="button" role="radio" aria-checked="true" data-carrier="bluedart" onclick="switchCarrier('bluedart')"><span class="tick"><svg class="i"><use href="#check"/></svg></span><img class="logo" src="__TRK_BLUEDART__" alt="" /><b>Blue Dart</b><span>AWB numbers · usually 11 digits</span></button>
      <button type="button" role="radio" aria-checked="false" data-carrier="dtdc" onclick="switchCarrier('dtdc')"><span class="tick"><svg class="i"><use href="#check"/></svg></span><img class="logo" src="__TRK_DTDC__" alt="" /><b>DTDC</b><span>Consignment numbers · letters and digits</span></button>
    </div>
  </section>
  <section class="card trk-form">
    <form id="trk-form" novalidate onsubmit="event.preventDefault(); track();">
      <label class="field"><svg class="i"><use href="#search"/></svg><input id="awb" name="awb" inputmode="numeric" autocomplete="off" maxlength="2000" placeholder="e.g. 76662235090" aria-label="AWB / Waybill number, or several separated by commas" aria-describedby="awb-err" /><button type="button" class="x" aria-label="Clear" onclick="clearAwb()"><svg class="i"><use href="#x"/></svg></button></label>
      <button id="go" type="submit" class="go"><svg class="i"><use href="#search"/></svg><span>Track Shipment</span><svg class="i"><use href="#arrow"/></svg></button>
    </form>
    <div id="awb-err" class="err" role="alert" hidden></div>
    <div class="trk-tools">
      <label class="upl"><svg class="i"><use href="#up"/></svg><span>Upload Excel / CSV</span><input id="awb-file" type="file" accept=".xlsx,.xls,.csv" onchange="uploadFile(event)" /></label>
      <button type="button" class="sample-btn" onclick="downloadTemplate()"><svg class="i"><use href="#dl"/></svg>Download sample Excel file</button>
      <p class="upl-state" id="upl-state">Up to 100 shipments at a time</p>
    </div>
    <p class="trk-note"><svg class="i"><use href="#info"/></svg><span id="trk-hint">Your AWB (waybill) number is on your Blue Dart receipt or in your shipping confirmation. It is usually 11 digits. To track several, separate them with commas.</span></p>
  </section>
  <section class="trk-out" id="out" aria-live="polite">
    <div class="card trk-empty">
      <svg class="big" viewBox="0 0 120 64" fill="none" aria-hidden="true"><use href="#truckart"/></svg>
      <b>Your shipment details will appear here</b>
      <span>Enter one AWB, paste several, or upload a file. Results come live from the courier.</span>
      <div class="feats">
        <div><i><svg class="i" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg></i><b>Live status</b><span>Straight from Blue Dart and DTDC</span></div>
        <div><i><svg class="i"><use href="#check"/></svg></i><b>Step-by-step timeline</b><span>Every scan, location and date</span></div>
        <div><i><svg class="i"><use href="#up"/></svg></i><b>Bulk tracking</b><span>Up to 100 shipments with Excel export</span></div>
      </div>
    </div>
  </section>
</div></main>

<dialog id="trk-dialog" aria-labelledby="dlg-title" onclick="if(event.target===this)this.close()">
  <div class="dlg-top"><h2 id="dlg-title">Shipment details</h2><button type="button" class="dlg-x" aria-label="Close" onclick="$('trk-dialog').close()"><svg class="i"><use href="#x"/></svg></button></div>
  <div class="dlg-body" id="dlg-body"></div>
</dialog>
<dialog id="confirm-dialog" aria-labelledby="cf-title">
  <h2 id="cf-title"><svg class="i"><use href="#warn"/></svg><span>Switch courier?</span></h2>
  <p id="cf-text"></p>
  <div class="cf-acts"><button type="button" class="small-btn" onclick="$('confirm-dialog').close()">Cancel</button><button type="button" class="go" id="cf-ok">Switch and clear</button></div>
</dialog>

<svg class="wave" viewBox="0 0 1586 105" preserveAspectRatio="none" aria-hidden="true">
  <defs><linearGradient id="w1" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#9a5670"/><stop offset="1" stop-color="#85425c"/></linearGradient><linearGradient id="w2" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#85425c"/><stop offset="1" stop-color="#743650"/></linearGradient></defs>
  <path fill="url(#w1)" d="M0 20C260 16 440 78 600 96 690 106 880 108 1000 97 1180 82 1330 22 1586 0V105H0Z"/><path fill="url(#w2)" d="M0 43C110 40 190 70 270 105H0ZM1586 25C1450 36 1350 78 1250 105H1586Z"/>
</svg>

<script>
const $ = id => document.getElementById(id);
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const icon = (n, c="") => `<svg class="i ${c}"><use href="#${n}"/></svg>`;
const MIN_LOADER_MS = 900;
let busy = false, loaderBlob = null, loaderUrl = null;
fetch("/rdp-logo").then(r => r.ok ? r.blob() : null).then(b => loaderBlob = b).catch(() => {});
function loader(on) {
  if (on && loaderBlob) { if (loaderUrl) URL.revokeObjectURL(loaderUrl); loaderUrl = URL.createObjectURL(loaderBlob); $("loader-img").src = loaderUrl; }
  $("loader").hidden = !on;
}
function showErr(msg) { $("awb-err").textContent = msg; $("awb-err").hidden = !msg; $("awb").setAttribute("aria-invalid", msg ? "true" : "false"); }
function clearAwb() { $("awb").value = ""; showErr(""); $("awb").focus(); }
const CARRIERS = {
  bluedart: { name:"Blue Dart", api:"/api/bluedart/track", sub:"Enter your Blue Dart AWB number to check your shipment status.", ph:"e.g. 76662235090, 76662235091", mode:"text",
    hint:"Your AWB (waybill) number is on your Blue Dart receipt or in your shipping confirmation. It is usually 11 digits. To track several, separate them with commas." },
  dtdc: { name:"DTDC", api:"/api/dtdc/track", sub:"Enter your DTDC consignment number to check your shipment status.", ph:"e.g. D12345678, D12345679", mode:"text",
    hint:"Your DTDC consignment (AWB) number is on your DTDC receipt or in your shipping confirmation. It can contain letters and digits. To track several, separate them with commas." },
};
let carrier = "bluedart";
function setCarrier(c, keep) {
  carrier = CARRIERS[c] ? c : "bluedart";
  document.querySelectorAll("[data-carrier]").forEach(b => b.setAttribute("aria-checked", String(b.dataset.carrier === carrier)));
  const k = CARRIERS[carrier];
  $("trk-sub").textContent = k.sub; $("trk-hint").textContent = k.hint; $("awb").placeholder = k.ph; $("awb").inputMode = k.mode;
  if (!keep) { showErr(""); }
}
const EMPTY_OUT = $("out").innerHTML;
function hasWork() { return !!$("awb").value.trim() || lastBulk.length > 0 || !$("out").querySelector(".trk-empty"); }
function clearAll() {
  $("awb").value = ""; showErr(""); lastBulk = []; bulkFilter = "all";
  $("out").innerHTML = EMPTY_OUT; $("upl-state").textContent = "Up to 100 shipments at a time";
  history.replaceState(null, "", "/track");
}
function switchCarrier(c) {
  if (c === carrier || busy) return;
  if (!hasWork()) return setCarrier(c);
  const from = CARRIERS[carrier].name, to = CARRIERS[c].name;
  $("cf-text").textContent = `Your current ${from} AWB numbers and results will be removed when you switch to ${to}. Nothing is saved, so export them to Excel first if you need them.`;
  $("cf-ok").onclick = () => { $("confirm-dialog").close(); clearAll(); setCarrier(c); $("awb").focus(); };
  $("confirm-dialog").showModal();
}
function validate(v) {
  if (carrier === "dtdc") {
    if (!v) return "Please enter your DTDC consignment number.";
    if (/[^A-Za-z0-9]/.test(v)) return "Consignment numbers contain only letters and digits. Please remove symbols.";
    if (v.length < 8 || v.length > 15) return "Please check the number. DTDC consignment numbers are 8 to 15 characters.";
    return "";
  }
  if (!v) return "Please enter your Blue Dart AWB number.";
  if (/[^0-9]/.test(v)) return "AWB numbers contain digits only. Please remove letters or symbols.";
  if (v.length < 8 || v.length > 14) return "Please check the number. Blue Dart AWB numbers are usually 11 digits.";
  return "";
}

// Pasting a column from Excel: keep each line as a separate AWB (one-line boxes would join them).
$("awb").addEventListener("paste", e => {
  const t = (e.clipboardData || window.clipboardData)?.getData("text") || "";
  if (!/[\r\n\t]/.test(t)) return;
  e.preventDefault();
  const el = $("awb"), parts = t.split(/[\r\n\t]+/).map(x => x.trim()).filter(Boolean).join(", ");
  const before = el.value.slice(0, el.selectionStart), after = el.value.slice(el.selectionEnd);
  el.value = [before.replace(/[,\s]+$/, ""), parts, after.replace(/^[,\s]+/, "")].filter(Boolean).join(", ");
});
function splitAwbs(text) {
  return [...new Set(String(text || "").split(/[,;\n\r\t]+/).map(x => x.replace(/[\s-]/g, "")).map(x => carrier === "dtdc" ? x.toUpperCase() : x).filter(Boolean))];
}

async function track(fromUrl) {
  if (busy) return;
  const list = splitAwbs($("awb").value);
  if (list.length > 1) {
    if (list.length > MAX_BULK) { showErr(`You can track up to ${MAX_BULK} shipments at a time. You entered ${list.length}.`); return; }
    showErr(""); $("awb").value = list.join(", ");
    return trackBulk(list.map(a => ({ awb: a, courier: carrier })));
  }
  let awb = $("awb").value.replace(/[\s-]/g, "");
  if (carrier === "dtdc") awb = awb.toUpperCase();
  $("awb").value = awb;
  const bad = validate(awb);
  showErr(bad);
  if (bad) { $("awb").focus(); return; }
  busy = true; $("go").disabled = true; loader(true);
  const wait = new Promise(r => setTimeout(r, MIN_LOADER_MS));
  let data, status = 0;
  try {
    const ctrl = new AbortController(), timer = setTimeout(() => ctrl.abort(), 30000);
    const res = await fetch(`${CARRIERS[carrier].api}?awb=${encodeURIComponent(awb)}`, { headers: { Accept: "application/json" }, signal: ctrl.signal });
    clearTimeout(timer); status = res.status;
    data = await res.json().catch(() => ({ ok:false, error_type:"unavailable", message:"The tracking service returned an unexpected response." }));
  } catch (e) {
    data = { ok:false, error_type: e.name === "AbortError" ? "timeout" : "network", message: e.name === "AbortError" ? "Tracking is taking too long. Please try again." : "Could not connect. Please check your internet connection and try again." };
  }
  await wait;
  busy = false; $("go").disabled = false; loader(false);
  if (data.ok) { renderResult(data); if (!fromUrl) history.replaceState(null, "", `/track?courier=${carrier}&awb=${awb}`); }
  else if (data.error_type === "validation") showErr(data.message);
  else renderError(awb, data);
  if (innerWidth < 1024) $("out").scrollIntoView({ behavior:"smooth", block:"start" });
}

function renderError(awb, d) {
  const nf = d.error_type === "not_found" || d.error_type === "no_info";
  const title = d.error_type === "not_found" ? "AWB not found"
    : d.error_type === "no_info" ? "No tracking updates yet"
    : d.error_type === "rate_limited" ? "Please wait a moment"
    : `We couldn't reach ${CARRIERS[carrier].name} right now`;
  const extra = nf ? "" : `<p>This is a problem with the tracking service, not with your shipment. Your parcel's status has not been checked.</p>`;
  $("out").innerHTML = `<div class="card err-card ${nf ? "nf" : "api"}"><span class="medal">${icon(nf ? "info" : "warn")}</span><div><h2>${esc(title)}</h2><p>${esc(d.message || "Please try again.")}</p>${extra}
    <div class="again"><button type="button" class="small-btn" onclick="retry()">${icon("reset")}Try again</button><button type="button" class="small-btn" onclick="another()">Track another AWB</button></div></div></div>`;
}
function retry() { lastBulk.length && !$("awb").value ? trackBulk(lastBulk.map(r => ({ awb: r.awb, courier: r.courier }))) : track(); }
function another() { history.replaceState(null, "", "/track"); clearAwb(); window.scrollTo({ top:0, behavior:"smooth" }); }

/* ---------- bulk tracking ---------- */
const MAX_BULK = 100, BATCH = 10;
let lastBulk = [], bulkFilter = "all";
function loaderMsg(t) { $("loader-msg").textContent = t || ""; }
async function postBatch(courier, awbs) {
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const ctrl = new AbortController(), timer = setTimeout(() => ctrl.abort(), 55000);
      const res = await fetch("/api/track/bulk", { method:"POST", headers:{ "Content-Type":"application/json", Accept:"application/json" }, body: JSON.stringify({ courier, awbs }), signal: ctrl.signal });
      clearTimeout(timer);
      const data = await res.json().catch(() => null);
      if (res.status === 429 && attempt < 2) { await new Promise(r => setTimeout(r, (Number(res.headers.get("Retry-After")) || 10) * 1000)); continue; }
      if (data && data.ok) return data.results;
      const msg = (data && data.message) || "The tracking service returned an unexpected response.";
      return awbs.map(a => ({ ok:false, awb:a, courier, error_type: (data && data.error_type) || "unavailable", message: msg }));
    } catch (e) {
      if (attempt === 2) return awbs.map(a => ({ ok:false, awb:a, courier, error_type: e.name === "AbortError" ? "timeout" : "network", message: e.name === "AbortError" ? "Tracking took too long. Please try again." : "Could not connect. Please check your internet connection." }));
    }
  }
}
async function trackBulk(items) {
  if (busy || !items.length) return;
  busy = true; $("go").disabled = true; loader(true);
  const order = items.map(i => i.courier + ":" + i.awb), out = new Map(), groups = {};
  items.forEach(i => (groups[i.courier] = groups[i.courier] || []).push(i.awb));
  let done = 0; loaderMsg(`Tracking 0 of ${items.length}…`);
  for (const [courier, awbs] of Object.entries(groups)) {
    for (let i = 0; i < awbs.length; i += BATCH) {
      const chunk = awbs.slice(i, i + BATCH);
      const res = await postBatch(courier, chunk);
      res.forEach((r, k) => out.set(courier + ":" + chunk[k], { ...r, courier }));
      done += chunk.length; loaderMsg(`Tracking ${done} of ${items.length}…`);
    }
  }
  lastBulk = order.map(k => out.get(k)).filter(Boolean);
  busy = false; $("go").disabled = false; loader(false); loaderMsg("");
  bulkFilter = "all"; renderBulk();
  history.replaceState(null, "", "/track");
  if (innerWidth < 1024) $("out").scrollIntoView({ behavior:"smooth", block:"start" });
}
function bucket(r) {
  if (!r.ok) return r.error_type === "not_found" || r.error_type === "no_info" ? "notfound" : r.error_type === "validation" ? "invalid" : "failed";
  if (r.stage === "delivered") return "delivered";
  if (r.stage === "returned" || r.is_exception) return "exceptions";
  return "transit";
}
function bulkChip(r) {
  const b = bucket(r);
  if (b === "delivered") return `<span class="chip ok">${icon("check")}Delivered</span>`;
  if (b === "exceptions") return `<span class="chip ${r.stage === "returned" ? "no" : "warn"}">${icon("warn")}${esc(r.stage_label || "Exception")}</span>`;
  if (b === "transit") return `<span class="chip move">${esc(r.stage_label || "In transit")}</span>`;
  if (b === "notfound") return `<span class="chip nf">${r.error_type === "no_info" ? "No updates yet" : "Not found"}</span>`;
  if (b === "invalid") return `<span class="chip no">${icon("x")}Invalid number</span>`;
  return `<span class="chip err-chip">${icon("warn")}Check failed</span>`;
}
function renderBulk() {
  const rows = lastBulk, count = k => rows.filter(r => k === "all" || bucket(r) === k).length;
  const tabs = [["all","All"],["delivered","Delivered"],["transit","In transit"],["exceptions","Exceptions"],["notfound","Not found"],["failed","Check failed"],["invalid","Invalid"]].filter(([k]) => k === "all" || count(k));
  const shown = rows.map((r, i) => [r, i]).filter(([r]) => bulkFilter === "all" || bucket(r) === bulkFilter);
  const multi = new Set(rows.map(r => r.courier)).size > 1;
  const body = shown.map(([r, i]) => {
    const name = CARRIERS[r.courier]?.name || r.courier;
    const booked = r.ok ? (r.booking_date ? esc(r.booking_date) : r.pickup_date ? `${esc(r.pickup_date)}<small>pickup date</small>` : "—") : "";
    const exp = r.ok ? (r.stage === "delivered" ? (r.actual_delivery ? `${esc(r.actual_delivery)}<small>delivered</small>` : "Delivered") : (r.expected_delivery && r.stage !== "returned" ? esc(r.expected_delivery) : "—")) : "";
    return `<tr class="r-${bucket(r)}"><td><b>${esc(r.awb)}</b>${multi ? `<small>${esc(name)}</small>` : ""}</td><td>${bulkChip(r)}${r.ok && r.status ? `<small>${esc(r.status)}</small>` : ""}</td>
      ${r.ok ? `<td>${booked}</td><td>${exp}</td><td>${esc(r.destination || "—")}</td><td><button type="button" class="small-btn" onclick="viewOne(${i})" aria-label="Show complete details for ${esc(r.awb)}">Details ${icon("right")}</button></td>`
             : `<td colspan="3" class="msg">${esc(r.message || "")}</td><td>${r.error_type === "validation" ? "" : `<button type="button" class="small-btn" onclick="retryOne(${i})">${icon("reset")}Retry</button>`}</td>`}</tr>`;
  }).join("");
  const delivered = count("delivered"), problems = count("failed");
  $("out").innerHTML = `
    <div class="card bulk-head"><span class="medal">${icon("check")}</span><div><h2>Tracking complete</h2><p>${rows.length} shipments · ${delivered} delivered${problems ? ` · ${problems} could not be checked` : ""}</p></div>
      <div class="acts"><button type="button" class="small-btn" onclick="exportBulk()">${icon("dl")}Export Excel</button><button type="button" class="small-btn" onclick="another()">Track more</button></div></div>
    <div class="bfil">${tabs.map(([k, l]) => `<button type="button" class="${bulkFilter === k ? "on" : ""}" aria-pressed="${bulkFilter === k}" onclick="bulkFilter='${k}';renderBulk()">${l}<b>${count(k)}</b></button>`).join("")}</div>
    <div class="card btbl"><div class="tbl"><table><thead><tr><th>AWB / Waybill</th><th>Current status</th><th>Booking date</th><th>Expected delivery</th><th>Destination</th><th></th></tr></thead><tbody>${body || `<tr><td colspan="6" class="msg">No shipments in this group.</td></tr>`}</tbody></table></div></div>
    ${problems ? `<p class="state" style="font-size:.85rem">"Check failed" means the courier's tracking service could not be reached or rejected the request. It says nothing about the shipment itself. Use Retry to check again.</p>` : ""}`;
}
function viewOne(i) {
  const r = lastBulk[i]; if (!r || !r.ok) return;
  $("dlg-title").innerHTML = `Shipment details <small>${esc(CARRIERS[r.courier]?.name || "")} · ${esc(r.awb)}</small>`;
  $("dlg-body").innerHTML = resultHTML(r, false);
  $("trk-dialog").showModal(); $("dlg-body").scrollTop = 0; $("trk-dialog").scrollTop = 0;
}
async function retryOne(i) {
  const r = lastBulk[i]; if (!r || busy) return;
  busy = true; loader(true); loaderMsg(`Tracking ${r.awb}…`);
  const [res] = await postBatch(r.courier, [r.awb]);
  lastBulk[i] = { ...res, courier: r.courier };
  busy = false; loader(false); loaderMsg(""); renderBulk();
}
function exportBulk() {
  if (!window.XLSX) { alert("The Excel library could not be loaded. Check your internet connection and reload the page."); return; }
  const rows = [["AWB", "Courier", "Result", "Status", "Stage", "Current location", "Origin", "Destination", "Last update", "Expected delivery", "Actual delivery", "Remarks / error"]];
  const LABEL = { delivered:"Delivered", transit:"In transit", exceptions:"Exception", notfound:"Not found", failed:"Check failed", invalid:"Invalid number" };
  for (const r of lastBulk) rows.push([r.awb, CARRIERS[r.courier]?.name || r.courier, LABEL[bucket(r)], r.status || "", r.stage_label || "", r.current_location || "", r.origin || "", r.destination || "",
    r.status_updated || "", r.stage === "returned" ? "" : (r.expected_delivery || ""), r.actual_delivery || "", r.ok ? (r.remarks || []).join(" · ") : (r.message || "")]);
  const wb = XLSX.utils.book_new(), ws = XLSX.utils.aoa_to_sheet(rows);
  ws["!cols"] = [16,12,12,28,22,20,18,18,22,18,22,50].map(wch => ({ wch }));
  XLSX.utils.book_append_sheet(wb, ws, "Tracking");
  XLSX.writeFile(wb, `shipment-tracking-${new Date().toISOString().slice(0,10)}.xlsx`);
}
function downloadTemplate() {
  if (!window.XLSX) { alert("The Excel library could not be loaded. Check your internet connection and reload the page."); return; }
  const ws = XLSX.utils.aoa_to_sheet([["AWB", "Courier"], ["76662235090", "Blue Dart"], ["D12345678", "DTDC"]]);
  ws["!cols"] = [{ wch: 18 }, { wch: 12 }];
  const wb = XLSX.utils.book_new(); XLSX.utils.book_append_sheet(wb, ws, "AWBs");
  XLSX.writeFile(wb, "awb-tracking-sample.xlsx");
}
async function uploadFile(ev) {
  const file = ev.target.files && ev.target.files[0]; if (!file) return;
  const st = $("upl-state");
  try {
    if (!window.XLSX) throw new Error("The Excel library could not be loaded. Check your internet connection and reload the page.");
    const wb = XLSX.read(await file.arrayBuffer(), { type:"array", raw:false });
    const rows = XLSX.utils.sheet_to_json(wb.Sheets[wb.SheetNames[0]], { header:1, defval:"", raw:false });
    if (!rows.length) throw new Error("The file is empty.");
    const norm = v => String(v || "").toLowerCase().replace(/[^a-z]/g, "");
    const AWB_H = ["awb","awbno","awbnumber","waybill","waybillno","waybillnumber","consignment","consignmentno","consignmentnumber","cnno","trackingno","trackingnumber","tracking","docketno","docket"];
    const header = rows[0].map(norm);
    let col = header.findIndex(h => AWB_H.includes(h)), ccol = header.findIndex(h => ["courier","carrier","couriername","courierpartner","partner"].includes(h));
    const hasHeader = col >= 0 || ccol >= 0; if (col < 0) col = 0;
    const items = [], seen = new Set();
    for (const row of rows.slice(hasHeader ? 1 : 0)) {
      let awb = String(row[col] ?? "").replace(/[\s-]/g, "").replace(/\.0$/, ""); if (!awb) continue;
      const cv = ccol >= 0 ? String(row[ccol] || "") : "";
      const c = /dtdc/i.test(cv) ? "dtdc" : /blue\s*dart|bluedart|\bbd\b/i.test(cv) ? "bluedart" : carrier;
      if (c === "dtdc") awb = awb.toUpperCase();
      const key = c + ":" + awb; if (seen.has(key)) continue; seen.add(key);
      items.push({ awb, courier: c });
    }
    if (!items.length) throw new Error("No AWB numbers found. Put them in a column named AWB, or in the first column.");
    if (items.length > MAX_BULK) throw new Error(`This file has ${items.length} shipments. Please upload up to ${MAX_BULK} at a time.`);
    const n = items.filter(i => i.courier === "dtdc").length;
    st.textContent = `${file.name} · ${items.length} shipment${items.length === 1 ? "" : "s"}${ccol >= 0 ? ` (${items.length - n} Blue Dart, ${n} DTDC)` : ` (${CARRIERS[carrier].name})`}`;
    showErr(""); $("awb").value = "";
    await trackBulk(items);
  } catch (e) { st.textContent = e.message || "Could not read this file."; }
  finally { ev.target.value = ""; }
}

function renderResult(d) { $("out").innerHTML = resultHTML(d, true); }
function resultHTML(d, withActions) {
  const tone = d.stage === "delivered" ? "ok" : d.stage === "returned" ? "bad" : d.is_exception ? "alert" : "go-on";
  const medal = d.stage === "delivered" ? icon("check") : d.is_exception ? icon("warn") : `<svg class="i" viewBox="0 0 24 24"><path d="M3 7h11v9H3zM14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/></svg>`;
  const steps = d.timeline.map(s => {
    const mark = s.state === "pending" ? "" : icon("check");
    const sub = s.state === "done" ? [s.when, s.location].filter(Boolean).map(esc).join("<br>") : s.state === "not_reported" ? "No scan reported" : "";
    return `<li class="st-${s.state}${s.current ? " cur" : ""}"><span class="dot">${mark}</span><b>${esc(s.label)}</b>${sub ? `<small>${sub}</small>` : ""}</li>`;
  }).join("");
  const exc = d.exceptions.length ? `<div class="exc">${d.exceptions.map(e => `<div class="${e.key === "returned" ? "ret" : e.key}">${icon("warn")}<span><b>${esc(e.label)}${e.current ? " · current status" : ""}</b>${esc([e.description, e.location, e.when].filter(Boolean).join(" · "))}</span></div>`).join("")}</div>` : "";
  const facts = [
    ["AWB / Waybill", d.awb], ["Current status", d.status], ["Booking date", d.booking_date], ["Pickup date", d.pickup_date],
    ["Origin", d.origin], ["Destination", d.destination], ["Current location", d.current_location],
    ["Expected delivery", d.stage === "delivered" ? "" : d.expected_delivery], ["Actual delivery", d.actual_delivery],
    ["Service", d.service], ["Reference no.", d.reference], ["Weight", d.weight ? d.weight + " kg" : ""],
  ].filter(([, v]) => v).map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("");
  const remarks = d.remarks.length ? `<div class="remarks"><b>Delivery remarks</b>${d.remarks.map(esc).join(" · ")}</div>` : "";
  const rows = d.scans.map(s => `<tr><td>${esc(s.when || "—")}</td><td><b>${esc(s.description)}</b>${s.stage && s.stage !== "in_transit" ? `<span class="tag ${s.stage}">${esc(stageName(s.stage))}</span>` : ""}${s.comments ? `<small>${esc(s.comments)}</small>` : ""}</td><td>${esc(s.location || "—")}</td></tr>`).join("");
  return `
    <div class="card sum ${tone}"><span class="medal">${medal}</span><div><h2>${esc(d.status || d.stage_label)}</h2><p>${esc(d.stage_label)}${d.status_updated ? " · updated " + esc(d.status_updated) : ""}</p></div>
      <div class="awb">AWB<b>${esc(d.awb)}</b></div></div>
    <div class="card tl"><h3>Shipment progress</h3><ol class="steps">${steps}</ol>${exc}</div>
    <div class="card facts"><h3>Shipment details</h3><dl>${facts}</dl>${remarks}</div>
    <div class="card hist"><h3>Scan history <span class="tag">${d.scans.length} ${d.scans.length === 1 ? "update" : "updates"}</span></h3>
      ${rows ? `<div class="tbl"><table><thead><tr><th>Date &amp; time</th><th>Update</th><th>Location</th></tr></thead><tbody>${rows}</tbody></table></div>` : `<p class="state">${esc((CARRIERS[d.courier] || CARRIERS[carrier]).name)} has not shared any scan events for this shipment yet.</p>`}
      <div class="again" style="justify-content:space-between;align-items:center">${withActions ? `<button type="button" class="small-btn" onclick="another()">Track another AWB</button>` : "<span></span>"}<span class="meta">Source: ${esc(d.source)} · checked ${esc(d.fetched_at)}</span></div></div>`;
}
const NAMES = { booked:"Booked", picked_up:"Picked up", at_destination:"At destination", out_for_delivery:"Out for delivery", delivered:"Delivered", attempted:"Attempted", exception:"Exception", on_hold:"On hold", returned:"Returned" };
const stageName = k => NAMES[k] || "";

const qs = new URLSearchParams(location.search), start = qs.get("awb");
setCarrier(qs.get("courier") === "dtdc" ? "dtdc" : "bluedart", true);
if (start) { $("awb").value = (carrier === "dtdc" ? start.replace(/[^A-Za-z0-9]/g, "").toUpperCase() : start.replace(/[^0-9]/g, "")).slice(0, 15); track(true); }
</script>
<script type="speculationrules">{"prerender":[{"source":"list","urls":["/pincode"],"eagerness":"moderate"}]}</script>
</body>
</html>
"""


register_tracking(app, page_template=PAGE_TEMPLATE, brand_mark=RDP_MARK, logos=COURIER_LOGOS)
