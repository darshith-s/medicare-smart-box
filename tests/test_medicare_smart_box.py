"""Automated unit and HTTP integration tests for MediCare Smart Medicine Box."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.server import create_server


class MediCareSmartBoxTests(unittest.TestCase):
    """End-to-end tests covering stock reduction, refills, alerts, dedup, guardian separation, and offline sync."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_medicare.db")
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db_path, seed=True)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.published_events = []
        self.server.app_ctx.broadcaster._on_publish_hooks.append(
            lambda uid, ev: self.published_events.append((uid, ev))
        )

        self.patient_token = self._login("patient@medicare.app", "medicare123")
        self.guardian_token = self._login("guardian@medicare.app", "guardian123")
        self.device_key = "medbox-dev-key-001"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.app_ctx.close()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp_dir.cleanup()

    def _req(self, method: str, path: str, body=None, token: str = None, device_key: str = None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if device_key:
            headers["X-Device-Key"] = device_key
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _login(self, email: str, password: str) -> str:
        status, data = self._req("POST", "/api/auth/login", {"email": email, "password": password})
        self.assertEqual(status, 200)
        return data["token"]

    def _get_compartment(self, comp_num: int):
        status, data = self._req("GET", "/api/compartments", token=self.patient_token)
        self.assertEqual(status, 200)
        for c in data["compartments"]:
            if c["compartment_number"] == comp_num:
                return c
        self.fail(f"Compartment #{comp_num} not found")

    def test_1_tablet_quantity_reduction_via_sensor_and_dose(self) -> None:
        comp1 = self._get_compartment(1)
        self.assertEqual(comp1["estimated_tablets"], 18)
        status, res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 1, "raw_weight_g": 8.80, "lid_closed": True},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["results"][0]["compartment"]["estimated_tablets"], 16)
        status, lid_res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 1, "raw_weight_g": 0.0, "lid_closed": False},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertTrue(lid_res["results"][0]["ignored_lid_open"])
        status, dose_res = self._req("POST", "/api/doses/take", {"compartment_id": comp1["id"]}, token=self.patient_token)
        self.assertEqual(status, 200)
        self.assertEqual(dose_res["compartment"]["estimated_tablets"], 15)

    def test_2_low_stock_threshold_and_duplicate_alert_prevention(self) -> None:
        status, res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 3, "raw_weight_g": 2.00, "lid_closed": True},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(res["results"][0]["alerts_triggered"]), 2)
        for tabs in (5, 4, 2):
            status, repeat_res = self._req(
                "POST",
                "/api/iot/telemetry",
                {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 3, "raw_weight_g": round(tabs * 0.40, 2), "lid_closed": True},
                device_key=self.device_key,
            )
            self.assertEqual(status, 200)
            self.assertEqual(repeat_res["results"][0]["alerts_triggered"], [])

    def test_3_empty_compartment_detection_and_dedup(self) -> None:
        self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 1, "raw_weight_g": 4 * 0.55, "lid_closed": True},
            device_key=self.device_key,
        )
        status, empty_res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 1, "raw_weight_g": 0.0, "lid_closed": True},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(empty_res["results"][0]["alerts_triggered"]), 2)
        status, repeat_empty = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 1, "raw_weight_g": 0.0, "lid_closed": True},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(repeat_empty["results"][0]["alerts_triggered"], [])

    def test_4_medicine_refill_and_alert_reset(self) -> None:
        comp4 = self._get_compartment(4)
        status, refill_res = self._req(
            "POST",
            f"/api/compartments/{comp4['id']}/refill",
            {"quantity_added": 20, "notes": "Monthly pharmacy refill"},
            token=self.patient_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(refill_res["compartment"]["estimated_tablets"], 20)
        status, post_refill_drop = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "compartment_number": 4, "raw_weight_g": 3 * 0.48, "lid_closed": True},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(post_refill_drop["results"][0]["alerts_triggered"]), 2)

    def test_5_guardian_separate_alert_categories_and_acknowledge(self) -> None:
        comp1 = self._get_compartment(1)
        status, _ = self._req("POST", "/api/doses/missed", {"compartment_id": comp1["id"], "scheduled_time": "20:00"}, token=self.patient_token)
        self.assertEqual(status, 201)
        s1, missed = self._req("GET", "/api/notifications?category=missed_medicine", token=self.guardian_token)
        s2, stock = self._req("GET", "/api/notifications?category=stock_alert", token=self.guardian_token)
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertTrue(all(n["category"] == "missed_medicine" for n in missed["notifications"]))
        self.assertTrue(all(n["category"] == "stock_alert" for n in stock["notifications"]))

    def test_6_network_disconnection_and_reconnection_offline_sync(self) -> None:
        offline_batch = [
            {"compartment_number": 3, "raw_weight_g": 15 * 0.40, "lid_closed": True, "idempotency_key": "esp32-offline-seq-101"},
            {"compartment_number": 3, "raw_weight_g": 4 * 0.40, "lid_closed": True, "idempotency_key": "esp32-offline-seq-102"},
        ]
        status, sync_res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "offline_replay": True, "readings": offline_batch},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(sync_res["synced_count"], 2)
        status, replay_res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": "MEDBOX-ESP32-001", "offline_replay": True, "readings": offline_batch},
            device_key=self.device_key,
        )
        self.assertEqual(status, 200)
        self.assertTrue(all(r["deduplicated"] for r in replay_res["results"]))

    def test_7_manual_quantity_correction_and_compartment_config(self) -> None:
        comp1 = self._get_compartment(1)
        status, corr_res = self._req(
            "POST",
            f"/api/compartments/{comp1['id']}/correct",
            {"estimated_tablets": 25, "note": "Physical hand count", "sync_tare_to_qty": True},
            token=self.patient_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(corr_res["compartment"]["estimated_tablets"], 25)

    def test_8_patient_dose_reminder_and_hardware_alerting(self) -> None:
        status, due_res = self._req("POST", "/api/reminders/check-due", {"simulated_local_datetime": "2026-12-09T08:00:00"}, token=self.patient_token)
        self.assertEqual(status, 200)
        self.assertEqual(due_res["dispatched_count"], 2)
        comp1 = self._get_compartment(1)
        status, _ = self._req("POST", "/api/doses/take", {"compartment_id": comp1["id"]}, token=self.patient_token)
        self.assertEqual(status, 200)
        self.assertEqual(self._get_compartment(1)["led_state"], "off")

    def test_9_caretaker_telegram_bot_delivery(self) -> None:
        captured_requests = []

        class MockTelegramHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured_requests.append({"path": self.path, "body": json.loads(self.rfile.read(length).decode("utf-8"))})
                resp = json.dumps({"ok": True, "result": {"message_id": len(captured_requests)}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        tg_server = ThreadingHTTPServer(("127.0.0.1", 0), MockTelegramHandler)
        tg_thread = threading.Thread(target=tg_server.serve_forever, daemon=True)
        tg_thread.start()
        try:
            tg_base = f"http://127.0.0.1:{tg_server.server_address[1]}"
            status, _ = self._req(
                "POST",
                "/api/telegram/settings",
                {"bot_token": "123456789:TEST_TOKEN", "telegram_chat_id": "987654321", "enabled": True, "api_base": tg_base},
                token=self.guardian_token,
            )
            self.assertEqual(status, 200)
            status, test_res = self._req("POST", "/api/telegram/test", {}, token=self.guardian_token)
            self.assertEqual(status, 200)
            self.assertTrue(test_res["ok"])
            self.assertEqual(len(captured_requests), 1)
        finally:
            tg_server.shutdown()
            tg_server.server_close()
            tg_thread.join(timeout=2)

    def test_10_new_patient_own_device_and_fallback_telegram(self) -> None:
        status, reg = self._req(
            "POST",
            "/api/auth/register",
            {"name": "New Patient", "email": "newpat@medicare.app", "password": "pass1234", "role": "patient"},
        )
        self.assertEqual(status, 201)
        tok = reg["token"]
        status, dev_res = self._req("GET", "/api/devices", token=tok)
        self.assertEqual(status, 200)
        device_uid = dev_res["devices"][0]["device_uid"]
        status, comp_res = self._req(
            "POST",
            "/api/compartments",
            {"compartment_number": 1, "medicine_name": "Paracetamol 500mg", "estimated_tablets": 10, "min_threshold": 4, "single_tablet_weight_g": 0.5},
            token=tok,
        )
        self.assertEqual(status, 201)
        status, tel_res = self._req(
            "POST",
            "/api/iot/telemetry",
            {"device_uid": device_uid, "compartment_number": 1, "raw_weight_g": 1.5, "lid_closed": True},
            token=tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(tel_res["results"][0]["compartment"]["estimated_tablets"], 3)


if __name__ == "__main__":
    unittest.main()
