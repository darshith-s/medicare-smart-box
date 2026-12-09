"""Core Smart Medicine Box stock calculation, alert state machine, refill, and sync engine."""

import json
import math
import queue
import sqlite3
import threading
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.db import utc_now_iso
from backend.telegram_notifier import (
    dispatch_guardian_telegram,
    format_guardian_telegram_message,
    get_effective_telegram_config,
)


class EventBroadcaster:
    """Thread-safe in-memory SSE broadcaster for live mobile push notifications & device updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: Dict[int, List[queue.Queue]] = {}
        self._on_publish_hooks: List[Callable[[int, Dict[str, Any]], None]] = []

    def subscribe(self, user_id: int) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.setdefault(user_id, []).append(q)
        return q

    def unsubscribe(self, user_id: int, q: queue.Queue) -> None:
        with self._lock:
            subs = self._subscribers.get(user_id, [])
            if q in subs:
                subs.remove(q)
            if not subs and user_id in self._subscribers:
                del self._subscribers[user_id]

    def publish(self, user_id: int, event_type: str, payload: Dict[str, Any]) -> None:
        event = {"type": event_type, "data": payload}
        with self._lock:
            targets = list(self._subscribers.get(user_id, []))
            hooks = list(self._on_publish_hooks)
        for q in targets:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass
        for hook in hooks:
            try:
                hook(user_id, event)
            except Exception:
                pass


def compute_stock_metrics(row: sqlite3.Row) -> Dict[str, Any]:
    """Enrich a compartment DB row with derived stock status, days remaining, and refill flag."""
    data = dict(row)
    qty = int(data["estimated_tablets"])
    threshold = int(data["min_threshold"])
    per_dose = int(data["tablets_per_dose"])
    per_day = int(data["doses_per_day"])
    daily_usage = per_dose * per_day

    if qty <= 0:
        status = "out_of_stock"
    elif qty <= threshold:
        status = "low_stock"
    else:
        status = "normal"

    days_remaining: Optional[int] = None
    if daily_usage > 0:
        days_remaining = math.floor(qty / daily_usage)

    data["stock_status"] = status
    data["is_low_stock"] = status == "low_stock"
    data["is_out_of_stock"] = status == "out_of_stock"
    data["needs_refill"] = status in ("low_stock", "out_of_stock")
    data["daily_usage"] = daily_usage
    data["estimated_days_remaining"] = days_remaining
    return data


def weight_to_tablets(
    raw_weight_g: float,
    tare_offset_g: float,
    single_tablet_weight_g: float,
    previous_tablets: Optional[int] = None,
    hysteresis_fraction: float = 0.20,
) -> Tuple[int, float]:
    """Convert raw load-cell mass (grams) to an integer tablet count."""
    net_g = max(0.0, float(raw_weight_g) - float(tare_offset_g))
    exact_count = net_g / float(single_tablet_weight_g)
    rounded = max(0, int(round(exact_count)))

    if previous_tablets is not None and rounded != previous_tablets:
        diff_from_prev = abs(exact_count - previous_tablets)
        if diff_from_prev < (0.5 + hysteresis_fraction) and abs(rounded - previous_tablets) == 1:
            if diff_from_prev < 0.55:
                return previous_tablets, round(net_g, 3)

    return rounded, round(net_g, 3)


def _create_notification(
    conn: sqlite3.Connection,
    broadcaster: Optional[EventBroadcaster],
    *,
    patient_id: int,
    recipient_user_id: int,
    recipient_role: str,
    category: str,
    alert_type: str,
    compartment_id: Optional[int],
    compartment_number: Optional[int],
    medicine_name: str,
    estimated_remaining: Optional[int],
    title: str,
    message: str,
    created_at: str,
) -> Dict[str, Any]:
    cur = conn.execute(
        """INSERT INTO notifications
           (patient_id, recipient_user_id, recipient_role, category, alert_type,
            compartment_id, compartment_number, medicine_name, estimated_remaining,
            title, message, push_sent, telegram_sent, telegram_error, acknowledged, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, '', 0, ?)""",
        (
            patient_id,
            recipient_user_id,
            recipient_role,
            category,
            alert_type,
            compartment_id,
            compartment_number,
            medicine_name,
            estimated_remaining,
            title,
            message,
            created_at,
        ),
    )
    notif_id = cur.lastrowid

    if recipient_role == "guardian":
        tg_text = format_guardian_telegram_message(
            alert_type=alert_type,
            title=title,
            message=message,
            medicine_name=medicine_name,
            compartment_number=compartment_number,
            estimated_remaining=estimated_remaining,
        )
        dispatch_guardian_telegram(
            conn,
            patient_id=patient_id,
            guardian_user_id=recipient_user_id,
            notification_id=notif_id,
            text=tg_text,
        )

    row = conn.execute("SELECT * FROM notifications WHERE id = ?", (notif_id,)).fetchone()
    notif_dict = dict(row)
    if broadcaster is not None:
        broadcaster.publish(recipient_user_id, "push_notification", notif_dict)
    return notif_dict


def _get_patient_and_guardians(conn: sqlite3.Connection, patient_id: int) -> Tuple[Optional[sqlite3.Row], List[sqlite3.Row]]:
    patient = conn.execute("SELECT * FROM users WHERE id = ?", (patient_id,)).fetchone()
    guardians = conn.execute(
        "SELECT * FROM users WHERE role = 'guardian' AND linked_patient_id = ?",
        (patient_id,),
    ).fetchall()
    return patient, list(guardians)


def evaluate_stock_alerts(
    conn: sqlite3.Connection,
    compartment_id: int,
    broadcaster: Optional[EventBroadcaster] = None,
    now_iso: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Evaluate threshold/empty state for a compartment and emit deduplicated alerts."""
    ts = now_iso or utc_now_iso()
    comp = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
    if comp is None:
        return []

    qty = int(comp["estimated_tablets"])
    threshold = int(comp["min_threshold"])
    low_active = int(comp["low_stock_alert_active"])
    empty_active = int(comp["empty_alert_active"])
    med_name = comp["medicine_name"]
    comp_num = int(comp["compartment_number"])
    patient_id = int(comp["patient_id"])
    current_led = comp["led_state"]

    emitted: List[Dict[str, Any]] = []
    patient, guardians = _get_patient_and_guardians(conn, patient_id)
    patient_name = patient["name"] if patient else "Patient"

    if qty > threshold:
        new_led = "off" if current_led in ("low_stock", "empty") else current_led
        if low_active != 0 or empty_active != 0 or new_led != current_led:
            conn.execute(
                "UPDATE compartments SET low_stock_alert_active = 0, empty_alert_active = 0, led_state = ?, updated_at = ? WHERE id = ?",
                (new_led, ts, compartment_id),
            )
        return emitted

    if qty == 0:
        new_led = "empty" if current_led != "locate" else current_led
        if empty_active == 0:
            emitted.append(
                _create_notification(
                    conn,
                    broadcaster,
                    patient_id=patient_id,
                    recipient_user_id=patient_id,
                    recipient_role="patient",
                    category="stock_alert",
                    alert_type="OUT_OF_STOCK",
                    compartment_id=compartment_id,
                    compartment_number=comp_num,
                    medicine_name=med_name,
                    estimated_remaining=0,
                    title=f"Empty Compartment: {med_name} (Compartment #{comp_num})",
                    message=f"{med_name} in Compartment #{comp_num} is empty (0 tablets remaining). Please refill immediately.",
                    created_at=ts,
                )
            )
            if guardians:
                for g in guardians:
                    emitted.append(
                        _create_notification(
                            conn,
                            broadcaster,
                            patient_id=patient_id,
                            recipient_user_id=int(g["id"]),
                            recipient_role="guardian",
                            category="stock_alert",
                            alert_type="OUT_OF_STOCK",
                            compartment_id=compartment_id,
                            compartment_number=comp_num,
                            medicine_name=med_name,
                            estimated_remaining=0,
                            title=f"Patient Out of Stock: {med_name} (Compartment #{comp_num})",
                            message=f"{patient_name}'s {med_name} in Compartment #{comp_num} is empty (0 tablets remaining). Refill required.",
                            created_at=ts,
                        )
                    )
            else:
                cfg = get_effective_telegram_config(conn, patient_id)
                if cfg.get("caretaker_chat_id"):
                    dispatch_guardian_telegram(
                        conn,
                        patient_id=patient_id,
                        guardian_user_id=None,
                        notification_id=None,
                        text=format_guardian_telegram_message(
                            alert_type="OUT_OF_STOCK",
                            title=f"Patient Out of Stock: {med_name} (Compartment #{comp_num})",
                            message=f"{patient_name}'s {med_name} in Compartment #{comp_num} is empty (0 tablets remaining). Refill required.",
                            medicine_name=med_name,
                            compartment_number=comp_num,
                            estimated_remaining=0,
                        ),
                    )
        conn.execute(
            "UPDATE compartments SET low_stock_alert_active = 1, empty_alert_active = 1, led_state = ?, updated_at = ? WHERE id = ?",
            (new_led, ts, compartment_id),
        )
        return emitted

    new_led = "low_stock" if current_led != "locate" else current_led
    if low_active == 0:
        emitted.append(
            _create_notification(
                conn,
                broadcaster,
                patient_id=patient_id,
                recipient_user_id=patient_id,
                recipient_role="patient",
                category="stock_alert",
                alert_type="LOW_STOCK",
                compartment_id=compartment_id,
                compartment_number=comp_num,
                medicine_name=med_name,
                estimated_remaining=qty,
                title=f"Low Stock: {med_name} (Compartment #{comp_num})",
                message=f"{med_name} in Compartment #{comp_num} is running low: ~{qty} tablets remaining (threshold: {threshold}).",
                created_at=ts,
            )
        )
        if guardians:
            for g in guardians:
                emitted.append(
                    _create_notification(
                        conn,
                        broadcaster,
                        patient_id=patient_id,
                        recipient_user_id=int(g["id"]),
                        recipient_role="guardian",
                        category="stock_alert",
                        alert_type="LOW_STOCK",
                        compartment_id=compartment_id,
                        compartment_number=comp_num,
                        medicine_name=med_name,
                        estimated_remaining=qty,
                        title=f"Patient Low Stock: {med_name} (Compartment #{comp_num})",
                        message=f"{patient_name}'s {med_name} in Compartment #{comp_num} is running low (~{qty} tablets remaining, threshold: {threshold}).",
                        created_at=ts,
                    )
                )
        else:
            cfg = get_effective_telegram_config(conn, patient_id)
            if cfg.get("caretaker_chat_id"):
                dispatch_guardian_telegram(
                    conn,
                    patient_id=patient_id,
                    guardian_user_id=None,
                    notification_id=None,
                    text=format_guardian_telegram_message(
                        alert_type="LOW_STOCK",
                        title=f"Patient Low Stock: {med_name} (Compartment #{comp_num})",
                        message=f"{patient_name}'s {med_name} in Compartment #{comp_num} is running low (~{qty} tablets remaining, threshold: {threshold}).",
                        medicine_name=med_name,
                        compartment_number=comp_num,
                        estimated_remaining=qty,
                    ),
                )
    conn.execute(
        "UPDATE compartments SET low_stock_alert_active = 1, empty_alert_active = 0, led_state = ?, updated_at = ? WHERE id = ?",
        (new_led, ts, compartment_id),
    )
    return emitted


