import asyncio
import re
import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Multi-Carrier Pincode Serviceability Console")

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours


class CheckRequest(BaseModel):
    origin: str = Field(..., pattern=r"^\d{6}$")
    destinations: list[str] = Field(..., min_length=1, max_length=50)
    services: list[str] | None = None


def _extract_service_flag(text_or_obj: Any, carrier_names: list[str]) -> tuple[bool | None, str]:
    """Best-effort parser for JSON, HTML, or plain text carrier responses."""
    if text_or_obj is None:
        return None, "No response data received"

    if isinstance(text_or_obj, (dict, list)):
        raw_str = str(text_or_obj)
        low_str = raw_str.lower()
        for k in ("serviceable", "is_serviceable", "isServiceable", "delivery", "status", "available"):
            if isinstance(text_or_obj, dict) and k in text_or_obj:
                val = text_or_obj[k]
                if isinstance(val, bool):
                    return val, f"{'Serviceable' if val else 'Not serviceable'} (API)"
                if isinstance(val, str):
                    lv = val.strip().lower()
                    if any(w in lv for w in ("not serviceable", "unserviceable", "no", "false", "unavailable", "inactive")):
                        return False, f"Not serviceable ({val.strip()[:80]})"
                    if any(w in lv for w in ("serviceable", "yes", "true", "available", "active", "success", "ok")):
                        return True, f"Serviceable ({val.strip()[:80]})"

        if any(w in low_str for w in ("not serviceable", "unserviceable", "non-serviceable", '"serviceable": false', "'serviceable': false")):
            return False, "Marked as not serviceable in response"
        if any(w in low_str for w in ('"serviceable": true', "'serviceable': true", '"available": true', "serviceable")):
            return True, "Marked as serviceable in response"

        compact = re.sub(r"\s+", " ", raw_str).strip()
        return None, f"Response received: {compact[:120]}"

    raw_text = str(text_or_obj)
    clean_text = re.sub(r"<[^>]+>", " ", raw_text)
    clean_text = re.sub(r"&nbsp;", " ", clean_text)
    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    low_clean = clean_text.lower()

    for cname in carrier_names:
        pattern = re.compile(re.escape(cname), re.IGNORECASE)
        for m in pattern.finditer(clean_text):
            start = max(0, m.start() - 40)
            end = min(len(clean_text), m.end() + 140)
            snippet = clean_text[start:end]
            low_snip = snippet.lower()
            if any(neg in low_snip for neg in ("not serviceable", "unserviceable", "non serviceable", "not available", "no service")):
                return False, snippet.strip()[:140]
            if any(pos in low_snip for pos in ("serviceable", "available", "yes", "supported", "active")):
                return True, snippet.strip()[:140]

    if any(neg in low_clean for neg in ("not serviceable", "unserviceable", "non-serviceable")):
        return False, "Not serviceable"
    if "serviceable" in low_clean:
        return True, "Serviceable"

    return None, (clean_text[:130] if clean_text else "Empty response")


