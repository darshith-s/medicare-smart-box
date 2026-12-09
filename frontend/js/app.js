/* Main MediCare Mobile PWA Controller */
(() => {
  const { getToken, setToken, request, escapeHtml, formatDate } = window.MediCareAPI;

  let currentUser = null;
  let meData = null;
  let currentDevice = null;
  let compartments = [];
  let activeNav = "today";
  let sseSource = null;
  let swRegistration = null;
  let simWifiOnline = true;
  let offlineTelemetryQueue = [];

  function showToast(title, message, variant = "") {
    const container = document.getElementById("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${variant}`;
    el.innerHTML = `<strong>${escapeHtml(title)}</strong><div style="margin-top:3px;opacity:0.9;">${escapeHtml(message)}</div>`;
    container.appendChild(el);
    setTimeout(() => el.remove(), 5200);
  }

  async function runSafely(fn) {
    try {
      await fn();
    } catch (err) {
      showToast("Action Failed", err?.message || "Unexpected error", "danger");
    }
  }

  async function registerServiceWorker() {
    if ("serviceWorker" in navigator) {
      try {
        swRegistration = await navigator.serviceWorker.register("/sw.js");
      } catch (_) {
        swRegistration = null;
      }
    }
  }

  async function dispatchMobilePush(notif) {
    showToast(notif.title || "MediCare Alert", notif.message || "", notif.alert_type === "OUT_OF_STOCK" ? "danger" : "warn");
    if ("Notification" in window && Notification.permission === "granted") {
      if (swRegistration && swRegistration.active) {
        swRegistration.active.postMessage({ type: "SHOW_PUSH_NOTIFICATION", payload: notif });
      } else {
        new Notification(notif.title || "MediCare Alert", { body: notif.message || "" });
      }
    }
  }

  function connectSSE() {
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    const token = getToken();
    if (!token) return;
    sseSource = new EventSource(`/api/events/stream?token=${encodeURIComponent(token)}`);
    sseSource.addEventListener("push_notification", (ev) => {
      try {
        const notif = JSON.parse(ev.data);
        dispatchMobilePush(notif);
        refreshAll();
      } catch (_) {}
    });
    sseSource.addEventListener("stock_updated", () => {
      refreshAll();
    });
  }

  function openModal(title, html, onBind) {
    document.getElementById("modal-title").textContent = title;
    document.getElementById("modal-body").innerHTML = html;
    document.getElementById("modal-backdrop").classList.remove("hidden");
    if (onBind) onBind();
  }

  function closeModal() {
    document.getElementById("modal-backdrop").classList.add("hidden");
    document.getElementById("modal-body").innerHTML = "";
  }

  function setupAuthUI() {
    document.querySelectorAll("[data-auth-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.authTab;
        document.querySelectorAll("[data-auth-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        document.getElementById("login-form").classList.toggle("hidden", tab !== "login");
        document.getElementById("register-form").classList.toggle("hidden", tab !== "register");
        document.getElementById("auth-error").classList.add("hidden");
      });
    });

    document.getElementById("reg-role").addEventListener("change", (e) => {
      const isGuardian = e.target.value === "guardian";
      document.getElementById("reg-patient-email-wrap").classList.toggle("hidden", !isGuardian);
      document.getElementById("reg-telegram-wrap").classList.toggle("hidden", !isGuardian);
    });

    document.getElementById("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await performLogin(document.getElementById("login-email").value, document.getElementById("login-password").value);
    });

    document.getElementById("demo-patient-btn").addEventListener("click", () => performLogin("patient@medicare.app", "medicare123"));
    document.getElementById("demo-guardian-btn").addEventListener("click", () => performLogin("guardian@medicare.app", "guardian123"));

    document.getElementById("register-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errEl = document.getElementById("auth-error");
      errEl.classList.add("hidden");
      try {
        const res = await request("/api/auth/register", {
          method: "POST",
          body: {
            name: document.getElementById("reg-name").value,
            email: document.getElementById("reg-email").value,
            password: document.getElementById("reg-password").value,
            role: document.getElementById("reg-role").value,
            patient_email: document.getElementById("reg-patient-email").value,
            telegram_chat_id: document.getElementById("reg-telegram-chat-id").value,
          },
        });
        setToken(res.token);
        await enterApp();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    });
  }

  async function performLogin(email, password) {
    const errEl = document.getElementById("auth-error");
    errEl.classList.add("hidden");
    try {
      const res = await request("/api/auth/login", { method: "POST", body: { email, password } });
      setToken(res.token);
      await enterApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }

  async function enterApp() {
    if (!getToken()) {
      showAuth();
      return;
    }
    try {
      meData = await request("/api/auth/me");
      currentUser = meData.user;
    } catch (_) {
      setToken("");
      showAuth();
      return;
    }

    document.getElementById("auth-view").classList.add("hidden");
    document.getElementById("app-shell").classList.remove("hidden");
    document.getElementById("user-badge").textContent = `${currentUser.role.toUpperCase()} • ${currentUser.name}`;

    const isGuardian = currentUser.role === "guardian";
    document.getElementById("patient-views").classList.toggle("hidden", isGuardian);
    document.getElementById("patient-bottom-nav").classList.toggle("hidden", isGuardian);
    document.getElementById("guardian-views").classList.toggle("hidden", !isGuardian);

    connectSSE();
    await refreshAll();
  }

  function showAuth() {
    if (sseSource) sseSource.close();
    currentUser = null;
    meData = null;
    currentDevice = null;
    compartments = [];
    simWifiOnline = true;
    offlineTelemetryQueue = [];
    document.getElementById("auth-view").classList.remove("hidden");
    document.getElementById("app-shell").classList.add("hidden");
  }

  async function refreshAll() {
    if (!currentUser) return;
    if (currentUser.role === "guardian") {
      await window.MediCareGuardian.loadAndRender(meData);
      return;
    }
    const [compRes, schedRes, notifRes, refillRes, devRes, eventsRes] = await Promise.all([
      request("/api/compartments"),
      request("/api/schedules"),
      request("/api/notifications"),
      request("/api/refills"),
      request("/api/devices"),
      request("/api/stock-events"),
    ]);

    compartments = compRes.compartments || [];
    currentDevice = devRes.devices?.[0] || null;
    renderToday(schedRes, compRes, currentDevice, notifRes);
    renderStockDashboard(compRes, refillRes.refills || []);
    renderPatientAlerts(notifRes);
    renderHardwareSimulator(currentDevice, eventsRes.events || []);
  }

  function renderToday(schedRes, compRes, device, notifRes) {
    const connPill = document.getElementById("box-connection-pill");
    const online = device ? Boolean(device.is_online) : false;
    connPill.textContent = online ? "Box Online (Wi-Fi)" : "Box Offline";
    connPill.className = `status-pill ${online ? "online" : "offline"}`;

    const activeReminders = (notifRes?.notifications || []).filter(
      (n) => n.category === "dose_reminder" && !n.acknowledged
    );
    const remBanner = document.getElementById("today-reminder-banner");
    if (activeReminders.length) {
      const r = activeReminders[0];
      remBanner.classList.remove("hidden");
      remBanner.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <div>
            <strong>Medicine Reminder: ${escapeHtml(r.title)}</strong>
            <div style="margin-top:4px;">${escapeHtml(r.message)}</div>
          </div>
          <div class="btn-row" style="margin:0;">
            <button type="button" class="btn btn-primary btn-sm banner-take-btn" data-comp="${r.compartment_id}" data-notif="${r.id}">Take Tablets</button>
            <button type="button" class="btn btn-outline btn-sm banner-ack-btn" data-notif="${r.id}">Dismiss</button>
          </div>
        </div>`;
      remBanner.querySelector(".banner-take-btn").addEventListener("click", () =>
        runSafely(async () => {
          await request("/api/doses/take", { method: "POST", body: { compartment_id: Number(r.compartment_id) } });
          await request(`/api/notifications/${r.id}/acknowledge`, { method: "POST", body: {} });
          showToast("Dose Taken", "Stock updated and reminder cleared.");
          await refreshAll();
        })
      );
      remBanner.querySelector(".banner-ack-btn").addEventListener("click", () =>
        runSafely(async () => {
          await request(`/api/notifications/${r.id}/acknowledge`, { method: "POST", body: {} });
          await refreshAll();
        })
      );
    } else {
      remBanner.classList.add("hidden");
    }

    const needing = (compRes.compartments || []).filter((c) => c.needs_refill);
    const banner = document.getElementById("today-refill-banner");
    if (needing.length) {
      banner.classList.remove("hidden");
      banner.innerHTML = `<strong>Refill Reminder:</strong> ${needing
        .map((c) => `${escapeHtml(c.medicine_name)} (Compartment #${escapeHtml(c.compartment_number)}: ${escapeHtml(c.estimated_tablets)} left)`)
        .join(" | ")}`;
    } else {
      banner.classList.add("hidden");
    }

    const schedules = schedRes.schedules || [];
    document.getElementById("schedule-list").innerHTML = schedules.length
      ? schedules
          .map(
            (s) => `
          <div class="card" style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
            <div>
              <span class="comp-num">Compartment #${escapeHtml(s.compartment_number)} • ${escapeHtml(s.scheduled_time)}</span>
              <h3 style="margin:6px 0 2px;">${escapeHtml(s.medicine_name)}</h3>
              <p class="muted">${escapeHtml(s.label)} • ${escapeHtml(s.dosage_label)} • Stock: <strong>${escapeHtml(s.estimated_tablets)}</strong> left</p>
            </div>
            <div class="btn-row" style="margin:0;">
              <button type="button" class="btn btn-primary btn-sm take-dose-btn" data-comp="${s.compartment_id}" data-sched="${s.id}">Confirm Taken</button>
              <button type="button" class="btn btn-outline btn-sm remind-dose-btn" data-comp="${s.compartment_id}" data-sched="${s.id}" data-time="${escapeHtml(s.scheduled_time)}" data-label="${escapeHtml(s.label)}">Remind Now</button>
              <button type="button" class="btn btn-outline btn-sm missed-dose-btn" data-comp="${s.compartment_id}" data-time="${escapeHtml(s.scheduled_time)}">Simulate Missed</button>
            </div>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No active schedules configured.</p></div>`;

    document.querySelectorAll(".take-dose-btn").forEach((btn) => {
      btn.addEventListener("click", () =>
        runSafely(async () => {
          await request("/api/doses/take", {
            method: "POST",
            body: { compartment_id: Number(btn.dataset.comp), schedule_id: Number(btn.dataset.sched) },
          });
          showToast("Dose Recorded", "Compartment stock updated automatically.");
          await refreshAll();
        })
      );
    });

    document.querySelectorAll(".remind-dose-btn").forEach((btn) => {
      btn.addEventListener("click", () =>
        runSafely(async () => {
          await request("/api/reminders/trigger", {
            method: "POST",
            body: {
              compartment_id: Number(btn.dataset.comp),
              schedule_id: Number(btn.dataset.sched),
              scheduled_time: btn.dataset.time,
              label: btn.dataset.label,
            },
          });
          showToast("Reminder Triggered", "Patient notified & medicine box buzzer/LED activated.");
          await refreshAll();
        })
      );
    });

    document.querySelectorAll(".missed-dose-btn").forEach((btn) => {
      btn.addEventListener("click", () =>
        runSafely(async () => {
          await request("/api/doses/missed", {
            method: "POST",
            body: { compartment_id: Number(btn.dataset.comp), scheduled_time: btn.dataset.time },
          });
          showToast("Missed Dose Logged", "Guardian notified via Missed Medicine Alert channel.", "warn");
          await refreshAll();
        })
      );
    });

    const logs = schedRes.dose_logs || [];
    document.getElementById("dose-log-list").innerHTML = logs.length
      ? logs
          .slice(0, 8)
          .map(
            (l) => `
          <div class="card" style="display:flex;justify-content:space-between;align-items:center;">
            <div>
              <strong>${escapeHtml(l.medicine_name)} (Compartment #${escapeHtml(l.compartment_number)})</strong>
              <p class="muted">Source: ${escapeHtml(l.source)} • ${escapeHtml(formatDate(l.created_at))}</p>
            </div>
            <span class="status-pill ${l.status === "missed" ? "out_of_stock" : "normal"}">${escapeHtml(l.status)}</span>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No dose logs yet.</p></div>`;
  }

  function renderStockDashboard(compRes, refills) {
    const s = compRes.summary || {};
    document.getElementById("stock-kpi-grid").innerHTML = `
      <div class="kpi-card"><div class="kpi-val">${escapeHtml(s.total_compartments ?? 0)}</div><div class="kpi-label">Compartments</div></div>
      <div class="kpi-card warn"><div class="kpi-val">${escapeHtml(s.low_stock_count ?? 0)}</div><div class="kpi-label">Low Stock</div></div>
      <div class="kpi-card danger"><div class="kpi-val">${escapeHtml(s.out_of_stock_count ?? 0)}</div><div class="kpi-label">Out of Stock</div></div>
      <div class="kpi-card"><div class="kpi-val">${escapeHtml(s.needs_refill_count ?? 0)}</div><div class="kpi-label">Needs Refill</div></div>
    `;

    const needing = compartments.filter((c) => c.needs_refill);
    const strip = document.getElementById("needs-refill-strip");
    if (needing.length) {
      strip.classList.remove("hidden");
      strip.innerHTML = `<strong>Needs Refilling:</strong> ${needing
        .map((c) => `Compartment #${escapeHtml(c.compartment_number)} ${escapeHtml(c.medicine_name)} (${escapeHtml(c.estimated_tablets)} left)`)
        .join(" • ")}`;
    } else {
      strip.classList.add("hidden");
    }

    document.getElementById("compartment-grid").innerHTML = compartments
      .map((c) => {
        const pct = Math.min(100, Math.round((c.estimated_tablets / Math.max(1, c.max_capacity)) * 100));
        const daysText = c.estimated_days_remaining !== null ? `${c.estimated_days_remaining} days` : "N/A";
        const statusLabel = c.is_out_of_stock ? "Out of Stock" : c.is_low_stock ? "Low Stock" : "Healthy";
        return `
          <div class="card comp-card ${escapeHtml(c.stock_status)}">
            <div class="comp-top">
              <div>
                <span class="comp-num">
                  <span class="led-dot ${escapeHtml(c.led_state)}"></span>
                  Compartment #${escapeHtml(c.compartment_number)}
                </span>
                <h3 style="margin:6px 0 2px;">${escapeHtml(c.medicine_name)}</h3>
                <p class="muted">${escapeHtml(c.dosage_label)} • ${escapeHtml(c.single_tablet_weight_g)}g/tab</p>
              </div>
              <span class="status-pill ${escapeHtml(c.stock_status)}">${escapeHtml(statusLabel)}</span>
            </div>

            <div class="qty-row">
              <span class="qty-big">${escapeHtml(c.estimated_tablets)} <small style="font-size:0.85rem;font-weight:500;">tablets left</small></span>
              <span class="muted">Threshold: ${escapeHtml(c.min_threshold)}</span>
            </div>

            <div class="progress-track"><div class="progress-fill ${escapeHtml(c.stock_status)}" style="width:${pct}%"></div></div>

            <div class="meta-grid">
              <span>Est. Days Left: <strong>${escapeHtml(daysText)}</strong></span>
              <span>Last Refill: <strong>${escapeHtml(formatDate(c.last_refill_at))}</strong></span>
              <span>Daily Usage: <strong>${escapeHtml(c.daily_usage)}/day</strong></span>
              <span>Refill Reminder: <strong>${c.needs_refill ? "YES" : "No"}</strong></span>
            </div>

            <div class="btn-row">
              <button type="button" class="btn btn-primary btn-sm comp-refill-btn" data-id="${c.id}">Refill</button>
              <button type="button" class="btn btn-outline btn-sm comp-correct-btn" data-id="${c.id}">Correct Qty</button>
              <button type="button" class="btn btn-outline btn-sm comp-edit-btn" data-id="${c.id}">Configure</button>
              <button type="button" class="btn btn-ghost btn-sm comp-led-btn" data-num="${c.compartment_number}" data-led="${escapeHtml(c.led_state)}">
                ${c.led_state === "locate" ? "LED Off" : "Locate LED"}
              </button>
            </div>
          </div>`;
      })
      .join("");

    document.querySelectorAll(".comp-refill-btn").forEach((b) => b.addEventListener("click", () => openRefillModal(Number(b.dataset.id))));
    document.querySelectorAll(".comp-correct-btn").forEach((b) => b.addEventListener("click", () => openCorrectModal(Number(b.dataset.id))));
    document.querySelectorAll(".comp-edit-btn").forEach((b) => b.addEventListener("click", () => openEditModal(Number(b.dataset.id))));
    document.querySelectorAll(".comp-led-btn").forEach((b) =>
      b.addEventListener("click", () =>
        runSafely(async () => {
          const cmd = b.dataset.led === "locate" ? "clear_led" : "locate_led";
          await request("/api/iot/command", { method: "POST", body: { command: cmd, compartment_number: Number(b.dataset.num) } });
          await refreshAll();
        })
      )
    );

    document.getElementById("patient-refill-history").innerHTML = refills.length
      ? refills
          .slice(0, 10)
          .map(
            (r) => `
          <div class="card">
            <strong>+${escapeHtml(r.quantity_added)} tablets — ${escapeHtml(r.medicine_name)} (Compartment #${escapeHtml(r.compartment_number)})</strong>
            <p class="muted">${escapeHtml(r.previous_tablets)} → ${escapeHtml(r.new_tablets)} tablets • ${escapeHtml(formatDate(r.refill_date))} • ${escapeHtml(r.notes || "")}</p>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No refill records yet.</p></div>`;
  }

  function renderPatientAlerts(notifRes) {
    const unread = (notifRes.unread_counts?.stock_alert ?? 0) + (notifRes.unread_counts?.dose_reminder ?? 0);
    const badge = document.getElementById("patient-alert-badge");
    badge.textContent = unread;
    badge.classList.toggle("hidden", unread === 0);

    const list = notifRes.notifications || [];
    document.getElementById("patient-notifications-list").innerHTML = list.length
      ? list
          .map(
            (n) => `
          <div class="card notif-card alert-${escapeHtml(n.alert_type)} ${n.acknowledged ? "acked" : ""}">
            <div>
              <strong>${escapeHtml(n.title)}</strong>
              <p class="muted">${escapeHtml(n.message)}</p>
              <p class="muted" style="font-size:0.78rem;margin-top:6px;">
                Compartment #${escapeHtml(n.compartment_number)} • ${escapeHtml(n.medicine_name)} • Est. Remaining: ${escapeHtml(n.estimated_remaining ?? "-")} • ${escapeHtml(formatDate(n.created_at))}
              </p>
            </div>
            <div>
              ${
                n.acknowledged
                  ? `<span class="status-pill normal">Acknowledged</span>`
                  : `<button type="button" class="btn btn-outline btn-sm p-ack-btn" data-id="${n.id}">Acknowledge</button>`
              }
            </div>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No stock notifications yet.</p></div>`;

    document.querySelectorAll(".p-ack-btn").forEach((btn) => {
      btn.addEventListener("click", () =>
        runSafely(async () => {
          await request(`/api/notifications/${btn.dataset.id}/acknowledge`, { method: "POST", body: {} });
          await refreshAll();
        })
      );
    });
  }

  function renderHardwareSimulator(device, events) {
    if (device) {
      document.getElementById("hw-device-uid").textContent = device.device_uid;
      document.getElementById("hw-wifi-ssid").textContent = device.wifi_ssid;
      document.getElementById("hw-lcd-1").textContent = device.lcd_line1;
      document.getElementById("hw-lcd-2").textContent = device.lcd_line2;
    }
    document.getElementById("hw-offline-count").textContent = String(offlineTelemetryQueue.length);
    document.getElementById("hw-toggle-wifi-btn").textContent = simWifiOnline ? "Disconnect Wi-Fi" : "Wi-Fi Disconnected";
    document.getElementById("hw-sync-offline-btn").classList.toggle("hidden", offlineTelemetryQueue.length === 0 && simWifiOnline);

    const sel = document.getElementById("sim-compartment-select");
    const prevVal = sel.value;
    sel.innerHTML = compartments
      .map((c) => `<option value="${c.compartment_number}">#${c.compartment_number} — ${escapeHtml(c.medicine_name)} (${c.estimated_tablets} tabs, ${c.last_measured_weight_g}g)</option>`)
      .join("");
    if (prevVal && compartments.some((c) => String(c.compartment_number) === prevVal)) {
      sel.value = prevVal;
    }
    const selectedComp = compartments.find((c) => String(c.compartment_number) === sel.value) || compartments[0];
    if (selectedComp && !document.getElementById("sim-weight-input").matches(":focus")) {
      document.getElementById("sim-weight-input").value = selectedComp.last_measured_weight_g;
    }

    document.getElementById("stock-events-list").innerHTML = events.length
      ? events
          .slice(0, 12)
          .map(
            (e) => `
          <div class="card">
            <strong>#${escapeHtml(e.compartment_number)} ${escapeHtml(e.medicine_name)} — ${escapeHtml(e.event_type)} (${e.delta_tablets >= 0 ? "+" : ""}${escapeHtml(e.delta_tablets)})</strong>
            <p class="muted">${escapeHtml(e.previous_tablets)} → ${escapeHtml(e.new_tablets)} tablets • Weight: ${escapeHtml(e.raw_weight_g ?? "-")}g • ${escapeHtml(formatDate(e.recorded_at))}</p>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No telemetry events recorded yet.</p></div>`;
  }

  function openRefillModal(compId) {
    const c = compartments.find((x) => x.id === compId);
    if (!c) return;
    openModal(
      `Refill Compartment #${c.compartment_number}`,
      `
      <form id="refill-modal-form" class="modal-form">
        <p class="muted" style="margin-bottom:12px;">${escapeHtml(c.medicine_name)} • Current stock: <strong>${c.estimated_tablets}</strong> tablets</p>
        <label><span>Quantity Added (Tablets)</span><input type="number" id="refill-qty" min="1" value="30" required /></label>
        <label><span>Notes</span><input type="text" id="refill-notes" placeholder="Pharmacy bottle refill" /></label>
        <button type="submit" class="btn btn-primary btn-block">Save Refill</button>
      </form>`,
      () => {
        document.getElementById("refill-modal-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            await request(`/api/compartments/${compId}/refill`, {
              method: "POST",
              body: {
                quantity_added: Number(document.getElementById("refill-qty").value),
                notes: document.getElementById("refill-notes").value,
              },
            });
            closeModal();
            showToast("Refill Saved", `${c.medicine_name} stock updated and alert status refreshed.`);
            await refreshAll();
          });
        });
      }
    );
  }

  function openCorrectModal(compId) {
    const c = compartments.find((x) => x.id === compId);
    if (!c) return;
    openModal(
      `Manual Quantity Correction (#${c.compartment_number})`,
      `
      <form id="correct-modal-form" class="modal-form">
        <p class="muted" style="margin-bottom:12px;">${escapeHtml(c.medicine_name)}</p>
        <label><span>Actual Remaining Tablets</span><input type="number" id="correct-qty" min="0" value="${c.estimated_tablets}" required /></label>
        <label><span>Reason / Note</span><input type="text" id="correct-note" value="Manual count verification" /></label>
        <button type="submit" class="btn btn-primary btn-block">Update Quantity</button>
      </form>`,
      () => {
        document.getElementById("correct-modal-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            await request(`/api/compartments/${compId}/correct`, {
              method: "POST",
              body: {
                estimated_tablets: Number(document.getElementById("correct-qty").value),
                note: document.getElementById("correct-note").value,
                sync_tare_to_qty: true,
              },
            });
            closeModal();
            await refreshAll();
          });
        });
      }
    );
  }

  function openEditModal(compId) {
    const c = compartments.find((x) => x.id === compId);
    if (!c) return;
    openModal(
      `Configure Compartment #${c.compartment_number}`,
      `
      <form id="edit-modal-form" class="modal-form">
        <label><span>Medicine Name</span><input type="text" id="edit-med-name" value="${escapeHtml(c.medicine_name)}" required /></label>
        <label><span>Compartment Number</span><input type="number" id="edit-comp-num" min="1" max="12" value="${c.compartment_number}" required /></label>
        <label><span>Low-Stock Threshold (Tablets)</span><input type="number" id="edit-threshold" min="0" value="${c.min_threshold}" required /></label>
        <label><span>Doses Per Day</span><input type="number" id="edit-doses-day" min="0" value="${c.doses_per_day}" required /></label>
        <label><span>Single Tablet Weight (grams)</span><input type="number" step="0.01" min="0.05" id="edit-unit-weight" value="${c.single_tablet_weight_g}" required /></label>
        <button type="submit" class="btn btn-primary btn-block">Save Configuration</button>
      </form>`,
      () => {
        document.getElementById("edit-modal-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            await request(`/api/compartments/${compId}`, {
              method: "PATCH",
              body: {
                medicine_name: document.getElementById("edit-med-name").value,
                compartment_number: Number(document.getElementById("edit-comp-num").value),
                min_threshold: Number(document.getElementById("edit-threshold").value),
                doses_per_day: Number(document.getElementById("edit-doses-day").value),
                single_tablet_weight_g: Number(document.getElementById("edit-unit-weight").value),
              },
            });
            closeModal();
            await refreshAll();
          });
        });
      }
    );
  }

  function openAddCompartmentModal() {
    const nextNum = compartments.length ? Math.max(...compartments.map((c) => c.compartment_number)) + 1 : 1;
    openModal(
      "Add New Compartment",
      `
      <form id="add-comp-form" class="modal-form">
        <label><span>Compartment Number</span><input type="number" id="add-comp-num" min="1" max="12" value="${nextNum}" required /></label>
        <label><span>Medicine Name</span><input type="text" id="add-med-name" placeholder="Aspirin 75mg" required /></label>
        <label><span>Initial Tablets</span><input type="number" id="add-init-qty" min="0" value="20" required /></label>
        <label><span>Low-Stock Threshold</span><input type="number" id="add-threshold" min="0" value="5" required /></label>
        <label><span>Doses Per Day</span><input type="number" id="add-doses-day" min="0" value="1" required /></label>
        <label><span>Single Tablet Weight (g)</span><input type="number" step="0.01" min="0.05" id="add-unit-weight" value="0.35" required /></label>
        <button type="submit" class="btn btn-primary btn-block">Assign Medicine</button>
      </form>`,
      () => {
        document.getElementById("add-comp-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            await request("/api/compartments", {
              method: "POST",
              body: {
                compartment_number: Number(document.getElementById("add-comp-num").value),
                medicine_name: document.getElementById("add-med-name").value,
                estimated_tablets: Number(document.getElementById("add-init-qty").value),
                min_threshold: Number(document.getElementById("add-threshold").value),
                doses_per_day: Number(document.getElementById("add-doses-day").value),
                single_tablet_weight_g: Number(document.getElementById("add-unit-weight").value),
              },
            });
            closeModal();
            showToast("Compartment Added", "Medicine compartment configured successfully.");
            await refreshAll();
          });
        });
      }
    );
  }

  function openAddScheduleModal() {
    if (!compartments.length) {
      showToast("Add Compartment First", "Assign a medicine to a compartment before scheduling doses.", "warn");
      openAddCompartmentModal();
      return;
    }
    const options = compartments
      .map((c) => `<option value="${c.id}">#${c.compartment_number} — ${escapeHtml(c.medicine_name)}</option>`)
      .join("");
    const now = new Date();
    const defaultTime = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
    openModal(
      "Add Medicine Reminder Schedule",
      `
      <form id="add-sched-form" class="modal-form">
        <label><span>Medicine Compartment</span><select id="sched-comp-id">${options}</select></label>
        <label><span>Daily Reminder Time (24h)</span><input type="time" id="sched-time" value="${defaultTime}" required /></label>
        <label><span>Reminder Label</span><input type="text" id="sched-label" value="Scheduled Dose" required /></label>
        <button type="submit" class="btn btn-primary btn-block">Save Schedule</button>
      </form>`,
      () => {
        document.getElementById("add-sched-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            await request("/api/schedules", {
              method: "POST",
              body: {
                compartment_id: Number(document.getElementById("sched-comp-id").value),
                scheduled_time: document.getElementById("sched-time").value,
                label: document.getElementById("sched-label").value,
              },
            });
            closeModal();
            showToast("Schedule Saved", "MediCare will notify the patient and trigger the box buzzer at this time.");
            await refreshAll();
          });
        });
      }
    );
  }

  async function openPatientTelegramModal() {
    const tgData = await request("/api/telegram/settings");
    const placeholder = tgData.bot_token_masked ? `Saved: ${tgData.bot_token_masked} (leave blank to keep)` : "123456789:AA...";
    openModal(
      "Caretaker Telegram Bot Settings",
      `
      <form id="p-tg-form" class="modal-form">
        <p class="muted" style="margin-bottom:10px;">Send Missed Medicine, Low-Stock, and Empty Compartment alerts to your caretaker on Telegram.</p>
        <label><span>Telegram Bot Token</span><input type="password" id="p-tg-token" placeholder="${escapeHtml(placeholder)}" autocomplete="off" /></label>
        <label><span>Caretaker Telegram Chat ID</span><input type="text" id="p-tg-chat" value="${escapeHtml(tgData.telegram_chat_id || "")}" placeholder="e.g. 987654321" /></label>
        <label style="flex-direction:row;align-items:center;gap:8px;"><input type="checkbox" id="p-tg-enabled" ${tgData.enabled ? "checked" : ""} style="width:auto;" /><span>Enable Telegram alerts</span></label>
        <div class="btn-row">
          <button type="submit" class="btn btn-primary btn-sm">Save Settings</button>
          <button type="button" id="p-tg-test-btn" class="btn btn-outline btn-sm">Send Test Message</button>
        </div>
      </form>`,
      () => {
        document.getElementById("p-tg-form").addEventListener("submit", (e) => {
          e.preventDefault();
          runSafely(async () => {
            const payload = {
              telegram_chat_id: document.getElementById("p-tg-chat").value.trim(),
              enabled: document.getElementById("p-tg-enabled").checked,
            };
            const tok = document.getElementById("p-tg-token").value.trim();
            if (tok) payload.bot_token = tok;
            await request("/api/telegram/settings", { method: "POST", body: payload });
            closeModal();
            showToast("Telegram Saved", "Caretaker Telegram Bot settings updated.");
          });
        });
        document.getElementById("p-tg-test-btn").addEventListener("click", () => {
          runSafely(async () => {
            const res = await request("/api/telegram/test", {
              method: "POST",
              body: { telegram_chat_id: document.getElementById("p-tg-chat").value.trim() },
            });
            showToast("Telegram Sent", `Test message delivered to chat ${res.chat_id}.`);
          });
        });
      }
    );
  }

  async function sendSimulatedReading(compartmentNumber, rawWeightG) {
    const lidClosed = document.getElementById("sim-lid-select").value === "closed";
    const reading = {
      compartment_number: Number(compartmentNumber),
      raw_weight_g: Number(rawWeightG),
      lid_closed: lidClosed,
      idempotency_key: `sim-${compartmentNumber}-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
      recorded_at: new Date().toISOString(),
    };

    if (!simWifiOnline) {
      offlineTelemetryQueue.push(reading);
      document.getElementById("hw-offline-count").textContent = String(offlineTelemetryQueue.length);
      document.getElementById("hw-sync-offline-btn").classList.remove("hidden");
      showToast("ESP32 Offline Mode", `Queued telemetry in NVS buffer (${offlineTelemetryQueue.length} pending).`, "warn");
      return;
    }

    const deviceUid = (currentDevice && currentDevice.device_uid) || "MEDBOX-ESP32-001";
    const res = await request("/api/iot/telemetry", { method: "POST", body: { device_uid: deviceUid, readings: [reading] } });
    if (res.results?.[0]?.ignored_lid_open) {
      showToast("Lid Open Guard", "Reading ignored until compartment lid closes and scale settles.", "warn");
    } else {
      showToast("Sensor Synced", `Compartment #${compartmentNumber} updated from HX711 weight.`);
    }
    await refreshAll();
  }

  function bindEvents() {
    document.getElementById("modal-close-btn").addEventListener("click", closeModal);
    document.getElementById("about-nav-btn").addEventListener("click", () => {
      document.getElementById("about-section").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    document.getElementById("logout-btn").addEventListener("click", () => {
      setToken("");
      showAuth();
    });

    document.getElementById("enable-push-btn").addEventListener("click", async () => {
      if ("Notification" in window) {
        const perm = await Notification.requestPermission();
        if (perm === "granted") {
          await request("/api/push/subscribe", { method: "POST", body: { endpoint: `pwa://${currentUser.id}`, device_label: navigator.userAgent.slice(0, 60) } });
          showToast("Push Alerts Enabled", "You will receive mobile push notifications for low stock and empty compartments.");
        } else {
          showToast("Permission Denied", "Browser blocked OS notifications; in-app alerts remain active.", "warn");
        }
      }
    });

    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeNav = btn.dataset.nav;
        document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b === btn));
        ["today", "stock", "alerts", "hardware"].forEach((view) => {
          document.getElementById(`view-${view}`).classList.toggle("hidden", view !== activeNav);
        });
      });
    });

    document.getElementById("add-compartment-btn").addEventListener("click", openAddCompartmentModal);
    document.getElementById("add-schedule-btn").addEventListener("click", openAddScheduleModal);
    document.getElementById("patient-telegram-btn").addEventListener("click", () => runSafely(openPatientTelegramModal));
    document.getElementById("patient-ack-all-btn").addEventListener("click", () =>
      runSafely(async () => {
        await request("/api/notifications/acknowledge-all", { method: "POST", body: {} });
        await refreshAll();
      })
    );

    document.getElementById("hw-buzz-btn").addEventListener("click", () =>
      runSafely(async () => {
        await request("/api/iot/command", { method: "POST", body: { command: "buzz_reminder" } });
        showToast("Buzzer Active", "ESP32 buzzer sounding medicine reminder chime.");
        await refreshAll();
      })
    );
    document.getElementById("hw-stop-buzz-btn").addEventListener("click", () =>
      runSafely(async () => {
        await request("/api/iot/command", { method: "POST", body: { command: "stop_buzzer" } });
        await refreshAll();
      })
    );
    document.getElementById("hw-toggle-wifi-btn").addEventListener("click", () =>
      runSafely(async () => {
        simWifiOnline = !simWifiOnline;
        await request("/api/iot/command", { method: "POST", body: { command: "set_online", is_online: simWifiOnline } });
        if (simWifiOnline && offlineTelemetryQueue.length > 0) {
          document.getElementById("hw-sync-offline-btn").classList.remove("hidden");
        }
        await refreshAll();
      })
    );
    document.getElementById("hw-sync-offline-btn").addEventListener("click", () =>
      runSafely(async () => {
        simWifiOnline = true;
        if (offlineTelemetryQueue.length > 0) {
          const deviceUid = (currentDevice && currentDevice.device_uid) || "MEDBOX-ESP32-001";
          await request("/api/iot/telemetry", {
            method: "POST",
            body: { device_uid: deviceUid, offline_replay: true, readings: offlineTelemetryQueue },
          });
          const synced = offlineTelemetryQueue.length;
          offlineTelemetryQueue = [];
          showToast("Offline Sync Complete", `Replayed ${synced} buffered HX711 readings cleanly.`);
        }
        await refreshAll();
      })
    );
    document.getElementById("sim-compartment-select").addEventListener("change", (e) => {
      const c = compartments.find((x) => String(x.compartment_number) === e.target.value);
      if (c) document.getElementById("sim-weight-input").value = c.last_measured_weight_g;
    });
    document.getElementById("sim-take-one-btn").addEventListener("click", () =>
      runSafely(async () => {
        const num = Number(document.getElementById("sim-compartment-select").value);
        const c = compartments.find((x) => x.compartment_number === num);
        if (!c) {
          showToast("No Compartment", "Add a compartment in Stock first before simulating sensor readings.", "warn");
          return;
        }
        const nextWeight = Math.max(0, Number((c.estimated_tablets - 1) * c.single_tablet_weight_g).toFixed(2));
        document.getElementById("sim-weight-input").value = nextWeight;
        await sendSimulatedReading(num, nextWeight);
      })
    );
    document.getElementById("sim-send-weight-btn").addEventListener("click", () =>
      runSafely(async () => {
        const num = Number(document.getElementById("sim-compartment-select").value);
        if (!num) {
          showToast("No Compartment", "Add a compartment in Stock first before sending telemetry.", "warn");
          return;
        }
        const w = Number(document.getElementById("sim-weight-input").value);
        await sendSimulatedReading(num, w);
      })
    );
    document.getElementById("sim-empty-btn").addEventListener("click", () =>
      runSafely(async () => {
        const num = Number(document.getElementById("sim-compartment-select").value);
        if (!num) {
          showToast("No Compartment", "Add a compartment in Stock first.", "warn");
          return;
        }
        document.getElementById("sim-weight-input").value = 0;
        await sendSimulatedReading(num, 0);
      })
    );
  }

  window.addEventListener("DOMContentLoaded", async () => {
    registerServiceWorker();
    setupAuthUI();
    window.MediCareGuardian.init({ refreshCallback: refreshAll });
    bindEvents();
    await enterApp();
  });
})();