def apply_stock_change(
    conn: sqlite3.Connection,
    compartment_id: int,
    new_tablets: int,
    *,
    event_type: str,
    source: str,
    raw_weight_g: Optional[float] = None,
    idempotency_key: Optional[str] = None,
    note: str = "",
    recorded_at: Optional[str] = None,
    broadcaster: Optional[EventBroadcaster] = None,
    sync_tare_to_qty: bool = False,
) -> Dict[str, Any]:
    """Update compartment stock atomically, log stock_event, and evaluate alerts."""
    ts = recorded_at or utc_now_iso()
    comp = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
    if comp is None:
        raise ValueError(f"Compartment {compartment_id} not found")

    if idempotency_key:
        existing = conn.execute(
            "SELECT * FROM stock_events WHERE compartment_id = ? AND idempotency_key = ?",
            (compartment_id, idempotency_key),
        ).fetchone()
        if existing is not None:
            refreshed = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
            return {
                "deduplicated": True,
                "compartment": compute_stock_metrics(refreshed),
                "alerts_triggered": [],
            }

    prev_qty = int(comp["estimated_tablets"])
    clamped_qty = max(0, int(new_tablets))
    delta = clamped_qty - prev_qty

    measured_g = raw_weight_g
    tare_g = float(comp["tare_offset_g"])
    unit_g = float(comp["single_tablet_weight_g"])

    if measured_g is None:
        measured_g = round(tare_g + (clamped_qty * unit_g), 3)
    elif sync_tare_to_qty:
        tare_g = round(float(measured_g) - (clamped_qty * unit_g), 3)

    conn.execute(
        """UPDATE compartments
           SET estimated_tablets = ?, last_measured_weight_g = ?, tare_offset_g = ?, updated_at = ?
           WHERE id = ?""",
        (clamped_qty, round(float(measured_g), 3), tare_g, ts, compartment_id),
    )

    conn.execute(
        """INSERT INTO stock_events
           (compartment_id, patient_id, event_type, previous_tablets, new_tablets, delta_tablets,
            raw_weight_g, source, idempotency_key, note, recorded_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            compartment_id,
            int(comp["patient_id"]),
            event_type,
            prev_qty,
            clamped_qty,
            delta,
            round(float(measured_g), 3),
            source,
            idempotency_key,
            note,
            ts,
            utc_now_iso(),
        ),
    )

    if event_type in ("sensor_reading", "offline_sync") and delta < 0:
        conn.execute(
            """INSERT INTO dose_logs
               (patient_id, compartment_id, schedule_id, scheduled_for, status, source, tablets_delta, confirmed_at, created_at)
               VALUES (?, ?, NULL, ?, 'taken', 'sensor', ?, ?, ?)""",
            (int(comp["patient_id"]), compartment_id, ts, delta, ts, utc_now_iso()),
        )

    if event_type == "dose_taken" or (event_type in ("sensor_reading", "offline_sync") and delta < 0):
        if comp["led_state"] == "reminder":
            conn.execute("UPDATE compartments SET led_state = 'off', updated_at = ? WHERE id = ?", (ts, compartment_id))
        conn.execute("UPDATE devices SET buzzer_active = 0 WHERE id = ?", (int(comp["device_id"]),))

    alerts = evaluate_stock_alerts(conn, compartment_id, broadcaster=broadcaster, now_iso=ts)
    refreshed = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
    enriched = compute_stock_metrics(refreshed)

    if broadcaster is not None:
        patient, guardians = _get_patient_and_guardians(conn, int(comp["patient_id"]))
        broadcaster.publish(int(comp["patient_id"]), "stock_updated", enriched)
        for g in guardians:
            broadcaster.publish(int(g["id"]), "stock_updated", enriched)

    return {
        "deduplicated": False,
        "compartment": enriched,
        "alerts_triggered": alerts,
    }


def process_sensor_reading(
    conn: sqlite3.Connection,
    device_id: int,
    compartment_number: int,
    *,
    raw_weight_g: Optional[float] = None,
    estimated_tablets: Optional[int] = None,
    lid_closed: bool = True,
    idempotency_key: Optional[str] = None,
    recorded_at: Optional[str] = None,
    is_offline_replay: bool = False,
    broadcaster: Optional[EventBroadcaster] = None,
) -> Dict[str, Any]:
    """Process an ESP32 load-cell/HX711 telemetry reading for a compartment."""
    comp = conn.execute(
        "SELECT * FROM compartments WHERE device_id = ? AND compartment_number = ?",
        (device_id, compartment_number),
    ).fetchone()
    if comp is None:
        raise ValueError(f"Compartment #{compartment_number} not configured on device {device_id}")

    if not lid_closed:
        return {
            "ignored_lid_open": True,
            "compartment": compute_stock_metrics(comp),
            "alerts_triggered": [],
        }

    if raw_weight_g is not None:
        calc_qty, _ = weight_to_tablets(
            raw_weight_g,
            float(comp["tare_offset_g"]),
            float(comp["single_tablet_weight_g"]),
            previous_tablets=int(comp["estimated_tablets"]),
        )
    elif estimated_tablets is not None:
        calc_qty = max(0, int(estimated_tablets))
    else:
        raise ValueError("Either raw_weight_g or estimated_tablets must be provided")

    event_type = "offline_sync" if is_offline_replay else "sensor_reading"
    return apply_stock_change(
        conn,
        int(comp["id"]),
        calc_qty,
        event_type=event_type,
        source="esp32_hx711",
        raw_weight_g=raw_weight_g,
        idempotency_key=idempotency_key,
        note="Offline buffer replay" if is_offline_replay else "Live HX711 sensor reading",
        recorded_at=recorded_at,
        broadcaster=broadcaster,
    )


def refill_compartment(
    conn: sqlite3.Connection,
    compartment_id: int,
    quantity_added: int,
    refilled_by_user_id: int,
    *,
    notes: str = "",
    refill_date: Optional[str] = None,
    broadcaster: Optional[EventBroadcaster] = None,
) -> Dict[str, Any]:
    """Add tablets to a compartment, log refill history, and clear resolved alerts."""
    if quantity_added <= 0:
        raise ValueError("quantity_added must be greater than 0")
    comp = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
    if comp is None:
        raise ValueError(f"Compartment {compartment_id} not found")

    ts = refill_date or utc_now_iso()
    prev_qty = int(comp["estimated_tablets"])
    new_qty = prev_qty + int(quantity_added)

    conn.execute(
        "UPDATE compartments SET last_refill_at = ? WHERE id = ?",
        (ts, compartment_id),
    )
    conn.execute(
        """INSERT INTO refill_history
           (compartment_id, patient_id, refilled_by_user_id, quantity_added,
            previous_tablets, new_tablets, refill_date, notes, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            compartment_id,
            int(comp["patient_id"]),
            refilled_by_user_id,
            int(quantity_added),
            prev_qty,
            new_qty,
            ts,
            notes or f"Refilled +{quantity_added} tablets",
            utc_now_iso(),
        ),
    )

    result = apply_stock_change(
        conn,
        compartment_id,
        new_qty,
        event_type="refill",
        source="app",
        note=notes or f"Refill +{quantity_added}",
        recorded_at=ts,
        broadcaster=broadcaster,
    )
    return result


