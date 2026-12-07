import time
from typing import Any, Callable, Awaitable
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Multi-Carrier Pincode Serviceability")

CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
CACHE_TTL = 86400  # 24 hours


class CheckRequest(BaseModel):
    origin: str = Field(..., pattern=r"^\d{6}$")
    destination: str = Field(..., pattern=r"^\d{6}$")


async def check_dtdc(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Queries DTDC ebooking backend serviceableDelivery endpoint."""
    url = "https://ebookingbackend.dtdc.in/serviceableDelivery"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.dtdc.com/",
        "Origin": "https://www.dtdc.com",
    }
    try:
        resp = await client.get(
            url,
            params={"src": origin, "dst": destination},
            headers=headers,
        )
        if resp.status_code != 200:
            return {
                "status": "manual_check",
                "serviceable": None,
                "summary": f"DTDC returned HTTP {resp.status_code}; verify manually",
                "meta": {"fallback_url": "https://www.dtdc.com/support-service-guide/"},
            }

        try:
            data = resp.json()
        except ValueError:
            text_val = resp.text.strip().lower()
            if "not serviceable" in text_val or "unserviceable" in text_val or text_val in {"false", "no", "0"}:
                return {
                    "status": "checked",
                    "serviceable": False,
                    "summary": f"Not serviceable ({resp.text.strip()[:120]})",
                    "meta": {"raw": resp.text.strip()[:500]},
                }
            if "serviceable" in text_val or text_val in {"true", "yes", "1"}:
                return {
                    "status": "checked",
                    "serviceable": True,
                    "summary": f"Serviceable ({resp.text.strip()[:120]})",
                    "meta": {"raw": resp.text.strip()[:500]},
                }
            return {
                "status": "manual_check",
                "serviceable": None,
                "summary": f"Unexpected response format: {resp.text.strip()[:120]}",
                "meta": {"fallback_url": "https://www.dtdc.com/support-service-guide/"},
            }

        payload_str = str(data).lower()
        serviceable: bool | None = None

        if isinstance(data, dict):
            for key in ("serviceable", "isServiceable", "is_serviceable", "deliveryAvailable", "status"):
                if key in data:
                    val = data[key]
                    if isinstance(val, bool):
                        serviceable = val
                        break
                    if isinstance(val, str):
                        low = val.strip().lower()
                        if low in {"true", "yes", "y", "1", "serviceable", "available", "success"}:
                            serviceable = True
                            break
                        if low in {"false", "no", "n", "0", "not serviceable", "unserviceable", "unavailable"}:
                            serviceable = False
                            break

        if serviceable is None:
            if any(term in payload_str for term in ("not serviceable", "unserviceable", "not_serviceable", '"serviceable": false', "'serviceable': false")):
                serviceable = False
            elif any(term in payload_str for term in ("serviceable", '"serviceable": true', "'serviceable': true", '"status": "ok"', '"status": "success"')):
                serviceable = True

        if serviceable is True:
            summary = "Serviceable via DTDC"
        elif serviceable is False:
            summary = "Not serviceable via DTDC"
        else:
            summary = "Response received — check raw data"

        return {
            "status": "checked",
            "serviceable": serviceable,
            "summary": summary,
            "meta": data,
        }

    except Exception as exc:
        return {
            "status": "manual_check",
            "serviceable": None,
            "summary": "Could not reach DTDC serviceability endpoint",
            "meta": {"error": str(exc), "fallback_url": "https://www.dtdc.com/support-service-guide/"},
        }


async def check_bluedart_placeholder(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Staged slot for Blue Dart API integration."""
    return {
        "status": "staged",
        "serviceable": None,
        "summary": "Queued for Blue Dart integration",
        "meta": {"origin": origin, "destination": destination},
    }


async def check_slot_placeholder(origin: str, destination: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """Staged slot for upcoming carrier integrations."""
    return {
        "status": "staged",
        "serviceable": None,
        "summary": "Configured slot — ready for handler",
        "meta": {"origin": origin, "destination": destination},
    }


SERVICE_CATALOG: list[dict[str, Any]] = [
    {
        "id": "dtdc",
        "name": "DTDC",
        "tag": "Primary Route Check",
        "state": "active",
        "handler": check_dtdc,
    },
    {
        "id": "bluedart",
        "name": "Blue Dart",
        "tag": "Next Integration",
        "state": "staged",
        "handler": check_bluedart_placeholder,
    },
    {
        "id": "service_3",
        "name": "Carrier Slot 03",
        "tag": "Reserved Service",
        "state": "staged",
        "handler": check_slot_placeholder,
    },
    {
        "id": "service_4",
        "name": "Carrier Slot 04",
        "tag": "Reserved Service",
        "state": "staged",
        "handler": check_slot_placeholder,
    },
    {
        "id": "service_5",
        "name": "Carrier Slot 05",
        "tag": "Reserved Service",
        "state": "staged",
        "handler": check_slot_placeholder,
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

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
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
  <title>Serviceability Console · 5-Carrier Route Check</title>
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
          Internal Ops Lookup · 5 Services Configured
        </div>
        <h1 class="text-2xl sm:text-3xl font-semibold tracking-tight text-slate-950">
          Pincode Serviceability Console
        </h1>
        <p class="text-sm text-slate-500 max-w-2xl">
          Verify origin-to-destination coverage across five shipping services from a single route query.
        </p>
      </div>
      <div class="text-xs text-slate-500 bg-white border border-slate-200 rounded-xl px-3.5 py-2.5 shadow-2xs">
        <span class="font-medium text-slate-700">Active now:</span> DTDC &nbsp;·&nbsp;
        <span class="text-slate-400">4 slots staged (Blue Dart + 3)</span>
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
            <span id="btn-label">Check 5 Services</span>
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

    <!-- 5-Service Cards Grid -->
    <section id="cards-grid" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
      <!-- Populated dynamically -->
    </section>

  </div>

  <script>
    const RECENT_KEY = "psc_recent_routes_v1";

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
      grid.innerHTML = Array.from({ length: 5 }).map((_, idx) => `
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
      if (svc.state === "staged") {
        return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-slate-100 text-slate-500 border border-slate-200/70">Staged</span>`;
      }
      if (svc.serviceable === true) {
        return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">Serviceable</span>`;
      }
      if (svc.serviceable === false) {
        return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200">Not Serviceable</span>`;
      }
      return `<span class="text-[11px] font-medium px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-200">Manual Check</span>`;
    }

    function renderCards(services) {
      const grid = document.getElementById("cards-grid");
      grid.innerHTML = services.map((svc, index) => {
        const isStaged = svc.state === "staged";
        const fallbackLink = svc.meta && svc.meta.fallback_url
          ? `<a href="${svc.meta.fallback_url}" target="_blank" rel="noopener" class="inline-flex items-center gap-1 text-xs font-medium text-slate-900 underline underline-offset-4 hover:text-slate-600 mt-2">Open official check ↗</a>`
          : "";

        return `
          <article class="bg-white rounded-2xl border ${isStaged ? "border-slate-200/70 bg-slate-50/40" : "border-slate-200 shadow-2xs"} p-5 flex flex-col justify-between gap-4 transition">
            <div class="space-y-2">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">0${index + 1} · ${svc.tag}</span>
                  <h2 class="text-base font-semibold text-slate-950 mt-0.5">${svc.name}</h2>
                </div>
                ${badgeForService(svc)}
              </div>
              <p class="text-xs text-slate-600 leading-relaxed">${svc.summary || ""}</p>
              ${fallbackLink}
            </div>

            <div class="pt-3 border-t border-slate-100 flex items-center justify-between text-[11px] text-slate-400">
              <span>ID: <code class="text-slate-600">${svc.id}</code></span>
              <span>${isStaged ? "Awaiting API hook" : "Live proxy"}</span>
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
        btnLabel.textContent = "Check 5 Services";
      }
    }

    renderRecent();
    renderCards([
      { id: "dtdc", name: "DTDC", tag: "Primary Route Check", state: "active", serviceable: null, summary: "Enter origin and destination pincodes to check DTDC serviceability." },
      { id: "bluedart", name: "Blue Dart", tag: "Next Integration", state: "staged", serviceable: null, summary: "Ready for Blue Dart pincode service API integration." },
      { id: "service_3", name: "Carrier Slot 03", tag: "Reserved Service", state: "staged", serviceable: null, summary: "Reserved service slot #3." },
      { id: "service_4", name: "Carrier Slot 04", tag: "Reserved Service", state: "staged", serviceable: null, summary: "Reserved service slot #4." },
      { id: "service_5", name: "Carrier Slot 05", tag: "Reserved Service", state: "staged", serviceable: null, summary: "Reserved service slot #5." },
    ]);
  </script>
</body>
</html>
"""
