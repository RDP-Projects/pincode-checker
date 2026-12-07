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
