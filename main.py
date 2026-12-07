import asyncio
import re
import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Ramadevi Food Products · Pincode Service Checker")

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours


class CheckRequest(BaseModel):
    origin: str | None = Field(default="")
    destinations: list[str] = Field(..., min_length=1, max_length=50)
    services: list[str] | None = None


def _clean_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#8377;", "₹")
    return re.sub(r"\s+", " ", text).strip()


def _parse_carrier_details(clean_text: str, carrier_label: str, aliases: list[str]) -> dict[str, Any]:
    """Extracts clean service mode, COD availability, and SLA without noisy page text."""
    snippet = ""
    for alias in aliases:
        for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
            # Take text starting right at the carrier name so preceding page headers are excluded
            candidate = clean_text[m.start() : min(len(clean_text), m.start() + 220)]
            if any(k in candidate.lower() for k in ("serviceable", "cod", "cash on delivery", "sla", "prepaid", "delivery")):
                snippet = candidate
                break
        if snippet:
            break

    if not snippet:
        snippet = clean_text[:220]

    low = snippet.lower()
    serviceable: bool | None = None
    if any(w in low for w in ("not serviceable", "unserviceable", "non-serviceable", "not available")):
        serviceable = False
    elif "serviceable" in low or "available" in low:
        serviceable = True

    # Extract Service Mode (e.g., "Delhivery Standard Surface", "Blue Dart Air Priority")
    mode_match = re.search(
        r"(?:Delhivery|Blue Dart|DTDC|India Post(?:\s*\(Speed Post\))?)\s+([A-Za-z0-9\s/\-\(\)]+?)(?=\s*(?:Serviceable|Not Serviceable|Unserviceable|✅|❌|Cash On Delivery|COD))",
        snippet,
        re.IGNORECASE,
    )
    service_mode = mode_match.group(1).strip(" :-→•") if mode_match else ""

    # Extract COD status
    cod_info = ""
    cod_match = re.search(
        r"(?:Cash On Delivery\s*\(COD\)|COD)\s*:\s*([A-Za-z0-9₹,\s\(\)\-]+?)(?=\s*(?:Estimated|Delivery|SLA|Transit|$))",
        snippet,
        re.IGNORECASE,
    )
    if cod_match:
        cod_info = cod_match.group(1).strip(" :-•")
    elif "prepaid only" in low:
        cod_info = "Prepaid Only"
    elif "cod" in low and "supported" in low:
        cod_info = "COD Available"

    # Extract Estimated Delivery / SLA
    sla_info = ""
    sla_match = re.search(
        r"(?:Estimated Delivery(?:\s*SLA)?|Delivery SLA|SLA)\s*:\s*([0-9\-–to\s]+(?:days?|hrs?|hours?)?)",
        snippet,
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
        readable_summary = f"Delivery available via {carrier_label}"
    elif serviceable is False:
        readable_summary = f"Not serviceable by {carrier_label}"
    else:
        readable_summary = "Coverage details unavailable"

    return {
        "serviceable": serviceable,
        "short_label": "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Check Details"),
        "summary": readable_summary,
        "highlights": [p for p in [service_mode, f"COD: {cod_info}" if cod_info else "", f"Est. {sla_info}" if sla_info else ""] if p],
    }


