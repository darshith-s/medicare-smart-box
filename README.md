# MediCare — Smart Medicine Box with Automatic Stock Monitoring

Full-stack extension of the **MediCare** medication adherence application integrating an **ESP32-based multi-compartment IoT Smart Medicine Box** with automatic load-cell stock monitoring, deduplicated low-stock and empty-compartment alerts, refill management, and a separated Guardian Dashboard.

## Project Structure

- `backend/` — Pure Python 3 standard-library REST + Server-Sent Events (SSE) server and SQLite database (`medicare.db`)
- `frontend/` — Mobile-first Progressive Web App (Patient & Guardian modes + interactive ESP32 Hardware Simulator)
- `tests/test_medicare_smart_box.py` — Automated unit + HTTP integration test suite

### Demo Accounts
- **Patient:** `patient@medicare.app` / `medicare123`
- **Guardian:** `guardian@medicare.app` / `guardian123`
