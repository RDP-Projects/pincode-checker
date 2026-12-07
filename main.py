import asyncio
import os
import re
import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, FileResponse, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Ramadevi Food Products · Pincode Service Checker")

CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours
CACHE_VERSION = "v3"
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
    """True when text is general editorial copy listing multiple carriers rather than a pin result."""
    low = text.lower()
    has_multi_list = (
        "across delhivery" in low
        or "xpressbees, and shadowfax" in low
        or ("turnaround time (tat)" in low and "out of delivery area (oda) surcharges" in low)
        or "check serviceability →" in low
    )
    return has_multi_list


def _parse_carrier_details(clean_text: str, carrier_label: str, aliases: list[str]) -> dict[str, Any]:
    """Extracts serviceability, service mode, COD availability, and ETA from carrier-specific text."""
    best_snippet = ""

    for alias in aliases:
        for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
            start = max(0, m.start() - 30)
            candidate = clean_text[start : min(len(clean_text), m.end() + 260)]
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
                )
            ):
                best_snippet = candidate
                break
        if best_snippet:
            break

    if not best_snippet:
        for alias in aliases:
            for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
                start = max(0, m.start() - 30)
                candidate = clean_text[start : min(len(clean_text), m.end() + 220)]
                if not _is_generic_overview(candidate):
                    best_snippet = candidate
                    break
            if best_snippet:
                break

    low = best_snippet.lower()
    serviceable: bool | None = None

    # Explicit negative checks only on carrier-specific text (never treat general ODA info as unserviceable)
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
        r"✅",
    ]

    if best_snippet:
        if any(re.search(p, low) for p in neg_patterns):
            serviceable = False
        elif any(re.search(p, low) for p in pos_patterns):
            serviceable = True

    mode_match = re.search(
        r"(?:Delhivery|Blue Dart|DTDC|India Post(?:\s*\(Speed Post\))?|India Post|Speed Post)\s+([A-Za-z0-9\s/\-\(\)&]+?)(?=\s*(?:Serviceable|Not Serviceable|Unserviceable|✅|❌|Cash On Delivery|COD|Estimated|Delivery SLA|SLA|$))",
        best_snippet,
        re.IGNORECASE,
    )
    service_mode = mode_match.group(1).strip(" :-→•|") if mode_match else ""
    bad_modes = {
        "pin",
        "pincode",
        "serviceability",
        "rate calculator",
        "pri™ score",
        "i™ score",
        "and sorting hub hubs",
        "and sorting hub",
    }
    if not service_mode or service_mode.lower() in bad_modes or len(service_mode) > 45:
        # Infer common service modes if present in snippet
        if "standard surface" in low:
            service_mode = "Standard Surface"
        elif "air priority" in low:
            service_mode = "Air Priority"
        elif "national speed post" in low:
            service_mode = "National Speed Post"
        elif "plus / lite" in low or "plus/lite" in low:
            service_mode = "Plus / Lite"
        else:
            service_mode = ""

    cod_info = ""
    cod_match = re.search(
        r"(?:Cash On Delivery\s*\(COD\)|COD)\s*:\s*([A-Za-z0-9₹,\s\(\)\-]+?)(?=\s*(?:Estimated|Delivery|SLA|Transit|✅|❌|$))",
        best_snippet,
        re.IGNORECASE,
    )
    if cod_match:
        cod_info = cod_match.group(1).strip(" :-•")
    elif "prepaid only" in low:
        cod_info = "Prepaid Only"
    elif "cod" in low and any(x in low for x in ("supported", "available", "yes", "✅")):
        cod_info = "COD Available"

    sla_info = ""
    sla_match = re.search(
        r"(?:Estimated Delivery(?:\s*SLA)?|Delivery SLA|SLA)\s*:\s*([0-9\-–to\s]+(?:days?|hrs?|hours?)?)",
        best_snippet,
        re.IGNORECASE,
    )
    if sla_match:
        val = sla_match.group(1).strip(" :-•")
        if val.isdigit():
            val = f"{val} Days"
        sla_info = val

    parts: list[str] = []
    if service_mode:
        parts.append(service_mode)
    if cod_info:
        parts.append(f"COD: {cod_info}")
    if sla_info:
        parts.append(f"ETA: {sla_info}")

    if parts:
        readable_summary = " · ".join(parts)
    elif serviceable is True:
        readable_summary = f"Serviceable via {carrier_label}"
    elif serviceable is False:
        readable_summary = f"Not serviceable via {carrier_label}"
    else:
        readable_summary = f"Verify on {carrier_label} portal"

    return {
        "serviceable": serviceable,
        "short_label": "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Check Details"),
        "summary": readable_summary,
        "highlights": [
            p
            for p in [
                service_mode,
                f"COD: {cod_info}" if cod_info else "",
                f"Est. {sla_info}" if sla_info else "",
            ]
            if p
        ],
    }


