import re
import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Multi-Carrier Pincode Serviceability (6 Services)")

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours


class CheckRequest(BaseModel):
    origin: str = Field(..., pattern=r"^\d{6}$")
    destination: str = Field(..., pattern=r"^\d{6}$")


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

    # String (HTML or text)
    raw_text = str(text_or_obj)
    clean_text = re.sub(r"<[^>]+>", " ", raw_text)
    clean_text = re.sub(r"&nbsp;", " ", clean_text)
    clean_text = re.sub(r"\s+", " ", clean_text).strip()
    low_clean = clean_text.lower()

    # If carrier name appears in HTML/text, inspect nearby context first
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
    target_pin = destination
    status_code, payload, err = await _fetch_pincode_radar(target_pin, client)
    if err:
        return {
            "status": "manual_check",
            "serviceable": None,
            "summary": f"Lookup error for PIN {target_pin}: {err[:90]}",
            "meta": {"pin": target_pin, "source": "pincoderadar.in"},
        }
    if status_code != 200:
        return {
            "status": "manual_check",
            "serviceable": None,
            "summary": f"PincodeRadar returned HTTP {status_code} for PIN {target_pin}",
            "meta": {"pin": target_pin, "source": "pincoderadar.in"},
        }

    serviceable, detail = _extract_service_flag(payload, aliases)
    return {
        "status": "checked",
        "serviceable": serviceable,
        "summary": f"PIN {target_pin}: {detail}",
        "meta": {"pin": target_pin, "origin": origin, "source": "pincoderadar.in"},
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
                "summary": f"Shree Maruti returned HTTP {resp.status_code}",
                "meta": {"pin": destination, "source": "shreemaruti.com"},
            }
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        serviceable, detail = _extract_service_flag(data, ["shree maruti", "maruti"])
        return {
            "status": "checked",
            "serviceable": serviceable,
            "summary": f"PIN {destination}: {detail}",
            "meta": {"pin": destination, "source": "shreemaruti.com"},
        }
    except Exception as exc:
        return {
            "status": "manual_check",
            "serviceable": None,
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
                "summary": f"GMS returned HTTP {resp.status_code}",
                "meta": {"pin": destination, "source": "gmsglobe.com"},
            }
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        serviceable, detail = _extract_service_flag(data, ["gms"])
        return {
            "status": "checked",
            "serviceable": serviceable,
            "summary": f"PIN {destination}: {detail}",
            "meta": {"pin": destination, "source": "gmsglobe.com"},
        }
    except Exception as exc:
        return {
            "status": "manual_check",
            "serviceable": None,
            "summary": f"Could not reach GMS API: {str(exc)[:90]}",
            "meta": {"pin": destination, "source": "gmsglobe.com"},
        }


SERVICE_CATALOG: list[dict[str, Any]] = [
    {
        "id": "delhivery",
        "name": "Delhivery",
        "tag": "Pincode Radar",
        "state": "active",
        "handler": check_delhivery,
    },
    {
        "id": "bluedart",
        "name": "Blue Dart",
        "tag": "Pincode Radar",
        "state": "active",
        "handler": check_bluedart,
    },
    {
        "id": "dtdc",
        "name": "DTDC",
        "tag": "Pincode Radar",
        "state": "active",
        "handler": check_dtdc,
    },
    {
        "id": "indiapost",
        "name": "India Post (Speed Post)",
        "tag": "Pincode Radar",
        "state": "active",
        "handler": check_indiapost,
    },
    {
        "id": "shree_maruti",
        "name": "Shree Maruti",
        "tag": "Direct Network API",
        "state": "active",
        "handler": check_shree_maruti,
    },
    {
        "id": "gms",
        "name": "GMS",
        "tag": "Direct Pincode API",
        "state": "active",
        "handler": check_gms,
    },
]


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


@app.post("/api/check")
async def check_route(req: CheckRequest):
    cache_key = (req.origin, req.destination)
    now = time.time()
    if cache_key in CACHE and now - CACHE[cache_key][0] < CACHE_TTL:
        return {**CACHE[cache_key][1], "cached": True}

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        origin_area = await resolve_pincode_area(req.origin, client)
        dest_area = await resolve_pincode_area(req.destination, client)

        services_output = []
        for svc in SERVICE_CATALOG:
            fn: Callable[[str, str, httpx.AsyncClient], Awaitable[dict[str, Any]]] = svc["handler"]
            outcome = await fn(req.origin, req.destination, client)
            services_output.append(
                {
                    "id": svc["id"],
                    "name": svc["name"],
                    "tag": svc["tag"],
                    "state": svc["state"],
                    **outcome,
                }
            )

    response_payload = {
        "origin": req.origin,
        "origin_area": origin_area,
        "destination": req.destination,
        "destination_area": dest_area,
        "services": services_output,
        "cached": False,
    }
    CACHE[cache_key] = (now, response_payload)
    return response_payload


