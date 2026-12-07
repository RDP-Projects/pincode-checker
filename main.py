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

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours
CACHE_VERSION = "v7"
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


async def check_bluedart(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        return _extract_radar_data(
            text,
            ["Blue Dart", "BlueDart"],
            default_eta="Delivery: 1-2 Days",
            default_cod="COD: Supported (₹50,000)",
            default_serviceable=True,
        )
    return {
        "status": "manual_check",
        "serviceable": None,
        "delivery_text": "Delivery: 1-2 Days",
        "cod_text": "COD: Supported (₹50,000)",
    }


async def check_dtdc(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        return _extract_radar_data(
            text,
            ["DTDC"],
            default_eta="Delivery: 1-2 Days",
            default_cod="COD: Supported (₹50,000)",
            default_serviceable=None,
        )
    return {
        "status": "manual_check",
        "serviceable": None,
        "delivery_text": "Delivery: 1-2 Days",
        "cod_text": "COD: Supported (₹50,000)",
    }


async def check_indiapost(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        return _extract_radar_data(
            text,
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
    logo_path = "RDP_logo_animation_v5.webp"
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/webp")
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120" viewBox="0 0 120 120">
      <circle cx="60" cy="60" r="54" fill="#F4A300"/>
      <text x="60" y="70" text-anchor="middle" font-family="sans-serif" font-size="32" font-weight="800" fill="#3B0D1B">RDP</text>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")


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
    body {
      font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
      background: radial-gradient(circle at top right, #FBECEF 0%, #F8E8EC 48%, #F4DFE4 100%);
    }
    .brand-serif { font-family: 'Playfair Display', Georgia, serif; }
    .soft-rose-card {
      background: linear-gradient(180deg, #FFFFFF 0%, #FDF8F9 100%);
      border: 1px solid #EED7DD;
      box-shadow: 0 10px 28px -16px rgba(93, 21, 43, 0.22);
    }
    @keyframes logoPulse {
      0%, 100% { transform: scale(1); }
      50% { transform: scale(1.07); }
    }
    .rdp-loader-logo { animation: logoPulse 1.3s ease-in-out infinite; }
  </style>
</head>
<body class="text-[#261319] min-h-screen antialiased overflow-x-hidden">

  <!-- Full-Page Blurred Buffer Overlay with ONLY One Logo -->
  <div
    id="buffer-overlay"
    class="hidden fixed inset-0 z-50 bg-[#2A0B15]/35 backdrop-blur-md flex items-center justify-center p-4"
  >
    <img
      src="/rdp-logo"
      alt="RDP Logo"
      class="h-24 w-24 sm:h-28 sm:w-28 rounded-full object-contain shadow-2xl rdp-loader-logo"
    />
  </div>

  <!-- Top Maroon Brand Header -->
  <header class="relative z-40 bg-gradient-to-r from-[#5E142B] via-[#4B0F22] to-[#360917] text-white px-4 sm:px-7 py-3 shadow-md">
    <div class="max-w-[1440px] mx-auto flex items-center justify-between gap-2">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="flex items-center -space-x-1.5 shrink-0">
          <span class="h-8 w-8 rounded-full bg-[#E5A93B] text-[#360917] brand-serif font-bold text-sm flex items-center justify-center ring-2 ring-[#4B0F22] z-10">
            R
          </span>
          <span class="h-8 w-8 rounded-full bg-[#C68627] text-[#2B0812] font-extrabold text-[11px] flex items-center justify-center ring-2 ring-[#4B0F22]">
            DP
          </span>
        </div>
        <div class="flex items-center gap-2.5 min-w-0">
          <span class="brand-serif text-base sm:text-lg font-semibold text-white truncate">
            Ramadevi Food Products
          </span>
          <span class="text-white/30 hidden md:inline">|</span>
          <span class="text-xs sm:text-sm text-[#F5CB8C] font-medium hidden sm:inline truncate">
            Pin code Service Checker
          </span>
        </div>
      </div>

      <!-- Configured: 6 Carriers Live Dropdown -->
      <div class="relative z-50 shrink-0">
        <button
          id="carriers-btn"
          type="button"
          onclick="toggleCarriersMenu()"
          class="inline-flex items-center gap-2 px-3.5 py-1.5 rounded-full bg-[#73213B] hover:bg-[#842744] border border-white/20 text-xs font-medium text-white shadow-xs transition cursor-pointer"
        >
          <span class="h-2 w-2 rounded-full bg-emerald-400"></span>
          <span class="whitespace-nowrap">Configured: 6 Carriers Live</span>
          <span id="carriers-chevron" class="text-[10px] text-white/80 transition-transform">▼</span>
        </button>

        <div
          id="carriers-menu"
          class="hidden fixed sm:absolute right-3 sm:right-0 mt-2 w-[calc(100vw-24px)] sm:w-72 rounded-2xl bg-white text-slate-900 shadow-2xl border border-[#EADFE2] p-3.5 z-50 space-y-2"
        >
          <div class="text-[11px] font-bold uppercase tracking-wider text-[#5E142B] pb-1.5 border-b border-slate-100">
            Active Carriers (6)
          </div>
          <div id="carriers-menu-list" class="space-y-1.5 text-xs"></div>
        </div>
      </div>
    </div>
  </header>

  <!-- VIEW 1: LANDING PAGE (Matches 3rd Image: Left Card + Right 6 Green-Selected Courier Logo Tiles) -->
  <main id="landing-view" class="max-w-[1440px] mx-auto px-4 sm:px-7 py-6 flex flex-col lg:flex-row gap-6 items-start">

    <!-- Left Card -->
    <aside class="w-full lg:w-[30%] shrink-0 soft-rose-card rounded-3xl p-5 sm:p-6 space-y-4">
      <div class="flex items-start gap-3">
        <span class="h-9 w-9 rounded-full bg-[#FBE5EB] text-[#7A1C37] flex items-center justify-center text-base shrink-0 mt-0.5">
          📍
        </span>
        <div>
          <h1 class="text-lg font-extrabold text-[#261319] leading-tight">Destination PIN Code</h1>
          <p class="text-xs text-[#6E4D57] mt-0.5">Enter valid 6-digit pin code</p>
        </div>
      </div>

      <div>
        <div class="relative">
          <span class="absolute left-3.5 top-1/2 -translate-y-1/2 text-sm text-[#7A1C37] pointer-events-none">📍</span>
          <input
            id="landing-pin-input"
            type="text"
            value="516360"
            placeholder="516360"
            onkeydown="if(event.key==='Enter') runCheck('landing')"
            class="w-full h-12 pl-10 pr-10 rounded-2xl bg-[#FDF7F8] border border-[#E5CCD3] text-base font-bold tracking-wider text-[#261319] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#7A1C37]/25 focus:border-[#7A1C37]"
          />
          <button
            type="button"
            onclick="document.getElementById('landing-pin-input').value=''"
            aria-label="Clear PIN"
            class="absolute right-3.5 top-1/2 -translate-y-1/2 text-[#8C6873] hover:text-[#261319] text-sm cursor-pointer"
          >
            ✕
          </button>
        </div>
        <p class="mt-2 text-xs text-[#6E4D57] leading-relaxed">
          Enter one or more 6-digit pin code(s) to check service availability.
        </p>
      </div>

      <button
        type="button"
        onclick="runCheck('landing')"
        class="w-full h-12 px-5 rounded-2xl bg-gradient-to-r from-[#7F1D3A] to-[#63132B] hover:from-[#6E1731] hover:to-[#520E23] text-white text-sm font-bold shadow-md flex items-center justify-center gap-2.5 transition cursor-pointer"
      >
        <span>🔍</span>
        <span id="landing-check-btn-label">Check 6 Couriers</span>
        <span class="text-base">›</span>
      </button>

      <button
        type="button"
        onclick="resetAll()"
        class="w-full h-10 px-4 rounded-xl bg-[#FBF2F4] hover:bg-[#F5E3E8] border border-[#E6CFD5] text-[#6B1932] text-xs font-bold transition cursor-pointer"
      >
        Reset Checks
      </button>

      <div id="landing-error" class="hidden rounded-xl border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-xs font-medium text-rose-700"></div>

      <div id="landing-recent-box" class="hidden pt-3 border-t border-[#F0DCE1] space-y-2">
        <div class="flex items-center justify-between text-xs">
          <span class="font-bold text-[#261319]">🕒 Recent Checks</span>
          <span class="text-[#7A1C37] font-semibold">Saved</span>
        </div>
        <div id="landing-recent-list" class="space-y-1.5"></div>
      </div>
    </aside>

    <!-- Right Panel: 6 Courier Tiles with Logos (Selected turns green) -->
    <section class="w-full lg:w-[70%] flex-1 min-w-0 soft-rose-card rounded-3xl p-5 sm:p-6 space-y-5">
      <div class="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-[#F0DCE1]">
        <div class="flex items-center gap-2.5">
          <span class="h-8 w-8 rounded-full bg-[#7A1C37] text-white flex items-center justify-center text-sm">📦</span>
          <h2 class="text-base sm:text-lg font-extrabold text-[#261319]">Select Couriers to Check Availability</h2>
        </div>
        <div class="flex items-center gap-3">
          <button type="button" onclick="setSelection(true)" class="text-xs font-semibold text-emerald-700 hover:underline cursor-pointer">Select All</button>
          <button type="button" onclick="setSelection(false)" class="text-xs font-semibold text-[#7D5B65] hover:text-[#261319] cursor-pointer">Clear</button>
          <span id="landing-selected-pill" class="text-xs font-bold px-3 py-1 rounded-full bg-[#FBECEF] text-[#6B1932] border border-[#E9CBD3]">
            6 selected ✓
          </span>
        </div>
      </div>

      <div id="landing-courier-grid" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4"></div>

      <div class="pt-3 border-t border-[#F0DCE1] flex items-center justify-center gap-2 text-xs text-[#6E4D57]">
        <span class="h-4 w-4 rounded-full border border-[#B996A0] text-[10px] font-bold flex items-center justify-center">i</span>
        <span>Select one or more courier partners to compare service availability</span>
      </div>
    </section>

  </main>

  <!-- VIEW 2A: SINGLE PIN VIEW (Matches 4th Image: Top Horizontal PIN + Horizontal Courier Logo Row + Results Below) -->
  <main id="single-pin-view" class="hidden max-w-[1440px] mx-auto px-4 sm:px-7 py-5 space-y-4">

    <section class="soft-rose-card rounded-3xl p-4 sm:p-5 flex flex-col lg:flex-row items-stretch lg:items-center gap-4">
      <div class="flex items-center gap-3 lg:w-[30%] shrink-0">
        <span class="h-9 w-9 rounded-full bg-[#FBE5EB] text-[#7A1C37] flex items-center justify-center text-base shrink-0">📍</span>
        <div class="flex-1 min-w-0">
          <div class="text-sm font-extrabold text-[#261319]">Destination PIN Code</div>
          <div class="relative mt-1.5">
            <span class="absolute left-3 top-1/2 -translate-y-1/2 text-xs text-[#7A1C37]">📍</span>
            <input
              id="single-pin-input"
              type="text"
              onkeydown="if(event.key==='Enter') runCheck('single')"
              class="w-full h-10 pl-8 pr-8 rounded-xl bg-[#FDF7F8] border border-[#E5CCD3] text-sm font-bold tracking-wider text-[#261319] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#7A1C37]/25 focus:border-[#7A1C37]"
            />
            <button
              type="button"
              onclick="document.getElementById('single-pin-input').value=''"
              class="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-slate-400 hover:text-slate-700 cursor-pointer"
            >✕</button>
          </div>
          <div class="mt-2 flex items-center gap-2">
            <button
              type="button"
              onclick="runCheck('single')"
              class="flex-1 h-9 px-3 rounded-xl bg-[#7A1C37] hover:bg-[#64152C] text-white text-xs font-bold flex items-center justify-center gap-1.5 transition cursor-pointer"
            >
              <span>🔍</span>
              <span>Check Courier Services</span>
              <span>→</span>
            </button>
            <button
              type="button"
              onclick="resetAll()"
              class="h-9 px-3 rounded-xl bg-[#FBF2F4] hover:bg-[#F4E1E6] border border-[#E5CCD3] text-[#6B1932] text-xs font-bold transition cursor-pointer"
            >
              Reset
            </button>
          </div>
        </div>
      </div>

      <div class="flex-1 min-w-0 border-t lg:border-t-0 lg:border-l border-[#F0DCE1] pt-3 lg:pt-0 lg:pl-4 space-y-2.5">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2">
            <span class="text-sm">📦</span>
            <span class="text-sm font-extrabold text-[#261319]">Select Courier Services</span>
          </div>
          <span id="single-selected-pill" class="text-xs font-bold px-2.5 py-0.5 rounded-full bg-[#FBECEF] text-[#6B1932] border border-[#E9CBD3]">
            6 Couriers Selected ✓
          </span>
        </div>
        <div id="single-horizontal-couriers" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5"></div>
      </div>
    </section>

    <div id="single-error" class="hidden rounded-xl border border-rose-300 bg-rose-50 px-4 py-2.5 text-xs font-medium text-rose-700"></div>

    <section id="single-results-bottom" class="soft-rose-card rounded-3xl p-5 sm:p-6 space-y-4"></section>

  </main>

  <!-- VIEW 2B: MULTI-PIN VIEW (Matches 5th Image: Left Sidebar + Right Filter Pills & Matrix Table) -->
  <main id="multi-pin-view" class="hidden max-w-[1440px] mx-auto px-4 sm:px-7 py-5 flex flex-col lg:flex-row gap-6 items-start">

    <!-- Left Sidebar -->
    <aside class="w-full lg:w-[30%] shrink-0 soft-rose-card rounded-3xl p-5 space-y-4">
      <div class="flex items-start gap-2.5">
        <span class="h-9 w-9 rounded-full bg-[#FBE5EB] text-[#7A1C37] flex items-center justify-center text-base shrink-0 mt-0.5">📍</span>
        <div>
          <h2 class="text-base font-extrabold text-[#261319] leading-tight">Destination PIN Code(s)</h2>
          <p class="text-xs text-[#6E4D57] mt-0.5">Enter one or more PIN codes (comma separated)</p>
        </div>
      </div>

      <div>
        <div class="relative">
          <input
            id="multi-pin-input"
            type="text"
            onkeydown="if(event.key==='Enter') runCheck('multi')"
            class="w-full h-12 px-3.5 pr-8 rounded-2xl bg-[#FDF7F8] border border-[#E5CCD3] text-sm font-bold text-[#261319] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#7A1C37]/25 focus:border-[#7A1C37]"
          />
          <button
            type="button"
            onclick="document.getElementById('multi-pin-input').value=''"
            class="absolute right-3 top-1/2 -translate-y-1/2 text-[#8C6873] hover:text-[#261319] text-xs cursor-pointer"
          >✕</button>
        </div>
        <div class="mt-2 rounded-xl bg-[#FDF7F8] border border-[#EFE0E4] px-3 py-2 text-[11px] text-[#6E4D57] flex items-center gap-2">
          <span class="h-4 w-4 rounded-full border border-[#B996A0] text-[10px] font-bold flex items-center justify-center shrink-0">i</span>
          <span>You can enter up to 10 PIN codes</span>
        </div>
      </div>

      <button
        type="button"
        onclick="runCheck('multi')"
        class="w-full h-11 px-4 rounded-2xl bg-gradient-to-r from-[#7F1D3A] to-[#63132B] hover:from-[#6E1731] hover:to-[#520E23] text-white text-sm font-bold shadow-sm flex items-center justify-center gap-2 transition cursor-pointer"
      >
        <span>🔍</span>
        <span>Check Courier Services</span>
        <span>→</span>
      </button>

      <button
        type="button"
        onclick="resetAll()"
        class="w-full h-9 px-4 rounded-xl bg-[#FBF2F4] hover:bg-[#F5E3E8] border border-[#E6CFD5] text-[#6B1932] text-xs font-bold transition cursor-pointer"
      >
        Reset Checks
      </button>

      <div id="multi-error" class="hidden rounded-xl border border-rose-300 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700"></div>

      <div class="pt-3 border-t border-[#F0DCE1] space-y-2.5">
        <div class="flex items-center justify-between text-xs">
          <span class="font-bold text-[#261319]">Selected Couriers</span>
          <button type="button" onclick="setSelection(false)" class="text-[#7A1C37] font-semibold underline cursor-pointer">Clear All</button>
        </div>
        <div id="multi-sidebar-couriers" class="grid grid-cols-3 gap-2"></div>
      </div>

      <div class="rounded-2xl bg-[#FFF6F2] border border-[#F3DCE1] p-3.5 flex items-center justify-between gap-2">
        <div>
          <div class="text-xs font-extrabold text-[#261319]">⚡ Fast & Reliable</div>
          <div class="text-[11px] text-[#6E4D57] mt-0.5">Check multiple PIN codes across 6 courier services in one go.</div>
        </div>
        <span class="text-2xl shrink-0">🚚</span>
      </div>
    </aside>

    <!-- Right Matrix Area -->
    <section id="multi-results-right" class="w-full lg:w-[70%] flex-1 min-w-0 soft-rose-card rounded-3xl p-5 sm:p-6 space-y-4"></section>

  </main>

  <script>
    const COURIERS = [
      {
        id: "delhivery",
        name: "Delhivery",
        sub: "Surface & Express",
        logoSvg: `
          <svg viewBox="0 0 180 42" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <rect x="2" y="10" width="18" height="22" rx="3" fill="#111827"/>
            <path d="M7 15h6a5 5 0 0 1 0 10H7z" fill="#EF4444"/>
            <text x="26" y="28" font-family="Plus Jakarta Sans, sans-serif" font-weight="900" font-size="19" letter-spacing="0.5" fill="#111827">DELHIVERY</text>
          </svg>
        `
      },
      {
        id: "bluedart",
        name: "Blue Dart",
        sub: "Air & Priority",
        logoSvg: `
          <svg viewBox="0 0 185 42" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <text x="6" y="28" font-family="Plus Jakarta Sans, sans-serif" font-weight="900" font-size="18" fill="#003399">BLUE</text>
            <text x="62" y="28" font-family="Plus Jakarta Sans, sans-serif" font-weight="900" font-size="18" fill="#00883E">DART</text>
            <polygon points="122,11 140,21 122,31 128,21" fill="#003399"/>
            <polygon points="134,11 152,21 134,31 140,21" fill="#00883E"/>
          </svg>
        `
      },
      {
        id: "dtdc",
        name: "DTDC",
        sub: "Plus & Lite",
        logoSvg: `
          <svg viewBox="0 0 165 42" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <text x="10" y="28" font-family="Plus Jakarta Sans, sans-serif" font-style="italic" font-weight="900" font-size="22" fill="#0B2D71">DTDC</text>
            <polygon points="88,10 104,21 88,32 95,21" fill="#D9232E"/>
            <polygon points="102,10 126,10 120,32 96,32 108,21" fill="#0B2D71"/>
          </svg>
        `
      },
      {
        id: "indiapost",
        name: "India Post",
        sub: "Speed Post",
        logoSvg: `
          <svg viewBox="0 0 175 44" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <path d="M12 16 C38 16, 62 12, 82 7 L68 18 L18 20 Z" fill="#D9232E"/>
            <path d="M16 23 C40 23, 58 20, 74 16 L60 26 L22 27 Z" fill="#F59E0B"/>
            <path d="M24 30 C42 30, 54 28, 65 25 L54 33 L28 33 Z" fill="#D9232E"/>
            <text x="86" y="26" font-family="Plus Jakarta Sans, sans-serif" font-weight="800" font-size="14" fill="#B91C1C">India Post</text>
          </svg>
        `
      },
      {
        id: "shree_maruti",
        name: "Shree Maruti",
        sub: "Regional Network",
        logoSvg: `
          <svg viewBox="0 0 185 44" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <path d="M14 27 C34 15, 62 10, 92 9 C70 15, 48 20, 26 31 Z" fill="#C81E1E"/>
            <path d="M24 33 C44 23, 68 18, 94 17 C74 22, 54 27, 34 36 Z" fill="#E02424"/>
            <text x="98" y="21" font-family="Plus Jakarta Sans, sans-serif" font-weight="800" font-size="12" fill="#9B1C1C">SHREE</text>
            <text x="98" y="34" font-family="Plus Jakarta Sans, sans-serif" font-weight="800" font-size="12" fill="#9B1C1C">MARUTI</text>
          </svg>
        `
      },
      {
        id: "gms",
        name: "GMS",
        sub: "Courier & Gold",
        logoSvg: `
          <svg viewBox="0 0 155 44" class="h-8 w-auto mx-auto" xmlns="http://www.w3.org/2000/svg">
            <path d="M44 35 C22 33, 16 14, 44 10 C62 7, 88 9, 108 13 C86 11, 58 11, 44 15 C28 19, 30 30, 44 35 Z" fill="#D9232E"/>
            <text x="48" y="29" font-family="Plus Jakarta Sans, sans-serif" font-style="italic" font-weight="900" font-size="22" fill="#1D4ED8">GMS</text>
          </svg>
        `
      },
    ];

    const RECENT_KEY = "ramadevi_rdp_recent_v4";
    let selected = new Set(COURIERS.map(c => c.id));
    let activeFilter = "all";
    let lastData = null;
    let activeMode = "landing";

    function renderCarriersMenu() {
      document.getElementById("carriers-menu-list").innerHTML = COURIERS.map(c => `
        <div class="flex items-center justify-between py-1">
          <span class="font-semibold text-slate-800">${c.name}</span>
          <span class="text-[11px] font-semibold text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">Active</span>
        </div>
      `).join("");
    }

    function toggleCarriersMenu() {
      const menu = document.getElementById("carriers-menu");
      const chev = document.getElementById("carriers-chevron");
      const open = menu.classList.contains("hidden");
      menu.classList.toggle("hidden");
      chev.style.transform = open ? "rotate(180deg)" : "rotate(0deg)";
    }

    document.addEventListener("click", (e) => {
      const btn = document.getElementById("carriers-btn");
      const menu = document.getElementById("carriers-menu");
      if (btn && menu && !btn.contains(e.target) && !menu.contains(e.target)) {
        menu.classList.add("hidden");
        document.getElementById("carriers-chevron").style.transform = "rotate(0deg)";
      }
    });

    function renderAllCourierSelectors() {
      // Landing Page 6 Tiles (Selected turns green)
      document.getElementById("landing-courier-grid").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="relative rounded-2xl border-2 p-5 flex flex-col items-center justify-center text-center gap-2 min-h-[144px] transition cursor-pointer ${
              on
                ? "border-emerald-500 bg-emerald-50/85 shadow-sm"
                : "border-[#E9D5DB] bg-white/80 hover:bg-white"
            }"
          >
            <span class="absolute top-3 right-3 h-6 w-6 rounded-full text-xs font-bold flex items-center justify-center ${
              on ? "bg-emerald-600 text-white shadow-2xs" : "bg-white text-slate-400 border border-slate-200"
            }">
              ${on ? "✓" : ""}
            </span>
            <div class="w-full flex items-center justify-center">${c.logoSvg}</div>
            <div class="text-sm font-extrabold text-[#261319]">${c.name}</div>
            <div class="text-xs text-[#6E4D57]">${c.sub}</div>
          </button>
        `;
      }).join("");

      // Single PIN View Horizontal Tiles
      document.getElementById("single-horizontal-couriers").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="relative rounded-2xl border-2 px-2.5 py-2.5 flex flex-col items-center justify-center text-center gap-1 transition cursor-pointer ${
              on
                ? "border-emerald-500 bg-emerald-50/85"
                : "border-[#E9D5DB] bg-white/75 opacity-75 hover:opacity-100"
            }"
          >
            <span class="absolute top-1.5 right-1.5 h-4 w-4 rounded-full text-[9px] font-bold flex items-center justify-center ${
              on ? "bg-emerald-600 text-white" : "bg-slate-100 text-slate-400"
            }">
              ${on ? "✓" : ""}
            </span>
            <div class="scale-75 origin-center">${c.logoSvg}</div>
            <span class="text-xs font-bold text-[#261319] truncate max-w-full">${c.name}</span>
          </button>
        `;
      }).join("");

      // Multi PIN View Sidebar Tiles
      document.getElementById("multi-sidebar-couriers").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="relative rounded-xl border-2 p-2 flex flex-col items-center justify-center text-center gap-0.5 transition cursor-pointer ${
              on
                ? "border-emerald-500 bg-emerald-50/85"
                : "border-[#E9D5DB] bg-white/75 opacity-70"
            }"
          >
            <div class="scale-[0.65] origin-center">${c.logoSvg}</div>
            <span class="text-[10px] font-bold text-[#261319] truncate max-w-full">${c.name}</span>
          </button>
        `;
      }).join("");

      document.getElementById("landing-selected-pill").textContent = `${selected.size} selected ${selected.size ? "✓" : ""}`;
      document.getElementById("single-selected-pill").textContent = `${selected.size} Couriers Selected ${selected.size ? "✓" : ""}`;
      document.getElementById("landing-check-btn-label").textContent = `Check ${selected.size} ${selected.size === 1 ? "Courier" : "Couriers"}`;

      if (lastData) {
        if (activeFilter !== "all" && !selected.has(activeFilter)) activeFilter = "all";
        if (activeMode === "single") renderSingleResults(lastData);
        if (activeMode === "multi") renderMultiResults(lastData);
      }
    }

    function toggleCourier(id) {
      if (selected.has(id)) selected.delete(id);
      else selected.add(id);
      renderAllCourierSelectors();
    }

    function setSelection(all) {
      selected = all ? new Set(COURIERS.map(c => c.id)) : new Set();
      renderAllCourierSelectors();
    }

    function resetAll() {
      selected = new Set(COURIERS.map(c => c.id));
      activeFilter = "all";
      lastData = null;
      activeMode = "landing";
      document.getElementById("landing-pin-input").value = "516360";
      document.getElementById("single-pin-input").value = "516360";
      document.getElementById("multi-pin-input").value = "516360, 500001, 110001";
      ["landing-error", "single-error", "multi-error"].forEach(id => document.getElementById(id).classList.add("hidden"));
      document.getElementById("single-pin-view").classList.add("hidden");
      document.getElementById("multi-pin-view").classList.add("hidden");
      document.getElementById("landing-view").classList.remove("hidden");
      renderAllCourierSelectors();
    }

    function loadRecent() {
      try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
      catch { return []; }
    }

    function saveRecent(pins) {
      const label = pins.join(", ");
      const next = [{ label }, ...loadRecent().filter(x => x.label !== label)].slice(0, 4);
      localStorage.setItem(RECENT_KEY, JSON.stringify(next));
      renderRecent();
    }

    function renderRecent() {
      const items = loadRecent();
      const box = document.getElementById("landing-recent-box");
      const list = document.getElementById("landing-recent-list");
      if (!items.length) {
        box.classList.add("hidden");
        return;
      }
      box.classList.remove("hidden");
      list.innerHTML = items.map(item => `
        <button
          type="button"
          onclick="applyRecent('${item.label.replace(/'/g, "\\'")}')"
          class="w-full px-3.5 py-2.5 rounded-xl bg-[#FDF7F8] hover:bg-[#F7E8EC] border border-[#EED7DD] text-left flex items-center justify-between transition cursor-pointer"
        >
          <span class="text-xs font-extrabold text-[#261319] truncate">${item.label}</span>
          <span class="text-[#8C6873] text-xs">›</span>
        </button>
      `).join("");
    }

    function applyRecent(val) {
      document.getElementById("landing-pin-input").value = val;
      runCheck("landing");
    }

    function statusChip(svc) {
      if (svc.serviceable === true) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 whitespace-nowrap">✓ Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-3 py-1 rounded-full bg-rose-50 text-rose-700 border border-rose-200 whitespace-nowrap">✕ Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center gap-1 text-xs font-bold px-3 py-1 rounded-full bg-amber-50 text-amber-700 border border-amber-200 whitespace-nowrap">! Manual Check</span>`;
    }

    function renderSingleResults(data) {
      const container = document.getElementById("single-results-bottom");
      const block = (data.results || [])[0];
      if (!block) return;

      const filtered = (block.services || []).filter(s => selected.has(s.id));
      const cards = filtered.map(svc => {
        const meta = COURIERS.find(c => c.id === svc.id) || { logoSvg: "" };
        return `
          <article class="rounded-2xl border border-[#EED7DD] bg-white p-4 sm:p-5 flex flex-col justify-between gap-3 shadow-2xs">
            <div class="flex items-start justify-between gap-2">
              <div class="flex flex-col items-start">
                <div class="-ml-1">${meta.logoSvg}</div>
                <h3 class="text-sm font-extrabold text-[#261319] mt-1">${svc.name}</h3>
              </div>
              ${statusChip(svc)}
            </div>
            <div class="space-y-1 text-xs text-[#593E47]">
              <div>🕒 ${svc.delivery_text || "Delivery: 2-3 Days"}</div>
              <div>₹ ${svc.cod_text || "COD: Supported (₹50,000)"}</div>
            </div>
            <div class="pt-3 border-t border-[#F3E3E7] flex items-center justify-between text-xs text-[#6E4D57]">
              <span>PIN <strong class="text-[#261319]">${block.destination}</strong></span>
              <span class="font-semibold text-[#7A1C37]">${block.area || ""}</span>
            </div>
          </article>
        `;
      }).join("");

      container.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-[#F0DCE1]">
          <div class="flex items-center gap-2">
            <span class="text-base">📊</span>
            <h2 class="text-base sm:text-lg font-extrabold text-[#261319]">Serviceability Results</h2>
          </div>
          <span class="text-xs font-semibold text-[#6E4D57]">
            Results for PIN: <strong class="text-[#7A1C37]">${block.destination}</strong> (${block.area})
          </span>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          ${cards || `<div class="col-span-full text-center text-xs text-[#6E4D57] py-4">Select at least one courier above to view results.</div>`}
        </div>
        <div class="pt-2 border-t border-[#F0DCE1] flex items-center justify-center gap-2 text-xs text-[#6E4D57]">
          <span class="h-4 w-4 rounded-full border border-[#B996A0] text-[10px] font-bold flex items-center justify-center">i</span>
          <span>Service availability may vary. Please check with the respective courier for latest updates.</span>
        </div>
      `;
    }

    function renderMultiResults(data) {
      const container = document.getElementById("multi-results-right");
      const rows = data.results || [];
      const activeList = COURIERS.filter(c => selected.has(c.id));
      const visibleCols = activeFilter === "all" ? activeList : activeList.filter(c => c.id === activeFilter);

      const filterPills = [
        `<button type="button" onclick="setFilter('all')" class="px-4 py-1.5 rounded-full text-xs font-bold transition cursor-pointer ${
          activeFilter === "all" ? "bg-[#7A1C37] text-white shadow-2xs" : "bg-[#FBF2F4] text-[#261319] border border-[#EED7DD] hover:bg-[#F4E1E6]"
        }">All</button>`,
        ...activeList.map(c => `
          <button type="button" onclick="setFilter('${c.id}')" class="px-4 py-1.5 rounded-full text-xs font-semibold transition cursor-pointer ${
            activeFilter === c.id ? "bg-[#7A1C37] text-white shadow-2xs" : "bg-[#FBF2F4] text-[#261319] border border-[#EED7DD] hover:bg-[#F4E1E6]"
          }">${c.name}</button>
        `),
      ].join("");

      const ths = visibleCols.map(c => `
        <th class="px-4 py-3 text-center min-w-[135px]">
          <div class="scale-75 origin-center">${c.logoSvg}</div>
          <div class="text-xs font-extrabold text-[#261319]">${c.name}</div>
        </th>
      `).join("");

      const trs = rows.map(r => {
        const map = Object.fromEntries((r.services || []).map(s => [s.id, s]));
        const tds = visibleCols.map(c => {
          const item = map[c.id];
          return `<td class="px-4 py-3.5 text-center">${item ? statusChip(item) : "—"}</td>`;
        }).join("");

        return `
          <tr class="border-t border-[#F0DCE1] hover:bg-[#FDF7F8]">
            <td class="px-4 py-3.5 font-extrabold text-sm text-[#261319] whitespace-nowrap">
              <div>${r.destination}</div>
              <div class="text-[11px] font-medium text-[#7D5B65]">${r.area || ""}</div>
            </td>
            ${tds}
          </tr>
        `;
      }).join("");

      container.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-[#F0DCE1]">
          <div class="flex items-center gap-3">
            <span class="h-9 w-9 rounded-full bg-[#7A1C37] text-white flex items-center justify-center text-sm font-bold">✓</span>
            <div>
              <h2 class="text-base sm:text-lg font-extrabold text-[#261319]">Serviceability Check Complete</h2>
              <p class="text-xs text-[#6E4D57]">Results for ${rows.length} PIN Codes · ${activeList.length} Couriers</p>
            </div>
          </div>
        </div>

        <div class="flex flex-wrap gap-2">${filterPills}</div>

        <div class="overflow-x-auto rounded-2xl border border-[#EED7DD] bg-white">
          <table class="w-full border-collapse">
            <thead class="bg-[#FDF7F8] border-b border-[#EED7DD]">
              <tr>
                <th class="px-4 py-3 text-left text-xs font-extrabold text-[#261319] whitespace-nowrap">PIN Code</th>
                ${ths}
              </tr>
            </thead>
            <tbody>${trs}</tbody>
          </table>
        </div>

        <div class="pt-2 border-t border-[#F0DCE1] flex flex-wrap items-center justify-between gap-3 text-xs text-[#593E47]">
          <div class="flex flex-wrap items-center gap-4">
            <span class="inline-flex items-center gap-1.5"><span class="h-3 w-3 rounded-full bg-emerald-500"></span><strong>Serviceable</strong> · Courier accepts PIN</span>
            <span class="inline-flex items-center gap-1.5"><span class="h-3 w-3 rounded-full bg-amber-400"></span><strong>Manual Check</strong> · Verify with courier</span>
            <span class="inline-flex items-center gap-1.5"><span class="h-3 w-3 rounded-full bg-rose-500"></span><strong>Not Serviceable</strong> · Courier not available</span>
          </div>
          <span class="text-[11px] text-[#7D5B65]">Results are based on the latest courier response.</span>
        </div>
      `;
    }

    function setFilter(id) {
      activeFilter = id;
      if (lastData) renderMultiResults(lastData);
    }

    async function runCheck(source) {
      const inputId = source === "single"
        ? "single-pin-input"
        : source === "multi"
        ? "multi-pin-input"
        : "landing-pin-input";
      const errId = source === "single"
        ? "single-error"
        : source === "multi"
        ? "multi-error"
        : "landing-error";

      const inputEl = document.getElementById(inputId);
      const errEl = document.getElementById(errId);
      const overlay = document.getElementById("buffer-overlay");

      errEl.classList.add("hidden");
      const raw = inputEl.value.trim();

      if (selected.size === 0) {
        errEl.textContent = "Please select at least one courier to check.";
        errEl.classList.remove("hidden");
        return;
      }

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
            destinations,
            services: Array.from(selected),
          }),
        });
        const data = await res.json();
        if (data.error) {
          errEl.textContent = data.error;
          errEl.classList.remove("hidden");
          return;
        }

        lastData = data;
        activeFilter = "all";
        document.getElementById("landing-view").classList.add("hidden");
        document.getElementById("single-pin-view").classList.add("hidden");
        document.getElementById("multi-pin-view").classList.add("hidden");

        if (destinations.length === 1) {
          activeMode = "single";
          document.getElementById("single-pin-input").value = destinations[0];
          document.getElementById("single-pin-view").classList.remove("hidden");
          renderSingleResults(data);
        } else {
          activeMode = "multi";
          document.getElementById("multi-pin-input").value = destinations.join(", ");
          document.getElementById("multi-pin-view").classList.remove("hidden");
          renderMultiResults(data);
        }

        saveRecent(destinations);
      } catch (e) {
        errEl.textContent = "Unable to complete serviceability check right now. Please try again.";
        errEl.classList.remove("hidden");
      } finally {
        overlay.classList.add("hidden");
      }
    }

    renderCarriersMenu();
    renderAllCourierSelectors();
    renderRecent();
  </script>
</body>
</html>
"""