def record_missed_medicine_alert(
    conn: sqlite3.Connection,
    patient_id: int,
    compartment_id: int,
    scheduled_time: str = "",
    broadcaster: Optional[EventBroadcaster] = None,
) -> Dict[str, Any]:
    """Create a missed medicine confirmation alert for the guardian (category='missed_medicine')."""
    comp = conn.execute(
        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
        (compartment_id, patient_id),
    ).fetchone()
    if comp is None:
        raise ValueError("Compartment not found for patient")

    ts = utc_now_iso()
    patient, guardians = _get_patient_and_guardians(conn, patient_id)
    patient_name = patient["name"] if patient else "Patient"
    med_name = comp["medicine_name"]
    comp_num = int(comp["compartment_number"])
    qty = int(comp["estimated_tablets"])
    time_text = f" ({scheduled_time})" if scheduled_time else ""

    conn.execute(
        """INSERT INTO dose_logs
           (patient_id, compartment_id, schedule_id, scheduled_for, status, source, tablets_delta, confirmed_at, created_at)
           VALUES (?, ?, NULL, ?, 'missed', 'scheduler', 0, NULL, ?)""",
        (patient_id, compartment_id, scheduled_time or ts, ts),
    )

    created = []
    if guardians:
        for g in guardians:
            created.append(
                _create_notification(
                    conn,
                    broadcaster,
                    patient_id=patient_id,
                    recipient_user_id=int(g["id"]),
                    recipient_role="guardian",
                    category="missed_medicine",
                    alert_type="MISSED_DOSE",
                    compartment_id=compartment_id,
                    compartment_number=comp_num,
                    medicine_name=med_name,
                    estimated_remaining=qty,
                    title=f"Missed Medicine: {med_name} (Compartment #{comp_num})",
                    message=f"{patient_name} missed the scheduled dose{time_text} of {med_name} in Compartment #{comp_num}. No tablet removal was confirmed.",
                    created_at=ts,
                )
            )
    else:
        cfg = get_effective_telegram_config(conn, patient_id)
        if cfg.get("caretaker_chat_id"):
            tg_res = dispatch_guardian_telegram(
                conn,
                patient_id=patient_id,
                guardian_user_id=None,
                notification_id=None,
                text=format_guardian_telegram_message(
                    alert_type="MISSED_DOSE",
                    title=f"Missed Medicine: {med_name} (Compartment #{comp_num})",
                    message=f"{patient_name} missed the scheduled dose{time_text} of {med_name} in Compartment #{comp_num}. No tablet removal was confirmed.",
                    medicine_name=med_name,
                    compartment_number=comp_num,
                    estimated_remaining=qty,
                ),
            )
            return {"missed_notifications": created, "telegram_dispatch": tg_res}
    return {"missed_notifications": created}