async def _fetch_pincode_radar(pin: str, client: httpx.AsyncClient) -> tuple[int | None, str, str]:
    url = "https://www.pincoderadar.in/tools/pincode-serviceability"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.pincoderadar.in/tools/pincode-serviceability",
    }
    try:
        resp = await client.get(url, params={"pin": pin}, headers=headers)
        return resp.status_code, _clean_html(resp.text), ""
    except Exception as exc:
        return None, "", str(exc)


async def check_radar_carrier(
    origin: str,
    destination: str,
    client: httpx.AsyncClient,
    carrier_label: str,
    aliases: list[str],
) -> dict[str, Any]:
    status_code, clean_text, err = await _fetch_pincode_radar(destination, client)
    if err or status_code != 200 or not clean_text:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": f"Could not reach serviceability source for {carrier_label}",
            "highlights": [],
        }

    parsed = _parse_carrier_details(clean_text, carrier_label, aliases)
    return {
        "status": "checked",
        **parsed,
    }


async def check_delhivery(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "Delhivery", ["Delhivery"])


async def check_bluedart(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "Blue Dart", ["Blue Dart", "BlueDart"])


async def check_dtdc(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "DTDC", ["DTDC"])


async def check_indiapost(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "India Post (Speed Post)",
        ["India Post (Speed Post)", "India Post", "Speed Post"],
    )


def _interpret_maruti_payload(raw_text: str) -> dict[str, Any] | None:
    stripped = (raw_text or "").strip()
    if not stripped or stripped in {"0", "-1"}:
        return None

    low = stripped.lower()
    if any(
        w in low
        for w in (
            "not serviceable",
            "unserviceable",
            "non-serviceable",
            "we regret to inform you that this route is currently not serviceable",
            '"serviceable":false',
            '"serviceable": false',
        )
    ):
        return {
            "status": "checked",
            "serviceable": False,
            "short_label": "Not Serviceable",
            "summary": "Not serviceable via Shree Maruti network",
            "highlights": [],
        }

    if any(
        k in low
        for k in (
            '"serviceable":true',
            '"serviceable": true',
            '"success":true',
            '"success": true',
            '"status":"success"',
            '"status": "success"',
            "serviceable",
            "branch",
            "hub",
            "pincode",
        )
    ):
        if "page not found" not in low and "invalid action" not in low and "<!doctype html>" not in low:
            return {
                "status": "checked",
                "serviceable": True,
                "short_label": "Serviceable",
                "summary": "Covered under Shree Maruti network",
                "highlights": ["Network Active"],
            }

    return None


async def check_shree_maruti(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    url = "https://shreemaruti.com/wp-admin/admin-ajax.php"
    payload = {
        "action": "sm_api",
        "ep": "network",
        "pincode": destination,
        "pin": destination,
    }
    if origin:
        payload["origin"] = origin
        payload["destination"] = destination

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://shreemaruti.com",
        "Referer": "https://shreemaruti.com/",
    }

    try:
        resp = await client.post(url, data=payload, headers=headers)
        parsed = _interpret_maruti_payload(resp.text)
        if parsed:
            return parsed

        resp_get = await client.get(url, params=payload, headers=headers)
        parsed_get = _interpret_maruti_payload(resp_get.text)
        if parsed_get:
            return parsed_get

        code = resp.status_code if resp.status_code != 200 else resp_get.status_code
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Portal Check",
            "summary": f"Shree Maruti API did not return public pin data (HTTP {code})",
            "highlights": ["Verify on Shree Maruti portal"],
        }
    except Exception:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": "Could not reach Shree Maruti network endpoint",
            "highlights": [],
        }


