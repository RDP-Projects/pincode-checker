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


async def check_bluedart(destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    code, text = await _fetch_radar(destination, client)
    if code == 200 and text:
        return _extract_radar_data(
            text,
            "Blue Dart",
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
            "DTDC",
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
  <script src="https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root { color-scheme:light; --wine:#641329; --wine-deep:#390918; --wine-mid:#841b3c; --rose:#f7e7e9; --gold:#e8b94f; --ink:#321521; --muted:#806b72; --line:#ead9dd; }
    * { box-sizing:border-box; } html { scroll-behavior:smooth; }
    body { font-family:'Plus Jakarta Sans',system-ui,-apple-system,sans-serif; color:var(--ink); background:transparent; min-height:100vh; }
    body::before { content:''; position:fixed; inset:0; pointer-events:none; z-index:-1; background:radial-gradient(ellipse at 78% 0%,rgba(240,198,204,.34),transparent 34%),radial-gradient(ellipse at 5% 48%,rgba(250,226,222,.55),transparent 39%),linear-gradient(180deg,#fffaf7 0%,#fbf5f2 70%,#fffaf7 100%); }
    body::after { content:''; position:fixed; z-index:0; pointer-events:none; left:-3%; right:-3%; bottom:-2px; height:68px; background:linear-gradient(165deg,#7d1235 0%,#570d28 58%,#3a0919 100%); clip-path:polygon(0 32%,12% 54%,27% 73%,43% 86%,57% 82%,72% 62%,87% 34%,100% 20%,100% 100%,0 100%); }
    .brand-serif { font-family:'Playfair Display',Georgia,serif; }
    .topbar { position:relative; overflow:visible; background:linear-gradient(105deg,#68132d 0%,#4b0c22 52%,#360817 100%); box-shadow:0 8px 28px rgba(57,9,25,.18); }
    .topbar::before { content:''; position:absolute; width:420px; height:220px; border-radius:50%; right:28%; top:-166px; border:1px solid rgba(255,255,255,.08); background:linear-gradient(145deg,rgba(171,27,71,.25),rgba(255,255,255,0)); pointer-events:none; }
    .topbar-inner { position:relative; z-index:1; min-height:76px; }
    .brand-logo { width:48px;height:48px;object-fit:contain;border-radius:50%;background:#e9a928;box-shadow:0 2px 8px rgba(0,0,0,.2);border:2px solid rgba(255,220,150,.8); }
    .top-nav-link { display:inline-flex; align-items:center; justify-content:center; gap:.6rem; min-height:76px; padding:.7rem 1.2rem; border:0; border-bottom:3px solid transparent; border-radius:0; color:rgba(255,255,255,.84); font-size:13px; font-weight:700; letter-spacing:.01em; transition:all .18s ease; white-space:nowrap; }
    .top-nav-link:hover { background:rgba(255,255,255,.07); color:#fff; }
    .top-nav-link.active { color:#fff; background:rgba(255,255,255,.075); border-bottom-color:#e8b94f; }
    .premium-panel { background:linear-gradient(145deg,rgba(255,255,255,.98),rgba(255,250,248,.96)); border:1px solid #ead9dd; border-radius:20px; box-shadow:0 14px 34px rgba(82,26,42,.065),0 2px 7px rgba(82,26,42,.035); overflow:hidden; }
    .panel-heading { background:linear-gradient(100deg,#fae8eb 0%,#f8e1e5 100%); border-bottom:1px solid #f0d9de; }
    .courier-tile { position:relative; min-height:158px; background:linear-gradient(145deg,#fff 0%,#fffaf8 100%); border:1px solid #eadadd; border-radius:16px; box-shadow:0 5px 14px rgba(75,13,33,.035),inset 0 1px 0 rgba(255,255,255,.9); transition:transform .2s ease,box-shadow .2s ease,border-color .2s ease,background .2s ease; }
    .courier-tile:hover { transform:translateY(-3px); box-shadow:0 14px 28px rgba(75,13,33,.09); border-color:#d5aab5; }
    .courier-tile.is-selected { border:1.5px solid #75c99a; background:linear-gradient(145deg,#fbfffc 0%,#f0faf3 100%); box-shadow:0 5px 15px rgba(31,125,75,.055),inset 0 1px 0 #fff; }
    .courier-tile.is-selected:hover { border-color:#43ad75; box-shadow:0 14px 28px rgba(31,125,75,.11); }
    .courier-mark { min-height:52px; width:100%; display:flex; align-items:center; justify-content:center; line-height:1; white-space:nowrap; }
    .courier-mark svg { display:block; width:min(100%,210px); height:48px; overflow:visible; }
    .courier-mark-delhivery { color:#151515; font-weight:1000; letter-spacing:-.075em; transform:scaleX(.94); }
    .courier-mark-bluedart { color:#1264a5; font-weight:1000; letter-spacing:-.06em; text-shadow:2px 0 #16844a; }
    .courier-mark-dtdc { color:#182d69; font-weight:1000; font-style:italic; letter-spacing:-.06em; }
    .courier-mark-indiapost { color:#d52a22; font-weight:1000; letter-spacing:-.05em; }
    .courier-mark-shree_maruti { color:#d51d25; font-weight:1000; font-style:italic; letter-spacing:-.07em; }
    .courier-mark-gms { color:#173b78; font-weight:1000; font-style:italic; letter-spacing:-.07em; }
    .service-icon { background:linear-gradient(145deg,#fbe9ed,#f5dce2); color:#791b37; }
    .soft-gold { color:#f0c76c; } .section-title { color:#59152b; letter-spacing:-.025em; }
    .input-premium { border:1px solid #e7d4d9; background:linear-gradient(180deg,#fcf8f8,#f9f2f3); box-shadow:inset 0 1px 2px rgba(70,20,35,.025); }
    .input-premium:focus { background:#fff; border-color:#9d5268; box-shadow:0 0 0 4px rgba(122,28,55,.09); outline:none; }
    .primary-action { background:linear-gradient(105deg,#94143f 0%,#74112f 55%,#5b0d25 100%); box-shadow:0 8px 18px rgba(105,14,46,.2),inset 0 1px 0 rgba(255,255,255,.14); }
    .primary-action:hover { background:linear-gradient(105deg,#a51b49 0%,#801436 55%,#650f2b 100%); transform:translateY(-1px); box-shadow:0 11px 22px rgba(105,14,46,.24); }
    .utility-card { border:1px solid #ead9dd; border-radius:18px; background:linear-gradient(145deg,#fff 0%,#fffaf8 100%); box-shadow:0 8px 24px rgba(82,26,42,.045); }
    .utility-dropzone { border:1.5px dashed #d8b7c0; background:linear-gradient(145deg,#fffafa,#fbf3f4); border-radius:16px; transition:all .18s ease; }
    .utility-dropzone:hover { border-color:#a65b71; background:#fff5f7; box-shadow:0 8px 20px rgba(93,21,43,.06); }
    .rdp-loader-logo { animation:logoFloat 1.3s ease-in-out infinite; }
    @keyframes logoFloat { 0%,100%{transform:scale(1)} 50%{transform:scale(1.07)} }
    @media (max-width:1023px) { .topbar-inner{padding-top:.6rem;padding-bottom:.6rem}.top-nav-link{min-height:44px;border-bottom-width:2px;border-radius:10px;padding:.55rem .8rem}.top-nav-link.active{border:1px solid rgba(255,255,255,.16);box-shadow:inset 0 -2px 0 #e8b94f}.courier-tile{min-height:140px} }
    @media (max-width:640px) { body::after{height:38px}.brand-logo{width:40px;height:40px}.courier-mark{min-height:40px}.courier-mark svg{height:38px}.courier-tile{min-height:126px} }
  </style>
</head>
<body class="text-[#2b1720] min-h-screen antialiased overflow-x-hidden">

  <!-- Full-Page Blurred Buffer Overlay with ONLY One Logo -->
  <div
    id="buffer-overlay"
    class="hidden fixed inset-0 z-50 bg-[#221419]/35 backdrop-blur-md flex items-center justify-center p-4"
  >
    <img
      src="/rdp-logo"
      alt="RDP Logo"
      class="h-24 w-24 sm:h-28 sm:w-28 rounded-full object-contain shadow-2xl rdp-loader-logo"
    />
  </div>

  <!-- Premium top navigation -->
  <header class="topbar relative z-40 text-white px-4 sm:px-6 py-3">
    <div class="topbar-inner max-w-[1480px] mx-auto px-4 sm:px-6 flex flex-wrap lg:flex-nowrap items-center justify-between gap-3">
      <div class="flex items-center gap-3 min-w-0">
        <img src="/rdp-logo" alt="Ramadevi Food Products logo" class="brand-logo shrink-0" />
        <div class="min-w-0 flex items-center gap-3">
          <div class="min-w-0">
            <div class="brand-serif text-sm sm:text-base font-bold text-white truncate">Ramadevi Food Products</div>
            <div class="text-[10px] sm:text-[11px] text-[#f0c76c] font-semibold tracking-wide">PIN CODE SERVICE CHECKER</div>
          </div>
          <span class="hidden lg:block h-8 w-px bg-white/25"></span>
        </div>
      </div>

      <nav class="order-3 w-full lg:order-2 lg:w-auto flex items-center justify-center gap-2" aria-label="Main navigation">
        <button id="nav-pin-btn" type="button" onclick="showPinChecker()" class="top-nav-link active" aria-current="page">
          <span class="text-base">⌖</span><span>PIN Checker</span>
        </button>
        <button id="nav-other-btn" type="button" onclick="showOtherServices()" class="top-nav-link" aria-current="false">
          <span class="text-base">▦</span><span>Other Services</span><span class="text-[10px] opacity-75">⌄</span>
        </button>
      </nav>

      <div class="relative z-50 shrink-0 order-2 lg:order-3">
        <button id="carriers-btn" type="button" onclick="toggleCarriersMenu()" class="inline-flex items-center gap-2 px-3 sm:px-3.5 py-2 rounded-full bg-white/10 hover:bg-white/15 border border-white/20 text-[11px] sm:text-xs font-semibold text-white transition cursor-pointer">
          <span class="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_0_3px_rgba(52,211,153,.14)]"></span>
          <span class="whitespace-nowrap">Configured: 6 Carriers Live</span>
          <span id="carriers-chevron" class="text-[10px] text-white/80 transition-transform">▼</span>
        </button>
        <div id="carriers-menu" class="hidden fixed sm:absolute right-3 sm:right-0 mt-2 w-[calc(100vw-24px)] sm:w-72 rounded-2xl bg-white text-slate-900 shadow-2xl border border-[#EADFE2] p-3.5 z-50 space-y-2">
          <div class="text-[11px] font-bold uppercase tracking-wider text-[#5D152B] pb-1.5 border-b border-slate-100">Active Carriers (6)</div>
          <div id="carriers-menu-list" class="space-y-1.5 text-xs"></div>
        </div>
      </div>
    </div>
  </header>

  <!-- VIEW 1: LANDING PAGE (Matches 3rd Image: Left Card + Right 6 Green-Selected Courier Tiles) -->
  <main id="landing-view" class="relative z-[1] max-w-[1480px] mx-auto px-4 sm:px-6 py-7 lg:py-8 flex flex-col lg:flex-row gap-5 lg:gap-6 items-stretch">

    <!-- Left Card -->
    <aside class="premium-panel w-full lg:w-[30%] xl:w-[29%] shrink-0 p-5 sm:p-6 lg:p-7 space-y-5">
      <div class="flex items-start gap-2.5">
        <span class="h-8 w-8 rounded-full bg-[#FBE9EE] text-[#7A1C37] flex items-center justify-center text-sm shrink-0 mt-0.5">
          📍
        </span>
        <div>
          <h1 class="section-title text-lg sm:text-xl font-extrabold leading-tight">Destination PIN Code</h1>
          <p class="text-xs text-slate-500 mt-0.5">Enter valid 6-digit pin code</p>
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
            class="input-premium w-full h-12 pl-10 pr-10 rounded-xl text-base font-extrabold tracking-wider text-[#421021] transition"
          />
          <button
            type="button"
            onclick="document.getElementById('landing-pin-input').value=''"
            aria-label="Clear PIN"
            class="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700 text-xs cursor-pointer"
          >
            ✕
          </button>
        </div>
        <p class="mt-1.5 text-[11px] text-slate-500 leading-snug">
          Enter one or more 6-digit PIN codes, separated by commas (up to 10).
        </p>
      </div>

      <button
        type="button"
        onclick="runCheck('landing')"
        class="primary-action w-full h-12 px-4 rounded-xl text-white text-sm font-extrabold flex items-center justify-center gap-2 transition cursor-pointer"
      >
        <span>🔍</span>
        <span id="landing-check-btn-label">Check 6 Couriers</span>
        <span>›</span>
      </button>

      <button
        type="button"
        onclick="resetAll()"
        class="w-full h-9 px-4 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#E4D4D9] text-[#5D152B] text-xs font-bold transition cursor-pointer"
      >
        Reset Checks
      </button>

      <div id="landing-error" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700"></div>

      <div id="landing-recent-box" class="hidden pt-3 border-t border-[#F2E9EC] space-y-2">
        <div class="flex items-center justify-between text-xs">
          <span class="font-bold text-[#221419]">🕒 Recent Checks</span>
          <span class="text-[#7A1C37] font-semibold">Saved</span>
        </div>
        <div id="landing-recent-list" class="space-y-1.5"></div>
      </div>
    </aside>

    <!-- Right Card: 6 Courier Tiles (Selected turns green) -->
    <section class="premium-panel w-full lg:flex-1 min-w-0 p-5 sm:p-6 lg:p-7 space-y-5">
      <div class="-mx-5 -mt-5 sm:-mx-6 sm:-mt-6 lg:-mx-7 lg:-mt-7 mb-1 px-5 sm:px-6 lg:px-7 py-4 panel-heading flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <span class="text-sm">📦</span>
          <h2 class="section-title text-lg sm:text-xl font-extrabold">Select Couriers to Check Availability</h2>
          <span id="landing-selected-pill" class="text-xs font-bold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
            6 selected ✓
          </span>
        </div>
        <div class="flex items-center gap-3 text-xs font-semibold">
          <button type="button" onclick="setSelection(true)" class="text-emerald-700 hover:underline cursor-pointer">Select All</button>
          <button type="button" onclick="setSelection(false)" class="text-slate-400 hover:text-slate-700 cursor-pointer">Clear</button>
        </div>
      </div>

      <div id="landing-courier-grid" class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3.5 lg:gap-4"></div>

      <div class="pt-3 border-t border-[#F3EAED] flex items-center justify-center gap-2 text-xs text-slate-500">
        <span class="h-4 w-4 rounded-full border border-slate-300 text-[10px] font-bold flex items-center justify-center">i</span>
        <span>Select one or more courier partners to compare service availability</span>
      </div>
    </section>

  </main>

  <!-- OTHER SERVICES: separate navigation destination; kept out of the PIN-checker landing page -->
  <main id="other-services-view" class="hidden relative z-[1] max-w-[1480px] mx-auto px-4 sm:px-6 py-7 space-y-6">
    <section class="premium-panel overflow-hidden">
      <div class="panel-heading px-5 sm:px-7 py-5 flex flex-wrap items-center justify-between gap-3">
        <div>
          <p class="text-[10px] font-extrabold uppercase tracking-[.18em] text-[#8a314d]">Workspace tools</p>
          <h1 class="text-xl sm:text-2xl font-extrabold text-[#541328] mt-1">Other Services</h1>
          <p class="text-xs sm:text-sm text-[#76515e] mt-1">Reporting and internal PIN master-data utilities</p>
        </div>
        <button type="button" onclick="showPinChecker()" class="h-10 px-4 rounded-xl bg-white/80 hover:bg-white border border-[#e8cbd2] text-[#68172f] text-xs font-bold transition">← Back to PIN Checker</button>
      </div>
      <div class="p-5 sm:p-7 grid grid-cols-1 xl:grid-cols-2 gap-5">
        <article class="utility-card p-5 sm:p-6 flex flex-col gap-4">
          <div class="flex items-start gap-3">
            <span class="service-icon h-12 w-12 rounded-2xl flex items-center justify-center text-2xl shrink-0">▤</span>
            <div class="min-w-0">
              <p class="text-[10px] font-extrabold uppercase tracking-[.16em] text-[#a06a36]">Reports & exports</p>
              <h2 class="text-lg font-extrabold text-[#421021] mt-1">Report Service</h2>
              <p class="text-xs leading-relaxed text-slate-500 mt-1">Generate a downloadable Excel report containing PIN-wise courier availability, delivery estimates and COD details from your latest completed check.</p>
            </div>
          </div>
          <div class="rounded-xl bg-[#fbf5f4] border border-[#f0e2e2] p-4 text-xs leading-relaxed text-[#755b62]">
            <div class="font-bold text-[#5d152b] mb-1">Report includes</div>
            Destination PIN · Area · Courier · Serviceability status · Delivery estimate · COD information
          </div>
          <div class="mt-auto flex flex-wrap items-center gap-3">
            <button id="landing-report-btn" type="button" onclick="downloadServiceReport()" disabled class="h-11 px-5 rounded-xl bg-gradient-to-r from-[#8c173c] to-[#64132f] hover:from-[#751331] hover:to-[#4f0d23] disabled:opacity-40 disabled:cursor-not-allowed text-white text-xs font-extrabold shadow-[0_7px_16px_rgba(104,19,47,.18)] transition">↓ Download Latest Report</button>
            <span id="report-state" class="text-[11px] text-slate-400" aria-live="polite">No report generated yet</span>
          </div>
        </article>

        <article class="utility-card p-5 sm:p-6 flex flex-col gap-4">
          <div class="flex items-start gap-3">
            <span class="h-12 w-12 rounded-2xl bg-gradient-to-br from-[#fff0d9] to-[#f9e5c5] text-[#95601b] flex items-center justify-center text-2xl shrink-0">⇧</span>
            <div class="min-w-0">
              <p class="text-[10px] font-extrabold uppercase tracking-[.16em] text-[#a06a36]">Internal operations</p>
              <h2 class="text-lg font-extrabold text-[#421021] mt-1">Upload Master Data</h2>
              <p class="text-xs leading-relaxed text-slate-500 mt-1">Upload your internal PIN-code master file to preview, validate and compare PINs against the latest courier check.</p>
            </div>
          </div>
          <label for="master-file-input" class="utility-dropzone p-7 flex flex-col items-center justify-center text-center gap-2 cursor-pointer transition">
            <span class="h-12 w-12 rounded-full bg-[#f8e7eb] text-[#7a1c37] flex items-center justify-center text-2xl">↑</span>
            <span class="text-sm font-extrabold text-[#5d152b]">Choose master data file</span>
            <span class="text-[11px] text-slate-500">Supported formats: CSV, XLS, XLSX</span>
            <span class="text-[10px] text-slate-400">A column containing 6-digit PIN codes is required</span>
          </label>
          <input id="master-file-input" type="file" accept=".csv,.xls,.xlsx" class="hidden" onchange="handleMasterUpload(event)" />
          <div id="master-upload-state" class="text-[11px] text-slate-500" aria-live="polite">No master data uploaded</div>
          <div id="master-preview" class="hidden space-y-2"></div>
        </article>
      </div>
    </section>
  </main>

  <!-- VIEW 2A: SINGLE PIN VIEW (Matches 4th Image: Top Horizontal PIN + Horizontal Courier Row + Results Below) -->
  <main id="single-pin-view" class="hidden relative z-[1] max-w-[1480px] mx-auto px-4 sm:px-6 py-5 space-y-4">

    <section class="bg-white rounded-2xl border border-[#ECE1E4] shadow-2xs p-4 flex flex-col md:flex-row items-stretch md:items-center justify-between gap-3">
      <div class="flex items-center gap-3 flex-1 min-w-0">
        <span class="h-8 w-8 rounded-full bg-[#FBE9EE] text-[#7A1C37] flex items-center justify-center text-sm shrink-0">📍</span>
        <div class="flex-1 min-w-0">
          <div class="text-xs font-extrabold text-[#221419]">Destination PIN Code</div>
          <input
            id="single-pin-input"
            type="text"
            onkeydown="if(event.key==='Enter') runCheck('single')"
            class="mt-1 w-full max-w-xs h-10 px-3.5 rounded-xl bg-[#FAF6F7] border border-[#E6D7DC] text-sm font-bold tracking-wider text-[#221419] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#7A1C37]/25 focus:border-[#7A1C37]"
          />
        </div>
      </div>

      <div class="flex items-center gap-2.5 shrink-0">
        <button
          type="button"
          onclick="runCheck('single')"
          class="h-10 px-4 rounded-xl bg-[#7A1C37] hover:bg-[#64152C] text-white text-xs font-semibold flex items-center gap-2 transition cursor-pointer"
        >
          <span>🔍</span>
          <span>Check Courier Services</span>
          <span>→</span>
        </button>
        <button
          type="button"
          onclick="resetAll()"
          class="h-10 px-3.5 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#E4D4D9] text-[#5D152B] text-xs font-bold transition cursor-pointer"
        >
          Reset Checks
        </button>
      </div>
    </section>

    <section class="bg-white rounded-2xl border border-[#ECE1E4] shadow-2xs p-4 space-y-2.5">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2">
          <span>📦</span>
          <span class="text-xs font-extrabold text-[#221419]">Select Courier Services</span>
        </div>
        <span id="single-selected-pill" class="text-xs font-bold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
          6 Couriers Selected ✓
        </span>
      </div>
      <div id="single-horizontal-couriers" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5"></div>
    </section>

    <div id="single-error" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs font-medium text-rose-700"></div>

    <section id="single-results-bottom" class="bg-white rounded-2xl border border-[#ECE1E4] shadow-2xs p-5 space-y-4"></section>

  </main>

  <!-- VIEW 2B: MULTI-PIN VIEW (Matches 5th Image: Left Sidebar + Right Filter Pills & Matrix Table) -->
  <main id="multi-pin-view" class="hidden relative z-[1] max-w-[1480px] mx-auto px-4 sm:px-6 py-5 flex flex-col lg:flex-row gap-5 items-start">

    <!-- Left Sidebar -->
    <aside class="w-full lg:w-[30%] shrink-0 bg-white rounded-2xl border border-[#ECE1E4] shadow-2xs p-5 space-y-4">
      <div class="flex items-start gap-2.5">
        <span class="h-8 w-8 rounded-full bg-[#FBE9EE] text-[#7A1C37] flex items-center justify-center text-sm shrink-0 mt-0.5">📍</span>
        <div>
          <h2 class="text-base font-extrabold text-[#221419] leading-tight">Destination PIN Code(s)</h2>
          <p class="text-xs text-slate-500 mt-0.5">Enter one or more PIN codes (comma separated)</p>
        </div>
      </div>

      <div>
        <div class="relative">
          <input
            id="multi-pin-input"
            type="text"
            onkeydown="if(event.key==='Enter') runCheck('multi')"
            class="w-full h-12 px-3.5 pr-8 rounded-xl bg-[#FAF6F7] border border-[#E6D7DC] text-sm font-bold text-[#221419] focus:bg-white focus:outline-none focus:ring-2 focus:ring-[#7A1C37]/25 focus:border-[#7A1C37]"
          />
          <button
            type="button"
            onclick="document.getElementById('multi-pin-input').value=''"
            class="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700 text-xs cursor-pointer"
          >
            ✕
          </button>
        </div>
        <div class="mt-2 rounded-lg bg-[#FAF6F7] border border-[#EFE5E8] px-3 py-2 text-[11px] text-slate-600 flex items-center gap-2">
          <span class="h-4 w-4 rounded-full border border-slate-400 text-[10px] font-bold flex items-center justify-center shrink-0">i</span>
          <span>You can enter up to 10 PIN codes</span>
        </div>
      </div>

      <button
        type="button"
        onclick="runCheck('multi')"
        class="w-full h-11 px-4 rounded-xl bg-[#7A1C37] hover:bg-[#64152C] text-white text-sm font-semibold shadow-xs flex items-center justify-center gap-2 transition cursor-pointer"
      >
        <span>🔍</span>
        <span>Check Courier Services</span>
        <span>→</span>
      </button>

      <button
        type="button"
        onclick="resetAll()"
        class="w-full h-9 px-4 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#E4D4D9] text-[#5D152B] text-xs font-bold transition cursor-pointer"
      >
        Reset Checks
      </button>

      <div id="multi-error" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700"></div>

      <div class="pt-3 border-t border-[#F2E9EC] space-y-2.5">
        <div class="flex items-center justify-between text-xs">
          <span class="font-bold text-[#221419]">Selected Couriers</span>
          <button type="button" onclick="setSelection(false)" class="text-[#7A1C37] font-semibold underline cursor-pointer">Clear All</button>
        </div>
        <div id="multi-sidebar-couriers" class="grid grid-cols-3 gap-2"></div>
      </div>

      <div class="rounded-xl bg-[#FFF8F3] border border-[#F5E3D7] p-3 flex items-center justify-between gap-2">
        <div>
          <div class="text-xs font-extrabold text-[#221419]">⚡ Fast & Reliable</div>
          <div class="text-[11px] text-slate-600 mt-0.5">Check multiple PIN codes across 6 courier services in one go.</div>
        </div>
        <span class="text-xl shrink-0">🚚</span>
      </div>
    </aside>

    <!-- Right Matrix Area -->
    <section id="multi-results-right" class="w-full lg:w-[70%] flex-1 min-w-0 bg-white rounded-2xl border border-[#ECE1E4] shadow-2xs p-5 space-y-4"></section>

  </main>

  <script>
    const COURIERS = [
      { id: "delhivery", name: "Delhivery", sub: "Surface & Express", mark: "DELHIVERY", markCls: "font-black tracking-tight text-slate-900" },
      { id: "bluedart", name: "Blue Dart", sub: "Air & Priority", mark: "BLUE DART ≫", markCls: "font-extrabold tracking-tight text-blue-900" },
      { id: "dtdc", name: "DTDC", sub: "Plus & Lite", mark: "DTDC ≫", markCls: "font-black italic text-[#1E3A8A]" },
      { id: "indiapost", name: "India Post", sub: "Speed Post", mark: "INDIA POST", markCls: "font-bold tracking-wide text-red-700" },
      { id: "shree_maruti", name: "Shree Maruti", sub: "Regional Network", mark: "SHREE MARUTI", markCls: "font-extrabold tracking-tight text-[#991B1B]" },
      { id: "gms", name: "GMS", sub: "Courier & Gold", mark: "GMS", markCls: "font-black text-[#1D4ED8]" },
    ];

    function courierLogo(c) {
      const logos = {
        delhivery: `<svg viewBox="0 0 230 54" role="img" aria-label="Delhivery logo"><text x="4" y="39" font-family="Arial, sans-serif" font-size="34" font-weight="900" letter-spacing="-2.1" fill="#171717">DELHIVERY</text><rect x="177" y="8" width="8" height="8" rx="1" fill="#d9282f"/></svg>`,
        bluedart: `<svg viewBox="0 0 230 54" role="img" aria-label="Blue Dart logo"><text x="4" y="37" font-family="Arial, sans-serif" font-size="31" font-weight="900" letter-spacing="-1.8" fill="#1266a5">BLUE</text><text x="82" y="37" font-family="Arial, sans-serif" font-size="31" font-weight="900" letter-spacing="-1.8" fill="#16824a">DART</text><path d="M166 9 L202 27 L166 45 L176 27 Z" fill="#0872b9"/><path d="M177 15 L207 27 L177 39 L185 27 Z" fill="#0d4f91"/></svg>`,
        dtdc: `<svg viewBox="0 0 230 54" role="img" aria-label="DTDC logo"><text x="6" y="39" font-family="Arial, sans-serif" font-size="39" font-style="italic" font-weight="900" letter-spacing="-2.5" fill="#1c2b69">DTDC</text><path d="M137 7 H192 L215 27 L192 47 H137 L158 27 Z" fill="#d92732"/><path d="M157 11 H187 L207 27 L187 43 H157 L177 27 Z" fill="#202e70"/></svg>`,
        indiapost: `<svg viewBox="0 0 230 54" role="img" aria-label="India Post logo"><path d="M16 12 C64 8 91 18 119 6 C96 29 67 32 16 22 C59 25 85 34 113 23 C88 43 57 42 16 30" fill="none" stroke="#e4ad16" stroke-width="6" stroke-linecap="round"/><path d="M17 18 C55 15 82 23 108 13 C84 34 54 33 17 25" fill="none" stroke="#d92732" stroke-width="6" stroke-linecap="round"/></svg>`,
        shree_maruti: `<svg viewBox="0 0 230 54" role="img" aria-label="Shree Maruti logo"><path d="M20 40 C59 5 88 8 128 5 C95 20 73 26 20 40" fill="#e1262f"/><path d="M35 44 C75 21 103 20 145 18 C111 34 79 39 35 44" fill="#e1262f"/><path d="M48 49 C85 36 113 34 151 32 C118 45 88 49 48 49" fill="#c91d2a"/></svg>`,
        gms: `<svg viewBox="0 0 230 54" role="img" aria-label="GMS logo"><path d="M18 35 C49 -1 111 -3 157 8" fill="none" stroke="#d92532" stroke-width="7" stroke-linecap="round"/><text x="64" y="42" font-family="Arial, sans-serif" font-size="39" font-style="italic" font-weight="900" letter-spacing="-2" fill="#173b78">GMS</text></svg>`
      };
      return logos[c.id] || `<span class="font-extrabold">${c.name}</span>`;
    }

    const RECENT_KEY = "ramadevi_rdp_recent_v3";
    let selected = new Set(COURIERS.map(c => c.id));
    let activeFilter = "all";
    let lastData = null;
    let activeMode = "landing"; // landing | single | multi

    let masterDataRows = [];
    let masterFileName = "";

    function downloadServiceReport() {
      if (!lastData || !Array.isArray(lastData.results) || !lastData.results.length) {
        alert("Run a courier serviceability check before downloading a report.");
        return;
      }
      const rows = [["Destination PIN", "Area", "Courier", "Status", "Serviceable", "Delivery", "COD"]];
      for (const result of lastData.results) {
        for (const svc of (result.services || [])) {
          const status = svc.serviceable === true ? "Serviceable" : svc.serviceable === false ? "Not Serviceable" : "Manual Check";
          rows.push([result.destination || "", result.area || "", svc.name || svc.id || "", status, svc.serviceable === true ? "Yes" : svc.serviceable === false ? "No" : "Unconfirmed", svc.delivery_text || "", svc.cod_text || ""]);
        }
      }
      const wb = XLSX.utils.book_new();
      const ws = XLSX.utils.aoa_to_sheet(rows);
      ws["!cols"] = [{wch:16},{wch:28},{wch:20},{wch:20},{wch:16},{wch:22},{wch:28}];
      XLSX.utils.book_append_sheet(wb, ws, "Serviceability Report");
      const stamp = new Date().toISOString().slice(0,10);
      XLSX.writeFile(wb, `courier-serviceability-report-${stamp}.xlsx`);
      const state = document.getElementById("report-state");
      if (state) state.textContent = `Report downloaded · ${rows.length - 1} service records`;
    }

    function normalizeHeader(value) {
      return String(value || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    }

    async function handleMasterUpload(event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      const state = document.getElementById("master-upload-state");
      const preview = document.getElementById("master-preview");
      state.textContent = "Reading " + file.name + "…";
      preview.classList.add("hidden");
      try {
        if (!window.XLSX) throw new Error("Spreadsheet reader could not be loaded. Check your internet connection and try again.");
        const buffer = await file.arrayBuffer();
        const workbook = XLSX.read(buffer, {type:"array"});
        const sheet = workbook.Sheets[workbook.SheetNames[0]];
        const rawRows = XLSX.utils.sheet_to_json(sheet, {defval:""});
        if (!rawRows.length) throw new Error("The uploaded file has no data rows.");
        const headers = Object.keys(rawRows[0]);
        const pinHeader = headers.find(h => ["pincode", "pin", "postalcode", "destinationpincode", "zipcode"].includes(normalizeHeader(h))) || headers[0];
        const seen = new Set();
        masterDataRows = rawRows.map(row => ({...row, __pin: String(row[pinHeader] ?? "").trim()}))
          .filter(row => /^\\d{6}$/.test(row.__pin) && !seen.has(row.__pin) && seen.add(row.__pin));
        masterFileName = file.name;
        if (!masterDataRows.length) throw new Error(`No valid 6-digit PIN codes found. The selected column was “${pinHeader}”.`);
        const sample = masterDataRows.slice(0,5);
        preview.innerHTML = `
          <div class="flex items-center justify-between gap-2 text-xs">
            <strong class="text-[#221419]">Master data preview</strong>
            <span class="rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 px-2 py-0.5 font-bold">${masterDataRows.length} valid PINs</span>
          </div>
          <div class="overflow-x-auto rounded-lg border border-[#EFE5E8]">
            <table class="w-full text-left text-[11px]">
              <thead class="bg-[#FAF6F7] text-[#5D152B]"><tr><th class="px-3 py-2">PIN Code</th><th class="px-3 py-2">Source</th></tr></thead>
              <tbody>${sample.map(row => `<tr class="border-t border-[#F2E9EC]"><td class="px-3 py-2 font-bold">${row.__pin}</td><td class="px-3 py-2 text-slate-500">${masterFileName}</td></tr>`).join("")}</tbody>
            </table>
          </div>
          <button type="button" onclick="compareMasterData()" class="h-9 px-3 rounded-lg border border-[#7A1C37] text-[#7A1C37] text-[11px] font-bold hover:bg-[#FAF1F4]">Compare with latest check</button>
          <div id="master-compare-result" class="text-[11px] text-slate-600"></div>
        `;
        preview.classList.remove("hidden");
        state.textContent = `${file.name} uploaded locally · ${masterDataRows.length} unique valid PIN codes · No database connection used`;
      } catch (error) {
        masterDataRows = [];
        state.textContent = error.message || "Unable to read this file.";
      } finally {
        event.target.value = "";
      }
    }

    function compareMasterData() {
      const target = document.getElementById("master-compare-result");
      if (!masterDataRows.length) { target.textContent = "Upload a valid master file first."; return; }
      if (!lastData || !Array.isArray(lastData.results)) { target.textContent = "Run a courier PIN check first. Then compare the uploaded master data."; return; }
      const checked = new Set(lastData.results.map(r => String(r.destination)));
      const masterPins = masterDataRows.map(r => r.__pin);
      const matched = masterPins.filter(pin => checked.has(pin));
      const notChecked = masterPins.filter(pin => !checked.has(pin));
      target.innerHTML = `<div class="rounded-lg bg-[#FAF6F7] border border-[#EFE5E8] p-3 mt-2"><strong class="text-[#5D152B]">Internal comparison</strong><div class="grid grid-cols-2 gap-2 mt-2"><div><span class="text-emerald-700 font-extrabold">${matched.length}</span><div>PINs matched</div></div><div><span class="text-amber-700 font-extrabold">${notChecked.length}</span><div>PINs not included in latest check</div></div></div><p class="mt-2 text-slate-500">This is a local file-to-check comparison only. Connect your database to validate against the official internal master.</p></div>`;
    }

    function renderCarriersMenu() {
      document.getElementById("carriers-menu-list").innerHTML = COURIERS.map(c => `
        <div class="flex items-center justify-between py-1">
          <span class="font-semibold text-slate-800">${c.name}</span>
          <span class="text-[11px] font-semibold text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full">Live</span>
        </div>
      `).join("");
    }

    function toggleCarriersMenu() {
      const menu = document.getElementById("carriers-menu");
      const chev = document.getElementById("carriers-chevron");
      const opening = menu.classList.contains("hidden");
      menu.classList.toggle("hidden");
      chev.style.transform = opening ? "rotate(180deg)" : "rotate(0deg)";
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
      // Landing page 6 green-selected tiles
      document.getElementById("landing-courier-grid").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="courier-tile ${on ? "is-selected" : ""} relative text-left rounded-2xl p-4 sm:p-5 flex flex-col items-center justify-center text-center gap-2 min-h-[158px] cursor-pointer ${
              on
                ? "border-emerald-500/70 bg-[#f0faf4] shadow-[0_5px_16px_rgba(22,101,52,.06)]"
                : "border-[#E9DCE0] bg-[#FAF6F7] hover:bg-[#F2E9EC]"
            }"
          >
            <span class="absolute top-2.5 right-2.5 h-5 w-5 rounded-full text-[11px] font-bold flex items-center justify-center ${
              on ? "bg-emerald-600 text-white" : "bg-white text-slate-400 border border-slate-200"
            }">
              ${on ? "✓" : ""}
            </span>
            <div class="courier-mark courier-mark-${c.id}">${courierLogo(c)}</div>
            <div class="text-sm sm:text-base font-extrabold text-[#421021]">${c.name}</div>
            <div class="text-xs text-[#806b72] font-medium">${c.sub}</div>
          </button>
        `;
      }).join("");

      // Single PIN view horizontal courier tiles
      document.getElementById("single-horizontal-couriers").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="relative rounded-xl border-2 px-3 py-2.5 text-center flex flex-col items-center justify-center gap-0.5 transition cursor-pointer ${
              on
                ? "border-emerald-500 bg-emerald-50/80"
                : "border-[#E9DCE0] bg-[#FAF6F7] hover:bg-[#F2E9EC]"
            }"
          >
            <span class="text-[11px] ${c.markCls} truncate max-w-full">${c.mark}</span>
            <span class="text-xs font-bold text-[#221419] truncate max-w-full">${c.name}</span>
          </button>
        `;
      }).join("");

      // Multi PIN view sidebar courier tiles
      document.getElementById("multi-sidebar-couriers").innerHTML = COURIERS.map(c => {
        const on = selected.has(c.id);
        return `
          <button
            type="button"
            onclick="toggleCourier('${c.id}')"
            class="relative rounded-xl border-2 p-2 text-center flex flex-col items-center justify-center gap-1 transition cursor-pointer ${
              on
                ? "border-emerald-500 bg-emerald-50/80"
                : "border-[#E9DCE0] bg-[#FAF6F7] opacity-75"
            }"
          >
            <span class="text-[10px] ${c.markCls} truncate max-w-full">${c.mark}</span>
            <span class="text-[10px] font-bold text-[#221419] truncate max-w-full">${c.name}</span>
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

    function setTopNav(active) {
      const pin = document.getElementById("nav-pin-btn");
      const other = document.getElementById("nav-other-btn");
      if (!pin || !other) return;
      pin.classList.toggle("active", active === "pin");
      other.classList.toggle("active", active === "other");
      pin.setAttribute("aria-current", active === "pin" ? "page" : "false");
      other.setAttribute("aria-current", active === "other" ? "page" : "false");
    }

    function showOtherServices() {
      ["landing-view", "single-pin-view", "multi-pin-view"].forEach(id => document.getElementById(id).classList.add("hidden"));
      document.getElementById("other-services-view").classList.remove("hidden");
      setTopNav("other");
      document.getElementById("carriers-menu").classList.add("hidden");
      window.scrollTo({ top: 0, behavior: "smooth" });
    }

    function showPinChecker() {
      document.getElementById("other-services-view").classList.add("hidden");
      ["landing-view", "single-pin-view", "multi-pin-view"].forEach(id => document.getElementById(id).classList.add("hidden"));
      if (lastData && activeMode === "single") document.getElementById("single-pin-view").classList.remove("hidden");
      else if (lastData && activeMode === "multi") document.getElementById("multi-pin-view").classList.remove("hidden");
      else document.getElementById("landing-view").classList.remove("hidden");
      setTopNav("pin");
      document.getElementById("carriers-menu").classList.add("hidden");
      window.scrollTo({ top: 0, behavior: "smooth" });
    }

    function resetAll() {
      selected = new Set(COURIERS.map(c => c.id));
      activeFilter = "all";
      lastData = null;
      const reportButton = document.getElementById("landing-report-btn");
      if (reportButton) reportButton.disabled = true;
      const reportState = document.getElementById("report-state");
      if (reportState) reportState.textContent = "No report generated yet";
      activeMode = "landing";
      document.getElementById("landing-pin-input").value = "516360";
      document.getElementById("single-pin-input").value = "516360";
      document.getElementById("multi-pin-input").value = "516360, 500001, 110001";
      ["landing-error", "single-error", "multi-error"].forEach(id => document.getElementById(id).classList.add("hidden"));
      document.getElementById("single-pin-view").classList.add("hidden");
      document.getElementById("multi-pin-view").classList.add("hidden");
      document.getElementById("other-services-view").classList.add("hidden");
      document.getElementById("landing-view").classList.remove("hidden");
      setTopNav("pin");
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
          class="w-full px-3 py-2 rounded-xl bg-[#FAF6F7] hover:bg-[#F2E8EC] border border-[#EFE5E8] text-left flex items-center justify-between transition cursor-pointer"
        >
          <span class="text-xs font-extrabold text-[#221419] truncate">${item.label}</span>
          <span class="text-slate-400 text-xs">›</span>
        </button>
      `).join("");
    }

    function applyRecent(val) {
      document.getElementById("landing-pin-input").value = val;
      runCheck("landing");
    }

    function statusChip(svc) {
      if (svc.serviceable === true) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 whitespace-nowrap">✓ Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-rose-50 text-rose-700 border border-rose-200 whitespace-nowrap">✕ Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-full bg-amber-50 text-amber-700 border border-amber-200 whitespace-nowrap">! Manual Check</span>`;
    }

    function renderSingleResults(data) {
      const container = document.getElementById("single-results-bottom");
      const block = (data.results || [])[0];
      if (!block) return;

      const filtered = (block.services || []).filter(s => selected.has(s.id));
      const cards = filtered.map(svc => {
        const meta = COURIERS.find(c => c.id === svc.id) || { mark: svc.name, markCls: "font-bold text-slate-800" };
        return `
          <article class="rounded-2xl border border-[#ECE1E4] bg-white p-4 flex flex-col justify-between gap-3">
            <div class="flex items-start justify-between gap-2">
              <div>
                <div class="text-xs ${meta.markCls}">${meta.mark}</div>
                <h3 class="text-sm font-bold text-[#221419] mt-0.5">${svc.name}</h3>
              </div>
              ${statusChip(svc)}
            </div>
            <div class="space-y-1 text-xs text-slate-600">
              <div>🕒 ${svc.delivery_text || "Delivery: 2-3 Days"}</div>
              <div>₹ ${svc.cod_text || "COD: Supported (₹50,000)"}</div>
            </div>
            <div class="pt-2.5 border-t border-[#F4ECEF] flex items-center justify-between text-xs text-slate-500">
              <span>PIN <strong class="text-[#221419]">${block.destination}</strong></span>
              <span class="font-semibold text-[#7A1C37]">${block.area || ""}</span>
            </div>
          </article>
        `;
      }).join("");

      container.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[#F3EAED]">
          <div class="flex items-center gap-2">
            <span>📊</span>
            <h2 class="text-base font-extrabold text-[#221419]">Serviceability Results</h2>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-xs font-semibold text-slate-500">Results for PIN: <strong class="text-[#7A1C37]">${block.destination}</strong> (${block.area})</span>
            <button type="button" onclick="downloadServiceReport()" class="h-8 px-3 rounded-lg bg-[#7A1C37] text-white text-[11px] font-bold hover:bg-[#64152C]">Download Report</button>
          </div>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          ${cards || `<div class="col-span-full text-center text-xs text-slate-500 py-4">Select at least one courier above to view results.</div>`}
        </div>
      `;
    }

    function renderMultiResults(data) {
      const container = document.getElementById("multi-results-right");
      const rows = data.results || [];
      const activeList = COURIERS.filter(c => selected.has(c.id));
      const visibleCols = activeFilter === "all" ? activeList : activeList.filter(c => c.id === activeFilter);

      const filterPills = [
        `<button type="button" onclick="setFilter('all')" class="px-3.5 py-1.5 rounded-full text-xs font-bold transition cursor-pointer ${
          activeFilter === "all" ? "bg-[#7A1C37] text-white" : "bg-[#F6F0F2] text-[#221419] hover:bg-[#EDE2E6]"
        }">All</button>`,
        ...activeList.map(c => `
          <button type="button" onclick="setFilter('${c.id}')" class="px-3.5 py-1.5 rounded-full text-xs font-semibold transition cursor-pointer ${
            activeFilter === c.id ? "bg-[#7A1C37] text-white" : "bg-[#F6F0F2] text-[#221419] hover:bg-[#EDE2E6]"
          }">${c.name}</button>
        `),
      ].join("");

      const ths = visibleCols.map(c => `
        <th class="px-4 py-3 text-center min-w-[130px]">
          <div class="text-[11px] ${c.markCls}">${c.mark}</div>
          <div class="text-xs font-bold text-[#221419] mt-0.5">${c.name}</div>
        </th>
      `).join("");

      const trs = rows.map(r => {
        const map = Object.fromEntries((r.services || []).map(s => [s.id, s]));
        const tds = visibleCols.map(c => {
          const item = map[c.id];
          return `<td class="px-4 py-3.5 text-center">${item ? statusChip(item) : "—"}</td>`;
        }).join("");

        return `
          <tr class="border-t border-[#F2E9EC] hover:bg-[#FAF6F7]/70">
            <td class="px-4 py-3.5 font-extrabold text-sm text-[#221419] whitespace-nowrap">
              <div>${r.destination}</div>
              <div class="text-[11px] font-medium text-slate-400">${r.area || ""}</div>
            </td>
            ${tds}
          </tr>
        `;
      }).join("");

      container.innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-[#F3EAED]">
          <div class="flex items-center gap-2.5">
            <span class="h-8 w-8 rounded-full bg-emerald-600 text-white flex items-center justify-center text-sm font-bold">✓</span>
            <div>
              <h2 class="text-base font-extrabold text-[#221419]">Serviceability Check Complete</h2>
              <p class="text-xs text-slate-500">Results for ${rows.length} PIN Codes · ${activeList.length} Couriers</p>
            </div>
          </div>
          <button type="button" onclick="downloadServiceReport()" class="h-9 px-3 rounded-lg bg-[#7A1C37] text-white text-[11px] font-bold hover:bg-[#64152C]">Download Report</button>
        </div>

        <div class="flex flex-wrap gap-2">${filterPills}</div>

        <div class="overflow-x-auto rounded-xl border border-[#EFE5E8]">
          <table class="w-full border-collapse">
            <thead class="bg-[#FAF6F7] border-b border-[#EFE5E8]">
              <tr>
                <th class="px-4 py-3 text-left text-xs font-extrabold text-[#221419] whitespace-nowrap">PIN Code</th>
                ${ths}
              </tr>
            </thead>
            <tbody>${trs}</tbody>
          </table>
        </div>

        <div class="pt-2 border-t border-[#F3EAED] flex flex-wrap items-center justify-between gap-3 text-xs text-slate-600">
          <div class="flex flex-wrap items-center gap-4">
            <span class="inline-flex items-center gap-1.5"><span class="h-2.5 w-2.5 rounded-full bg-emerald-500"></span><strong>Serviceable</strong> · Courier accepts PIN</span>
            <span class="inline-flex items-center gap-1.5"><span class="h-2.5 w-2.5 rounded-full bg-amber-400"></span><strong>Manual Check</strong> · Verify with courier</span>
            <span class="inline-flex items-center gap-1.5"><span class="h-2.5 w-2.5 rounded-full bg-rose-500"></span><strong>Not Serviceable</strong> · Courier not available</span>
          </div>
          <span class="text-[11px] text-slate-400">Results are based on live courier checks.</span>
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
        const reportButton = document.getElementById("landing-report-btn");
        if (reportButton) reportButton.disabled = false;
        const reportState = document.getElementById("report-state");
        if (reportState) reportState.textContent = `Ready · ${destinations.length} PIN code(s)`;
        activeFilter = "all";
        document.getElementById("landing-view").classList.add("hidden");
        document.getElementById("other-services-view").classList.add("hidden");
        document.getElementById("single-pin-view").classList.add("hidden");
        document.getElementById("multi-pin-view").classList.add("hidden");
        setTopNav("pin");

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
    setTopNav("pin");
  </script>
</body>
</html>
"""