def trigger_patient_dose_reminder(
    conn: sqlite3.Connection,
    patient_id: int,
    compartment_id: int,
    *,
    schedule_id: Optional[int] = None,
    scheduled_time: str = "",
    label: str = "",
    broadcaster: Optional[EventBroadcaster] = None,
) -> Dict[str, Any]:
    """Notify the patient to take their tablets via mobile push, box buzzer, LED, and LCD."""
    comp = conn.execute(
        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
        (compartment_id, patient_id),
    ).fetchone()
    if comp is None:
        raise ValueError("Compartment not found for patient")

    ts = utc_now_iso()
    med_name = comp["medicine_name"]
    comp_num = int(comp["compartment_number"])
    dose_qty = int(comp["tablets_per_dose"])
    remaining = int(comp["estimated_tablets"])
    time_display = scheduled_time or datetime.now().strftime("%H:%M")
    label_suffix = f" ({label})" if label else ""

    if comp["led_state"] != "locate":
        conn.execute(
            "UPDATE compartments SET led_state = 'reminder', updated_at = ? WHERE id = ?",
            (ts, compartment_id),
        )

    line1 = f"TAKE C{comp_num}: {med_name[:10]}"[:20]
    line2 = f"{dose_qty} tab @ {time_display}"[:20]
    conn.execute(
        "UPDATE devices SET buzzer_active = 1, lcd_line1 = ?, lcd_line2 = ? WHERE id = ?",
        (line1, line2, int(comp["device_id"])),
    )

    notif = _create_notification(
        conn,
        broadcaster,
        patient_id=patient_id,
        recipient_user_id=patient_id,
        recipient_role="patient",
        category="dose_reminder",
        alert_type="DOSE_REMINDER",
        compartment_id=compartment_id,
        compartment_number=comp_num,
        medicine_name=med_name,
        estimated_remaining=remaining,
        title=f"Time to Take {med_name} (Compartment #{comp_num})",
        message=f"Please take {dose_qty} tablet(s) of {med_name} from Compartment #{comp_num} ({time_display}){label_suffix}. Remaining stock: {remaining}.",
        created_at=ts,
    )

    if broadcaster is not None:
        refreshed = conn.execute("SELECT * FROM compartments WHERE id = ?", (compartment_id,)).fetchone()
        broadcaster.publish(patient_id, "stock_updated", compute_stock_metrics(refreshed))

    return {"reminder_notification": notif, "lcd_line1": line1, "lcd_line2": line2, "buzzer_active": True}


