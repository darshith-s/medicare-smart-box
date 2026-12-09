"""HTTP REST + Server-Sent Events server for MediCare & Smart Medicine Box."""

import json
import mimetypes
import os
import queue
import re
import sqlite3
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from backend.auth import create_token, hash_password, verify_password, verify_token
from backend.config import DEFAULT_DB_PATH, DEFAULT_HOST, DEFAULT_PORT, FRONTEND_DIR
from backend.db import init_db, utc_now_iso
from backend.stock_engine import (
    EventBroadcaster,
    apply_stock_change,
    build_device_lcd_summary,
    check_and_dispatch_due_reminders,
    compute_stock_metrics,
    evaluate_stock_alerts,
    process_sensor_reading,
    record_missed_medicine_alert,
    refill_compartment,
    trigger_patient_dose_reminder,
)
from backend.telegram_notifier import (
    get_effective_telegram_config,
    mask_bot_token,
    send_telegram_message,
)


class MediCareAppContext:
    """Shared application state holding DB connection, lock, SSE broadcaster, and reminder scheduler."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH, seed: bool = True, start_scheduler: bool = True) -> None:
        self.db_path = db_path
        self.conn: sqlite3.Connection = init_db(db_path, seed=seed)
        self.lock = threading.RLock()
        self.broadcaster = EventBroadcaster()
        self._stop_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        if start_scheduler:
            self._scheduler_thread = threading.Thread(target=self._run_scheduler, daemon=True)
            self._scheduler_thread.start()

    def _run_scheduler(self) -> None:
        while not self._stop_event.wait(5.0):
            try:
                with self.lock:
                    dispatched = check_and_dispatch_due_reminders(self.conn, broadcaster=self.broadcaster)
                    if dispatched:
                        self.conn.commit()
            except Exception:
                pass

    def close(self) -> None:
        self._stop_event.set()
        if self._scheduler_thread is not None:
            self._scheduler_thread.join(timeout=1.5)
        with self.lock:
            self.conn.close()


def _resolve_patient_id(user: sqlite3.Row) -> int:
    if user["role"] == "guardian" and user["linked_patient_id"] is not None:
        return int(user["linked_patient_id"])
    return int(user["id"])


class MediCareRequestHandler(BaseHTTPRequestHandler):
    """Thread-safe HTTP handler serving REST API, SSE stream, and PWA static assets."""

    protocol_version = "HTTP/1.1"

    @property
    def ctx(self) -> MediCareAppContext:
        return self.server.app_ctx  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("MEDICARE_VERBOSE") == "1":
            super().log_message(format, *args)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Device-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _authenticate_user(self, token_override: Optional[str] = None) -> Optional[sqlite3.Row]:
        token = token_override
        if not token:
            auth_header = self.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header[7:].strip()
        if not token:
            return None
        payload = verify_token(token)
        if not payload:
            return None
        user_id = int(payload["sub"])
        with self.ctx.lock:
            return self.ctx.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def _authenticate_device(self, body: Optional[Dict[str, Any]] = None) -> Optional[sqlite3.Row]:
        device_key = self.headers.get("X-Device-Key", "").strip()
        device_uid = (body or {}).get("device_uid")
        with self.ctx.lock:
            if device_key:
                dev = self.ctx.conn.execute("SELECT * FROM devices WHERE api_key = ?", (device_key,)).fetchone()
                if dev is not None:
                    return dev
            if device_uid:
                user = self._authenticate_user()
                if user is not None:
                    patient_id = _resolve_patient_id(user)
                    return self.ctx.conn.execute(
                        "SELECT * FROM devices WHERE device_uid = ? AND patient_id = ?",
                        (device_uid, patient_id),
                    ).fetchone()
        return None

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Device-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json(200, {"status": "ok", "service": "MediCare Smart Medicine Box"})
            return

        if path == "/api/events/stream":
            self._handle_sse(qs)
            return

        if path.startswith("/api/"):
            self._handle_api_get(path, qs)
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        self._handle_api_write("POST", parsed.path)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        self._handle_api_write("PATCH", parsed.path)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        self._handle_api_write("PUT", parsed.path)

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        safe_path = os.path.normpath(os.path.join(FRONTEND_DIR, rel))
        if not safe_path.startswith(os.path.normpath(FRONTEND_DIR)) or not os.path.isfile(safe_path):
            safe_path = os.path.join(FRONTEND_DIR, "index.html")
        if not os.path.isfile(safe_path):
            self._send_json(404, {"error": "Frontend asset not found"})
            return
        mime, _ = mimetypes.guess_type(safe_path)
        if safe_path.endswith(".js"):
            mime = "application/javascript; charset=utf-8"
        elif safe_path.endswith(".css"):
            mime = "text/css; charset=utf-8"
        elif safe_path.endswith(".json"):
            mime = "application/json; charset=utf-8"
        with open(safe_path, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _handle_sse(self, qs: Dict[str, List[str]]) -> None:
        token = (qs.get("token") or [""])[0]
        user = self._authenticate_user(token_override=token)
        if user is None:
            self._send_json(401, {"error": "Unauthorized SSE stream"})
            return

        user_id = int(user["id"])
        q = self.ctx.broadcaster.subscribe(user_id)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        try:
            self.wfile.write(b"event: connected\ndata: {\"ok\":true}\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=15)
                    msg = f"event: {event['type']}\ndata: {json.dumps(event['data'])}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.ctx.broadcaster.unsubscribe(user_id, q)

    def _handle_api_get(self, path: str, qs: Dict[str, List[str]]) -> None:
        user = self._authenticate_user()
        if user is None:
            self._send_json(401, {"error": "Authentication required"})
            return

        patient_id = _resolve_patient_id(user)

        with self.ctx.lock:
            conn = self.ctx.conn

            if path == "/api/auth/me":
                patient = conn.execute("SELECT id, name, email, role, phone, telegram_chat_id FROM users WHERE id = ?", (patient_id,)).fetchone()
                guardians = conn.execute(
                    "SELECT id, name, email, phone, telegram_chat_id FROM users WHERE role = 'guardian' AND linked_patient_id = ?",
                    (patient_id,),
                ).fetchall()
                self._send_json(
                    200,
                    {
                        "user": {
                            "id": user["id"],
                            "name": user["name"],
                            "email": user["email"],
                            "role": user["role"],
                            "phone": user["phone"],
                            "telegram_chat_id": user["telegram_chat_id"],
                            "linked_patient_id": user["linked_patient_id"],
                        },
                        "patient": dict(patient) if patient else None,
                        "guardians": [dict(g) for g in guardians],
                    },
                )
                return

            if path == "/api/telegram/settings":
                cfg = get_effective_telegram_config(conn, patient_id)
                guardians = conn.execute(
                    "SELECT id, name, email, telegram_chat_id FROM users WHERE role = 'guardian' AND linked_patient_id = ? ORDER BY id ASC",
                    (patient_id,),
                ).fetchall()
                logs = conn.execute(
                    "SELECT * FROM telegram_delivery_logs WHERE patient_id = ? ORDER BY id DESC LIMIT 20",
                    (patient_id,),
                ).fetchall()
                primary_chat_id = ""
                if user["role"] == "guardian" and user["telegram_chat_id"]:
                    primary_chat_id = user["telegram_chat_id"]
                elif guardians and guardians[0]["telegram_chat_id"]:
                    primary_chat_id = guardians[0]["telegram_chat_id"]
                elif cfg.get("caretaker_chat_id"):
                    primary_chat_id = cfg["caretaker_chat_id"]
                self._send_json(
                    200,
                    {
                        "enabled": cfg["enabled"],
                        "has_bot_token": bool(cfg["bot_token"]),
                        "bot_token_masked": mask_bot_token(cfg["bot_token"]),
                        "api_base": cfg["api_base"],
                        "telegram_chat_id": primary_chat_id,
                        "guardians": [dict(g) for g in guardians],
                        "delivery_logs": [dict(l) for l in logs],
                    },
                )
                return

            if path == "/api/devices":
                devices = conn.execute("SELECT * FROM devices WHERE patient_id = ?", (patient_id,)).fetchall()
                result = []
                for d in devices:
                    d_dict = dict(d)
                    l1, l2 = build_device_lcd_summary(conn, int(d["id"]))
                    d_dict["lcd_line1"] = l1
                    d_dict["lcd_line2"] = l2
                    result.append(d_dict)
                self._send_json(200, {"devices": result})
                return

            if path == "/api/compartments":
                rows = conn.execute(
                    """SELECT c.*, d.device_uid, d.name AS device_name, d.is_online AS device_online, d.last_seen_at
                       FROM compartments c
                       JOIN devices d ON d.id = c.device_id
                       WHERE c.patient_id = ?
                       ORDER BY c.compartment_number ASC""",
                    (patient_id,),
                ).fetchall()
                enriched = [compute_stock_metrics(r) for r in rows]
                needs_refill = [c for c in enriched if c["needs_refill"]]
                self._send_json(
                    200,
                    {
                        "compartments": enriched,
                        "summary": {
                            "total_compartments": len(enriched),
                            "low_stock_count": sum(1 for c in enriched if c["is_low_stock"]),
                            "out_of_stock_count": sum(1 for c in enriched if c["is_out_of_stock"]),
                            "needs_refill_count": len(needs_refill),
                        },
                    },
                )
                return

            if path == "/api/refills":
                comp_filter = (qs.get("compartment_id") or [None])[0]
                if comp_filter:
                    rows = conn.execute(
                        """SELECT r.*, c.medicine_name, c.compartment_number, u.name AS refilled_by_name
                           FROM refill_history r
                           JOIN compartments c ON c.id = r.compartment_id
                           LEFT JOIN users u ON u.id = r.refilled_by_user_id
                           WHERE r.patient_id = ? AND r.compartment_id = ?
                           ORDER BY r.refill_date DESC, r.id DESC""",
                        (patient_id, int(comp_filter)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT r.*, c.medicine_name, c.compartment_number, u.name AS refilled_by_name
                           FROM refill_history r
                           JOIN compartments c ON c.id = r.compartment_id
                           LEFT JOIN users u ON u.id = r.refilled_by_user_id
                           WHERE r.patient_id = ?
                           ORDER BY r.refill_date DESC, r.id DESC""",
                        (patient_id,),
                    ).fetchall()
                self._send_json(200, {"refills": [dict(r) for r in rows]})
                return

            if path == "/api/stock-events":
                rows = conn.execute(
                    """SELECT e.*, c.medicine_name, c.compartment_number
                       FROM stock_events e
                       JOIN compartments c ON c.id = e.compartment_id
                       WHERE e.patient_id = ?
                       ORDER BY e.id DESC LIMIT 60""",
                    (patient_id,),
                ).fetchall()
                self._send_json(200, {"events": [dict(r) for r in rows]})
                return

            if path == "/api/schedules":
                schedules = conn.execute(
                    """SELECT s.*, c.medicine_name, c.compartment_number, c.dosage_label,
                              c.tablets_per_dose, c.estimated_tablets, c.min_threshold
                       FROM medicine_schedules s
                       JOIN compartments c ON c.id = s.compartment_id
                       WHERE s.patient_id = ? AND s.active = 1
                       ORDER BY s.scheduled_time ASC""",
                    (patient_id,),
                ).fetchall()
                dose_logs = conn.execute(
                    """SELECT d.*, c.medicine_name, c.compartment_number
                       FROM dose_logs d
                       JOIN compartments c ON c.id = d.compartment_id
                       WHERE d.patient_id = ?
                       ORDER BY d.id DESC LIMIT 25""",
                    (patient_id,),
                ).fetchall()
                self._send_json(
                    200,
                    {
                        "schedules": [dict(s) for s in schedules],
                        "dose_logs": [dict(d) for d in dose_logs],
                    },
                )
                return

            if path == "/api/notifications":
                category = (qs.get("category") or [None])[0]
                ack_filter = (qs.get("acknowledged") or [None])[0]
                clauses = ["recipient_user_id = ?"]
                params: List[Any] = [int(user["id"])]
                if category in ("stock_alert", "missed_medicine", "dose_reminder"):
                    clauses.append("category = ?")
                    params.append(category)
                if ack_filter in ("0", "1"):
                    clauses.append("acknowledged = ?")
                    params.append(int(ack_filter))
                sql = f"SELECT * FROM notifications WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT 100"
                rows = conn.execute(sql, tuple(params)).fetchall()

                counts = conn.execute(
                    """SELECT category, COUNT(*) AS unread_count
                       FROM notifications
                       WHERE recipient_user_id = ? AND acknowledged = 0
                       GROUP BY category""",
                    (int(user["id"]),),
                ).fetchall()
                unread_by_category = {"stock_alert": 0, "missed_medicine": 0, "dose_reminder": 0}
                for c in counts:
                    unread_by_category[c["category"]] = int(c["unread_count"])

                self._send_json(
                    200,
                    {
                        "notifications": [dict(r) for r in rows],
                        "unread_counts": unread_by_category,
                    },
                )
                return

        self._send_json(404, {"error": f"Unknown endpoint {path}"})

    def _handle_api_write(self, method: str, path: str) -> None:
        try:
            body = self._read_json()
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        if method == "POST" and path == "/api/auth/register":
            self._handle_register(body)
            return
        if method == "POST" and path == "/api/auth/login":
            self._handle_login(body)
            return

        if method == "POST" and path == "/api/iot/telemetry":
            self._handle_iot_telemetry(body)
            return
        if method == "POST" and path == "/api/iot/heartbeat":
            self._handle_iot_heartbeat(body)
            return

        user = self._authenticate_user()
        if user is None:
            self._send_json(401, {"error": "Authentication required"})
            return

        patient_id = _resolve_patient_id(user)

        try:
            with self.ctx.lock:
                conn = self.ctx.conn

                if method == "POST" and path == "/api/push/subscribe":
                    endpoint = str(body.get("endpoint") or "pwa://local-browser")
                    keys_json = json.dumps(body.get("keys") or {})
                    label = str(body.get("device_label") or "MediCare Mobile PWA")
                    conn.execute(
                        """INSERT INTO push_subscriptions (user_id, endpoint, keys_json, device_label, created_at)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(user_id, endpoint) DO UPDATE SET keys_json = excluded.keys_json""",
                        (int(user["id"]), endpoint, keys_json, label, utc_now_iso()),
                    )
                    conn.commit()
                    self._send_json(200, {"subscribed": True})
                    return

                if method == "POST" and path == "/api/compartments":
                    if user["role"] != "patient":
                        self._send_json(403, {"error": "Only patients can configure compartments"})
                        return
                    dev = conn.execute("SELECT * FROM devices WHERE patient_id = ? LIMIT 1", (patient_id,)).fetchone()
                    if dev is None:
                        self._send_json(400, {"error": "No MediCare box registered for patient"})
                        return
                    comp_num = int(body["compartment_number"])
                    med_name = str(body["medicine_name"]).strip()
                    if not med_name:
                        raise ValueError("medicine_name is required")
                    qty = max(0, int(body.get("estimated_tablets", 0)))
                    unit_w = float(body.get("single_tablet_weight_g", 0.5))
                    threshold = max(0, int(body.get("min_threshold", 5)))
                    per_dose = max(1, int(body.get("tablets_per_dose", 1)))
                    per_day = max(0, int(body.get("doses_per_day", 1)))
                    cap = max(1, int(body.get("max_capacity", 60)))
                    dosage = str(body.get("dosage_label") or f"{per_dose} tablet")
                    now = utc_now_iso()
                    cur = conn.execute(
                        """INSERT INTO compartments
                           (device_id, patient_id, compartment_number, medicine_name, dosage_label,
                            tablets_per_dose, doses_per_day, single_tablet_weight_g, tare_offset_g,
                            last_measured_weight_g, estimated_tablets, min_threshold, max_capacity,
                            led_state, low_stock_alert_active, empty_alert_active, last_refill_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, 'off', 0, 0, ?, ?)""",
                        (
                            int(dev["id"]), patient_id, comp_num, med_name, dosage,
                            per_dose, per_day, unit_w, round(qty * unit_w, 3), qty, threshold, cap, now, now,
                        ),
                    )
                    comp_id = cur.lastrowid
                    evaluate_stock_alerts(conn, comp_id, broadcaster=self.ctx.broadcaster, now_iso=now)
                    conn.commit()
                    row = conn.execute("SELECT * FROM compartments WHERE id = ?", (comp_id,)).fetchone()
                    self._send_json(201, {"compartment": compute_stock_metrics(row)})
                    return

                m = re.fullmatch(r"/api/compartments/(\d+)", path)
                if method == "PATCH" and m:
                    if user["role"] != "patient":
                        self._send_json(403, {"error": "Only patients can edit compartment settings"})
                        return
                    comp_id = int(m.group(1))
                    comp = conn.execute(
                        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
                        (comp_id, patient_id),
                    ).fetchone()
                    if comp is None:
                        self._send_json(404, {"error": "Compartment not found"})
                        return
                    allowed = {
                        "medicine_name": str,
                        "compartment_number": int,
                        "dosage_label": str,
                        "tablets_per_dose": int,
                        "doses_per_day": int,
                        "single_tablet_weight_g": float,
                        "min_threshold": int,
                        "max_capacity": int,
                        "led_state": str,
                    }
                    updates = []
                    vals: List[Any] = []
                    for field, caster in allowed.items():
                        if field in body and body[field] is not None:
                            updates.append(f"{field} = ?")
                            vals.append(caster(body[field]))
                    if updates:
                        updates.append("updated_at = ?")
                        vals.append(utc_now_iso())
                        vals.append(comp_id)
                        conn.execute(f"UPDATE compartments SET {', '.join(updates)} WHERE id = ?", tuple(vals))
                    alerts = evaluate_stock_alerts(conn, comp_id, broadcaster=self.ctx.broadcaster)
                    conn.commit()
                    row = conn.execute("SELECT * FROM compartments WHERE id = ?", (comp_id,)).fetchone()
                    self._send_json(200, {"compartment": compute_stock_metrics(row), "alerts_triggered": alerts})
                    return

                m = re.fullmatch(r"/api/compartments/(\d+)/correct", path)
                if method == "POST" and m:
                    comp_id = int(m.group(1))
                    comp = conn.execute(
                        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
                        (comp_id, patient_id),
                    ).fetchone()
                    if comp is None:
                        self._send_json(404, {"error": "Compartment not found"})
                        return
                    new_qty = max(0, int(body["estimated_tablets"]))
                    res = apply_stock_change(
                        conn,
                        comp_id,
                        new_qty,
                        event_type="manual_correction",
                        source=f"user:{user['role']}",
                        raw_weight_g=float(comp["last_measured_weight_g"]) if body.get("sync_tare_to_qty") else None,
                        note=str(body.get("note") or f"Manual correction by {user['name']}"),
                        broadcaster=self.ctx.broadcaster,
                        sync_tare_to_qty=bool(body.get("sync_tare_to_qty", False)),
                    )
                    conn.commit()
                    self._send_json(200, res)
                    return

                m = re.fullmatch(r"/api/compartments/(\d+)/refill", path)
                if method == "POST" and m:
                    comp_id = int(m.group(1))
                    comp = conn.execute(
                        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
                        (comp_id, patient_id),
                    ).fetchone()
                    if comp is None:
                        self._send_json(404, {"error": "Compartment not found"})
                        return
                    qty_added = int(body["quantity_added"])
                    res = refill_compartment(
                        conn,
                        comp_id,
                        qty_added,
                        int(user["id"]),
                        notes=str(body.get("notes") or ""),
                        refill_date=body.get("refill_date"),
                        broadcaster=self.ctx.broadcaster,
                    )
                    conn.commit()
                    self._send_json(200, res)
                    return

                if method == "POST" and path == "/api/schedules":
                    if user["role"] != "patient":
                        self._send_json(403, {"error": "Only patients can add schedules"})
                        return
                    comp_id = int(body["compartment_id"])
                    sched_time = str(body["scheduled_time"]).strip()
                    label = str(body.get("label") or "Daily Dose")
                    cur = conn.execute(
                        "INSERT INTO medicine_schedules (patient_id, compartment_id, scheduled_time, label, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                        (patient_id, comp_id, sched_time, label, utc_now_iso()),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM medicine_schedules WHERE id = ?", (cur.lastrowid,)).fetchone()
                    self._send_json(201, {"schedule": dict(row)})
                    return

                if method == "POST" and path == "/api/doses/take":
                    comp_id = int(body["compartment_id"])
                    comp = conn.execute(
                        "SELECT * FROM compartments WHERE id = ? AND patient_id = ?",
                        (comp_id, patient_id),
                    ).fetchone()
                    if comp is None:
                        self._send_json(404, {"error": "Compartment not found"})
                        return
                    take_qty = int(body.get("tablets_taken") or comp["tablets_per_dose"])
                    new_qty = max(0, int(comp["estimated_tablets"]) - take_qty)
                    now = utc_now_iso()
                    conn.execute(
                        """INSERT INTO dose_logs
                           (patient_id, compartment_id, schedule_id, scheduled_for, status, source, tablets_delta, confirmed_at, created_at)
                           VALUES (?, ?, ?, ?, 'taken', 'app', ?, ?, ?)""",
                        (patient_id, comp_id, body.get("schedule_id"), now, -take_qty, now, now),
                    )
                    res = apply_stock_change(
                        conn,
                        comp_id,
                        new_qty,
                        event_type="dose_taken",
                        source="app",
                        note=f"Confirmed dose (-{take_qty} tablets)",
                        recorded_at=now,
                        broadcaster=self.ctx.broadcaster,
                    )
                    conn.commit()
                    self._send_json(200, res)
                    return

                if method in ("POST", "PUT") and path == "/api/telegram/settings":
                    now = utc_now_iso()
                    existing_cfg = conn.execute(
                        "SELECT * FROM telegram_settings WHERE patient_id = ?",
                        (patient_id,),
                    ).fetchone()
                    incoming_token = str(body.get("bot_token") or "").strip()
                    if "..." in incoming_token and existing_cfg:
                        incoming_token = existing_cfg["bot_token"]
                    elif not incoming_token and existing_cfg and "bot_token" not in body:
                        incoming_token = existing_cfg["bot_token"]

                    enabled = 1 if body.get("enabled", True) else 0
                    api_base = str(body.get("api_base") or (existing_cfg["api_base"] if existing_cfg else "https://api.telegram.org")).strip()
                    caretaker_chat = str(
                        body.get("telegram_chat_id")
                        if "telegram_chat_id" in body
                        else (existing_cfg["caretaker_chat_id"] if existing_cfg else "")
                    ).strip()

                    conn.execute(
                        """INSERT INTO telegram_settings (patient_id, bot_token, caretaker_chat_id, enabled, api_base, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?)
                           ON CONFLICT(patient_id) DO UPDATE SET
                             bot_token = excluded.bot_token,
                             caretaker_chat_id = excluded.caretaker_chat_id,
                             enabled = excluded.enabled,
                             api_base = excluded.api_base,
                             updated_at = excluded.updated_at""",
                        (patient_id, incoming_token, caretaker_chat, enabled, api_base, now),
                    )

                    if "telegram_chat_id" in body:
                        if user["role"] == "guardian":
                            conn.execute("UPDATE users SET telegram_chat_id = ? WHERE id = ?", (caretaker_chat, int(user["id"])))
                        else:
                            conn.execute(
                                "UPDATE users SET telegram_chat_id = ? WHERE role = 'guardian' AND linked_patient_id = ?",
                                (caretaker_chat, patient_id),
                            )
                    conn.commit()
                    cfg = get_effective_telegram_config(conn, patient_id)
                    self._send_json(
                        200,
                        {
                            "saved": True,
                            "enabled": cfg["enabled"],
                            "has_bot_token": bool(cfg["bot_token"]),
                            "bot_token_masked": mask_bot_token(cfg["bot_token"]),
                            "api_base": cfg["api_base"],
                        },
                    )
                    return

                if method == "POST" and path == "/api/telegram/test":
                    cfg = get_effective_telegram_config(conn, patient_id)
                    target_chat = str(body.get("telegram_chat_id") or "").strip()
                    if not target_chat:
                        g_row = conn.execute(
                            "SELECT telegram_chat_id FROM users WHERE role = 'guardian' AND linked_patient_id = ? AND telegram_chat_id != '' LIMIT 1",
                            (patient_id,),
                        ).fetchone()
                        target_chat = (g_row["telegram_chat_id"] if g_row else "") or cfg.get("caretaker_chat_id", "")
                    text = str(body.get("message") or "MediCare Test Alert: Your Telegram caretaker bot is connected and ready!")
                    ok, detail = send_telegram_message(
                        cfg["bot_token"],
                        target_chat,
                        text,
                        api_base=cfg["api_base"],
                    )
                    conn.execute(
                        """INSERT INTO telegram_delivery_logs
                           (patient_id, notification_id, chat_id, message_text, status, response_detail, created_at)
                           VALUES (?, NULL, ?, ?, ?, ?, ?)""",
                        (patient_id, target_chat or "-", text, "sent" if ok else "failed", detail, utc_now_iso()),
                    )
                    conn.commit()
                    self._send_json(200 if ok else 400, {"ok": ok, "detail": detail, "chat_id": target_chat})
                    return

                if method == "POST" and path == "/api/reminders/trigger":
                    comp_id = int(body["compartment_id"])
                    res = trigger_patient_dose_reminder(
                        conn,
                        patient_id,
                        comp_id,
                        schedule_id=body.get("schedule_id"),
                        scheduled_time=str(body.get("scheduled_time") or ""),
                        label=str(body.get("label") or ""),
                        broadcaster=self.ctx.broadcaster,
                    )
                    conn.commit()
                    self._send_json(201, res)
                    return

                if method == "POST" and path == "/api/reminders/check-due":
                    sim_time = body.get("simulated_local_datetime")
                    local_dt = datetime.fromisoformat(sim_time) if sim_time else None
                    dispatched = check_and_dispatch_due_reminders(
                        conn,
                        local_dt=local_dt,
                        broadcaster=self.ctx.broadcaster,
                    )
                    conn.commit()
                    self._send_json(200, {"dispatched_count": len(dispatched), "reminders": dispatched})
                    return

                if method == "POST" and path == "/api/doses/missed":
                    comp_id = int(body["compartment_id"])
                    sched_time = str(body.get("scheduled_time") or "")
                    res = record_missed_medicine_alert(
                        conn,
                        patient_id,
                        comp_id,
                        scheduled_time=sched_time,
                        broadcaster=self.ctx.broadcaster,
                    )
                    conn.commit()
                    self._send_json(201, res)
                    return

                m = re.fullmatch(r"/api/notifications/(\d+)/acknowledge", path)
                if method == "POST" and m:
                    notif_id = int(m.group(1))
                    notif = conn.execute(
                        "SELECT * FROM notifications WHERE id = ? AND recipient_user_id = ?",
                        (notif_id, int(user["id"])),
                    ).fetchone()
                    if notif is None:
                        self._send_json(404, {"error": "Notification not found"})
                        return
                    now = utc_now_iso()
                    conn.execute(
                        "UPDATE notifications SET acknowledged = 1, acknowledged_by_user_id = ?, acknowledged_at = ? WHERE id = ?",
                        (int(user["id"]), now, notif_id),
                    )
                    conn.commit()
                    updated = conn.execute("SELECT * FROM notifications WHERE id = ?", (notif_id,)).fetchone()
                    self._send_json(200, {"notification": dict(updated)})
                    return

                if method == "POST" and path == "/api/notifications/acknowledge-all":
                    cat = body.get("category")
                    now = utc_now_iso()
                    if cat in ("stock_alert", "missed_medicine", "dose_reminder"):
                        conn.execute(
                            """UPDATE notifications
                               SET acknowledged = 1, acknowledged_by_user_id = ?, acknowledged_at = ?
                               WHERE recipient_user_id = ? AND category = ? AND acknowledged = 0""",
                            (int(user["id"]), now, int(user["id"]), cat),
                        )
                    else:
                        conn.execute(
                            """UPDATE notifications
                               SET acknowledged = 1, acknowledged_by_user_id = ?, acknowledged_at = ?
                               WHERE recipient_user_id = ? AND acknowledged = 0""",
                            (int(user["id"]), now, int(user["id"])),
                        )
                    conn.commit()
                    self._send_json(200, {"acknowledged_all": True})
                    return

                if method == "POST" and path == "/api/iot/command":
                    dev = conn.execute("SELECT * FROM devices WHERE patient_id = ? LIMIT 1", (patient_id,)).fetchone()
                    if dev is None:
                        self._send_json(404, {"error": "No box registered"})
                        return
                    cmd = str(body.get("command") or "")
                    comp_num = body.get("compartment_number")
                    now = utc_now_iso()

                    if cmd == "locate_led" and comp_num is not None:
                        conn.execute(
                            "UPDATE compartments SET led_state = 'locate', updated_at = ? WHERE device_id = ? AND compartment_number = ?",
                            (now, int(dev["id"]), int(comp_num)),
                        )
                    elif cmd == "clear_led" and comp_num is not None:
                        comp = conn.execute(
                            "SELECT * FROM compartments WHERE device_id = ? AND compartment_number = ?",
                            (int(dev["id"]), int(comp_num)),
                        ).fetchone()
                        if comp:
                            next_led = "empty" if int(comp["estimated_tablets"]) == 0 else ("low_stock" if int(comp["estimated_tablets"]) <= int(comp["min_threshold"]) else "off")
                            conn.execute("UPDATE compartments SET led_state = ?, updated_at = ? WHERE id = ?", (next_led, now, int(comp["id"])))
                    elif cmd == "buzz_reminder":
                        conn.execute("UPDATE devices SET buzzer_active = 1 WHERE id = ?", (int(dev["id"]),))
                    elif cmd == "stop_buzzer":
                        conn.execute("UPDATE devices SET buzzer_active = 0 WHERE id = ?", (int(dev["id"]),))
                    elif cmd == "set_online":
                        online = 1 if body.get("is_online", True) else 0
                        conn.execute("UPDATE devices SET is_online = ?, last_seen_at = ? WHERE id = ?", (online, now, int(dev["id"])))

                    l1, l2 = build_device_lcd_summary(conn, int(dev["id"]))
                    conn.execute(
                        "UPDATE devices SET pending_command_json = ?, lcd_line1 = ?, lcd_line2 = ? WHERE id = ?",
                        (json.dumps(body), l1, l2, int(dev["id"])),
                    )
                    conn.commit()
                    updated_dev = conn.execute("SELECT * FROM devices WHERE id = ?", (int(dev["id"]),)).fetchone()
                    self._send_json(200, {"device": dict(updated_dev), "command": body})
                    return

        except (ValueError, KeyError, sqlite3.IntegrityError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(404, {"error": f"Unknown endpoint {path}"})

    def _handle_register(self, body: Dict[str, Any]) -> None:
        name = str(body.get("name") or "").strip()
        email = str(body.get("email") or "").strip().lower()
        password = str(body.get("password") or "")
        role = str(body.get("role") or "patient").strip().lower()
        phone = str(body.get("phone") or "").strip()
        telegram_chat_id = str(body.get("telegram_chat_id") or "").strip()
        patient_email = str(body.get("patient_email") or "").strip().lower()

        if not name or not email or not password or role not in ("patient", "guardian"):
            self._send_json(400, {"error": "name, email, password, and valid role (patient|guardian) are required"})
            return

        with self.ctx.lock:
            conn = self.ctx.conn
            linked_patient_id = None
            if role == "guardian":
                if patient_email:
                    pat = conn.execute("SELECT id FROM users WHERE email = ? AND role = 'patient'", (patient_email,)).fetchone()
                    if pat is None:
                        self._send_json(400, {"error": f"No patient found with email {patient_email}"})
                        return
                    linked_patient_id = int(pat["id"])
                elif body.get("linked_patient_id"):
                    linked_patient_id = int(body["linked_patient_id"])
                else:
                    pat = conn.execute("SELECT id FROM users WHERE role = 'patient' ORDER BY id ASC LIMIT 1").fetchone()
                    if pat:
                        linked_patient_id = int(pat["id"])

            try:
                now = utc_now_iso()
                cur = conn.execute(
                    "INSERT INTO users (name, email, password_hash, role, phone, telegram_chat_id, linked_patient_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, email, hash_password(password), role, phone, telegram_chat_id, linked_patient_id, now),
                )
                user_id = cur.lastrowid
                if role == "patient":
                    conn.execute(
                        """INSERT INTO devices
                           (device_uid, patient_id, name, api_key, wifi_ssid, firmware_version, is_online, last_seen_at, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                        (f"MEDBOX-ESP32-{user_id:03d}", user_id, f"{name}'s MediCare Box", f"medbox-key-{user_id}", "Home-WiFi", "1.2.0-esp32", now, now),
                    )
                conn.commit()
            except sqlite3.IntegrityError:
                self._send_json(409, {"error": "An account with this email already exists"})
                return

        token = create_token(user_id, role, email)
        self._send_json(
            201,
            {
                "token": token,
                "user": {"id": user_id, "name": name, "email": email, "role": role, "phone": phone, "linked_patient_id": linked_patient_id},
            },
        )

    def _handle_login(self, body: Dict[str, Any]) -> None:
        email = str(body.get("email") or "").strip().lower()
        password = str(body.get("password") or "")
        with self.ctx.lock:
            user = self.ctx.conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None or not verify_password(password, user["password_hash"]):
            self._send_json(401, {"error": "Invalid email or password"})
            return
        token = create_token(int(user["id"]), user["role"], user["email"])
        self._send_json(
            200,
            {
                "token": token,
                "user": {
                    "id": user["id"],
                    "name": user["name"],
                    "email": user["email"],
                    "role": user["role"],
                    "phone": user["phone"],
                    "linked_patient_id": user["linked_patient_id"],
                },
            },
        )

    def _handle_iot_telemetry(self, body: Dict[str, Any]) -> None:
        dev = self._authenticate_device(body)
        if dev is None:
            self._send_json(401, {"error": "Invalid device credentials"})
            return

        readings = body.get("readings")
        if readings is None:
            readings = [body]
        if not isinstance(readings, list) or not readings:
            self._send_json(400, {"error": "readings array or telemetry object is required"})
            return

        is_offline_replay = bool(body.get("offline_replay", len(readings) > 1))
        now = utc_now_iso()
        results = []

        try:
            with self.ctx.lock:
                conn = self.ctx.conn
                for item in readings:
                    res = process_sensor_reading(
                        conn,
                        int(dev["id"]),
                        int(item["compartment_number"]),
                        raw_weight_g=item.get("raw_weight_g"),
                        estimated_tablets=item.get("estimated_tablets"),
                        lid_closed=bool(item.get("lid_closed", True)),
                        idempotency_key=item.get("idempotency_key"),
                        recorded_at=item.get("recorded_at"),
                        is_offline_replay=bool(item.get("offline_replay", is_offline_replay)),
                        broadcaster=self.ctx.broadcaster,
                    )
                    results.append(res)

                l1, l2 = build_device_lcd_summary(conn, int(dev["id"]))
                conn.execute(
                    """UPDATE devices
                       SET is_online = 1, last_seen_at = ?, wifi_ssid = COALESCE(?, wifi_ssid),
                           lcd_line1 = ?, lcd_line2 = ?
                       WHERE id = ?""",
                    (now, body.get("wifi_ssid"), l1, l2, int(dev["id"])),
                )
                comps = conn.execute(
                    "SELECT compartment_number, led_state, estimated_tablets, min_threshold FROM compartments WHERE device_id = ? ORDER BY compartment_number",
                    (int(dev["id"]),),
                ).fetchall()
                conn.commit()
        except (ValueError, KeyError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(
            200,
            {
                "synced_count": len(results),
                "results": results,
                "device_state": {
                    "lcd_line1": l1,
                    "lcd_line2": l2,
                    "buzzer_active": bool(dev["buzzer_active"]),
                    "leds": {str(c["compartment_number"]): c["led_state"] for c in comps},
                },
            },
        )

    def _handle_iot_heartbeat(self, body: Dict[str, Any]) -> None:
        dev = self._authenticate_device(body)
        if dev is None:
            self._send_json(401, {"error": "Invalid device credentials"})
            return
        now = utc_now_iso()
        with self.ctx.lock:
            conn = self.ctx.conn
            l1, l2 = build_device_lcd_summary(conn, int(dev["id"]))
            conn.execute(
                "UPDATE devices SET is_online = 1, last_seen_at = ?, lcd_line1 = ?, lcd_line2 = ? WHERE id = ?",
                (now, l1, l2, int(dev["id"])),
            )
            comps = conn.execute(
                "SELECT compartment_number, medicine_name, estimated_tablets, min_threshold, led_state FROM compartments WHERE device_id = ? ORDER BY compartment_number",
                (int(dev["id"]),),
            ).fetchall()
            pending = json.loads(dev["pending_command_json"] or "{}")
            conn.execute("UPDATE devices SET pending_command_json = '{}' WHERE id = ?", (int(dev["id"]),))
            conn.commit()

        self._send_json(
            200,
            {
                "ok": True,
                "lcd_line1": l1,
                "lcd_line2": l2,
                "buzzer_active": bool(dev["buzzer_active"]),
                "pending_command": pending,
                "compartments": [dict(c) for c in comps],
            },
        )


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses noisy client-abort tracebacks on Windows."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = __import__("sys").exc_info()
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: str = DEFAULT_DB_PATH,
    seed: bool = True,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to the MediCare context."""
    server = QuietThreadingHTTPServer((host, port), MediCareRequestHandler)
    server.daemon_threads = True
    server.app_ctx = MediCareAppContext(db_path=db_path, seed=seed)  # type: ignore[attr-defined]
    return server


def main() -> None:
    server = create_server()
    host, port = server.server_address
    print(f"MediCare Smart Medicine Box server running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down MediCare server...")
    finally:
        server.app_ctx.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()
