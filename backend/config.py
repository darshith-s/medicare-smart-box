"""Configuration constants for MediCare Smart Medicine Box backend."""

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")

DEFAULT_DB_PATH = os.environ.get("MEDICARE_DB_PATH", os.path.join(DATA_DIR, "medicare.db"))
TOKEN_SECRET = os.environ.get("MEDICARE_TOKEN_SECRET", "medicare-iot-smart-box-dev-secret-2026")
_CLOUD_PORT = os.environ.get("PORT")
DEFAULT_HOST = os.environ.get("MEDICARE_HOST", "0.0.0.0" if _CLOUD_PORT else "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("MEDICARE_PORT") or _CLOUD_PORT or "8765")
TOKEN_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