def check_and_dispatch_due_reminders(
    conn: sqlite3.Connection,
    *,
    local_dt: Optional[datetime] = None,
    broadcaster: Optional[EventBroadcaster] = None,
) -> List[Dict[str, Any]]:
    """Check active schedules against local HH:MM and fire once-per-day patient dose reminders."""
    now_local = local_dt or datetime.now()
    hhmm = now_local.strftime("%H:%M")
    today_str = now_local.strftime("%Y-%m-%d")

    due_rows = conn.execute(
        """SELECT s.*
           FROM medicine_schedules s
           LEFT JOIN reminder_dispatch_log r
             ON r.schedule_id = s.id AND r.dispatch_date = ?
           WHERE s.active = 1 AND s.scheduled_time = ? AND r.id IS NULL""",
        (today_str, hhmm),
    ).fetchall()

    dispatched: List[Dict[str, Any]] = []
    now_iso = utc_now_iso()
    for sched in due_rows:
        conn.execute(
            "INSERT INTO reminder_dispatch_log (schedule_id, dispatch_date, created_at) VALUES (?, ?, ?)",
            (int(sched["id"]), today_str, now_iso),
        )
        res = trigger_patient_dose_reminder(
            conn,
            int(sched["patient_id"]),
            int(sched["compartment_id"]),
            schedule_id=int(sched["id"]),
            scheduled_time=sched["scheduled_time"],
            label=sched["label"] or "",
            broadcaster=broadcaster,
        )
        dispatched.append(res)
    return dispatched


