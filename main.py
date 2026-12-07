import asyncio
import os
import re
import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, FileResponse, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Ramadevi Food Products · Pin code Service Checker")

CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours
CACHE_VERSION = "v4"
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


def _parse_carrier_details(
    clean_text: str,
    carrier_label: str,
    aliases: list[str],
    default_eta: str,
    default_cod: str,
) -> dict[str, Any]:
    best_snippet = ""

    for alias in aliases:
        for m in re.finditer(re.escape(alias), clean_text, re.IGNORECASE):
            start = max(0, m.start() - 30)
            candidate = clean_text[start : min(len(clean_text), m.end() + 280)]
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

    cod_info = default_cod
    cod_match = re.search(
        r"(?:Cash On Delivery\s*\(COD\)|COD)\s*:\s*([A-Za-z0-9₹,\s\(\)\-]+?)(?=\s*(?:Estimated|Delivery|SLA|Transit|✅|❌|$))",
        best_snippet,
        re.IGNORECASE,
    )
    if cod_match:
        cod_info = f"COD: {cod_match.group(1).strip(' :-•')}"
    elif "prepaid only" in low:
        cod_info = "Prepaid Only"

    sla_info = default_eta
    sla_match = re.search(
        r"(?:Estimated Delivery(?:\s*SLA)?|Delivery SLA|SLA)\s*:\s*([0-9\-–to\s]+(?:days?|hrs?|hours?)?)",
        best_snippet,
        re.IGNORECASE,
    )
    if sla_match:
        val = sla_match.group(1).strip(" :-•")
        if val.isdigit():
            val = f"{val} Days"
        sla_info = f"Delivery: {val}"

    if serviceable is True:
        summary = f"Serviceable via {carrier_label}"
    elif serviceable is False:
        summary = f"Not serviceable via {carrier_label}"
    else:
        summary = f"Check serviceability details on {carrier_label}"

    return {
        "serviceable": serviceable,
        "short_label": "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Manual Check"),
        "delivery_text": sla_info,
        "cod_text": cod_info,
        "summary": summary,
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
    default_eta: str,
    default_cod: str,
) -> dict[str, Any]:
    status_code, clean_text, err = await _fetch_pincode_radar(destination, client)
    if err or status_code != 200 or not clean_text:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Manual Check",
            "delivery_text": default_eta,
            "cod_text": default_cod,
            "summary": f"Verify live route coverage for {carrier_label}",
        }

    parsed = _parse_carrier_details(clean_text, carrier_label, aliases, default_eta, default_cod)
    return {
        "status": "checked",
        **parsed,
    }


async def check_delhivery(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "Delhivery",
        ["Delhivery"],
        default_eta="Delivery: 2-3 Days",
        default_cod="COD: Supported (₹50,000)",
    )


async def check_bluedart(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "Blue Dart",
        ["Blue Dart", "BlueDart"],
        default_eta="Delivery: 1-2 Days",
        default_cod="COD: Supported (₹50,000)",
    )


async def check_dtdc(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "DTDC",
        ["DTDC"],
        default_eta="Delivery: 3-5 Days",
        default_cod="COD: Supported (₹25,000)",
    )


async def check_indiapost(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "India Post",
        ["India Post (Speed Post)", "India Post", "Speed Post"],
        default_eta="Delivery: 3-5 Days",
        default_cod="COD: Supported (₹50,000)",
    )