async def check_gms(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    url = "https://gmsglobe.com/webapi/get-pincode.php"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://gmsglobe.com/",
    }
    try:
        resp = await client.get(url, params={"pin": destination}, headers=headers)
        if resp.status_code != 200:
            return {
                "status": "manual_check",
                "serviceable": None,
                "short_label": "Unavailable",
                "summary": "Could not reach GMS serviceability lookup",
                "highlights": [],
            }

        data = resp.json()
        pindata = data.get("pindata") if isinstance(data, dict) else None
        if isinstance(pindata, list) and len(pindata) > 0 and isinstance(pindata[0], dict):
            row = pindata[0]
            svc_tier = str(row.get("service") or "Standard").strip().title()
            courier_ok = str(row.get("courier") or "").strip().upper() == "Y"
            gold_ok = str(row.get("gold") or "").strip().upper() == "Y"
            logistics_ok = str(row.get("logistics") or "").strip().upper() == "Y"
            any_ok = courier_ok or gold_ok or logistics_ok

            active_modes: list[str] = []
            if courier_ok:
                active_modes.append("Courier")
            if gold_ok:
                active_modes.append("Gold Priority")
            if logistics_ok:
                active_modes.append("Cargo / Logistics")

            if any_ok:
                summary = f"{svc_tier} Zone · Available for {', '.join(active_modes)}"
                highlights = [f"{svc_tier} Service", *active_modes]
            else:
                summary = "No active GMS delivery modes for this pincode"
                highlights = []

            return {
                "status": "checked",
                "serviceable": any_ok,
                "short_label": "Serviceable" if any_ok else "Not Serviceable",
                "summary": summary,
                "highlights": highlights,
            }

        return {
            "status": "checked",
            "serviceable": False,
            "short_label": "Not Serviceable",
            "summary": "Pincode not found in GMS serviceable list",
            "highlights": [],
        }
    except Exception:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": "Could not verify GMS coverage right now",
            "highlights": [],
        }


SERVICE_CATALOG: list[dict[str, Any]] = [
    {
        "id": "delhivery",
        "name": "Delhivery",
        "tag": "Surface & Express",
        "status_note": "Live · Coverage, COD & ETA",
        "handler": check_delhivery,
    },
    {
        "id": "bluedart",
        "name": "Blue Dart",
        "tag": "Air & Priority",
        "status_note": "Live · Coverage, COD & ETA",
        "handler": check_bluedart,
    },
    {
        "id": "dtdc",
        "name": "DTDC",
        "tag": "Plus & Lite",
        "status_note": "Live · Coverage, COD & ETA",
        "handler": check_dtdc,
    },
    {
        "id": "indiapost",
        "name": "India Post (Speed Post)",
        "tag": "National Postal",
        "status_note": "Live · Pan-India & COD",
        "handler": check_indiapost,
    },
    {
        "id": "shree_maruti",
        "name": "Shree Maruti",
        "tag": "Regional Network",
        "status_note": "AJAX Check · POST & GET",
        "handler": check_shree_maruti,
    },
    {
        "id": "gms",
        "name": "GMS",
        "tag": "Courier & Gold",
        "status_note": "Live · Courier, Gold & Cargo",
        "handler": check_gms,
    },
]

SERVICE_MAP: dict[str, dict[str, Any]] = {s["id"]: s for s in SERVICE_CATALOG}


class CheckRequest(BaseModel):
    origin: str | None = Field(default="")
    destinations: list[str] = Field(..., min_length=1, max_length=50)
    services: list[str] | None = None


@app.get("/rdp-logo")
async def rdp_logo():
    logo_path = "RDP_logo_animation_v5.webp"
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/webp")
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">
      <circle cx="32" cy="32" r="30" fill="#F4A300"/>
      <text x="32" y="39" text-anchor="middle" font-family="sans-serif" font-size="22" font-weight="800" fill="#360B18">RDP</text>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")


async def resolve_pincode_area(pincode: str, client: httpx.AsyncClient) -> str:
    if not pincode:
        return ""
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

                locality = ""
                for candidate in (block, division):
                    if candidate and candidate.lower() not in {"na", "n/a", "none"}:
                        locality = candidate
                        break

                if locality and district and locality.lower() != district.lower():
                    return f"{locality} ({district}), {state}".strip(", ")
                primary = locality or district or "India"
                return f"{primary}, {state}".strip(", ")
    except Exception:
        pass
    return "Area details unavailable"