def build_device_lcd_summary(conn: sqlite3.Connection, device_id: int) -> Tuple[str, str]:
    """Generate 2x16-style summary strings for the physical ESP32 LCD/OLED display."""
    comps = conn.execute(
        "SELECT * FROM compartments WHERE device_id = ? ORDER BY compartment_number ASC",
        (device_id,),
    ).fetchall()
    if not comps:
        return "MediCare Box", "No Meds Assigned"

    reminding = [c for c in comps if c["led_state"] == "reminder"]
    if reminding:
        first = reminding[0]
        line1 = f"TAKE C{first['compartment_number']}: {first['medicine_name'][:10]}"
        line2 = f"Take {first['tablets_per_dose']} tablet(s)"
        return line1[:20], line2[:20]

    urgent = [c for c in comps if int(c["estimated_tablets"]) <= int(c["min_threshold"])]
    if urgent:
        first = urgent[0]
        if int(first["estimated_tablets"]) == 0:
            line1 = f"EMPTY C{first['compartment_number']}: {first['medicine_name'][:8]}"
            line2 = "REFILL NEEDED!"
        else:
            line1 = f"LOW C{first['compartment_number']}: {first['medicine_name'][:10]}"
            line2 = f"Left: {first['estimated_tablets']} tabs"
        return line1[:20], line2[:20]

    first = comps[0]
    line1 = f"C{first['compartment_number']} {first['medicine_name'][:10]}:{first['estimated_tablets']}"
    line2 = f"{len(comps)} Slots OK"
    return line1[:20], line2[:20]