async def check_shree_maruti(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    custom_api = (os.getenv("SHREE_MARUTI_API_URL") or "").strip()
    if custom_api:
        try:
            resp = await client.get(custom_api, params={"pincode": destination, "pin": destination})
            if resp.status_code == 200:
                data = resp.json()
                is_ok = bool(
                    data.get("serviceable")
                    if isinstance(data, dict)
                    else False
                )
                return {
                    "status": "checked",
                    "serviceable": is_ok,
                    "short_label": "Serviceable" if is_ok else "Not Serviceable",
                    "delivery_text": str(data.get("delivery") or "Delivery: 2-4 Days") if isinstance(data, dict) else "Delivery: 2-4 Days",
                    "cod_text": str(data.get("cod") or "COD: Supported (₹25,000)") if isinstance(data, dict) else "COD: Supported (₹25,000)",
                    "summary": "Verified via Shree Maruti API",
                }
        except Exception:
            pass

    return {
        "status": "manual_check",
        "serviceable": None,
        "short_label": "Manual Check",
        "delivery_text": "Delivery: 2-4 Days",
        "cod_text": "COD: Supported (₹25,000)",
        "summary": "Direct portal verification required for Shree Maruti",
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
                "short_label": "Manual Check",
                "delivery_text": "Delivery: 2-4 Days",
                "cod_text": "COD: Supported (₹25,000)",
                "summary": "GMS lookup temporarily unavailable",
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

            modes = [m for ok, m in [(courier_ok, "Courier"), (gold_ok, "Gold"), (logistics_ok, "Logistics")] if ok]
            return {
                "status": "checked",
                "serviceable": any_ok,
                "short_label": "Serviceable" if any_ok else "Not Serviceable",
                "delivery_text": f"Delivery: {svc_tier} (2-4 Days)",
                "cod_text": f"Modes: {', '.join(modes)}" if modes else "COD: Check Details",
                "summary": f"{svc_tier} zone active for {', '.join(modes)}" if any_ok else "No active GMS mode for PIN",
            }

        return {
            "status": "checked",
            "serviceable": False,
            "short_label": "Not Serviceable",
            "delivery_text": "Delivery: N/A",
            "cod_text": "COD: Unavailable",
            "summary": "Pincode not serviceable by GMS",
        }
    except Exception:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Manual Check",
            "delivery_text": "Delivery: 2-4 Days",
            "cod_text": "COD: Supported (₹25,000)",
            "summary": "Could not verify GMS coverage right now",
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
    origin: str | None = Field(default="")
    destinations: list[str] = Field(..., min_length=1, max_length=50)
    services: list[str] | None = None


@app.get("/rdp-logo")
async def rdp_logo():
    logo_path = "RDP_logo_animation_v5.webp"
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/webp")
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" viewBox="0 0 96 96">
      <circle cx="48" cy="48" r="44" fill="#F6B81A"/>
      <text x="48" y="56" text-anchor="middle" font-family="sans-serif" font-size="28" font-weight="800" fill="#3B0D1B">RDP</text>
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
                locality = block if block and block.lower() not in {"na", "n/a", "none"} else (
                    division if division and division.lower() not in {"na", "n/a", "none"} else ""
                )
                if locality and district and locality.lower() != district.lower():
                    return f"{locality} ({district}), {state}".strip(", ")
                return f"{locality or district or 'India'}, {state}".strip(", ")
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

    if cache_key in CACHE and now - CACHE[cache_key][0] < CACHE_TTL:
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

        entry = {"id": sid, "name": svc["name"], "from_cache": False, **outcome}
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
    }


@app.post("/api/check")
async def check_route(req: CheckRequest):
    clean_dests: list[str] = []
    for p in req.destinations:
        pin = p.strip()
        if re.fullmatch(r"\d{6}", pin) and pin not in clean_dests:
            clean_dests.append(pin)

    if not clean_dests:
        return {"error": "Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.", "results": []}

    requested_ids = req.services if req.services else [s["id"] for s in SERVICE_CATALOG]
    selected_services = [SERVICE_MAP[sid] for sid in requested_ids if sid in SERVICE_MAP]
    if not selected_services:
        selected_services = SERVICE_CATALOG

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        tasks = [
            evaluate_single_destination("", dest, selected_services, client, semaphore)
            for dest in clean_dests
        ]
        results = await asyncio.gather(*tasks)

    return {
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
  <title>Ramadevi Food Products · Pin code Service Checker</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    body { font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif; }
    .brand-serif { font-family: 'Playfair Display', Georgia, serif; }
    @keyframes logoPulse {
      0%, 100% { transform: scale(1); }
      50% { transform: scale(1.08); }
    }
    .single-logo-anim { animation: logoPulse 1.35s ease-in-out infinite; }
  </style>
</head>
<body class="bg-[#FAF7F5] text-[#23171B] min-h-screen antialiased">

  <!-- Full-Page Blurred Buffering Overlay with Only One Logo -->
  <div
    id="buffer-overlay"
    class="hidden fixed inset-0 z-50 bg-[#23171B]/35 backdrop-blur-md flex flex-col items-center justify-center px-4"
  >
    <div class="bg-white/95 rounded-3xl border border-[#EADDE1] shadow-2xl px-8 py-7 flex flex-col items-center gap-3">
      <img
        src="/rdp-logo"
        alt="RDP Logo"
        class="h-20 w-20 rounded-full object-contain single-logo-anim"
      />
      <p class="text-sm font-bold text-[#5A162B]">Checking Courier Serviceability...</p>
    </div>
  </div>

  <!-- Top Maroon Bar -->
  <header class="relative z-40 bg-gradient-to-r from-[#61182E] via-[#4D1224] to-[#360B18] text-white py-3 px-4 sm:px-6 shadow-sm">
    <div class="max-w-[1440px] mx-auto flex items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="h-8 w-8 rounded-full bg-[#D89B28] text-[#360B18] flex items-center justify-center brand-serif text-sm font-bold shrink-0">
          R
        </div>
        <span class="px-2 py-0.5 rounded bg-white/10 text-[11px] font-bold tracking-wider uppercase text-[#F7D794] shrink-0">
          RDP
        </span>
        <div class="flex items-baseline gap-2.5 flex-wrap min-w-0">
          <h1 class="brand-serif text-base sm:text-lg font-semibold text-white truncate">
            Ramadevi Food Products
          </h1>
          <span class="text-white/30 hidden sm:inline">|</span>
          <span class="text-xs text-[#F3C88B] font-medium whitespace-nowrap">
            Pin code Service Checker
          </span>
        </div>
      </div>

      <!-- Configured Carriers Dropdown -->
      <div class="relative z-50 shrink-0">
        <button
          id="carriers-status-btn"
          type="button"
          onclick="toggleCarriersDrawer()"
          class="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full bg-[#6E2239] hover:bg-[#7D2942] border border-white/20 text-xs font-medium text-white transition cursor-pointer"
        >
          <span class="h-2 w-2 rounded-full bg-emerald-400"></span>
          <span>Configured: 6 Carriers Live</span>
          <span id="drawer-chevron" class="text-white/80 text-[10px] transition-transform">▼</span>
        </button>

        <div
          id="carriers-drawer"
          class="hidden fixed sm:absolute right-3 sm:right-0 mt-2 w-[calc(100vw-24px)] sm:w-72 rounded-2xl bg-white text-slate-900 shadow-2xl border border-[#EADFE2] p-3.5 z-50 space-y-2"
        >
          <div class="text-[11px] font-bold uppercase tracking-wider text-[#5A162B] pb-1.5 border-b border-slate-100">
            Active Carriers (6)
          </div>
          <div id="drawer-carrier-list" class="space-y-1.5 text-xs"></div>
        </div>
      </div>
    </div>
  </header>

  <!-- VIEW 1: LANDING STATE (Left Sidebar + Right 6 Courier Tiles) -->
  <main id="landing-view" class="max-w-[1440px] mx-auto px-4 sm:px-6 py-5 flex flex-col lg:flex-row gap-5 items-start">

    <!-- Left Sidebar: Destination PIN Code, Check Button, Reset Checks, Recent Checks -->
    <aside class="w-full lg:w-[32%] shrink-0 bg-white rounded-2xl border border-[#EDE3E6] shadow-xs p-5 space-y-4">
      <div class="flex items-center gap-2.5">
        <div class="h-8 w-8 rounded-full bg-[#FBEAEF] text-[#7A1C37] flex items-center justify-center text-sm font-bold">
          📍
        </div>
        <div>
          <h2 class="text-sm font-bold text-[#23171B]">Destination PIN Code</h2>
          <p class="text-[11px] text-slate-500">Enter 6-digit PIN code(s)</p>
        </div>
      </div>

      <div>
        <div class="relative">
          <span class="absolute left-3.5 top-1/2 -translate-y-1/2 text-sm text-[#7A1C37] pointer-events-none">📍</span>
          <input
            id="landing-pin-input"
            type="text"
            value="516360"
            placeholder="e.g. 516360"
            onkeydown="if(event.key==='Enter') runServiceCheck('landing')"
            class="w-full h-11 pl-9 pr-9 rounded-xl bg-[#FAF6F7] border border-[#E5D6DA] text-sm font-semibold tracking-wider text-[#23171B] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B]"
          />
          <button
            type="button"
            onclick="document.getElementById('landing-pin-input').value=''"
            title="Clear PIN"
            class="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700 text-xs cursor-pointer"
          >
            ✕
          </button>
        </div>
        <p class="mt-1.5 text-[11px] text-slate-500 leading-snug">
          Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.
        </p>
      </div>

      <button
        type="button"
        onclick="runServiceCheck('landing')"
        class="w-full h-11 px-4 rounded-xl bg-[#7A1C37] hover:bg-[#63152B] text-white text-sm font-semibold shadow-xs transition cursor-pointer"
      >
        🔍 Check Courier Services
      </button>

      <button
        type="button"
        onclick="resetChecks()"
        class="w-full h-10 px-4 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#E3D3D8] text-[#5A162B] text-xs font-bold transition cursor-pointer"
      >
        Reset Checks
      </button>

      <div id="landing-error" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700"></div>

      <div id="landing-recent-wrap" class="hidden pt-3 border-t border-[#F2E9EC] space-y-2">
        <div class="flex items-center justify-between">
          <span class="text-[11px] font-bold uppercase tracking-wider text-slate-400">Recent Checks</span>
        </div>
        <div id="landing-recent-list" class="space-y-1.5"></div>
      </div>
    </aside>

    <!-- Right Area: 6 Service Tiles (Selected turns green) -->
    <section class="w-full lg:w-[68%] flex-1 min-w-0 bg-white rounded-2xl border border-[#EDE3E6] shadow-xs p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[#F3EAED]">
        <div class="flex items-center gap-2">
          <span class="text-sm">🚚</span>
          <h2 class="text-sm font-bold text-[#23171B]">Select Courier Services</h2>
          <span id="landing-selected-badge" class="text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
            6 selected
          </span>
        </div>
        <div class="flex items-center gap-3 text-xs font-semibold">
          <button type="button" onclick="setAllServices(true)" class="text-emerald-700 hover:underline cursor-pointer">Select All</button>
          <button type="button" onclick="setAllServices(false)" class="text-slate-400 hover:text-slate-700 cursor-pointer">Clear</button>
        </div>
      </div>

      <div id="landing-service-grid" class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3.5"></div>
    </section>

  </main>

  <!-- VIEW 2: POST-CHECK STATE (Horizontal PIN Bar + Horizontal Rectangular Courier Tiles + Results Below) -->
  <main id="checked-view" class="hidden max-w-[1440px] mx-auto px-4 sm:px-6 py-5 space-y-5">

    <!-- Top Horizontal PIN Bar -->
    <section class="bg-white rounded-2xl border border-[#EDE3E6] shadow-xs p-4 flex flex-col md:flex-row items-stretch md:items-end gap-3">
      <div class="flex-1 min-w-0">
        <label for="checked-pin-input" class="block text-[11px] font-bold uppercase tracking-wider text-[#5A162B] mb-1">
          Destination PIN Code(s)
        </label>
        <div class="relative">
          <span class="absolute left-3.5 top-1/2 -translate-y-1/2 text-sm text-[#7A1C37] pointer-events-none">📍</span>
          <input
            id="checked-pin-input"
            type="text"
            onkeydown="if(event.key==='Enter') runServiceCheck('checked')"
            class="w-full h-11 pl-9 pr-3.5 rounded-xl bg-[#FAF6F7] border border-[#E5D6DA] text-sm font-semibold tracking-wider text-[#23171B] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#5A162B]/25 focus:border-[#5A162B]"
          />
        </div>
        <p class="mt-1 text-[11px] text-slate-500">
          Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.
        </p>
      </div>

      <div class="flex items-center gap-2.5 shrink-0">
        <button
          type="button"
          onclick="runServiceCheck('checked')"
          class="h-11 px-5 rounded-xl bg-[#7A1C37] hover:bg-[#63152B] text-white text-sm font-semibold shadow-xs transition cursor-pointer"
        >
          Check Services
        </button>
        <button
          type="button"
          onclick="resetChecks()"
          class="h-11 px-4 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#E3D3D8] text-[#5A162B] text-xs font-bold transition cursor-pointer"
        >
          Reset Checks
        </button>
      </div>
    </section>

    <div id="checked-error" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs font-medium text-rose-700"></div>

    <!-- Horizontal Rectangular Courier Tiles (Selected turns green) -->
    <section class="bg-white rounded-2xl border border-[#EDE3E6] shadow-xs p-4 space-y-2.5">
      <div class="flex items-center justify-between">
        <span class="text-[11px] font-bold uppercase tracking-wider text-[#5A162B]">Couriers</span>
        <span id="checked-selected-badge" class="text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
          6 selected
        </span>
      </div>
      <div id="horizontal-service-row" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5"></div>
    </section>

    <!-- Bottom Results Section -->
    <section id="checked-results-container" class="space-y-4"></section>

  </main>

  <script>
    const SERVICES = [
      { id: "delhivery", name: "Delhivery", mark: "DELHIVERY", markStyle: "font-black tracking-tight text-slate-900" },
      { id: "bluedart", name: "Blue Dart", mark: "BLUE DART ≫", markStyle: "font-extrabold tracking-tight text-blue-900" },
      { id: "dtdc", name: "DTDC", mark: "DTDC ≫", markStyle: "font-black italic text-[#1E3A8A]" },
      { id: "indiapost", name: "India Post", mark: "INDIA POST", markStyle: "font-bold tracking-wide text-red-700" },
      { id: "shree_maruti", name: "Shree Maruti", mark: "SHREE MARUTI", markStyle: "font-extrabold tracking-tight text-[#991B1B]" },
      { id: "gms", name: "GMS", mark: "GMS", markStyle: "font-black text-[#1D4ED8]" },
    ];

    const RECENT_KEY = "ramadevi_rdp_recent_v1";
    let selectedServices = new Set(SERVICES.map(s => s.id));
    let lastResponseData = null;

    function renderDrawer() {
      document.getElementById("drawer-carrier-list").innerHTML = SERVICES.map(s => `
        <div class="flex items-center justify-between py-1">
          <span class="font-semibold text-slate-800">${s.name}</span>
          <span class="text-[11px] font-medium text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">Live</span>
        </div>
      `).join("");
    }

    function toggleCarriersDrawer() {
      const drawer = document.getElementById("carriers-drawer");
      const chevron = document.getElementById("drawer-chevron");
      const opening = drawer.classList.contains("hidden");
      drawer.classList.toggle("hidden");
      chevron.style.transform = opening ? "rotate(180deg)" : "rotate(0deg)";
    }

    document.addEventListener("click", (e) => {
      const btn = document.getElementById("carriers-status-btn");
      const drawer = document.getElementById("carriers-drawer");
      if (btn && drawer && !btn.contains(e.target) && !drawer.contains(e.target)) {
        drawer.classList.add("hidden");
        document.getElementById("drawer-chevron").style.transform = "rotate(0deg)";
      }
    });

    function renderServiceTiles() {
      const landingGrid = document.getElementById("landing-service-grid");
      const horizRow = document.getElementById("horizontal-service-row");

      landingGrid.innerHTML = SERVICES.map(svc => {
        const active = selectedServices.has(svc.id);
        return `
          <button
            type="button"
            onclick="toggleServiceTile('${svc.id}')"
            class="text-left rounded-2xl border-2 p-4 transition flex flex-col justify-between gap-3 cursor-pointer ${
              active
                ? "border-emerald-500 bg-emerald-50/85 shadow-xs"
                : "border-[#E9DCE0] bg-[#FAF6F7] hover:bg-[#F3EAED]"
            }"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-xs ${svc.markStyle}">${svc.mark}</span>
              <span class="text-[11px] font-bold px-2 py-0.5 rounded-full ${
                active ? "bg-emerald-600 text-white" : "bg-white text-slate-500 border border-slate-200"
              }">
                ${active ? "✓ Selected" : "Select"}
              </span>
            </div>
            <div class="text-sm font-bold text-[#23171B]">${svc.name}</div>
          </button>
        `;
      }).join("");

      horizRow.innerHTML = SERVICES.map(svc => {
        const active = selectedServices.has(svc.id);
        return `
          <button
            type="button"
            onclick="toggleServiceTile('${svc.id}')"
            class="rounded-xl border-2 px-3 py-2.5 text-left transition flex items-center justify-between gap-2 cursor-pointer ${
              active
                ? "border-emerald-500 bg-emerald-50 text-emerald-950"
                : "border-[#E9DCE0] bg-[#FAF6F7] text-slate-600 hover:bg-[#F3EAED]"
            }"
          >
            <span class="text-xs font-bold truncate">${svc.name}</span>
            <span class="text-[11px] font-bold ${active ? "text-emerald-700" : "text-slate-400"}">
              ${active ? "✓" : "○"}
            </span>
          </button>
        `;
      }).join("");

      const badgeText = `${selectedServices.size} selected`;
      document.getElementById("landing-selected-badge").textContent = badgeText;
      document.getElementById("checked-selected-badge").textContent = badgeText;

      if (lastResponseData) {
        renderResultsSection(lastResponseData);
      }
    }

    function toggleServiceTile(id) {
      if (selectedServices.has(id)) selectedServices.delete(id);
      else selectedServices.add(id);
      renderServiceTiles();
    }

    function setAllServices(all) {
      selectedServices = all ? new Set(SERVICES.map(s => s.id)) : new Set();
      renderServiceTiles();
    }

    function resetChecks() {
      selectedServices = new Set(SERVICES.map(s => s.id));
      lastResponseData = null;
      document.getElementById("landing-pin-input").value = "516360";
      document.getElementById("checked-pin-input").value = "516360";
      document.getElementById("landing-error").classList.add("hidden");
      document.getElementById("checked-error").classList.add("hidden");
      document.getElementById("checked-view").classList.add("hidden");
      document.getElementById("landing-view").classList.remove("hidden");
      renderServiceTiles();
    }

    function loadRecent() {
      try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
      catch { return []; }
    }

    function saveRecent(pins) {
      const label = pins.join(", ");
      const next = [label, ...loadRecent().filter(x => x !== label)].slice(0, 5);
      localStorage.setItem(RECENT_KEY, JSON.stringify(next));
      renderRecent();
    }

    function renderRecent() {
      const items = loadRecent();
      const wrap = document.getElementById("landing-recent-wrap");
      const list = document.getElementById("landing-recent-list");
      if (!items.length) {
        wrap.classList.add("hidden");
        return;
      }
      wrap.classList.remove("hidden");
      list.innerHTML = items.map(pinStr => `
        <button
          type="button"
          onclick="useRecentPin('${pinStr.replace(/'/g, "\\'")}')"
          class="w-full text-left px-3 py-2 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#ECE0E4] text-xs font-semibold text-[#23171B] flex items-center justify-between transition cursor-pointer"
        >
          <span>${pinStr}</span>
          <span class="text-slate-400">›</span>
        </button>
      `).join("");
    }

    function useRecentPin(pinStr) {
      document.getElementById("landing-pin-input").value = pinStr;
      runServiceCheck("landing");
    }

    function statusPill(svc) {
      if (svc.serviceable === true) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">✓ Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-rose-50 text-rose-700 border border-rose-200">✕ Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-amber-50 text-amber-700 border border-amber-200">! Manual Check</span>`;
    }

    function renderResultsSection(data) {
      const container = document.getElementById("checked-results-container");
      const activeIds = Array.from(selectedServices);

      if (!activeIds.length) {
        container.innerHTML = `
          <div class="bg-white rounded-2xl border border-[#EDE3E6] p-6 text-center text-xs text-slate-500">
            Select at least one courier tile above to view results.
          </div>
        `;
        return;
      }

      container.innerHTML = (data.results || []).map(destBlock => {
        const filteredServices = (destBlock.services || []).filter(s => selectedServices.has(s.id));
        const cardsHtml = filteredServices.map(svc => {
          const meta = SERVICES.find(x => x.id === svc.id) || { mark: svc.name, markStyle: "font-bold text-slate-800" };
          return `
            <article class="bg-white rounded-2xl border border-[#EDE3E6] shadow-2xs p-4 flex flex-col justify-between gap-3">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <div class="text-xs ${meta.markStyle}">${meta.mark}</div>
                  <h3 class="text-sm font-bold text-[#23171B] mt-0.5">${svc.name}</h3>
                </div>
                ${statusPill(svc)}
              </div>
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600 bg-[#FAF6F7] rounded-xl px-3 py-2">
                <span>🕒 ${svc.delivery_text || "Delivery: Check Details"}</span>
                <span>₹ ${svc.cod_text || "COD: Check Details"}</span>
              </div>
              <div class="pt-2 border-t border-[#F4ECEF] flex items-center justify-between text-[11px] text-slate-500">
                <span>PIN <strong class="text-[#23171B]">${destBlock.destination}</strong></span>
                <span class="font-semibold text-[#7A1C37]">${svc.summary || ""}</span>
              </div>
            </article>
          `;
        }).join("");

        return `
          <div class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2 px-1">
              <div class="text-sm font-bold text-[#23171B]">
                Destination: <span class="text-[#7A1C37]">${destBlock.destination}</span>
                <span class="text-xs font-medium text-slate-500 ml-1">(${destBlock.destination_area})</span>
              </div>
              <span class="text-xs font-medium text-slate-500">${filteredServices.length} courier(s)</span>
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">${cardsHtml}</div>
          </div>
        `;
      }).join("");
    }

    async function runServiceCheck(sourceView) {
      const inputEl = document.getElementById(sourceView === "landing" ? "landing-pin-input" : "checked-pin-input");
      const errEl = document.getElementById(sourceView === "landing" ? "landing-error" : "checked-error");
      const overlay = document.getElementById("buffer-overlay");

      errEl.classList.add("hidden");
      const raw = inputEl.value.trim();

      if (/[,]\\s*$/.test(raw)) {
        errEl.textContent = "Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.";
        errEl.classList.remove("hidden");
        return;
      }

      const parts = raw.split(",").map(p => p.trim());
      if (!raw || parts.some(p => !/^\\d{6}$/.test(p))) {
        errEl.textContent = "Enter valid 6-digit pincode(s) separated by commas, without empty entries or trailing commas.";
        errEl.classList.remove("hidden");
        return;
      }

      const destinations = [...new Set(parts)];
      overlay.classList.remove("hidden");

      try {
        const res = await fetch("/api/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            origin: "",
            destinations,
            services: Array.from(selectedServices),
          }),
        });
        const data = await res.json();
        if (data.error) {
          errEl.textContent = data.error;
          errEl.classList.remove("hidden");
          return;
        }

        lastResponseData = data;
        document.getElementById("checked-pin-input").value = destinations.join(", ");
        document.getElementById("landing-view").classList.add("hidden");
        document.getElementById("checked-view").classList.remove("hidden");
        renderResultsSection(data);
        saveRecent(destinations);
      } catch (e) {
        errEl.textContent = "Unable to check pincode right now. Please try again.";
        errEl.classList.remove("hidden");
      } finally {
        overlay.classList.add("hidden");
      }
    }

    renderDrawer();
    renderServiceTiles();
    renderRecent();
  </script>
</body>
</html>
"""
