/* Guardian Dashboard controller: separate Missed Medicine vs Stock & Refill alerts + Stock Monitoring */
window.MediCareGuardian = (() => {
  const { request, escapeHtml, formatDate } = window.MediCareAPI;

  let activeTab = "missed";
  let onDataRefresh = null;

  function init({ refreshCallback }) {
    onDataRefresh = refreshCallback;
    document.querySelectorAll(".g-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTab = btn.dataset.gTab;
        document.querySelectorAll(".g-tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.getElementById("g-panel-missed").classList.toggle("hidden", activeTab !== "missed");
        document.getElementById("g-panel-stock").classList.toggle("hidden", activeTab !== "stock");
        document.getElementById("g-panel-inventory").classList.toggle("hidden", activeTab !== "inventory");
        document.getElementById("g-panel-telegram").classList.toggle("hidden", activeTab !== "telegram");
      });
    });

    document.getElementById("tg-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const feedback = document.getElementById("tg-feedback");
      feedback.textContent = "Saving Telegram settings...";
      try {
        const tokenInput = document.getElementById("tg-bot-token").value.trim();
        const payload = {
          telegram_chat_id: document.getElementById("tg-chat-id").value.trim(),
          enabled: document.getElementById("tg-enabled").checked,
        };
        if (tokenInput) {
          payload.bot_token = tokenInput;
        }
        await request("/api/telegram/settings", { method: "POST", body: payload });
        document.getElementById("tg-bot-token").value = "";
        feedback.textContent = "Telegram settings saved.";
        if (onDataRefresh) await onDataRefresh();
      } catch (err) {
        feedback.textContent = `Error: ${err.message}`;
      }
    });

    document.getElementById("tg-test-btn").addEventListener("click", async () => {
      const feedback = document.getElementById("tg-feedback");
      feedback.textContent = "Sending test message via Telegram Bot API...";
      try {
        const res = await request("/api/telegram/test", {
          method: "POST",
          body: { telegram_chat_id: document.getElementById("tg-chat-id").value.trim() },
        });
        feedback.textContent = `Sent to chat ${res.chat_id}: ${res.detail}`;
        if (onDataRefresh) await onDataRefresh();
      } catch (err) {
        feedback.textContent = `Telegram test failed: ${err.message}`;
      }
    });

    document.getElementById("g-ack-missed-btn").addEventListener("click", async () => {
      await request("/api/notifications/acknowledge-all", { method: "POST", body: { category: "missed_medicine" } });
      if (onDataRefresh) await onDataRefresh();
    });

    document.getElementById("g-ack-stock-btn").addEventListener("click", async () => {
      await request("/api/notifications/acknowledge-all", { method: "POST", body: { category: "stock_alert" } });
      if (onDataRefresh) await onDataRefresh();
    });
  }

  function renderNotificationCard(n) {
    const ackedClass = n.acknowledged ? "acked" : "";
    const meta = n.compartment_number
      ? `Compartment #${escapeHtml(n.compartment_number)} • ${escapeHtml(n.medicine_name)} • Est. Remaining: ${escapeHtml(n.estimated_remaining ?? "-")} tablets`
      : escapeHtml(n.medicine_name);
    const tgBadge = n.telegram_sent
      ? `<span class="status-pill normal" style="margin-right:6px;">Telegram Sent</span>`
      : `<span class="status-pill" style="background:#f1f5f9;color:#475569;margin-right:6px;">Telegram: ${escapeHtml(n.telegram_error || "Not configured")}</span>`;
    return `
      <div class="card notif-card alert-${escapeHtml(n.alert_type)} ${ackedClass}">
        <div>
          <strong>${escapeHtml(n.title)}</strong>
          <p class="muted">${escapeHtml(n.message)}</p>
          <p class="muted" style="font-size:0.78rem;margin-top:6px;">
            ${meta} • ${escapeHtml(formatDate(n.created_at))}
          </p>
          <div style="margin-top:6px;">${tgBadge}</div>
        </div>
        <div>
          ${
            n.acknowledged
              ? `<span class="status-pill normal">Acknowledged</span>`
              : `<button type="button" class="btn btn-outline btn-sm g-ack-single-btn" data-id="${n.id}">Acknowledge</button>`
          }
        </div>
      </div>
    `;
  }

  async function loadAndRender(meData) {
    const [missedData, stockAlertData, compData, refillData, tgData] = await Promise.all([
      request("/api/notifications?category=missed_medicine"),
      request("/api/notifications?category=stock_alert"),
      request("/api/compartments"),
      request("/api/refills"),
      request("/api/telegram/settings"),
    ]);

    const patientName = meData.patient ? meData.patient.name : "Patient";
    document.getElementById("guardian-patient-name").textContent = `Monitoring: ${patientName}`;

    const unreadMissed = missedData.unread_counts?.missed_medicine ?? 0;
    const unreadStock = stockAlertData.unread_counts?.stock_alert ?? 0;
    document.getElementById("badge-missed").textContent = unreadMissed;
    document.getElementById("badge-stock").textContent = unreadStock;

    const summary = compData.summary || {};
    document.getElementById("guardian-kpi-pills").innerHTML = `
      <span class="status-pill online">${escapeHtml(summary.total_compartments ?? 0)} Compartments</span>
      <span class="status-pill low_stock">${escapeHtml(summary.low_stock_count ?? 0)} Low Stock</span>
      <span class="status-pill out_of_stock">${escapeHtml(summary.out_of_stock_count ?? 0)} Empty</span>
    `;

    const missedEl = document.getElementById("g-missed-list");
    missedEl.innerHTML = missedData.notifications.length
      ? missedData.notifications.map(renderNotificationCard).join("")
      : `<div class="card"><p class="muted">No missed medicine alerts.</p></div>`;

    const stockEl = document.getElementById("g-stock-alert-list");
    stockEl.innerHTML = stockAlertData.notifications.length
      ? stockAlertData.notifications.map(renderNotificationCard).join("")
      : `<div class="card"><p class="muted">No low-stock or empty compartment alerts.</p></div>`;

    document.querySelectorAll(".g-ack-single-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await request(`/api/notifications/${btn.dataset.id}/acknowledge`, { method: "POST", body: {} });
        if (onDataRefresh) await onDataRefresh();
      });
    });

    const comps = compData.compartments || [];
    const needingRefill = comps.filter((c) => c.needs_refill);
    const strip = document.getElementById("g-needs-refill-strip");
    if (needingRefill.length) {
      strip.classList.remove("hidden");
      strip.innerHTML = `<strong>Needs Refill (${needingRefill.length}):</strong> ${needingRefill
        .map((c) => `#${escapeHtml(c.compartment_number)} ${escapeHtml(c.medicine_name)} (${escapeHtml(c.estimated_tablets)} left)`)
        .join(" • ")}`;
    } else {
      strip.classList.add("hidden");
    }

    document.getElementById("g-compartment-grid").innerHTML = comps
      .map((c) => {
        const pct = Math.min(100, Math.round((c.estimated_tablets / Math.max(1, c.max_capacity)) * 100));
        const daysText = c.estimated_days_remaining !== null ? `~${c.estimated_days_remaining} days` : "N/A";
        return `
          <div class="card comp-card ${escapeHtml(c.stock_status)}">
            <div class="comp-top">
              <div>
                <span class="comp-num">Compartment #${escapeHtml(c.compartment_number)}</span>
                <h3 style="margin:6px 0 2px;">${escapeHtml(c.medicine_name)}</h3>
                <p class="muted">${escapeHtml(c.dosage_label)}</p>
              </div>
              <span class="status-pill ${escapeHtml(c.stock_status)}">${escapeHtml(c.stock_status.replaceAll("_", " "))}</span>
            </div>
            <div class="qty-row">
              <span class="qty-big">${escapeHtml(c.estimated_tablets)} <small style="font-size:0.85rem;font-weight:500;">tablets</small></span>
              <span class="muted">Min: ${escapeHtml(c.min_threshold)}</span>
            </div>
            <div class="progress-track"><div class="progress-fill ${escapeHtml(c.stock_status)}" style="width:${pct}%"></div></div>
            <div class="meta-grid">
              <span>Days Left: <strong>${escapeHtml(daysText)}</strong></span>
              <span>Last Refill: <strong>${escapeHtml(formatDate(c.last_refill_at))}</strong></span>
            </div>
          </div>
        `;
      })
      .join("");

    const refills = refillData.refills || [];
    document.getElementById("g-refill-history").innerHTML = refills.length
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

    const isConfigured = Boolean(tgData.has_bot_token && tgData.telegram_chat_id);
    const tgPill = document.getElementById("tg-status-pill");
    tgPill.textContent = isConfigured ? (tgData.enabled ? "Connected" : "Paused") : "Not Configured";
    tgPill.className = `status-pill ${isConfigured && tgData.enabled ? "online" : "offline"}`;

    const tokenEl = document.getElementById("tg-bot-token");
    if (tgData.bot_token_masked) {
      tokenEl.placeholder = `Saved: ${tgData.bot_token_masked} (leave blank to keep)`;
    }
    const chatEl = document.getElementById("tg-chat-id");
    if (!chatEl.matches(":focus")) {
      chatEl.value = tgData.telegram_chat_id || "";
    }
    document.getElementById("tg-enabled").checked = Boolean(tgData.enabled);

    const tgLogs = tgData.delivery_logs || [];
    document.getElementById("g-telegram-logs").innerHTML = tgLogs.length
      ? tgLogs
          .map(
            (l) => `
          <div class="card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <strong>Chat ${escapeHtml(l.chat_id)}</strong>
              <span class="status-pill ${l.status === "sent" ? "normal" : l.status === "failed" ? "out_of_stock" : "low_stock"}">${escapeHtml(l.status)}</span>
            </div>
            <p class="muted" style="white-space:pre-line;margin-top:6px;">${escapeHtml(l.message_text)}</p>
            <p class="muted" style="font-size:0.76rem;margin-top:4px;">${escapeHtml(l.response_detail)} • ${escapeHtml(formatDate(l.created_at))}</p>
          </div>`
          )
          .join("")
      : `<div class="card"><p class="muted">No Telegram deliveries attempted yet.</p></div>`;
  }

  return { init, loadAndRender };
})();