async def _fetch_pincode_radar(pin: str, client: httpx.AsyncClient) -> tuple[int | None, Any, str]:
    url = "https://www.pincoderadar.in/tools/pincode-serviceability"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json, text/html, */*;q=0.9",
        "Referer": "https://www.pincoderadar.in/tools/pincode-serviceability",
    }
    try:
        resp = await client.get(url, params={"pin": pin}, headers=headers)
        ct = resp.headers.get("content-type", "").lower()
        if "application/json" in ct:
            try:
                return resp.status_code, resp.json(), ""
            except Exception:
                return resp.status_code, resp.text, ""
        return resp.status_code, resp.text, ""
    except Exception as exc:
        return None, None, str(exc)


async def check_radar_carrier(
    origin: str,
    destination: str,
    client: httpx.AsyncClient,
    carrier_label: str,
    aliases: list[str],
) -> dict[str, Any]:
    status_code, payload, err = await _fetch_pincode_radar(destination, client)
    if err:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Error",
            "summary": f"Lookup error for PIN {destination}: {err[:90]}",
            "meta": {"pin": destination, "origin": origin, "source": "pincoderadar.in"},
        }
    if status_code != 200:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": f"HTTP {status_code}",
            "summary": f"PincodeRadar returned HTTP {status_code} for PIN {destination}",
            "meta": {"pin": destination, "origin": origin, "source": "pincoderadar.in"},
        }

    serviceable, detail = _extract_service_flag(payload, aliases)
    short_label = "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Check Details")
    return {
        "status": "checked",
        "serviceable": serviceable,
        "short_label": short_label,
        "summary": f"PIN {destination}: {detail}",
        "meta": {"pin": destination, "origin": origin, "source": "pincoderadar.in"},
    }


async def check_delhivery(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "Delhivery", ["delhivery"])


async def check_bluedart(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "Blue Dart", ["blue dart", "bluedart"])


async def check_dtdc(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(origin, destination, client, "DTDC", ["dtdc"])


async def check_indiapost(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    return await check_radar_carrier(
        origin,
        destination,
        client,
        "India Post (Speed Post)",
        ["india post", "speed post", "indiapost", "speedpost", "post office"],
    )


async def check_shree_maruti(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    url = "https://shreemaruti.com/wp-admin/admin-ajax.php"
    params = {
        "action": "sm_api",
        "ep": "network",
        "pincode": destination,
        "pin": destination,
        "origin": origin,
        "destination": destination,
    }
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
                "short_label": f"HTTP {resp.status_code}",
                "summary": f"Shree Maruti returned HTTP {resp.status_code} (endpoint may require POST/auth)",
                "meta": {"pin": destination, "source": "shreemaruti.com"},
            }
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        serviceable, detail = _extract_service_flag(data, ["shree maruti", "maruti"])
        short_label = "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Check Details")
        return {
            "status": "checked",
            "serviceable": serviceable,
            "short_label": short_label,
            "summary": f"PIN {destination}: {detail}",
            "meta": {"pin": destination, "source": "shreemaruti.com"},
        }
    except Exception as exc:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": f"Could not reach Shree Maruti API: {str(exc)[:90]}",
            "meta": {"pin": destination, "source": "shreemaruti.com"},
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
                "short_label": f"HTTP {resp.status_code}",
                "summary": f"GMS returned HTTP {resp.status_code}",
                "meta": {"pin": destination, "source": "gmsglobe.com"},
            }
        data = resp.json()
        pindata = data.get("pindata") if isinstance(data, dict) else None
        if isinstance(pindata, list) and len(pindata) > 0 and isinstance(pindata[0], dict):
            row = pindata[0]
            svc_type = str(row.get("service") or "").strip()
            courier_ok = str(row.get("courier") or "").strip().upper() == "Y"
            gold_ok = str(row.get("gold") or "").strip().upper() == "Y"
            logistics_ok = str(row.get("logistics") or "").strip().upper() == "Y"
            any_ok = courier_ok or gold_ok or logistics_ok
            modes = []
            if courier_ok:
                modes.append("Courier")
            if gold_ok:
                modes.append("Gold")
            if logistics_ok:
                modes.append("Logistics")
            modes_str = ", ".join(modes) if modes else "None"
            detail = f"{svc_type or 'Standard'} · Modes: {modes_str}"
            return {
                "status": "checked",
                "serviceable": any_ok,
                "short_label": "Serviceable" if any_ok else "Not Serviceable",
                "summary": f"PIN {destination}: {detail}",
                "meta": {"pin": destination, "source": "gmsglobe.com", "raw": row},
            }

        serviceable, detail = _extract_service_flag(data, ["gms"])
        short_label = "Serviceable" if serviceable is True else ("Not Serviceable" if serviceable is False else "Check Details")
        return {
            "status": "checked",
            "serviceable": serviceable,
            "short_label": short_label,
            "summary": f"PIN {destination}: {detail}",
            "meta": {"pin": destination, "source": "gmsglobe.com"},
        }
    except Exception as exc:
        return {
            "status": "manual_check",
            "serviceable": None,
            "short_label": "Unavailable",
            "summary": f"Could not reach GMS API: {str(exc)[:90]}",
            "meta": {"pin": destination, "source": "gmsglobe.com"},
        }


SERVICE_CATALOG: list[dict[str, Any]] = [
    {
        "id": "delhivery",
        "name": "Delhivery",
        "tag": "Pincode Radar",
        "handler": check_delhivery,
    },
    {
        "id": "bluedart",
        "name": "Blue Dart",
        "tag": "Pincode Radar",
        "handler": check_bluedart,
    },
    {
        "id": "dtdc",
        "name": "DTDC",
        "tag": "Pincode Radar",
        "handler": check_dtdc,
    },
    {
        "id": "indiapost",
        "name": "India Post (Speed Post)",
        "tag": "Pincode Radar",
        "handler": check_indiapost,
    },
    {
        "id": "shree_maruti",
        "name": "Shree Maruti",
        "tag": "Direct Network API",
        "handler": check_shree_maruti,
    },
    {
        "id": "gms",
        "name": "GMS",
        "tag": "Direct Pincode API",
        "handler": check_gms,
    },
]

SERVICE_MAP: dict[str, dict[str, Any]] = {s["id"]: s for s in SERVICE_CATALOG}


async def resolve_pincode_area(pincode: str, client: httpx.AsyncClient) -> str:
    try:
        resp = await client.get(f"https://api.postalpincode.in/pincode/{pincode}")
        payload = resp.json()
        if payload and payload[0].get("Status") == "Success":
            po = payload[0]["PostOffice"][0]
            return f"{po.get('District', 'Unknown')}, {po.get('State', '')}".strip(", ")
    except Exception:
        pass
    return "Location lookup unavailable"


async def evaluate_single_destination(
    origin: str,
    destination: str,
    selected_services: list[dict[str, Any]],
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    cache_key = (origin, destination)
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

        # Merge into cache entry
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
    clean_dests: list[str] = []
    for p in req.destinations:
        pin = p.strip()
        if re.fullmatch(r"\d{6}", pin) and pin not in clean_dests:
            clean_dests.append(pin)

    if not clean_dests:
        return {"error": "Provide at least one valid 6-digit destination pincode.", "results": []}

    requested_ids = req.services if req.services else [s["id"] for s in SERVICE_CATALOG]
    selected_services = [SERVICE_MAP[sid] for sid in requested_ids if sid in SERVICE_MAP]
    if not selected_services:
        selected_services = SERVICE_CATALOG

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        origin_area = await resolve_pincode_area(req.origin, client)
        tasks = [
            evaluate_single_destination(req.origin, dest, selected_services, client)
            for dest in clean_dests
        ]
        results = await asyncio.gather(*tasks)

    return {
        "origin": req.origin,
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
  <title>Serviceability Console · Multi-Carrier Route & Bulk Check</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    body { font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  </style>
</head>
<body class="bg-[#F6F7F9] text-slate-900 min-h-screen antialiased">
  <div class="max-w-6xl mx-auto px-4 sm:px-6 py-8 sm:py-10 space-y-6">

    <!-- Premium Header -->
    <header class="bg-white rounded-2xl border border-slate-200/90 shadow-2xs p-5 sm:p-6 flex flex-col lg:flex-row lg:items-center justify-between gap-4">
      <div class="space-y-1.5">
        <div class="inline-flex items-center gap-2 px-2.5 py-1 rounded-full bg-emerald-50 border border-emerald-200/80 text-[11px] font-medium text-emerald-700">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-500"></span>
          Ops Serviceability Console · 6 Carriers Ready
        </div>
        <h1 class="text-xl sm:text-2xl font-semibold tracking-tight text-slate-950">
          Pincode Serviceability Checker
        </h1>
        <p class="text-xs sm:text-sm text-slate-500">
          Check one route or paste multiple destination pincodes at once, filtered to only the carriers you select.
        </p>
      </div>

      <!-- Mode Switcher -->
      <div class="inline-flex rounded-xl bg-slate-100 p-1 border border-slate-200/80 self-start lg:self-auto">
        <button
          id="tab-single"
          type="button"
          onclick="setMode('single')"
          class="px-3.5 py-2 rounded-lg text-xs font-semibold bg-white text-slate-950 shadow-2xs transition cursor-pointer"
        >
          One destination
        </button>
        <button
          id="tab-bulk"
          type="button"
          onclick="setMode('bulk')"
          class="px-3.5 py-2 rounded-lg text-xs font-semibold text-slate-600 hover:text-slate-950 transition cursor-pointer"
        >
          Many pincodes (Table)
        </button>
      </div>
    </header>

    <!-- Main Input & Carrier Selector Card -->
    <section class="bg-white rounded-2xl border border-slate-200/90 shadow-xs p-5 sm:p-7 space-y-6">

      <!-- Origin + Destination Controls -->
      <div class="grid grid-cols-1 md:grid-cols-12 gap-4 items-end">
        <div class="md:col-span-3">
          <label for="origin" class="block text-[11px] font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Origin Pincode
          </label>
          <input
            id="origin"
            type="text"
            inputmode="numeric"
            maxlength="6"
            value="516001"
            placeholder="e.g. 516001"
            class="w-full h-11 px-3.5 rounded-xl bg-slate-50/70 border border-slate-300 text-sm font-medium tracking-wider text-slate-900 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-slate-900 focus:border-slate-900 transition"
          />
        </div>

        <div id="single-dest-wrap" class="md:col-span-6">
          <label for="destination-single" class="block text-[11px] font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Destination Pincode
          </label>
          <input
            id="destination-single"
            type="text"
            inputmode="numeric"
            maxlength="6"
            value="516360"
            placeholder="e.g. 516360"
            class="w-full h-11 px-3.5 rounded-xl bg-slate-50/70 border border-slate-300 text-sm font-medium tracking-wider text-slate-900 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-slate-900 focus:border-slate-900 transition"
          />
        </div>

        <div id="bulk-dest-wrap" class="hidden md:col-span-6">
          <label for="destination-bulk" class="block text-[11px] font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Destination Pincodes (Comma, Space, or New Line Separated)
          </label>
          <textarea
            id="destination-bulk"
            rows="2"
            placeholder="516360, 500001, 560001, 600001"
            class="w-full p-3 rounded-xl bg-slate-50/70 border border-slate-300 text-sm font-medium tracking-wider text-slate-900 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-slate-900 focus:border-slate-900 transition"
          >516360, 500001, 560001</textarea>
        </div>

        <div class="md:col-span-3">
          <button
            id="submit-btn"
            type="button"
            onclick="runCheck()"
            class="w-full h-11 px-4 rounded-xl bg-slate-950 hover:bg-slate-800 disabled:opacity-50 text-white text-sm font-medium flex items-center justify-center gap-2 transition shadow-xs cursor-pointer"
          >
            <span id="btn-label">Check Selected</span>
          </button>
        </div>
      </div>

      <!-- Carrier Selection Bar (All checked by default) -->
      <div class="pt-5 border-t border-slate-100 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="text-xs font-semibold uppercase tracking-wider text-slate-500">
              Couriers to Check
            </span>
            <span id="selected-count-pill" class="text-[11px] font-medium px-2 py-0.5 rounded-full bg-slate-100 text-slate-700">
              6 of 6 selected
            </span>
          </div>
          <div class="flex items-center gap-3 text-xs font-medium">
            <button type="button" onclick="selectAllServices(true)" class="text-slate-700 hover:text-slate-950 underline underline-offset-4 cursor-pointer">
              Select all
            </button>
            <button type="button" onclick="selectAllServices(false)" class="text-slate-400 hover:text-slate-700 underline underline-offset-4 cursor-pointer">
              Clear
            </button>
          </div>
        </div>

        <div id="service-checkboxes" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
          <!-- Populated dynamically -->
        </div>
      </div>

      <!-- Error Banner -->
      <div id="error-banner" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs font-medium text-rose-700"></div>

      <!-- Recent Routes -->
      <div id="recent-wrap" class="hidden pt-3 border-t border-slate-100 flex flex-wrap items-center gap-2">
        <span class="text-xs text-slate-400 mr-1">Recent:</span>
        <div id="recent-list" class="flex flex-wrap gap-1.5"></div>
      </div>
    </section>

    <!-- Route Context Strip -->
    <section id="route-summary" class="hidden bg-white rounded-2xl border border-slate-200/90 px-5 py-3.5 flex flex-wrap items-center justify-between gap-3 shadow-2xs">
      <div class="flex flex-wrap items-center gap-2 text-xs sm:text-sm">
        <span class="text-slate-400 font-medium">Origin:</span>
        <span class="font-semibold text-slate-950" id="sum-origin"></span>
        <span class="text-xs text-slate-500" id="sum-origin-area"></span>
      </div>
      <div class="flex items-center gap-2">
        <span id="sum-dest-count" class="text-[11px] font-medium px-2.5 py-1 rounded-full bg-slate-100 text-slate-700"></span>
      </div>
    </section>

    <!-- Results Area: Cards (single pin) or Table (multiple pins) -->
    <section id="results-area" class="space-y-4"></section>

  </div>

  <script>
    const ALL_SERVICES = [
      { id: "delhivery", name: "Delhivery", tag: "Pincode Radar" },
      { id: "bluedart", name: "Blue Dart", tag: "Pincode Radar" },
      { id: "dtdc", name: "DTDC", tag: "Pincode Radar" },
      { id: "indiapost", name: "India Post", tag: "Speed Post" },
      { id: "shree_maruti", name: "Shree Maruti", tag: "Network API" },
      { id: "gms", name: "GMS", tag: "Pincode API" },
    ];

    const RECENT_KEY = "psc_recent_v3";
    let currentMode = "single";
    let selectedIds = new Set(ALL_SERVICES.map(s => s.id));

    function renderServiceCheckboxes() {
      const container = document.getElementById("service-checkboxes");
      container.innerHTML = ALL_SERVICES.map(svc => {
        const checked = selectedIds.has(svc.id);
        return `
          <label class="flex items-center gap-2.5 px-3 py-2.5 rounded-xl border ${
            checked ? "border-slate-900 bg-slate-950 text-white" : "border-slate-200 bg-slate-50/60 text-slate-700 hover:bg-slate-100/70"
          } transition cursor-pointer select-none">
            <input
              type="checkbox"
              ${checked ? "checked" : ""}
              onchange="toggleService('${svc.id}', this.checked)"
              class="h-4 w-4 rounded accent-emerald-500 cursor-pointer"
            />
            <div class="min-w-0">
              <div class="text-xs font-semibold truncate">${svc.name}</div>
              <div class="text-[10px] ${checked ? "text-slate-300" : "text-slate-400"} truncate">${svc.tag}</div>
            </div>
          </label>
        `;
      }).join("");

      document.getElementById("selected-count-pill").textContent = `${selectedIds.size} of ${ALL_SERVICES.length} selected`;
      document.getElementById("btn-label").textContent = selectedIds.size
        ? `Check ${selectedIds.size} ${selectedIds.size === 1 ? "Service" : "Services"}`
        : "Select a Service";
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
        tabSingle.className = "px-3.5 py-2 rounded-lg text-xs font-semibold bg-white text-slate-950 shadow-2xs transition cursor-pointer";
        tabBulk.className = "px-3.5 py-2 rounded-lg text-xs font-semibold text-slate-600 hover:text-slate-950 transition cursor-pointer";
        singleWrap.classList.remove("hidden");
        bulkWrap.classList.add("hidden");
      } else {
        tabBulk.className = "px-3.5 py-2 rounded-lg text-xs font-semibold bg-white text-slate-950 shadow-2xs transition cursor-pointer";
        tabSingle.className = "px-3.5 py-2 rounded-lg text-xs font-semibold text-slate-600 hover:text-slate-950 transition cursor-pointer";
        bulkWrap.classList.remove("hidden");
        singleWrap.classList.add("hidden");
      }
    }

    function loadRecent() {
      try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
      catch { return []; }
    }

    function saveRecent(origin, dests) {
      const label = dests.length === 1 ? `${origin} → ${dests[0]}` : `${origin} → ${dests.length} pins`;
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
          class="text-xs px-2.5 py-1 rounded-lg bg-slate-50 hover:bg-slate-100 border border-slate-200/80 text-slate-700 font-medium transition cursor-pointer"
        >
          ${r.label}
        </button>
      `).join("");
    }

    function applyRecent(idx) {
      const items = loadRecent();
      const item = items[idx];
      if (!item) return;
      document.getElementById("origin").value = item.origin;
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
        return `<span class="inline-flex items-center text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="inline-flex items-center text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200">Not Serviceable</span>`;
      }
      return `<span class="inline-flex items-center text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200">${svc.short_label || "Check Details"}</span>`;
    }

    function renderSingleCards(destResult) {
      const area = document.getElementById("results-area");
      const cards = destResult.services.map((svc, idx) => `
        <article class="bg-white rounded-2xl border border-slate-200/90 shadow-2xs p-5 flex flex-col justify-between gap-4">
          <div class="space-y-2">
            <div class="flex items-start justify-between gap-2">
              <div>
                <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">0${idx + 1} · ${svc.tag}</span>
                <h2 class="text-base font-semibold text-slate-950 mt-0.5">${svc.name}</h2>
              </div>
              ${statusBadge(svc)}
            </div>
            <p class="text-xs text-slate-600 leading-relaxed">${svc.summary || ""}</p>
          </div>
          <div class="pt-3 border-t border-slate-100 flex items-center justify-between text-[11px] text-slate-400">
            <span>PIN <code class="text-slate-700">${destResult.destination}</code></span>
            <span>${svc.from_cache ? "Cached" : (svc.meta?.source || "Live")}</span>
          </div>
        </article>
      `).join("");

      area.innerHTML = `
        <div class="flex items-center justify-between px-1">
          <div class="text-xs text-slate-600">
            Destination: <strong class="text-slate-950">${destResult.destination}</strong>
            <span class="text-slate-400">(${destResult.destination_area})</span>
          </div>
          <span class="text-[11px] text-slate-400">${destResult.services.length} services checked</span>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">${cards}</div>
      `;
    }

    function renderBulkTable(results, activeServices) {
      const area = document.getElementById("results-area");
      const headers = activeServices.map(s =>
        `<th class="px-4 py-3 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500 whitespace-nowrap">${s.name}</th>`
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
                <div class="text-[11px] text-slate-500 leading-snug">${item.summary || ""}</div>
              </div>
            </td>
          `;
        }).join("");

        return `
          <tr class="border-t border-slate-100 hover:bg-slate-50/60 transition">
            <td class="px-4 py-3.5 align-top whitespace-nowrap">
              <div class="text-sm font-semibold text-slate-950">${row.destination}</div>
              <div class="text-[11px] text-slate-500">${row.destination_area}</div>
            </td>
            ${cells}
          </tr>
        `;
      }).join("");

      area.innerHTML = `
        <div class="bg-white rounded-2xl border border-slate-200/90 shadow-xs overflow-hidden">
          <div class="px-5 py-3.5 border-b border-slate-100 flex items-center justify-between">
            <h2 class="text-sm font-semibold text-slate-900">Multi-Pincode Serviceability Matrix</h2>
            <span class="text-xs text-slate-400">${results.length} destination pincodes</span>
          </div>
          <div class="overflow-x-auto">
            <table class="w-full border-collapse">
              <thead class="bg-slate-50/90 border-b border-slate-200/80">
                <tr>
                  <th class="px-4 py-3 text-left text-[11px] font-semibold uppercase tracking-wider text-slate-500 whitespace-nowrap">Destination PIN</th>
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

      if (!/^\\d{6}$/.test(origin)) {
        errBanner.textContent = "Please enter a valid 6-digit Origin pincode.";
        errBanner.classList.remove("hidden");
        return;
      }

      if (selectedIds.size === 0) {
        errBanner.textContent = "Please select at least one courier service to check.";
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
        errBanner.textContent = "Please enter at least one valid 6-digit Destination pincode.";
        errBanner.classList.remove("hidden");
        return;
      }

      btn.disabled = true;
      document.getElementById("btn-label").textContent = "Checking...";
      document.getElementById("results-area").innerHTML = `
        <div class="bg-white rounded-2xl border border-slate-200/80 p-6 text-xs text-slate-500 animate-pulse">
          Querying ${selectedIds.size} selected service(s) across ${destinations.length} destination pincode(s)...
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

        document.getElementById("route-summary").classList.remove("hidden");
        document.getElementById("sum-origin").textContent = data.origin;
        document.getElementById("sum-origin-area").textContent = `(${data.origin_area})`;
        document.getElementById("sum-dest-count").textContent =
          `${(data.results || []).length} destination(s) · ${selectedIds.size} carrier(s)`;

        const activeServices = ALL_SERVICES.filter(s => selectedIds.has(s.id));
        if (currentMode === "single" && (data.results || []).length === 1) {
          renderSingleCards(data.results[0]);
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

    renderServiceCheckboxes();
    renderRecent();
  </script>
</body>
</html>
"""