async def evaluate_single_destination(
    origin: str,
    destination: str,
    selected_services: list[dict[str, Any]],
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    cache_key = (CACHE_VERSION, origin or "ANY", destination)
    now = time.time()
    cached_by_id: dict[str, dict[str, Any]] = {}
    was_cached = False

    if cache_key in CACHE and now - CACHE[cache_key][0] < CACHE_TTL:
        was_cached = True
        for item in CACHE[cache_key][1].get("services", []):
            cached_by_id[item["id"]] = item

    dest_area = await resolve_pincode_area(destination, client)
    services_output = []

    for svc in selected_services:
        sid = svc["id"]
        if sid in cached_by_id:
            services_output.append({**cached_by_id[sid], "from_cache": True})
            continue

        async with semaphore:
            fn: Callable[[str, str, httpx.AsyncClient], Awaitable[dict[str, Any]]] = svc["handler"]
            outcome = await fn(origin, destination, client)

        entry = {
            "id": sid,
            "name": svc["name"],
            "tag": svc["tag"],
            "from_cache": False,
            **outcome,
        }
        services_output.append(entry)

        existing_list = CACHE[cache_key][1]["services"] if cache_key in CACHE else []
        merged_map = {x["id"]: x for x in existing_list}
        merged_map[sid] = {k: v for k, v in entry.items() if k != "from_cache"}
        CACHE[cache_key] = (
            now,
            {
                "destination": destination,
                "destination_area": dest_area,
                "services": list(merged_map.values()),
            },
        )

    return {
        "destination": destination,
        "destination_area": dest_area,
        "services": services_output,
        "cached": was_cached and all(s["id"] in cached_by_id for s in selected_services),
    }


@app.post("/api/check")
async def check_route(req: CheckRequest):
    origin = (req.origin or "").strip()
    if origin and not re.fullmatch(r"\d{6}", origin):
        return {"error": "Origin pincode must be 6 digits or left empty.", "results": []}

    clean_dests: list[str] = []
    for p in req.destinations:
        pin = p.strip()
        if re.fullmatch(r"\d{6}", pin) and pin not in clean_dests:
            clean_dests.append(pin)

    if not clean_dests:
        return {"error": "Please enter at least one valid 6-digit destination pincode.", "results": []}

    requested_ids = req.services if req.services else [s["id"] for s in SERVICE_CATALOG]
    selected_services = [SERVICE_MAP[sid] for sid in requested_ids if sid in SERVICE_MAP]
    if not selected_services:
        selected_services = SERVICE_CATALOG

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        origin_area = await resolve_pincode_area(origin, client) if origin else ""
        tasks = [
            evaluate_single_destination(origin, dest, selected_services, client, semaphore)
            for dest in clean_dests
        ]
        results = await asyncio.gather(*tasks)

    return {
        "origin": origin,
        "origin_area": origin_area,
        "selected_service_ids": [s["id"] for s in selected_services],
        "results": results,
    }


@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Ramadevi Food Products · Pincode Service Checker</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    body { font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif; }
    .brand-serif { font-family: 'Playfair Display', Georgia, serif; }
    @keyframes pulseLogo {
      0%, 100% { transform: scale(1); opacity: 1; }
      50% { transform: scale(1.06); opacity: 0.85; }
    }
    .logo-buffer { animation: pulseLogo 1.4s ease-in-out infinite; }
  </style>
</head>
<body class="bg-[#FAF7F5] text-[#23171B] min-h-screen antialiased">

  <header class="relative z-40 bg-gradient-to-r from-[#61182E] via-[#4D1224] to-[#360B18] text-white py-3 px-4 sm:px-6 shadow-sm">
    <div class="max-w-[1400px] mx-auto flex items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="flex items-center -space-x-2 shrink-0">
          <div class="h-9 w-9 rounded-full bg-[#D89B28] text-[#360B18] flex items-center justify-center brand-serif text-base font-bold ring-2 ring-[#4D1224] z-10">
            R
          </div>
          <img
            src="/rdp-logo"
            alt="RDP Logo"
            class="h-9 w-9 rounded-full object-cover bg-white ring-2 ring-[#4D1224]"
          />
        </div>
        <div class="flex items-baseline gap-2 flex-wrap min-w-0">
          <h1 class="brand-serif text-base sm:text-lg font-semibold tracking-tight text-white truncate">
            Ramadevi Food Products
          </h1>
          <span class="text-[11px] text-[#F3C88B] font-medium whitespace-nowrap">
            Pincode Service Checker
          </span>
        </div>
      </div>

      <div class="relative z-50 shrink-0">
        <button
          id="carriers-status-btn"
          type="button"
          onclick="toggleCarriersDrawer()"
          class="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full bg-[#6E2239] hover:bg-[#7D2942] border border-white/20 text-xs font-medium text-white shadow-xs transition cursor-pointer"
        >
          <span class="h-2 w-2 rounded-full bg-emerald-400"></span>
          <span>Configured: 6 Carriers Live</span>
          <span id="drawer-chevron" class="text-white/80 text-[10px] transition-transform">▼</span>
        </button>

        <div
          id="carriers-drawer"
          class="hidden fixed sm:absolute right-3 sm:right-0 mt-2 w-[calc(100vw-24px)] sm:w-80 rounded-2xl bg-white text-slate-900 shadow-2xl border border-[#EADFE2] p-4 z-50 space-y-2.5"
        >
          <div class="flex items-center justify-between border-b border-slate-100 pb-2">
            <span class="text-xs font-bold uppercase tracking-wider text-[#5A162B]">Active Courier Integrations</span>
            <span class="text-[11px] font-medium text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">6 / 6 Online</span>
          </div>
          <div id="drawer-carrier-list" class="space-y-2"></div>
        </div>
      </div>
    </div>
  </header>

  <main class="max-w-[1400px] mx-auto px-4 sm:px-6 py-5 flex flex-col lg:flex-row gap-5 items-start">

    <!-- LEFT COLUMN (35% on desktop) -->
    <section class="w-full lg:w-[35%] shrink-0 min-w-0 bg-white rounded-2xl border border-[#EDE3E6] shadow-[0_8px_24px_-12px_rgba(77,18,36,0.12)] p-4 sm:p-5 space-y-4">

      <div>
        <label for="origin" class="block text-[11px] font-bold uppercase tracking-wider text-[#5A162B] mb-1.5">
          Origin Pincode <span class="text-slate-400 font-normal normal-case">(Optional)</span>
        </label>
        <div class="relative">
          <span class="absolute left-3.5 top-1/2 -translate-y-1/2 text-sm text-[#8C5B69] pointer-events-none">📍</span>
          <input
            id="origin"
            type="text"
            inputmode="numeric"
            maxlength="6"
            placeholder="e.g. 516001 (optional)"
            onkeydown="if(event.key==='Enter') runCheck()"
            class="w-full h-10 pl-9 pr-3.5 rounded-xl bg-[#FAF6F7] border border-[#E5D6DA] text-sm font-medium tracking-wider text-[#23171B] placeholder:text-slate-400 placeholder:tracking-normal focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B] transition"
          />
        </div>
      </div>

      <div>
        <label for="destination-input" class="block text-[11px] font-bold uppercase tracking-wider text-[#5A162B] mb-1.5">
          Destination Pincode(s)
        </label>
        <div class="relative">
          <span class="absolute left-3.5 top-1/2 -translate-y-1/2 text-sm text-[#8C5B69] pointer-events-none">📍</span>
          <input
            id="destination-input"
            type="text"
            inputmode="text"
            value="516360"
            placeholder="e.g. 516360 or 516360, 516001"
            onkeydown="if(event.key==='Enter') runCheck()"
            class="w-full h-11 pl-9 pr-3.5 rounded-xl bg-[#FAF6F7] border border-[#E5D6DA] text-sm font-semibold tracking-wider text-[#23171B] placeholder:text-slate-400 placeholder:tracking-normal focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B] transition"
          />
        </div>
        <p class="mt-1.5 text-[11px] text-slate-500 leading-snug">
          Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.
        </p>
      </div>

      <button
        id="submit-btn"
        type="button"
        onclick="runCheck()"
        class="w-full h-11 px-4 rounded-xl bg-[#5A162B] hover:bg-[#471021] disabled:opacity-50 text-white text-sm font-semibold shadow-xs transition cursor-pointer"
      >
        <span id="btn-label">Check 6 Couriers</span>
      </button>

      <div class="pt-3.5 border-t border-[#F2E9EC] space-y-2.5">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="text-xs font-bold text-[#23171B]">Couriers to check</span>
            <span id="selected-count-pill" class="text-[11px] font-medium px-2 py-0.5 rounded-full bg-[#F6F0F2] text-[#5A162B]">
              6 of 6 selected
            </span>
          </div>
          <div class="flex items-center gap-3 text-xs font-semibold">
            <button type="button" onclick="selectAllServices(true)" class="text-[#5A162B] hover:underline cursor-pointer">
              Select all
            </button>
            <button type="button" onclick="selectAllServices(false)" class="text-slate-400 hover:text-slate-700 cursor-pointer">
              Clear
            </button>
          </div>
        </div>

        <div id="service-checkboxes" class="grid grid-cols-2 gap-2"></div>
      </div>

      <div id="error-banner" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs font-medium text-rose-700"></div>

      <div id="recent-wrap" class="hidden pt-3 border-t border-[#F2E9EC] space-y-2">
        <span class="block text-[11px] font-semibold uppercase tracking-wider text-slate-400">Recent checks</span>
        <div id="recent-list" class="flex flex-wrap gap-1.5"></div>
      </div>
    </section>

    <!-- RIGHT COLUMN (65% on desktop) -->
    <section class="w-full lg:w-[65%] flex-1 min-w-0 space-y-4">
      <div id="route-summary" class="hidden bg-white rounded-2xl border border-[#EDE3E6] px-4 py-3 flex flex-wrap items-center justify-between gap-2 shadow-2xs">
        <div id="summary-text" class="flex flex-wrap items-center gap-2 text-xs sm:text-sm text-slate-700 min-w-0"></div>
        <span id="sum-dest-count" class="text-[11px] font-semibold px-3 py-1 rounded-full bg-[#F6F0F2] text-[#5A162B] shrink-0"></span>
      </div>

      <div id="results-area" class="space-y-4 min-w-0">
        <div class="bg-white rounded-2xl border border-[#EDE3E6] p-8 text-center space-y-2">
          <div class="flex items-center justify-center gap-2">
            <span class="h-8 w-8 rounded-full bg-[#D89B28] text-[#360B18] flex items-center justify-center brand-serif text-sm font-bold">R</span>
            <img src="/rdp-logo" alt="RDP" class="h-8 w-8 rounded-full object-cover border border-[#EDE3E6]" />
          </div>
          <p class="text-xs text-slate-500">
            Enter a destination pincode on the left and click <strong class="text-[#5A162B]">Check Couriers</strong> to view live serviceability.
          </p>
        </div>
      </div>
    </section>

  </main>

  <script>
    const ALL_SERVICES = [
      { id: "delhivery", name: "Delhivery", tag: "Surface & Express", note: "Coverage, COD & ETA" },
      { id: "bluedart", name: "Blue Dart", tag: "Air & Priority", note: "Coverage, COD & ETA" },
      { id: "dtdc", name: "DTDC", tag: "Plus & Lite", note: "Coverage, COD & ETA" },
      { id: "indiapost", name: "India Post", tag: "Speed Post", note: "Pan-India & COD" },
      { id: "shree_maruti", name: "Shree Maruti", tag: "Regional Network", note: "Direct Branch Network" },
      { id: "gms", name: "GMS", tag: "Courier & Gold", note: "Courier, Gold & Cargo" },
    ];

    const RECENT_KEY = "ramadevi_psc_recent_v6";
    let selectedIds = new Set(ALL_SERVICES.map(s => s.id));

    function renderDrawerList() {
      const list = document.getElementById("drawer-carrier-list");
      list.innerHTML = ALL_SERVICES.map(s => `
        <div class="flex items-center justify-between text-xs py-1">
          <div>
            <div class="font-semibold text-slate-900">${s.name}</div>
            <div class="text-[11px] text-slate-400">${s.note}</div>
          </div>
          <span class="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">
            <span class="h-1.5 w-1.5 rounded-full bg-emerald-500"></span> Active
          </span>
        </div>
      `).join("");
    }

    function toggleCarriersDrawer() {
      const drawer = document.getElementById("carriers-drawer");
      const chevron = document.getElementById("drawer-chevron");
      const isHidden = drawer.classList.contains("hidden");
      drawer.classList.toggle("hidden");
      chevron.style.transform = isHidden ? "rotate(180deg)" : "rotate(0deg)";
    }

    document.addEventListener("click", (e) => {
      const btn = document.getElementById("carriers-status-btn");
      const drawer = document.getElementById("carriers-drawer");
      if (btn && drawer && !btn.contains(e.target) && !drawer.contains(e.target)) {
        drawer.classList.add("hidden");
        document.getElementById("drawer-chevron").style.transform = "rotate(0deg)";
      }
    });

    function renderServiceCheckboxes() {
      const container = document.getElementById("service-checkboxes");
      container.innerHTML = ALL_SERVICES.map(svc => {
        const checked = selectedIds.has(svc.id);
        return `
          <label class="flex items-center gap-2 px-2.5 py-2 rounded-xl border min-w-0 ${
            checked
              ? "border-[#5A162B] bg-[#5A162B] text-white shadow-2xs"
              : "border-[#E9DCE0] bg-[#FAF6F7] text-slate-700 hover:bg-[#F3EAED]"
          } transition cursor-pointer select-none">
            <input
              type="checkbox"
              ${checked ? "checked" : ""}
              onchange="toggleService('${svc.id}', this.checked)"
              class="h-3.5 w-3.5 rounded accent-[#D89B28] cursor-pointer shrink-0"
            />
            <div class="min-w-0">
              <div class="text-xs font-semibold truncate">${svc.name}</div>
              <div class="text-[10px] ${checked ? "text-[#F3C88B]" : "text-slate-400"} truncate">${svc.tag}</div>
            </div>
          </label>
        `;
      }).join("");

      document.getElementById("selected-count-pill").textContent = `${selectedIds.size} of ${ALL_SERVICES.length} selected`;
      document.getElementById("btn-label").textContent = selectedIds.size
        ? `Check ${selectedIds.size} ${selectedIds.size === 1 ? "Courier" : "Couriers"}`
        : "Select a Courier";
    }

    function toggleService(id, isChecked) {
      if (isChecked) selectedIds.add(id);
      else selectedIds.delete(id);
      renderServiceCheckboxes();
    }

    function selectAllServices(all) {
      selectedIds = all ? new Set(ALL_SERVICES.map(s => s.id)) : new Set();
      renderServiceCheckboxes();
    }

    function loadRecent() {
      try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
      catch { return []; }
    }

    function saveRecent(origin, dests) {
      const destStr = dests.join(", ");
      const label = origin ? `${origin} → ${destStr}` : destStr;
      const current = loadRecent().filter(r => r.label !== label);
      current.unshift({ origin, dests, label });
      localStorage.setItem(RECENT_KEY, JSON.stringify(current.slice(0, 6)));
      renderRecent();
    }

    function renderRecent() {
      const items = loadRecent();
      const wrap = document.getElementById("recent-wrap");
      const list = document.getElementById("recent-list");
      if (!items.length) {
        wrap.classList.add("hidden");
        return;
      }
      wrap.classList.remove("hidden");
      list.innerHTML = items.map((r, idx) => `
        <button
          type="button"
          onclick="applyRecent(${idx})"
          class="text-xs px-2.5 py-1 rounded-full bg-[#FAF6F7] hover:bg-[#F2E9EC] border border-[#E7D8DD] text-[#5A162B] font-medium transition cursor-pointer"
        >
          ${r.label}
        </button>
      `).join("");
    }

    function applyRecent(idx) {
      const item = loadRecent()[idx];
      if (!item) return;
      document.getElementById("origin").value = item.origin || "";
      document.getElementById("destination-input").value = (item.dests || []).join(", ");
      runCheck();
    }

    function statusBadge(svc) {
      if (svc.serviceable === true) {
        return `<span class="inline-flex items-center gap-1 text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 shrink-0">✓ Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center gap-1 text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200 shrink-0">✕ Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200 shrink-0">${svc.short_label || "Check Details"}</span>`;
    }

    function renderHighlights(highlights) {
      if (!highlights || !highlights.length) return "";
      return `
        <div class="flex flex-wrap gap-1.5 pt-1">
          ${highlights.map(h => `
            <span class="text-[11px] font-medium px-2 py-0.5 rounded-md bg-[#FAF6F7] border border-[#EDE1E5] text-[#4A2530]">
              ${h}
            </span>
          `).join("")}
        </div>
      `;
    }

    function renderBufferingState(courierCount, pinCount) {
      return `
        <div class="bg-white rounded-2xl border border-[#EDE3E6] p-8 flex flex-col items-center justify-center text-center gap-3 shadow-2xs">
          <div class="flex items-center justify-center gap-2.5 logo-buffer">
            <div class="h-11 w-11 rounded-full bg-[#D89B28] text-[#360B18] flex items-center justify-center brand-serif text-lg font-bold shadow-sm">
              R
            </div>
            <img
              src="/rdp-logo"
              alt="Ramadevi RDP"
              class="h-11 w-11 rounded-full object-cover border border-[#EADDE1] shadow-sm"
            />
          </div>
          <div class="space-y-1">
            <p class="text-sm font-semibold text-[#5A162B]">Ramadevi Food Products</p>
            <p class="text-xs text-slate-500">
              Checking ${courierCount} courier(s) across ${pinCount} pincode(s)...
            </p>
          </div>
        </div>
      `;
    }

    function renderTwoByTwoGrid(destResult, origin, originArea) {
      const area = document.getElementById("results-area");
      const cards = destResult.services.map((svc, idx) => `
        <article class="bg-white rounded-2xl border border-[#EDE3E6] shadow-2xs p-4 flex flex-col justify-between gap-3 hover:border-[#D9C3CA] transition min-w-0">
          <div class="space-y-2">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <span class="text-[10px] font-semibold uppercase tracking-wider text-[#9A6E7B]">0${idx + 1} · ${svc.tag}</span>
                <h2 class="text-sm font-bold text-[#23171B] mt-0.5 truncate">${svc.name}</h2>
              </div>
              ${statusBadge(svc)}
            </div>
            <p class="text-xs text-slate-600 leading-relaxed">${svc.summary || ""}</p>
            ${renderHighlights(svc.highlights)}
          </div>
          <div class="pt-2.5 border-t border-[#F4ECEF] flex items-center justify-between text-[11px] text-slate-400">
            <span>PIN <strong class="text-slate-700">${destResult.destination}</strong></span>
            <span>${svc.from_cache ? "Cached" : "Live"}</span>
          </div>
        </article>
      `).join("");

      const routeLine = origin
        ? `Origin <strong class="text-[#23171B]">${origin}</strong> <span class="text-slate-400">(${originArea})</span> → <strong class="text-[#5A162B]">${destResult.destination}</strong> <span class="text-slate-500">(${destResult.destination_area})</span>`
        : `Destination: <strong class="text-[#5A162B]">${destResult.destination}</strong> <span class="text-slate-500">(${destResult.destination_area})</span>`;

      area.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2 px-1">
          <div class="text-xs sm:text-sm text-slate-700">${routeLine}</div>
          <span class="text-xs text-slate-400">${destResult.services.length} courier(s)</span>
        </div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">${cards}</div>
      `;
    }

    function renderBulkTable(results, activeServices) {
      const area = document.getElementById("results-area");
      const headers = activeServices.map(s =>
        `<th class="px-4 py-3 text-left text-[11px] font-bold uppercase tracking-wider text-[#5A162B] whitespace-nowrap">${s.name}</th>`
      ).join("");

      const rows = results.map(row => {
        const byId = Object.fromEntries((row.services || []).map(s => [s.id, s]));
        const cells = activeServices.map(s => {
          const item = byId[s.id];
          if (!item) return `<td class="px-4 py-3.5 text-xs text-slate-400">—</td>`;
          return `
            <td class="px-4 py-3.5 align-top min-w-[165px]">
              <div class="space-y-1">
                ${statusBadge(item)}
                <div class="text-[11px] text-slate-600 leading-snug">${item.summary || ""}</div>
              </div>
            </td>
          `;
        }).join("");

        return `
          <tr class="border-t border-[#F2E9EC] hover:bg-[#FAF6F7]/80 transition">
            <td class="px-4 py-3.5 align-top whitespace-nowrap">
              <div class="text-sm font-bold text-[#23171B]">${row.destination}</div>
              <div class="text-[11px] text-slate-500">${row.destination_area}</div>
            </td>
            ${cells}
          </tr>
        `;
      }).join("");

      area.innerHTML = `
        <div class="bg-white rounded-2xl border border-[#EDE3E6] shadow-xs overflow-hidden">
          <div class="px-5 py-3.5 border-b border-[#F2E9EC] flex items-center justify-between">
            <h2 class="text-sm font-bold text-[#23171B]">Multi-Pincode Serviceability Table</h2>
            <span class="text-xs font-medium text-slate-500">${results.length} destination pincodes</span>
          </div>
          <div class="overflow-x-auto">
            <table class="w-full border-collapse">
              <thead class="bg-[#FAF6F7] border-b border-[#EDE3E6]">
                <tr>
                  <th class="px-4 py-3 text-left text-[11px] font-bold uppercase tracking-wider text-[#5A162B] whitespace-nowrap">Destination PIN</th>
                  ${headers}
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        </div>
      `;
    }

    async function runCheck() {
      const origin = document.getElementById("origin").value.trim();
      const rawDestInput = document.getElementById("destination-input").value.trim();
      const errBanner = document.getElementById("error-banner");
      const btn = document.getElementById("submit-btn");
      errBanner.classList.add("hidden");

      if (origin && !/^\\d{6}$/.test(origin)) {
        errBanner.textContent = "Origin pincode must be 6 digits, or leave it empty.";
        errBanner.classList.remove("hidden");
        return;
      }

      if (selectedIds.size === 0) {
        errBanner.textContent = "Please select at least one courier to check.";
        errBanner.classList.remove("hidden");
        return;
      }

      if (/[,]\\s*$/.test(rawDestInput)) {
        errBanner.textContent = "Remove the trailing comma at the end, or enter another 6-digit pincode to check.";
        errBanner.classList.remove("hidden");
        return;
      }

      const parts = rawDestInput.split(",").map(p => p.trim());
      if (!rawDestInput || parts.some(p => !/^\\d{6}$/.test(p))) {
        errBanner.textContent = "Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.";
        errBanner.classList.remove("hidden");
        return;
      }

      const destinations = [...new Set(parts)];

      btn.disabled = true;
      document.getElementById("btn-label").textContent = "Checking...";
      document.getElementById("results-area").innerHTML = renderBufferingState(selectedIds.size, destinations.length);

      try {
        const res = await fetch("/api/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            origin,
            destinations,
            services: Array.from(selectedIds),
          }),
        });
        const data = await res.json();

        const summaryEl = document.getElementById("route-summary");
        const summaryText = document.getElementById("summary-text");
        summaryEl.classList.remove("hidden");

        if (data.origin) {
          summaryText.innerHTML = `<span class="text-slate-400">Origin:</span> <strong class="text-[#23171B]">${data.origin}</strong> <span class="text-slate-500">(${data.origin_area})</span>`;
        } else {
          summaryText.innerHTML = `<span class="text-slate-500">Destination-only check</span>`;
        }
        document.getElementById("sum-dest-count").textContent =
          `${(data.results || []).length} pincode(s) · ${selectedIds.size} courier(s)`;

        const activeServices = ALL_SERVICES.filter(s => selectedIds.has(s.id));
        if ((data.results || []).length === 1) {
          renderTwoByTwoGrid(data.results[0], data.origin, data.origin_area);
        } else {
          renderBulkTable(data.results || [], activeServices);
        }
        saveRecent(origin, destinations);
      } catch (err) {
        errBanner.textContent = "Unable to complete serviceability check. Please try again.";
        errBanner.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        renderServiceCheckboxes();
      }
    }

    renderDrawerList();
    renderServiceCheckboxes();
    renderRecent();
  </script>
</body>
</html>
"""
