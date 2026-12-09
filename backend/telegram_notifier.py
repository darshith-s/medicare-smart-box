"""Telegram Bot API dispatcher for MediCare caretaker/guardian notifications."""

import json
import os
import sqlite3
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from backend.db import utc_now_iso


def mask_bot_token(token: str) -> str:
    """Return a masked representation of a Telegram bot token for UI display."""
    clean = (token or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "*" * len(clean)
    return f"{clean[:6]}...{clean[-4:]}"


def format_guardian_telegram_message(
    *,
    alert_type: str,
    title: str,
    message: str,
    medicine_name: str,
    compartment_number: Optional[int],
    estimated_remaining: Optional[int],
) -> str:
    """Build a clear plain-text Telegram message for the caretaker."""
    header_map = {
        "LOW_STOCK": "LOW STOCK ALERT",
        "OUT_OF_STOCK": "EMPTY COMPARTMENT ALERT",
        "MISSED_DOSE": "MISSED MEDICINE ALERT",
    }
    badge = header_map.get(alert_type, "MEDICARE ALERT")
    lines = [
        f"MediCare Caretaker Notification — {badge}",
        f"{title}",
        "",
        f"Medicine: {medicine_name}",
    ]
    if compartment_number is not None:
        lines.append(f"Compartment: #{compartment_number}")
    if estimated_remaining is not None:
        lines.append(f"Estimated Remaining: {estimated_remaining} tablets")
    lines.extend(["", message])
    return "\n".join(lines)


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    api_base: str = "https://api.telegram.org",
    timeout: float = 6.0,
) -> Tuple[bool, str]:
    """Send a message via Telegram Bot API sendMessage endpoint."""
    token = (bot_token or "").strip()
    target_chat = str(chat_id or "").strip()
    if not token:
        return False, "Bot token not configured"
    if not target_chat:
        return False, "Caretaker telegram_chat_id not configured"

    base = (api_base or "https://api.telegram.org").rstrip("/")
    url = f"{base}/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": target_chat, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            if parsed.get("ok"):
                msg_id = (parsed.get("result") or {}).get("message_id", "")
                return True, f"Delivered (message_id={msg_id})"
            return False, str(parsed.get("description") or "Telegram API returned ok=false")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        return False, f"HTTP {err.code}: {detail}"
    except Exception as exc:
        return False, str(exc)


def get_effective_telegram_config(conn: sqlite3.Connection, patient_id: int) -> Dict[str, Any]:
    """Load Telegram bot settings for a patient, falling back to environment variables."""
    row = conn.execute("SELECT * FROM telegram_settings WHERE patient_id = ?", (patient_id,)).fetchone()
    env_token = os.environ.get("MEDICARE_TELEGRAM_BOT_TOKEN", "").strip()
    env_chat = os.environ.get("MEDICARE_TELEGRAM_CHAT_ID", "").strip()
    if row is None:
        return {
            "patient_id": patient_id,
            "bot_token": env_token,
            "caretaker_chat_id": env_chat,
            "enabled": True,
            "api_base": "https://api.telegram.org",
            "updated_at": utc_now_iso(),
        }
    token = (row["bot_token"] or "").strip() or env_token
    caretaker_chat = (row["caretaker_chat_id"] or "").strip() or env_chat
    return {
        "patient_id": patient_id,
        "bot_token": token,
        "caretaker_chat_id": caretaker_chat,
        "enabled": bool(row["enabled"]),
        "api_base": (row["api_base"] or "https://api.telegram.org").strip(),
        "updated_at": row["updated_at"],
    }


def dispatch_guardian_telegram(
    conn: sqlite3.Connection,
    *,
    patient_id: int,
    guardian_user_id: Optional[int],
    notification_id: Optional[int],
    text: str,
) -> Dict[str, Any]:
    """Attempt Telegram delivery to a caretaker and record delivery status in DB."""
    cfg = get_effective_telegram_config(conn, patient_id)
    guardian = (
        conn.execute("SELECT telegram_chat_id FROM users WHERE id = ?", (guardian_user_id,)).fetchone()
        if guardian_user_id is not None
        else None
    )
    chat_id = (
        (guardian["telegram_chat_id"] if guardian else "")
        or cfg.get("caretaker_chat_id", "")
        or os.environ.get("MEDICARE_TELEGRAM_CHAT_ID", "")
    ).strip()
    now = utc_now_iso()

    if not cfg["enabled"]:
        status = "skipped"
        detail = "Telegram notifications disabled in settings"
        ok = False
    elif not cfg["bot_token"] or not chat_id:
        status = "skipped"
        detail = "Bot token or caretaker Telegram chat ID not set"
        ok = False
    else:
        ok, detail = send_telegram_message(
            cfg["bot_token"],
            chat_id,
            text,
            api_base=cfg["api_base"],
        )
        status = "sent" if ok else "failed"

    conn.execute(
        """INSERT INTO telegram_delivery_logs
           (patient_id, notification_id, chat_id, message_text, status, response_detail, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (patient_id, notification_id, chat_id or "-", text, status, detail, now),
    )

    if notification_id is not None:
        conn.execute(
            "UPDATE notifications SET telegram_sent = ?, telegram_error = ? WHERE id = ?",
            (1 if ok else 0, "" if ok else detail, notification_id),
        )

    return {"ok": ok, "status": status, "detail": detail, "chat_id": chat_id}