@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Serviceability Console · 6-Carrier Route Check</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    body { font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  </style>
</head>
<body class="bg-[#F7F8FA] text-slate-900 min-h-screen antialiased">
  <div class="max-w-6xl mx-auto px-4 sm:px-6 py-8 sm:py-12 space-y-8">

    <!-- Top Header -->
    <header class="flex flex-col sm:flex-row sm:items-end justify-between gap-4 border-b border-slate-200/80 pb-6">
      <div class="space-y-1.5">
        <div class="inline-flex items-center gap-2 px-2.5 py-1 rounded-full bg-white border border-slate-200 text-xs font-medium text-slate-600 shadow-2xs">
          <span class="h-2 w-2 rounded-full bg-emerald-500"></span>
          Internal Ops Lookup · 6 Services Active
        </div>
        <h1 class="text-2xl sm:text-3xl font-semibold tracking-tight text-slate-950">
          Pincode Serviceability Console
        </h1>
        <p class="text-sm text-slate-500 max-w-2xl">
          Check pincode serviceability across Delhivery, Blue Dart, DTDC, India Post (Speed Post), Shree Maruti, and GMS in one click.
        </p>
      </div>
      <div class="text-xs text-slate-500 bg-white border border-slate-200 rounded-xl px-3.5 py-2.5 shadow-2xs">
        <span class="font-medium text-slate-700">Configured:</span> 6 Carriers Live
      </div>
    </header>

    <!-- Query Card -->
    <section class="bg-white rounded-2xl border border-slate-200/90 shadow-xs p-5 sm:p-7 space-y-5">
      <div class="grid grid-cols-1 md:grid-cols-12 gap-4 items-end">
        <div class="md:col-span-4">
          <label for="origin" class="block text-xs font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Origin Pincode
          </label>
          <input
            id="origin"
            type="text"
            inputmode="numeric"
            maxlength="6"
            placeholder="e.g. 500001"
            class="w-full h-11 px-3.5 rounded-xl bg-slate-50/70 border border-slate-300 text-sm font-medium tracking-wider text-slate-900 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-slate-900 focus:border-slate-900 transition"
          />
          <p id="origin-hint" class="mt-1.5 text-xs text-slate-400 min-h-4"></p>
        </div>

        <div class="md:col-span-1 flex justify-center md:pb-6">
          <button
            type="button"
            onclick="swapPins()"
            title="Swap Origin and Destination"
            class="h-10 w-10 rounded-full border border-slate-200 bg-white hover:bg-slate-50 text-slate-600 flex items-center justify-center transition shadow-2xs"
          >
            ⇄
          </button>
        </div>

        <div class="md:col-span-4">
          <label for="destination" class="block text-xs font-semibold uppercase tracking-wider text-slate-500 mb-2">
            Destination Pincode
          </label>
          <input
            id="destination"
            type="text"
            inputmode="numeric"
            maxlength="6"
            placeholder="e.g. 516360"
            class="w-full h-11 px-3.5 rounded-xl bg-slate-50/70 border border-slate-300 text-sm font-medium tracking-wider text-slate-900 placeholder:text-slate-400 focus:bg-white focus:outline-none focus:ring-2 focus:ring-slate-900 focus:border-slate-900 transition"
          />
          <p id="dest-hint" class="mt-1.5 text-xs text-slate-400 min-h-4"></p>
        </div>

        <div class="md:col-span-3 md:pb-5">
          <button
            id="submit-btn"
            type="button"
            onclick="runCheck()"
            class="w-full h-11 px-4 rounded-xl bg-slate-950 hover:bg-slate-800 disabled:opacity-50 text-white text-sm font-medium flex items-center justify-center gap-2 transition shadow-xs cursor-pointer"
          >
            <span id="btn-label">Check 6 Services</span>
          </button>
        </div>
      </div>

      <div id="error-banner" class="hidden rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs font-medium text-rose-700"></div>

      <!-- Recent Lookups -->
      <div id="recent-wrap" class="hidden pt-2 border-t border-slate-100 flex flex-wrap items-center gap-2">
        <span class="text-xs text-slate-400 mr-1">Recent routes:</span>
        <div id="recent-list" class="flex flex-wrap gap-1.5"></div>
      </div>
    </section>

    <!-- Route Summary Bar -->
    <section id="route-summary" class="hidden bg-white rounded-2xl border border-slate-200/90 px-5 py-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 shadow-2xs">
      <div class="flex flex-wrap items-center gap-2.5 text-sm">
        <span class="font-semibold text-slate-950" id="sum-origin"></span>
        <span class="text-xs text-slate-500" id="sum-origin-area"></span>
        <span class="text-slate-300 px-1">→</span>
        <span class="font-semibold text-slate-950" id="sum-dest"></span>
        <span class="text-xs text-slate-500" id="sum-dest-area"></span>
      </div>
      <span id="sum-cache" class="text-[11px] font-medium px-2.5 py-1 rounded-full bg-slate-100 text-slate-600 self-start sm:self-auto"></span>
    </section>

    <!-- 6-Service Cards Grid -->
    <section id="cards-grid" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
      <!-- Populated dynamically -->
    </section>

  </div>

  <script>
    const RECENT_KEY = "psc_recent_routes_v2";

    function loadRecent() {
      try {
        return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
      } catch {
        return [];
      }
    }

    function saveRecent(origin, destination) {
      const current = loadRecent().filter(r => !(r.origin === origin && r.destination === destination));
      current.unshift({ origin, destination });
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
      list.innerHTML = items.map(r => `
        <button
          type="button"
          onclick="fillAndCheck('${r.origin}', '${r.destination}')"
          class="text-xs px-2.5 py-1 rounded-lg bg-slate-50 hover:bg-slate-100 border border-slate-200/80 text-slate-700 font-medium transition"
        >
          ${r.origin} → ${r.destination}
        </button>
      `).join("");
    }

    function fillAndCheck(origin, destination) {
      document.getElementById("origin").value = origin;
      document.getElementById("destination").value = destination;
      runCheck();
    }

    function swapPins() {
      const o = document.getElementById("origin");
      const d = document.getElementById("destination");
      const tmp = o.value;
      o.value = d.value;
      d.value = tmp;
    }

    function renderSkeletons() {
      const grid = document.getElementById("cards-grid");
      grid.innerHTML = Array.from({ length: 6 }).map(() => `
        <div class="bg-white rounded-2xl border border-slate-200/80 p-5 space-y-3 animate-pulse">
          <div class="flex items-center justify-between">
            <div class="h-4 w-28 bg-slate-200 rounded"></div>
            <div class="h-5 w-16 bg-slate-100 rounded-full"></div>
          </div>
          <div class="h-3 w-40 bg-slate-100 rounded"></div>
          <div class="h-10 w-full bg-slate-50 rounded-xl"></div>
        </div>
      `).join("");
    }

    function badgeForService(svc) {
      if (svc.serviceable === true) {
        return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200">Not Serviceable</span>`;
      }
      return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200">Check Details</span>`;
    }

    function renderCards(services) {
      const grid = document.getElementById("cards-grid");
      grid.innerHTML = services.map((svc, index) => {
        const sourceName = svc.meta && svc.meta.source ? svc.meta.source : "Live proxy";
        return `
          <article class="bg-white rounded-2xl border border-slate-200 shadow-2xs p-5 flex flex-col justify-between gap-4 transition">
            <div class="space-y-2">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">0${index + 1} · ${svc.tag}</span>
                  <h2 class="text-base font-semibold text-slate-950 mt-0.5">${svc.name}</h2>
                </div>
                ${badgeForService(svc)}
              </div>
              <p class="text-xs text-slate-600 leading-relaxed">${svc.summary || ""}</p>
            </div>

            <div class="pt-3 border-t border-slate-100 flex items-center justify-between text-[11px] text-slate-400">
              <span>ID: <code class="text-slate-600">${svc.id}</code></span>
              <span>${sourceName}</span>
            </div>
          </article>
        `;
      }).join("");
    }

    async function runCheck() {
      const origin = document.getElementById("origin").value.trim();
      const destination = document.getElementById("destination").value.trim();
      const errBanner = document.getElementById("error-banner");
      const btn = document.getElementById("submit-btn");
      const btnLabel = document.getElementById("btn-label");

      errBanner.classList.add("hidden");
      if (!/^\\d{6}$/.test(origin) || !/^\\d{6}$/.test(destination)) {
        errBanner.textContent = "Please enter valid 6-digit numeric pincodes for both Origin and Destination.";
        errBanner.classList.remove("hidden");
        return;
      }

      btn.disabled = true;
      btnLabel.textContent = "Checking...";
      renderSkeletons();

      try {
        const res = await fetch("/api/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ origin, destination }),
        });
        const data = await res.json();

        document.getElementById("route-summary").classList.remove("hidden");
        document.getElementById("sum-origin").textContent = data.origin;
        document.getElementById("sum-origin-area").textContent = `(${data.origin_area})`;
        document.getElementById("sum-dest").textContent = data.destination;
        document.getElementById("sum-dest-area").textContent = `(${data.destination_area})`;
        document.getElementById("sum-cache").textContent = data.cached ? "Cached result" : "Fresh query";

        renderCards(data.services || []);
        saveRecent(origin, destination);
      } catch (err) {
        errBanner.textContent = "Unable to complete serviceability check. Please try again.";
        errBanner.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btnLabel.textContent = "Check 6 Services";
      }
    }

    renderRecent();
    renderCards([
      { id: "delhivery", name: "Delhivery", tag: "Pincode Radar", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "pincoderadar.in" } },
      { id: "bluedart", name: "Blue Dart", tag: "Pincode Radar", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "pincoderadar.in" } },
      { id: "dtdc", name: "DTDC", tag: "Pincode Radar", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "pincoderadar.in" } },
      { id: "indiapost", name: "India Post (Speed Post)", tag: "Pincode Radar", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "pincoderadar.in" } },
      { id: "shree_maruti", name: "Shree Maruti", tag: "Direct Network API", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "shreemaruti.com" } },
      { id: "gms", name: "GMS", tag: "Direct Pincode API", state: "active", serviceable: null, summary: "Enter pincodes and click Check 6 Services.", meta: { source: "gmsglobe.com" } },
    ]);
  </script>
</body>
</html>
"""