async def _fetch_pincode_radar(pin: str, client: httpx.AsyncClient) -> tuple[int | None, str, str]:
    url = "https://www.pincoderadar.in/tools/pincode-serviceability"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/html, */*;q=0.9",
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
    if err or status_code != 200:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": f"Could not verify {carrier_label} right now",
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


async def check_shree_maruti(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    url = "https://shreemaruti.com/wp-admin/admin-ajax.php"
    params = {
        "action": "sm_api",
        "ep": "network",
        "pincode": destination,
        "pin": destination,
    }
    if origin:
        params["origin"] = origin
        params["destination"] = destination

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://shreemaruti.com/",
    }
    try:
        resp = await client.get(url, params=params, headers=headers)
        if resp.status_code != 200:
            return {
                "status": "manual_check",
                "serviceable": None,
                "short_label": "Portal Check",
                "summary": "Direct check blocked by carrier gateway (verify on Shree Maruti portal)",
                "highlights": ["Requires portal session"],
            }
        raw_str = resp.text.lower()
        if any(w in raw_str for w in ("not serviceable", "unserviceable", '"serviceable":false', '"serviceable": false')):
            return {
                "status": "checked",
                "serviceable": False,
                "short_label": "Not Serviceable",
                "summary": "Not serviceable via Shree Maruti network",
                "highlights": [],
            }
        if any(w in raw_str for w in ("serviceable", '"serviceable":true', '"serviceable": true', "branch", "center")):
            return {
                "status": "checked",
                "serviceable": True,
                "short_label": "Serviceable",
                "summary": "Covered under Shree Maruti branch network",
                "highlights": ["Network Active"],
            }
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Portal Check",
            "summary": "Verify pincode directly on Shree Maruti network locator",
            "highlights": [],
        }
    except Exception:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": "Could not reach Shree Maruti network service",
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
        "status_note": "Configured · Direct Network Check",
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

                # Prefer town/taluk name (e.g., Proddatur for 516360) over broad district name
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
) -> dict[str, Any]:
    cache_key = (origin or "ANY", destination)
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

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        origin_area = await resolve_pincode_area(origin, client) if origin else ""
        tasks = [
            evaluate_single_destination(origin, dest, selected_services, client)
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
  </style>
</head>
<body class="bg-[#FAF7F5] text-[#23171B] min-h-screen antialiased">

  <!-- Deep Maroon Brand Hero Header -->
  <div class="relative overflow-hidden bg-gradient-to-br from-[#61182E] via-[#4D1224] to-[#360B18] text-white pb-24 pt-7 px-4 sm:px-8">
    <!-- Subtle Decorative Ring -->
    <div class="pointer-events-none absolute -right-24 -top-20 h-80 w-80 rounded-full border-[26px] border-white/[0.05]"></div>

    <div class="max-w-5xl mx-auto relative z-10 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
      <div class="flex items-center gap-3.5">
        <div class="h-11 w-11 rounded-full bg-[#D89B28] text-[#360B18] flex items-center justify-center brand-serif text-xl font-bold shadow-md shrink-0">
          R
        </div>
        <div>
          <h1 class="brand-serif text-xl sm:text-2xl font-semibold tracking-tight text-white">
            Ramadevi Food Products
          </h1>
          <p class="text-xs text-[#F3C88B] font-medium tracking-wide">
            Pincode Service Checker
          </p>
        </div>
      </div>

      <!-- Expandable Carriers Status Drawer Trigger -->
      <div class="relative self-start sm:self-auto">
        <button
          id="carriers-status-btn"
          type="button"
          onclick="toggleCarriersDrawer()"
          class="inline-flex items-center gap-2.5 px-4 py-2 rounded-full bg-white/10 hover:bg-white/15 border border-white/15 text-xs font-medium text-white backdrop-blur-xs transition cursor-pointer"
        >
          <span class="h-2 w-2 rounded-full bg-emerald-400"></span>
          <span>Configured: 6 Carriers Live</span>
          <span id="drawer-chevron" class="text-white/70 text-[10px] transition-transform">▼</span>
        </button>

        <!-- Expanded Carriers Panel -->
        <div
          id="carriers-drawer"
          class="hidden sm:absolute right-0 mt-2.5 w-full sm:w-80 rounded-2xl bg-white text-slate-900 shadow-xl border border-[#EADFE2] p-4 z-30 space-y-2.5"
        >
          <div class="flex items-center justify-between border-b border-slate-100 pb-2">
            <span class="text-xs font-bold uppercase tracking-wider text-[#5A162B]">Active Courier Integrations</span>
            <span class="text-[11px] font-medium text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">6 / 6 Online</span>
          </div>
          <div id="drawer-carrier-list" class="space-y-2"></div>
        </div>
      </div>
    </div>
  </div>

  <!-- Main Floating Console Container -->
  <main class="max-w-5xl mx-auto px-4 sm:px-8 -mt-16 pb-14 space-y-6 relative z-20">

    <!-- Elevated Search & Courier Selector Card -->
    <section class="bg-white rounded-3xl border border-[#EDE3E6] shadow-[0_14px_40px_-15px_rgba(77,18,36,0.14)] p-5 sm:p-8 space-y-6">

      <!-- Mode Switcher Pills + Optional Origin -->
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div class="inline-flex rounded-full bg-[#F6F0F2] p-1 border border-[#EADDE1] self-start">
          <button
            id="tab-single"
            type="button"
            onclick="setMode('single')"
            class="inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold bg-white text-[#5A162B] shadow-2xs transition cursor-pointer"
          >
            <span>📍</span> One pincode
          </button>
          <button
            id="tab-bulk"
            type="button"
            onclick="setMode('bulk')"
            class="inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold text-slate-600 hover:text-[#5A162B] transition cursor-pointer"
          >
            <span>☰</span> Many pincodes
          </button>
        </div>

        <!-- Optional Origin Field -->
        <div class="flex items-center gap-2">
          <label for="origin" class="text-xs font-medium text-slate-500 whitespace-nowrap">
            Origin PIN <span class="text-slate-400">(Optional)</span>:
          </label>
          <input
            id="origin"
            type="text"
            inputmode="numeric"
            maxlength="6"
            placeholder="e.g. 516360"
            class="w-32 h-9 px-3 rounded-xl bg-[#FAF6F7] border border-[#E4D5D9] text-xs font-semibold tracking-wider text-slate-800 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/30 focus:border-[#5A162B] transition"
          />
        </div>
      </div>

      <!-- Primary Destination Input Bar -->
      <div class="flex flex-col md:flex-row items-stretch gap-3">
        <!-- Single Destination Input -->
        <div id="single-dest-wrap" class="flex-1 relative">
          <span class="absolute left-4 top-1/2 -translate-y-1/2 text-[#8C5B69] text-base">📍</span>
          <input
            id="destination-single"
            type="text"
            inputmode="numeric"
            maxlength="6"
            value="516360"
            placeholder="0 0 0 0 0 0"
            onkeydown="if(event.key==='Enter') runCheck()"
            class="w-full h-14 pl-11 pr-4 rounded-2xl bg-[#FAF6F7] border border-[#E5D6DA] text-lg font-semibold tracking-[0.22em] text-[#2B171D] placeholder:text-[#D5C3C8] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B] transition"
          />
        </div>

        <!-- Many Pincodes Input -->
        <div id="bulk-dest-wrap" class="hidden flex-1">
          <textarea
            id="destination-bulk"
            rows="2"
            placeholder="Enter multiple 6-digit pincodes separated by comma, space, or new line (e.g. 516360, 516001, 500001)"
            class="w-full p-3.5 rounded-2xl bg-[#FAF6F7] border border-[#E5D6DA] text-sm font-medium tracking-wider text-[#2B171D] placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B] transition"
          >516360, 516001, 500001</textarea>
        </div>

        <button
          id="submit-btn"
          type="button"
          onclick="runCheck()"
          class="h-14 px-8 rounded-2xl bg-[#5A162B] hover:bg-[#471021] disabled:opacity-50 text-white text-sm font-semibold shadow-sm transition cursor-pointer shrink-0"
        >
          <span id="btn-label">Check</span>
        </button>
      </div>

      <p class="text-xs text-slate-400 -mt-3">
        Enter a 6-digit destination pincode to check delivery availability, COD support, and transit estimates.
      </p>

      <!-- Couriers to Check Selector -->
      <div class="pt-4 border-t border-[#F2E9EC] space-y-3">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="text-xs font-bold text-[#2B171D]">Couriers to check</span>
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

        <div id="service-checkboxes" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5"></div>
      </div>

      <!-- Error Banner -->
      <div id="error-banner" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs font-medium text-rose-700"></div>

      <!-- Recent Lookups -->
      <div id="recent-wrap" class="hidden pt-3 border-t border-[#F2E9EC] flex flex-wrap items-center gap-2">
        <span class="text-xs text-slate-400 mr-1">Recent checks:</span>
        <div id="recent-list" class="flex flex-wrap gap-1.5"></div>
      </div>
    </section>

    <!-- Location & Summary Strip -->
    <section id="route-summary" class="hidden bg-white rounded-2xl border border-[#EDE3E6] px-5 py-3.5 flex flex-wrap items-center justify-between gap-3 shadow-2xs">
      <div id="summary-text" class="flex flex-wrap items-center gap-2 text-xs sm:text-sm text-slate-700"></div>
      <span id="sum-dest-count" class="text-[11px] font-semibold px-3 py-1 rounded-full bg-[#F6F0F2] text-[#5A162B]"></span>
    </section>

    <!-- Results Area (Cards for Single Pincode, Matrix Table for Many Pincodes) -->
    <section id="results-area" class="space-y-4"></section>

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

    const RECENT_KEY = "ramadevi_psc_recent_v1";
    let currentMode = "single";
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
          <label class="flex items-center gap-2.5 px-3 py-2.5 rounded-2xl border ${
            checked
              ? "border-[#5A162B] bg-[#5A162B] text-white shadow-2xs"
              : "border-[#E9DCE0] bg-[#FAF6F7] text-slate-700 hover:bg-[#F3EAED]"
          } transition cursor-pointer select-none">
            <input
              type="checkbox"
              ${checked ? "checked" : ""}
              onchange="toggleService('${svc.id}', this.checked)"
              class="h-4 w-4 rounded accent-[#D89B28] cursor-pointer"
            />
            <div class="min-w-0">
              <div class="text-xs font-semibold truncate">${svc.name}</div>
              <div class="text-[10px] ${checked ? "text-[#F3C88B]" : "text-slate-400"} truncate">${svc.tag}</div>
            </div>
          </label>
        `;
      }).join("");

      document.getElementById("selected-count-pill").textContent = `${selectedIds.size} of ${ALL_SERVICES.length} selected`;
      document.getElementById("btn-label").textContent = selectedIds.size ? "Check" : "Select Courier";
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

    function setMode(mode) {
      currentMode = mode;
      const tabSingle = document.getElementById("tab-single");
      const tabBulk = document.getElementById("tab-bulk");
      const singleWrap = document.getElementById("single-dest-wrap");
      const bulkWrap = document.getElementById("bulk-dest-wrap");

      if (mode === "single") {
        tabSingle.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold bg-white text-[#5A162B] shadow-2xs transition cursor-pointer";
        tabBulk.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold text-slate-600 hover:text-[#5A162B] transition cursor-pointer";
        singleWrap.classList.remove("hidden");
        bulkWrap.classList.add("hidden");
      } else {
        tabBulk.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold bg-white text-[#5A162B] shadow-2xs transition cursor-pointer";
        tabSingle.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-full text-xs font-semibold text-slate-600 hover:text-[#5A162B] transition cursor-pointer";
        bulkWrap.classList.remove("hidden");
        singleWrap.classList.add("hidden");
      }
    }

    function loadRecent() {
      try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
      catch { return []; }
    }

    function saveRecent(origin, dests) {
      const base = dests.length === 1 ? dests[0] : `${dests.length} pincodes`;
      const label = origin ? `${origin} → ${base}` : base;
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
          class="text-xs px-3 py-1 rounded-full bg-[#FAF6F7] hover:bg-[#F2E9EC] border border-[#E7D8DD] text-[#5A162B] font-medium transition cursor-pointer"
        >
          ${r.label}
        </button>
      `).join("");
    }

    function applyRecent(idx) {
      const item = loadRecent()[idx];
      if (!item) return;
      document.getElementById("origin").value = item.origin || "";
      if (item.dests.length > 1) {
        setMode("bulk");
        document.getElementById("destination-bulk").value = item.dests.join(", ");
      } else {
        setMode("single");
        document.getElementById("destination-single").value = item.dests[0] || "";
      }
      runCheck();
    }

    function statusBadge(svc) {
      if (svc.serviceable === true) {
        return `<span class="inline-flex items-center gap-1 text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">✓ Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center gap-1 text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200">✕ Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200">${svc.short_label || "Portal Check"}</span>`;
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

    function renderSingleCards(destResult, origin, originArea) {
      const area = document.getElementById("results-area");
      const cards = destResult.services.map((svc, idx) => `
        <article class="bg-white rounded-2xl border border-[#EDE3E6] shadow-2xs p-5 flex flex-col justify-between gap-4 hover:border-[#D9C3CA] transition">
          <div class="space-y-2.5">
            <div class="flex items-start justify-between gap-2">
              <div>
                <span class="text-[11px] font-semibold uppercase tracking-wider text-[#9A6E7B]">0${idx + 1} · ${svc.tag}</span>
                <h2 class="text-base font-bold text-[#23171B] mt-0.5">${svc.name}</h2>
              </div>
              ${statusBadge(svc)}
            </div>
            <p class="text-xs text-slate-600 leading-relaxed">${svc.summary || ""}</p>
            ${renderHighlights(svc.highlights)}
          </div>
          <div class="pt-3 border-t border-[#F4ECEF] flex items-center justify-between text-[11px] text-slate-400">
            <span>PIN <strong class="text-slate-700">${destResult.destination}</strong></span>
            <span>${svc.from_cache ? "Cached" : "Live status"}</span>
          </div>
        </article>
      `).join("");

      const routeLine = origin
        ? `Route: <strong class="text-[#23171B]">${origin}</strong> <span class="text-slate-400">(${originArea})</span> → <strong class="text-[#5A162B]">${destResult.destination}</strong> <span class="text-slate-500">(${destResult.destination_area})</span>`
        : `Destination: <strong class="text-[#5A162B]">${destResult.destination}</strong> <span class="text-slate-500">(${destResult.destination_area})</span>`;

      area.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2 px-1">
          <div class="text-xs sm:text-sm text-slate-700">${routeLine}</div>
          <span class="text-xs text-slate-400">${destResult.services.length} courier(s) checked</span>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">${cards}</div>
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
            <td class="px-4 py-3.5 align-top min-w-[175px]">
              <div class="space-y-1.5">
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
        <div class="bg-white rounded-3xl border border-[#EDE3E6] shadow-xs overflow-hidden">
          <div class="px-5 py-4 border-b border-[#F2E9EC] flex items-center justify-between">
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

      let rawTokens = [];
      if (currentMode === "single") {
        rawTokens = [document.getElementById("destination-single").value.trim()];
      } else {
        rawTokens = document.getElementById("destination-bulk").value
          .split(/[\\s,;]+/)
          .map(t => t.trim())
          .filter(Boolean);
      }

      const destinations = [...new Set(rawTokens.filter(t => /^\\d{6}$/.test(t)))];
      if (!destinations.length) {
        errBanner.textContent = "Please enter at least one valid 6-digit destination pincode.";
        errBanner.classList.remove("hidden");
        return;
      }

      btn.disabled = true;
      document.getElementById("btn-label").textContent = "Checking...";
      document.getElementById("results-area").innerHTML = `
        <div class="bg-white rounded-2xl border border-[#EDE3E6] p-6 text-xs text-slate-500 animate-pulse">
          Checking ${selectedIds.size} selected courier(s) across ${destinations.length} pincode(s)...
        </div>
      `;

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
          summaryText.innerHTML = `<span class="text-slate-400">Dispatching from</span> <strong class="text-[#23171B]">${data.origin}</strong> <span class="text-slate-500">(${data.origin_area})</span>`;
        } else {
          summaryText.innerHTML = `<span class="text-slate-500">Destination-only lookup · No origin filter applied</span>`;
        }
        document.getElementById("sum-dest-count").textContent =
          `${(data.results || []).length} pincode(s) · ${selectedIds.size} courier(s)`;

        const activeServices = ALL_SERVICES.filter(s => selectedIds.has(s.id));
        if (currentMode === "single" && (data.results || []).length === 1) {
          renderSingleCards(data.results[0], data.origin, data.origin_area);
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
