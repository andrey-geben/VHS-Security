"""VHS-Security — карта объекта, камеры и события VHS.

Отдельный сервис поверх VHS-Streamer (видео/ONVIF) и VHS-Viewer (ALPR/YOLO).
Не изменяет их конфигурацию и не хранит видео: только пространственную
привязку камер и журнал событий.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
import concurrent.futures
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
import uuid
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlparse

import requests

try:
    import psutil
except ImportError:  # мониторинг не должен ломать Security
    psutil = None

from flask import (
    Flask,
    Response,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    stream_with_context,
    url_for,
)
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash, generate_password_hash

import notifications
import vhs_sso
from messaging_manager import MessageManager
from relay_manager import RelayManager
from __version__ import APP_FOOTER, APP_NAME, __author__, __copyright__, __license__, __url__, __version__

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)


def _load_env(path: Path):
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_env(BASE_DIR / ".env")

DATA_DIR = Path(os.environ.get("VHS_SECURITY_DATA", BASE_DIR / "data"))
if not DATA_DIR.is_absolute():
    DATA_DIR = (BASE_DIR / DATA_DIR).resolve()
PLAN_DIR = DATA_DIR / "plans"
DB_PATH = DATA_DIR / "vhs_security.db"
SECRET_KEY = os.environ.get("SECRET_KEY", "vhs-security-dev-key-change-me")
AUTH_ENABLED = os.environ.get("VHS_SECURITY_AUTH", "1") not in ("0", "false", "False")
AUTH_USER = os.environ.get("VHS_SECURITY_USER", "admin")
AUTH_PASSWORD = os.environ.get("VHS_SECURITY_PASSWORD", "change-me")
STREAMER_URL = os.environ.get("STREAMER_URL", "").rstrip("/")
STREAMER_TOKEN = os.environ.get("STREAMER_API_TOKEN", "")
VIEWER_URL_DEFAULT = os.environ.get("VIEWER_URL", "").rstrip("/")
GEO_MAP_PROVIDER = os.environ.get("GEO_MAP_PROVIDER", "leaflet").strip().lower()
YANDEX_MAPS_API_KEY = os.environ.get("YANDEX_MAPS_API_KEY", "").strip()
VIEWER_EVENTS_PATH = Path(os.environ.get("VIEWER_EVENTS_PATH", "")) if os.environ.get("VIEWER_EVENTS_PATH") else None
INGEST_TOKEN = os.environ.get("VHS_SECURITY_INGEST_TOKEN", "")
SSO_SECRET = os.environ.get("VHS_SSO_SECRET", "")

DATA_DIR.mkdir(parents=True, exist_ok=True)
PLAN_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_NAME="vhs_security_session",
    MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


# ----------------------------------------------------------------------
# База
# ----------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS buildings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'building',
    parent_id INTEGER REFERENCES buildings(id) ON DELETE CASCADE,
    center_lat REAL NOT NULL DEFAULT 0,
    center_lon REAL NOT NULL DEFAULT 0,
    geo_zoom INTEGER NOT NULL DEFAULT 16,
    boundary_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS floors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    building_id INTEGER NOT NULL REFERENCES buildings(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 1,
    plan_filename TEXT NOT NULL DEFAULT '',
    plan_width INTEGER NOT NULL DEFAULT 0,
    plan_height INTEGER NOT NULL DEFAULT 0,
    walls_json TEXT NOT NULL DEFAULT '[]' 
);
CREATE TABLE IF NOT EXISTS territory_buildings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    territory_id INTEGER NOT NULL REFERENCES buildings(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    points_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_ref TEXT NOT NULL,
    placed INTEGER NOT NULL DEFAULT 0,
    source_url TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    floor_id INTEGER NOT NULL REFERENCES floors(id) ON DELETE CASCADE,
    x REAL NOT NULL DEFAULT 50,
    y REAL NOT NULL DEFAULT 50,
    angle REAL NOT NULL DEFAULT 0,
    fov REAL NOT NULL DEFAULT 70,
    view_range REAL NOT NULL DEFAULT 35,
    stream_url TEXT NOT NULL DEFAULT '',
    zone_id INTEGER REFERENCES zones(id) ON DELETE SET NULL,
    armed INTEGER NOT NULL DEFAULT 0,
    guard_schedule_enabled INTEGER NOT NULL DEFAULT 0,
    alarm_types_json TEXT NOT NULL DEFAULT '["person","vehicle","plate"]',
    geo_lat REAL,
    geo_lon REAL,
    geo_alt REAL NOT NULL DEFAULT 0,
    geo_azimuth REAL NOT NULL DEFAULT 0,
    geo_fov REAL NOT NULL DEFAULT 60,
    geo_range_m REAL NOT NULL DEFAULT 80,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_seen REAL,
    UNIQUE(camera_ref)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL,
    source TEXT NOT NULL,
    external_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    plate TEXT NOT NULL DEFAULT '',
    snapshot_url TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS resident_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    apartment TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    building_id INTEGER REFERENCES buildings(id) ON DELETE SET NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS intercom_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    apartment TEXT NOT NULL DEFAULT '',
    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL,
    resident_username TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ringing',
    created_at REAL NOT NULL,
    answered_at REAL,
    opened_at REAL,
    ended_at REAL,
    door_opened INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'intercom',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS guest_passes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    apartment TEXT NOT NULL DEFAULT '',
    resident_username TEXT NOT NULL DEFAULT '',
    visitor_name TEXT NOT NULL DEFAULT '',
    valid_from REAL NOT NULL,
    valid_until REAL NOT NULL,
    max_uses INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS guest_pass_uses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pass_id INTEGER NOT NULL REFERENCES guest_passes(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    action TEXT NOT NULL DEFAULT 'use',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS access_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    apartment TEXT NOT NULL DEFAULT '',
    resident_username TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    call_id INTEGER REFERENCES intercom_calls(id) ON DELETE SET NULL,
    pass_id INTEGER REFERENCES guest_passes(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS appeals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'other',
    author_username TEXT NOT NULL DEFAULT '',
    apartment TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL,
    resolution TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS appeal_signatures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    appeal_id INTEGER NOT NULL REFERENCES appeals(id) ON DELETE CASCADE,
    username TEXT NOT NULL,
    apartment TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(appeal_id, username)
);
CREATE INDEX IF NOT EXISTS idx_intercom_calls_apartment ON intercom_calls(apartment, created_at);
CREATE INDEX IF NOT EXISTS idx_guest_passes_code ON guest_passes(code);
CREATE INDEX IF NOT EXISTS idx_access_log_ts ON access_log(ts);
CREATE INDEX IF NOT EXISTS idx_appeal_signatures_appeal ON appeal_signatures(appeal_id);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL,
    alarm_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning',
    status TEXT NOT NULL DEFAULT 'active',
    title TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_alarms_status ON alarms(status, created_at DESC);
CREATE TABLE IF NOT EXISTS camera_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    weekday INTEGER NOT NULL,
    arm_time TEXT NOT NULL DEFAULT '',
    disarm_time TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    UNIQUE(camera_id, weekday)
);
CREATE TABLE IF NOT EXISTS holidays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS zones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    floor_id INTEGER NOT NULL REFERENCES floors(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    geometry_json TEXT NOT NULL DEFAULT '[]',
    armed INTEGER NOT NULL DEFAULT 0,
    schedule_enabled INTEGER NOT NULL DEFAULT 0,
    holiday_mode TEXT NOT NULL DEFAULT 'weekday',
    weekend_arm_time TEXT NOT NULL DEFAULT '',
    weekend_disarm_time TEXT NOT NULL DEFAULT '',
    holiday_arm_time TEXT NOT NULL DEFAULT '',
    holiday_disarm_time TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS zone_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id INTEGER NOT NULL REFERENCES zones(id) ON DELETE CASCADE,
    weekday INTEGER NOT NULL,
    arm_time TEXT NOT NULL DEFAULT '',
    disarm_time TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    UNIQUE(zone_id, weekday)
);
CREATE TABLE IF NOT EXISTS notification_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alarm_id INTEGER REFERENCES alarms(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_notification_status ON notification_jobs(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_camera ON events(camera_id, ts DESC);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(cameras)").fetchall()}
    if "view_range" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN view_range REAL NOT NULL DEFAULT 35")
    if "stream_url" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN stream_url TEXT NOT NULL DEFAULT ''")
    if "armed" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN armed INTEGER NOT NULL DEFAULT 0")
    if "guard_schedule_enabled" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN guard_schedule_enabled INTEGER NOT NULL DEFAULT 0")
    if "alarm_types_json" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN alarm_types_json TEXT NOT NULL DEFAULT '[\"person\",\"vehicle\",\"plate\"]'")
    if "zone_id" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN zone_id INTEGER REFERENCES zones(id) ON DELETE SET NULL")
    if "placed" not in columns:
        db.execute("ALTER TABLE cameras ADD COLUMN placed INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE cameras SET placed=1")
    for geo_column, definition in (
        ("geo_lat", "REAL"),
        ("geo_lon", "REAL"),
        ("geo_alt", "REAL NOT NULL DEFAULT 0"),
        ("geo_azimuth", "REAL NOT NULL DEFAULT 0"),
        ("geo_fov", "REAL NOT NULL DEFAULT 60"),
        ("geo_range_m", "REAL NOT NULL DEFAULT 80"),
    ):
        if geo_column not in columns:
            db.execute(f"ALTER TABLE cameras ADD COLUMN {geo_column} {definition}")
    for camera in db.execute("SELECT * FROM cameras WHERE zone_id IS NULL").fetchall():
        db.execute(
            "INSERT INTO zones (floor_id, name, armed, schedule_enabled, created_at) VALUES (?, ?, ?, ?, ?)",
            (camera["floor_id"], f"{camera['name']} — зона", camera["armed"], camera["guard_schedule_enabled"], time.time()),
        )
        zone_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute("UPDATE cameras SET zone_id=? WHERE id=?", (zone_id, camera["id"]))
        for rule in db.execute("SELECT * FROM camera_schedules WHERE camera_id=?", (camera["id"],)).fetchall():
            db.execute(
                "INSERT OR IGNORE INTO zone_schedules (zone_id, weekday, arm_time, disarm_time, enabled) VALUES (?, ?, ?, ?, ?)",
                (zone_id, rule["weekday"], rule["arm_time"], rule["disarm_time"], rule["enabled"]),
            )
    floor_columns = {row[1] for row in db.execute("PRAGMA table_info(floors)").fetchall()}
    if "real_width_m" not in floor_columns:
        db.execute("ALTER TABLE floors ADD COLUMN real_width_m REAL NOT NULL DEFAULT 0")
    if "walls_json" not in floor_columns:
        db.execute("ALTER TABLE floors ADD COLUMN walls_json TEXT NOT NULL DEFAULT '[]'")
    if "apartments" not in floor_columns:
        db.execute("ALTER TABLE floors ADD COLUMN apartments TEXT NOT NULL DEFAULT ''")
    zone_columns = {row[1] for row in db.execute("PRAGMA table_info(zones)").fetchall()}
    if "geometry_json" not in zone_columns:
        db.execute("ALTER TABLE zones ADD COLUMN geometry_json TEXT NOT NULL DEFAULT '[]'")
    building_columns = {row[1] for row in db.execute("PRAGMA table_info(buildings)").fetchall()}
    for building_column, definition in (
        ("kind", "TEXT NOT NULL DEFAULT 'building'"),
        ("parent_id", "INTEGER"),
        ("center_lat", "REAL NOT NULL DEFAULT 0"),
        ("center_lon", "REAL NOT NULL DEFAULT 0"),
        ("geo_zoom", "INTEGER NOT NULL DEFAULT 16"),
        ("boundary_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("object_type", "TEXT NOT NULL DEFAULT 'mkd'"),
    ):
        if building_column not in building_columns:
            db.execute(f"ALTER TABLE buildings ADD COLUMN {building_column} {definition}")
    db.commit()
    # Журнал Security наполняется только событиями Viewer.
    db.execute("DELETE FROM events WHERE source='streamer'")
    db.commit()
    if db.execute("SELECT COUNT(*) FROM buildings").fetchone()[0] == 0:
        db.execute("INSERT INTO buildings (name, address) VALUES (?, ?)", ("Объект", ""))
        building_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute(
            "INSERT INTO floors (building_id, name, level) VALUES (?, ?, ?)",
            (building_id, "1 этаж", 1),
        )
        db.commit()
    _ensure_hierarchy(db)


def _ensure_hierarchy(db) -> None:
    """Территория → объект → этаж. Миграция старых kind/floor без потери данных."""
    def _all():
        return [dict(r) for r in db.execute(
            "SELECT id, name, kind, parent_id, center_lat, center_lon, geo_zoom "
            "FROM buildings ORDER BY id"
        ).fetchall()]

    items = _all()
    territories = [b for b in items if b.get("kind") == "territory"]
    if not territories:
        first = items[0] if items else {}
        db.execute(
            "INSERT INTO buildings (name, address, kind, parent_id, center_lat, center_lon, geo_zoom) "
            "VALUES (?, '', 'territory', NULL, ?, ?, ?)",
            (
                "Территория",
                first.get("center_lat") or 55.751244,
                first.get("center_lon") or 37.618423,
                first.get("geo_zoom") or 16,
            ),
        )
        db.commit()
        items = _all()
        territories = [b for b in items if b.get("kind") == "territory"]
    default_territory = territories[0]

    # Объекты не могут висеть без территории.
    for building in items:
        if building.get("kind") != "territory" and not building.get("parent_id"):
            db.execute(
                "UPDATE buildings SET parent_id=? WHERE id=?",
                (default_territory["id"], building["id"]),
            )
    db.commit()

    # Старые этажи, висевшие на территории, переносим на объект.
    for territory in territories:
        floor_count = db.execute(
            "SELECT COUNT(*) FROM floors WHERE building_id=?", (territory["id"],)
        ).fetchone()[0]
        if not floor_count:
            continue
        child = db.execute(
            "SELECT id FROM buildings WHERE parent_id=? AND kind='building' ORDER BY id LIMIT 1",
            (territory["id"],),
        ).fetchone()
        if child:
            child_id = child[0]
        else:
            db.execute(
                "INSERT INTO buildings (name, address, kind, parent_id, center_lat, center_lon, geo_zoom) "
                "VALUES (?, ?, 'building', ?, ?, ?, ?)",
                (
                    f"{territory['name']} — объект",
                    territory.get("address") or "",
                    territory["id"],
                    territory.get("center_lat") or 55.751244,
                    territory.get("center_lon") or 37.618423,
                    territory.get("geo_zoom") or 16,
                ),
            )
            child_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute(
            "UPDATE floors SET building_id=? WHERE building_id=?",
            (child_id, territory["id"]),
        )
    db.commit()


def rows(sql: str, params=()):
    return [dict(row) for row in get_db().execute(sql, params).fetchall()]


def one(sql: str, params=()):
    row = get_db().execute(sql, params).fetchone()
    return dict(row) if row else None


def get_streamer_url() -> str:
    row = one("SELECT value FROM settings WHERE key='streamer_url'")
    return (row["value"] if row else STREAMER_URL).rstrip("/")


def set_streamer_url(url: str):
    url = url.rstrip("/")
    get_db().execute(
        "INSERT INTO settings (key, value) VALUES ('streamer_url', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (url,)
    )
    get_db().commit()


def get_app_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_app_setting(key: str, value: str):
    get_db().execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    get_db().commit()


# ----------------------------------------------------------------------
# Автоматизация: реле и сообщения по событиям Viewer.
# Раньше жила в Viewer; теперь единственный владелец — Security.
# ----------------------------------------------------------------------
AUTOMATION_LOG_DIR = DATA_DIR / "logs"
_RELAY_MANAGER: RelayManager | None = None
_MESSAGE_MANAGER: MessageManager | None = None


def _automation_setting(key: str, default):
    raw = get_app_setting(key, "")
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _save_automation_setting(key: str, value) -> None:
    db = get_db()
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )
    db.commit()


def _automation_managers() -> tuple[RelayManager, MessageManager]:
    global _RELAY_MANAGER, _MESSAGE_MANAGER
    if _RELAY_MANAGER is None:
        _RELAY_MANAGER = RelayManager(
            _automation_setting("automation_relays", {"relays": []}),
            log_dir=AUTOMATION_LOG_DIR,
        )
    if _MESSAGE_MANAGER is None:
        _MESSAGE_MANAGER = MessageManager(
            _automation_setting("automation_messaging", {"channels": []}),
            log_dir=AUTOMATION_LOG_DIR,
        )
    return _RELAY_MANAGER, _MESSAGE_MANAGER


def reload_automation() -> None:
    """Пересобрать оба менеджера после изменения настроек."""
    global _RELAY_MANAGER, _MESSAGE_MANAGER
    _RELAY_MANAGER = None
    _MESSAGE_MANAGER = None
    _automation_managers()


def _automation_on_event(camera_ref: str, camera_name: str, event: dict) -> None:
    """Выполнить реакции Security на событие, пришедшее из Viewer."""
    try:
        relay, messaging = _automation_managers()
        category = str(event.get("category") or "object").lower()
        plate = str(event.get("plate") or "")
        detection = {
            "category": category,
            "label": event.get("label") or event.get("plate") or "?",
            "plate": plate,
            "confidence": event.get("confidence") or 0,
        }
        stream = {"id": str(camera_ref), "name": str(camera_name)}
        relay.check_all(
            plate,
            str(camera_ref),
            str(camera_name),
            category=category,
            label=str(detection.get("label") or detection.get("plate") or ""),
        )
        messaging.send_all(detection, stream, snapshot_path=None)
    except Exception:
        app.logger.exception("automation: ошибка обработки события")


def get_viewer_url() -> str:
    row = one("SELECT value FROM settings WHERE key='viewer_url'")
    return (row["value"] if row else VIEWER_URL_DEFAULT).rstrip("/")


def set_viewer_url(url: str):
    url = url.rstrip("/")
    get_db().execute(
        "INSERT INTO settings (key, value) VALUES ('viewer_url', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (url,)
    )
    get_db().commit()


def get_streamer_token() -> str:
    return (get_app_setting("streamer_token", STREAMER_TOKEN) or "").strip()


def get_ingest_token() -> str:
    return (get_app_setting("viewer_ingest_token", INGEST_TOKEN) or "").strip()


_PTZ_CACHE = {"ts": 0.0, "data": {}}
_PTZ_TTL = 60.0


def _viewer_ptz_headers() -> dict:
    token = get_ingest_token()
    return {"X-VHS-Key": token, "X-VHS-Service": "security"} if token else {}


def get_ptz_capabilities(force: bool = False) -> dict:
    now = time.time()
    if not force and now - _PTZ_CACHE["ts"] < _PTZ_TTL:
        return _PTZ_CACHE["data"]
    base = get_viewer_url()
    token = get_ingest_token()
    if not base or not token:
        return {}
    try:
        response = requests.get(
            base + "/api/integration/ptz/capabilities",
            headers=_viewer_ptz_headers(), timeout=8,
        )
        if not response.ok:
            return {}
        data = (response.json() or {}).get("cameras") or {}
    except (requests.RequestException, ValueError):
        return {}
    _PTZ_CACHE["data"] = data if isinstance(data, dict) else {}
    # Пустой ответ не держим минуту: Viewer мог быть ещё недоступен.
    _PTZ_CACHE["ts"] = now if _PTZ_CACHE["data"] else now - _PTZ_TTL + 2
    return _PTZ_CACHE["data"]


def viewer_ptz_request(camera_id: str, action: str, payload: dict | None = None):
    base = get_viewer_url()
    token = get_ingest_token()
    if not base or not token:
        return 503, {"ok": False, "error": "Viewer/ключ не настроены"}
    if action not in ("move", "stop", "home", "invert", "preset/goto", "preset/set", "preset/remove", "focus", "iris", "info"):
        return 400, {"ok": False, "error": "неизвестное PTZ-действие"}
    try:
        response = requests.post(
            f"{base}/api/integration/ptz/{camera_id}/{action}",
            headers={**_viewer_ptz_headers(), "Content-Type": "application/json"},
            json=payload or {}, timeout=10,
        )
        try:
            body = response.json()
        except ValueError:
            body = {"ok": response.ok, "text": response.text[:300]}
        if action == "invert":
            _PTZ_CACHE["ts"] = 0
        return response.status_code, body
    except requests.RequestException as exc:
        return 502, {"ok": False, "error": str(exc)}


def _local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _probe_viewer(url: str):
    try:
        response = requests.get(url.rstrip("/") + "/api/integration/info", timeout=0.45)
        if not response.ok:
            return None
        data = response.json()
        if data.get("app") != "VHS-Viewer":
            return None
        return {"url": url.rstrip("/"), "version": data.get("version", ""), "app": "VHS-Viewer"}
    except Exception:
        return None


def discover_viewers(subnet: str | None = None):
    if subnet:
        network = ipaddress.ip_network(subnet, strict=False)
    else:
        network = ipaddress.ip_network(f"{_local_ip()}/24", strict=False)
    hosts = list(network.hosts())[:254]
    candidates = [(str(host), 8200) for host in hosts]
    found = []
    def check(item):
        host, port = item
        return _probe_viewer(f"http://{host}:{port}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        for result in pool.map(check, candidates):
            if result:
                found.append(result)
    current_url = get_viewer_url()
    current = _probe_viewer(current_url) if current_url else None
    if current and all(x["url"] != current["url"] for x in found):
        found.append(current)
    unique = {item["url"]: item for item in found}
    return str(network), sorted(unique.values(), key=lambda x: x["url"])


def _streamer_headers():
    token = get_streamer_token()
    return ({"X-VHS-Key": token, "X-VHS-Service": "security", "X-API-Token": token} if token else {})


def _portal_floor_level():
    """Этаж из SSO-токена портала (None — обычный вход Security)."""
    try:
        return int(session.get("portal_floor") or 0) or None
    except (TypeError, ValueError):
        return None


def _camera_floor_allowed(level):
    portal_floor = _portal_floor_level()
    if portal_floor is None:
        return True
    try:
        return int(level) in (1, portal_floor)
    except (TypeError, ValueError):
        return False


def _default_floor_id() -> int:
    row = one("SELECT id FROM floors ORDER BY id LIMIT 1")
    return row["id"] if row else 1


def _camera_for_ref(camera_ref: str, name: str, source_url: str, floor_id: int):
    cam = one("SELECT * FROM cameras WHERE camera_ref=?", (camera_ref,))
    if cam:
        return cam
    base_ref = re.sub(r"_s\d+$", "", str(camera_ref or ""))
    for candidate in rows("SELECT * FROM cameras"):
        if re.sub(r"_s\d+$", "", str(candidate.get("camera_ref") or "")) == base_ref:
            return candidate
    # Viewer присылает stream_id (usb_..._s1), а камера уже создана по
    # camera_id/имени из состояния Viewer. Не плодим вторую запись.
    if source_url and source_url == get_viewer_url() and name:
        cam = one(
            "SELECT * FROM cameras WHERE name=? AND floor_id=? "
            "ORDER BY (stream_url != '') DESC, id LIMIT 1",
            (name, floor_id),
        )
        if cam:
            return cam
    # Совместимость Streamer/Viewer: у одного и того же устройства могут
    # быть разные ref, но одинаковое имя. Не создаём камеру-двойник.
    if name:
        cam = one(
            "SELECT * FROM cameras WHERE lower(trim(name))=lower(trim(?)) "
            "AND floor_id=? ORDER BY (stream_url != '') DESC, id LIMIT 1",
            (name, floor_id),
        )
        if cam:
            return cam
    get_db().execute(
        "INSERT INTO cameras (camera_ref, source_url, name, floor_id, placed) VALUES (?, ?, ?, ?, 0)",
        (camera_ref, source_url, name or camera_ref, floor_id),
    )
    get_db().commit()
    return one("SELECT * FROM cameras WHERE camera_ref=?", (camera_ref,))


def _parse_hhmm(value: str):
    try:
        hh, mm = str(value).split(":", 1)
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh * 60 + mm
    except (TypeError, ValueError):
        pass
    return None


def _holiday_today(now=None):
    from datetime import datetime
    now = now or datetime.now()
    return one(
        "SELECT * FROM holidays WHERE date=? AND enabled=1",
        (now.strftime("%Y-%m-%d"),),
    )


def _schedule_armed(cam: dict, now=None) -> bool:
    from datetime import datetime, timedelta
    now = now or datetime.now()
    if _holiday_today(now):
        return True
    rules = {r["weekday"]: r for r in rows(
        "SELECT * FROM camera_schedules WHERE camera_id=? AND enabled=1",
        (cam["id"],),
    )}
    def active_on(weekday, minutes):
        rule = rules.get(weekday)
        if not rule:
            return False
        arm = _parse_hhmm(rule.get("arm_time"))
        disarm = _parse_hhmm(rule.get("disarm_time"))
        if arm is None or disarm is None:
            return False
        if arm == disarm:
            return True
        if arm < disarm:
            return arm <= minutes < disarm
        return minutes >= arm or minutes < disarm
    today = now.isoweekday()
    minutes = now.hour * 60 + now.minute
    if active_on(today, minutes):
        return True
    # Ночной интервал предыдущего дня: 20:00–08:00.
    prev = now - timedelta(days=1)
    prev_rule = rules.get(prev.isoweekday())
    if prev_rule:
        arm = _parse_hhmm(prev_rule.get("arm_time"))
        disarm = _parse_hhmm(prev_rule.get("disarm_time"))
        if arm is not None and disarm is not None and arm > disarm and minutes < disarm:
            return True
    return False


def _time_in_interval(arm_time: str, disarm_time: str, now) -> bool:
    arm = _parse_hhmm(arm_time)
    disarm = _parse_hhmm(disarm_time)
    if arm is None or disarm is None:
        return False
    minutes = now.hour * 60 + now.minute
    if arm == disarm:
        return True
    if arm < disarm:
        return arm <= minutes < disarm
    return minutes >= arm or minutes < disarm


def _zone_effective(zone: dict, now=None) -> bool:
    from datetime import datetime
    now = now or datetime.now()
    if not zone.get("schedule_enabled"):
        return bool(zone.get("armed"))
    holiday = _holiday_today(now)
    mode = str(zone.get("holiday_mode") or "weekday")
    if holiday:
        if mode == "disarmed":
            return False
        if mode == "custom":
            return _time_in_interval(
                zone.get("holiday_arm_time", ""), zone.get("holiday_disarm_time", ""), now
            )
        if mode == "weekend":
            return _time_in_interval(
                zone.get("weekend_arm_time", ""), zone.get("weekend_disarm_time", ""), now
            )
    rules = {r["weekday"]: r for r in rows(
        "SELECT * FROM zone_schedules WHERE zone_id=? AND enabled=1", (zone["id"],)
    )}
    rule = rules.get(now.isoweekday())
    if rule and _time_in_interval(rule.get("arm_time", ""), rule.get("disarm_time", ""), now):
        return True
    # Ночной интервал предыдущего дня.
    from datetime import timedelta
    prev = now - timedelta(days=1)
    prev_rule = rules.get(prev.isoweekday())
    if prev_rule:
        arm = _parse_hhmm(prev_rule.get("arm_time", ""))
        disarm = _parse_hhmm(prev_rule.get("disarm_time", ""))
        if arm is not None and disarm is not None and arm > disarm:
            return now.hour * 60 + now.minute < disarm
    return False


def _effective_armed(cam: dict) -> bool:
    zone = one("SELECT * FROM zones WHERE id=?", (cam.get("zone_id"),)) if cam.get("zone_id") else None
    if zone:
        return _zone_effective(zone)
    return bool(cam.get("armed"))


def _sync_camera_list(cameras, base: str, floor_id: int):
    refs = []
    for cam in cameras if isinstance(cameras, list) else []:
        ref = str(cam.get("id") or "").strip()
        if not ref:
            continue
        _camera_for_ref(ref, cam.get("name") or ref, base, floor_id)
        refs.append(ref)
    db = get_db()
    if refs:
        placeholders = ",".join("?" for _ in refs)
        cursor = db.execute(
            f"DELETE FROM cameras WHERE source_url=? AND camera_ref NOT IN ({placeholders})",
            (base, *refs),
        )
    else:
        cursor = db.execute("DELETE FROM cameras WHERE source_url=?", (base,))
    db.commit()
    return len(refs), cursor.rowcount


def _event_type(topic: str, data: dict) -> str:
    topic = (topic or "").lower()
    if "motion" in topic or "fielddetector" in topic or "linedetector" in topic:
        return "motion"
    if "tamper" in topic:
        return "tamper"
    if data.get("plate") or data.get("PlateNumber"):
        return "plate"
    return "event"


def _insert_event(
    camera_id, source, external_key, event_type, title, ts, severity="info",
    description="", plate="", snapshot_url="", metadata=None,
):
    # Дедупликация только внутри одного источника. Событие Viewer и
    # событие Streamer о том же моменте — это два разных журнала, их
    # нельзя схлопывать.
    if camera_id is not None:
        ts_value = float(ts or time.time())
        existing = one(
            "SELECT id, snapshot_url FROM events "
            "WHERE source=? AND camera_id=? AND event_type=? AND title=? "
            "AND plate=? AND ABS(ts-?) < 1.5 ORDER BY id LIMIT 1",
            (source, camera_id, event_type, title, plate or "", ts_value),
        )
        if existing:
            if snapshot_url and not existing.get("snapshot_url"):
                get_db().execute(
                    "UPDATE events SET snapshot_url=? WHERE id=?",
                    (snapshot_url, existing["id"]),
                )
                get_db().commit()
            return existing["id"]

    cursor = get_db().execute(
        """INSERT OR IGNORE INTO events
           (camera_id, source, external_key, event_type, severity, title,
            description, plate, snapshot_url, ts, metadata_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            camera_id, source, external_key, event_type, severity, title,
            description, plate, snapshot_url, float(ts or time.time()),
            json.dumps(metadata or {}, ensure_ascii=False), time.time(),
        ),
    )
    get_db().commit()
    row = one("SELECT id FROM events WHERE external_key=?", (external_key,))
    return row["id"] if row else cursor.lastrowid


ALARM_TYPES = {"person", "plate", "vehicle", "animal", "tamper", "offline", "line_crossing"}


def _camera_alarm_types(cam: dict) -> set[str]:
    try:
        types = json.loads(cam.get("alarm_types_json") or "[]")
    except (TypeError, ValueError):
        types = []
    if not types:
        types = ["person", "vehicle", "plate"]
    return {str(t).lower() for t in types}


def _evaluate_alarm(event_id, cam, category: str, title: str, ts, metadata=None):
    if not cam or not _effective_armed(cam):
        return None
    category = (category or "object").lower()
    if category not in ALARM_TYPES or category not in _camera_alarm_types(cam):
        return None
    existing = one("SELECT id FROM alarms WHERE event_id=?", (event_id,))
    if existing:
        return existing["id"]
    get_db().execute(
        "INSERT INTO alarms (event_id, camera_id, alarm_type, severity, status, title, details_json, created_at) "
        "VALUES (?, ?, ?, ?, 'active', ?, ?, ?)",
        (event_id, cam["id"], category, "warning", title, json.dumps(metadata or {}, ensure_ascii=False), ts),
    )
    get_db().commit()
    alarm_id = one("SELECT id FROM alarms WHERE event_id=?", (event_id,))["id"]
    try:
        notifications.enqueue_alarm(alarm_id)
    except Exception:
        pass
    return alarm_id


def _event_with_snapshot(event: dict) -> dict:
    try:
        metadata = json.loads(event.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    path = metadata.get("snapshot") if isinstance(metadata, dict) else ""
    event = dict(event)
    event["snapshot_endpoint"] = url_for("api_event_snapshot", event_id=event["id"]) if path else ""
    if isinstance(metadata, dict):
        event["object_class"] = (metadata.get("object") or metadata.get("object_class")
                                 or metadata.get("label") or metadata.get("category") or "")
        event["confidence"] = metadata.get("confidence")
        event["plate_confidence"] = metadata.get("plate_confidence")
        event["snapshot"] = path or ""
    if not event.get("zone_name") and isinstance(metadata, dict):
        event["zone_name"] = metadata.get("zone_name") or ""
    if not event.get("zone_name"):
        event["zone_name"] = ""
    return event


def floor_payload(floor, include_events=False):
    result = dict(floor)
    # Территория может быть отдельным уровнем объекта (level=0,
    # «Придомовая территория»), поэтому online-карта определяется
    # не только старым building.kind == 'territory'.
    floor_name = str(floor.get("name") or "").lower()
    result["is_territory"] = bool(
        floor.get("building_kind") == "territory"
        or "территор" in floor_name
        or (floor.get("level") == 0 and not floor.get("plan_filename"))
    )
    try:
        result["walls"] = json.loads(floor.get("walls_json") or "[]")
    except ValueError:
        result["walls"] = []
    result["plan_url"] = url_for("plan_file", filename=floor["plan_filename"]) if floor["plan_filename"] else ""
    camera_rows = rows(
        "SELECT * FROM cameras WHERE floor_id=? AND placed=1 ORDER BY name", (floor["id"],)
    )
    for camera in camera_rows:
        camera["effective_armed"] = _effective_armed(camera)
        camera["alarm_types"] = sorted(_camera_alarm_types(camera))
        zone = one("SELECT * FROM zones WHERE id=?", (camera.get("zone_id"),)) if camera.get("zone_id") else None
        camera["zone_name"] = zone["name"] if zone else ""
    result["cameras"] = camera_rows
    zone_rows = rows("SELECT * FROM zones WHERE floor_id=? ORDER BY name", (floor["id"],))
    for zone in zone_rows:
        zone["effective_armed"] = _zone_effective(zone)
        zone["schedule"] = rows(
            "SELECT * FROM zone_schedules WHERE zone_id=? ORDER BY weekday", (zone["id"],)
        )
        zone["camera_count"] = one(
            "SELECT COUNT(*) AS n FROM cameras WHERE zone_id=?", (zone["id"],)
        )["n"]
    result["zones"] = zone_rows
    footprints = rows(
        "SELECT * FROM territory_buildings WHERE territory_id=? ORDER BY id",
        (floor["building_id"],),
    )
    for footprint in footprints:
        try:
            footprint["points"] = json.loads(footprint.get("points_json") or "[]")
        except ValueError:
            footprint["points"] = []
    result["footprints"] = footprints
    result["holidays"] = rows("SELECT * FROM holidays ORDER BY date")
    result["alarms"] = rows(
        "SELECT a.*, c.name AS camera_name FROM alarms a "
        "LEFT JOIN cameras c ON c.id=a.camera_id "
        "WHERE a.status='active' AND (c.floor_id=? OR c.floor_id IS NULL) "
        "ORDER BY a.created_at DESC LIMIT 100",
        (floor["id"],),
    )
    if include_events:
        result["events"] = [
            _event_with_snapshot(e) for e in rows(
                "SELECT e.*, c.name AS camera_name, c.zone_id AS camera_zone_id, "
                "z.name AS zone_name, a.id AS alarm_id, a.status AS alarm_status FROM events e "
                "LEFT JOIN cameras c ON c.id=e.camera_id "
                "LEFT JOIN zones z ON z.id=c.zone_id "
                "LEFT JOIN alarms a ON a.event_id=e.id "
                "WHERE c.floor_id=? OR c.floor_id IS NULL ORDER BY e.ts DESC LIMIT 100",
                (floor["id"],),
            )
        ]
    return result


def sync_streamer_cameras(floor_id: int):
    base = get_streamer_url()
    if not base:
        return 0, 0, "STREAMER_URL не задан"
    try:
        response = requests.get(
            f"{base}/api/cameras", headers=_streamer_headers(), timeout=8
        )
        if response.status_code == 404:
            # Совместимость со сборками Streamer без GET /api/cameras.
            list_response = requests.get(
                f"{base}/api/cameras/list", headers=_streamer_headers(), timeout=8
            )
            if list_response.ok:
                count, removed = _sync_camera_list(list_response.json(), base, floor_id)
                return count, removed, ""
            # Последний fallback: статус + карточки по одной.
            status_response = requests.get(
                f"{base}/api/cameras/status", headers=_streamer_headers(), timeout=8
            )
            status_response.raise_for_status()
            statuses = status_response.json()
            cameras = []
            for cam_id in statuses if isinstance(statuses, dict) else {}:
                detail = requests.get(
                    f"{base}/api/cameras/{cam_id}",
                    headers=_streamer_headers(), timeout=8,
                )
                if detail.ok:
                    cameras.append(detail.json())
        else:
            response.raise_for_status()
            cameras = response.json()
    except Exception as exc:
        return 0, 0, f"Streamer недоступен: {exc}"
    count, removed = _sync_camera_list(cameras, base, floor_id)
    return count, removed, ""


def sync_streamer_streams(floor_id: int):
    """Получить дублированные потоки Streamer (RTSP/WebRTC через MediaMTX)."""
    base = get_streamer_url()
    if not base:
        return 0, "STREAMER_URL не задан"
    try:
        response = requests.get(
            f"{base}/api/integration/streams",
            headers=_streamer_headers(), timeout=8,
        )
        response.raise_for_status()
        streams = response.json().get("streams", [])
    except Exception as exc:
        return 0, f"Дублированные потоки Streamer недоступны: {exc}"
    count = 0
    refs = []
    db = get_db()
    for stream in streams:
        cam_ref = str(stream.get("camera_id") or stream.get("id") or "").strip()
        if not cam_ref:
            continue
        name = str(stream.get("camera_name") or stream.get("name") or cam_ref)
        cam = _camera_for_ref(cam_ref, name, base, floor_id)
        url = str(stream.get("webrtc_url") or "")
        db.execute(
            "UPDATE cameras SET name=?, stream_url=? WHERE id=?",
            (name, url, cam["id"]),
        )
        refs.append(cam_ref)
        count += 1
    # У камеры может не остаться дублированного потока — не показываем
    # старую raw-ссылку в мозаике Security.
    refs = list(dict.fromkeys(refs))
    if refs:
        placeholders = ",".join("?" for _ in refs)
        db.execute(
            f"UPDATE cameras SET stream_url='' "
            f"WHERE source_url=? AND camera_ref NOT IN ({placeholders})",
            (base, *refs),
        )
    else:
        db.execute("UPDATE cameras SET stream_url='' WHERE source_url=?", (base,))
    db.commit()
    return count, ""


def sync_streamer_events(floor_id: int):
    base = get_streamer_url()
    if not base:
        return 0, "STREAMER_URL не задан"
    last = one("SELECT MAX(ts) AS ts FROM events WHERE source='streamer'")
    since = last["ts"] if last and last["ts"] else 0
    try:
        response = requests.get(
            f"{base}/api/events",
            params={"since_ts": since, "limit": 1000},
            headers=_streamer_headers(),
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        return 0, f"Ошибка событий Streamer: {exc}"
    count = 0
    for ev in payload.get("events", []):
        cam_ref = str(ev.get("camera_id") or "")
        if not cam_ref:
            continue
        data = ev.get("data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = {}
        cam = _camera_for_ref(cam_ref, cam_ref, base, floor_id)
        title = ev.get("topic_short") or ev.get("topic") or "Событие"
        etype = _event_type(ev.get("topic") or "", data)
        plate = str(data.get("plate") or data.get("PlateNumber") or "")
        external = f"streamer:{ev.get('id') or (cam_ref + ':' + str(ev.get('ts')))}"
        _insert_event(
            cam["id"], "streamer", external, etype, title,
            ev.get("ts") or time.time(), ev.get("severity") or "info",
            plate=plate, metadata={"topic": ev.get("topic"), "data": data},
        )
        count += 1
    return count, ""


# ----------------------------------------------------------------------
# Интеграция с Viewer (JSONL ALPR/YOLO)
# ----------------------------------------------------------------------
def sync_viewer_events(floor_id: int):
    if not VIEWER_EVENTS_PATH or not VIEWER_EVENTS_PATH.exists():
        return 0, "VIEWER_EVENTS_PATH не задан или файл не найден"
    count = 0
    try:
        with VIEWER_EVENTS_PATH.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()[-500:]
    except OSError as exc:
        return 0, f"Не удалось прочитать события Viewer: {exc}"
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        cam_ref = str(ev.get("camera_id") or "")
        if not cam_ref:
            continue
        cam = _camera_for_ref(cam_ref, ev.get("camera_name") or cam_ref, get_viewer_url() or "viewer", floor_id)
        category = ev.get("category") or "object"
        plate = str(ev.get("plate") or "")
        label = ev.get("label") or plate or "объект"
        snapshot = ev.get("snapshot") or ""
        snapshot_url = f"{get_viewer_url()}/snapshot/{snapshot}" if get_viewer_url() and snapshot else ""
        external = f"viewer:{ev.get('ts')}:{cam_ref}:{label}"
        title = {
            "plate": f"Номер {plate or label}",
            "person": "Обнаружен человек",
            "vehicle": "Обнаружен транспорт",
            "animal": "Обнаружено животное",
        }.get(category, f"Объект: {label}")
        _insert_event(
            cam["id"], "viewer", external, category, title,
            ev.get("ts") or time.time(), "warning" if category in ("plate", "person") else "info",
            description=f"Уверенность: {round(float(ev.get('confidence', 0)) * 100)}%",
            plate=plate, snapshot_url=snapshot_url, metadata=ev,
        )
        count += 1
    return count, ""


def merge_duplicate_cameras():
    """Объединить camera_id и stream_id одной камеры Viewer.

    Viewer отдаёт камеру как usb_..., а событие/старый импорт мог сохранить
    stream_id usb_..._s1. Это одна камера; оставляем запись без суффикса,
    переносим на неё события и тревоги.
    """
    cameras = rows("SELECT * FROM cameras ORDER BY id")
    groups = {}
    for camera in cameras:
        base_ref = re.sub(r"_s\d+$", "", str(camera.get("camera_ref") or ""))
        groups.setdefault(base_ref, []).append(camera)
    removed = 0
    db = get_db()
    for base_ref, cams in groups.items():
        if len(cams) < 2:
            continue
        # Предпочитаем camera_id без stream-суффикса; иначе — более новую запись.
        keeper = next(
            (camera for camera in cams if camera["camera_ref"] == base_ref and camera.get("placed")),
            None,
        ) or next((camera for camera in cams if camera.get("placed")), None) or next(
            (camera for camera in cams if camera["camera_ref"] == base_ref),
            cams[-1],
        )
        for camera in cams:
            if camera["id"] == keeper["id"]:
                continue
            db.execute("UPDATE events SET camera_id=? WHERE camera_id=?", (keeper["id"], camera["id"]))
            db.execute("UPDATE alarms SET camera_id=? WHERE camera_id=?", (keeper["id"], camera["id"]))
            db.execute("DELETE FROM cameras WHERE id=?", (camera["id"],))
            removed += 1

    # Отдельно склеиваем пары Viewer/Streamer с одинаковым именем, но
    # разными camera_ref (например, usb_enter и v4l2_3).
    streamer_url = get_streamer_url()
    viewer_url = get_viewer_url()
    by_name = {}
    for camera in rows("SELECT * FROM cameras ORDER BY id"):
        name = str(camera.get("name") or "").strip().casefold()
        if not name:
            continue
        by_name.setdefault((camera.get("floor_id"), name), []).append(camera)
    for cams in by_name.values():
        if len(cams) < 2:
            continue
        sources = {str(c.get("source_url") or "") for c in cams}
        if not (streamer_url in sources and viewer_url in sources):
            continue
        keeper = next(
            (c for c in cams if c.get("source_url") == streamer_url and c.get("stream_url")),
            None,
        ) or next(
            (c for c in cams if c.get("source_url") == streamer_url),
            None,
        ) or cams[0]
        for camera in cams:
            if camera["id"] == keeper["id"]:
                continue
            db.execute("UPDATE events SET camera_id=? WHERE camera_id=?", (keeper["id"], camera["id"]))
            db.execute("UPDATE alarms SET camera_id=? WHERE camera_id=?", (keeper["id"], camera["id"]))
            db.execute("DELETE FROM cameras WHERE id=?", (camera["id"],))
            removed += 1
        if removed:
            db.commit()
    if removed:
        db.commit()
    return removed


def cleanup_phantom_zones():
    """Удалить пустые автозоны, оставшиеся от старых миграций камер."""
    db = get_db()
    cursor = db.execute(
        "DELETE FROM zones WHERE "
        "id NOT IN (SELECT zone_id FROM cameras WHERE zone_id IS NOT NULL) "
        "AND (geometry_json IS NULL OR geometry_json='[]') "
        "AND id NOT IN (SELECT DISTINCT zone_id FROM zone_schedules)"
    )
    db.commit()
    return cursor.rowcount


def sync_viewer_cameras(floor_id: int):
    """Удалить камеры Viewer, которых нет в актуальном журнале событий."""
    if not VIEWER_EVENTS_PATH or not VIEWER_EVENTS_PATH.exists():
        return 0, ""
    refs = set()
    try:
        with VIEWER_EVENTS_PATH.open("r", encoding="utf-8") as fh:
            for line in fh.readlines()[-2000:]:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                ref = str(event.get("camera_id") or "").strip()
                if ref:
                    refs.add(ref)
    except OSError as exc:
        return 0, f"Не удалось проверить камеры Viewer: {exc}"
    db = get_db()
    if refs:
        placeholders = ",".join("?" for _ in refs)
        cursor = db.execute(
            f"DELETE FROM cameras WHERE source_url=? AND camera_ref NOT IN ({placeholders})",
            (get_viewer_url() or "viewer", *refs),
        )
    else:
        cursor = db.execute("DELETE FROM cameras WHERE source_url=?", (get_viewer_url() or "viewer",))
    db.commit()
    return cursor.rowcount, ""


def sync_viewer_state(floor_id: int):
    """Единственный источник камер, потоков и событий для Security — Viewer."""
    if not get_viewer_url():
        return 0, 0, 0, "VIEWER_URL не задан"
    if not get_ingest_token():
        return 0, 0, 0, "VHS_SECURITY_INGEST_TOKEN не задан"
    try:
        response = requests.get(
            f"{get_viewer_url()}/api/integration/state",
            headers={"X-VHS-Key": get_ingest_token(), "X-VHS-Service": "security", "X-Ingest-Token": get_ingest_token()}, timeout=12,
        )
        response.raise_for_status()
        state = response.json()
    except Exception as exc:
        return 0, 0, 0, f"Viewer недоступен: {exc}"
    cameras = state.get("cameras", [])
    refs = []
    streams = 0
    for item in cameras:
        ref = str(item.get("id") or "").strip()
        if not ref:
            continue
        name = str(item.get("name") or ref)
        cam = _camera_for_ref(ref, name, get_viewer_url(), floor_id)
        stream_list = item.get("streams") or []
        stream_url = str(stream_list[0].get("url") or "") if stream_list else ""
        get_db().execute(
            "UPDATE cameras SET name=?, source_url=?, stream_url=? WHERE camera_ref=? OR name=?",
            (name, get_viewer_url(), stream_url, ref, name),
        )
        if stream_url:
            streams += 1
        refs.append(ref)
        refs.extend(
            row["camera_ref"] for row in get_db().execute(
                "SELECT camera_ref FROM cameras WHERE name=?", (name,)
            ).fetchall()
        )
    refs = list(dict.fromkeys(refs))
    removed = 0
    db = get_db()
    if refs:
        placeholders = ",".join("?" for _ in refs)
        cursor = db.execute(
            f"DELETE FROM cameras WHERE source_url != 'manual' AND camera_ref NOT IN ({placeholders})",
            (*refs,),
        )
        removed = cursor.rowcount
    else:
        cursor = db.execute("DELETE FROM cameras WHERE source_url != 'manual'")
        removed = cursor.rowcount
    db.commit()
    accepted = 0
    for event in state.get("events", []):
        if isinstance(event, dict) and _ingest_viewer_event(event, floor_id) is not None:
            accepted += 1
    merge_duplicate_cameras()
    return len(refs), removed, accepted, ""


def sync_viewer_events_only(floor_id: int):
    """Импортировать только события Viewer, не трогая камеры/потоки."""
    if not get_viewer_url():
        return 0, "VIEWER_URL не задан"
    if not get_ingest_token():
        return 0, "VHS_SECURITY_INGEST_TOKEN не задан"
    try:
        response = requests.get(
            f"{get_viewer_url()}/api/integration/state",
            headers={
                "X-VHS-Key": get_ingest_token(),
                "X-VHS-Service": "security",
                "X-Ingest-Token": get_ingest_token(),
            },
            timeout=8,
        )
        response.raise_for_status()
        state = response.json()
    except Exception as exc:
        return 0, f"Viewer недоступен: {exc}"

    accepted = 0
    for event in state.get("events", []):
        if isinstance(event, dict) and _ingest_viewer_event(event, floor_id) is not None:
            accepted += 1
    merge_duplicate_cameras()
    return accepted, ""


def sync_event_journal(floor_id: int):
    """
    Забирать оба журнала одновременно:
      * Streamer — движение/события камер;
      * Viewer — аналитика, распознавание и снимки.

    Viewer не заменяет Streamer: если он недоступен, события Streamer
    продолжают поступать.

    Возвращает (streamer_events, viewer_events, source, error, viewer_warning).
    """
    streamer_events, streamer_error = sync_streamer_events(floor_id)
    viewer_events = 0
    viewer_error = ""
    viewer_configured = bool(get_viewer_url() and get_ingest_token())

    if viewer_configured:
        viewer_events, viewer_error = sync_viewer_events_only(floor_id)

    viewer_ok = viewer_configured and not viewer_error
    if viewer_ok and not streamer_error:
        source = "both"
    elif viewer_ok:
        source = "viewer"
    else:
        source = "streamer"

    set_app_setting("event_source", source)
    set_app_setting("event_source_ts", str(time.time()))
    set_app_setting("event_viewer_online", "1" if viewer_ok else "0")
    viewer_warning = ""
    if viewer_configured and viewer_error:
        viewer_warning = viewer_error
    return streamer_events, viewer_events, source, streamer_error, viewer_warning


def _authenticate(username: str, password: str):
    if hmac.compare_digest(str(username).encode("utf-8"), str(AUTH_USER).encode("utf-8")) and hmac.compare_digest(str(password).encode("utf-8"), str(AUTH_PASSWORD).encode("utf-8")):
        return {"username": username, "role": "admin"}
    row = one("SELECT * FROM users WHERE username=? AND active=1", (username,))
    if row and check_password_hash(row["password_hash"], password):
        return {"username": row["username"], "role": row["role"]}
    return None


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if (getattr(g, "user", None) or {}).get("role") != "admin":
            if request.path.startswith("/api/"):
                return jsonify({"error": "forbidden"}), 403
            return "Доступ только для администратора", 403
        return view(*args, **kwargs)
    return wrapped


def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def _current_user():
    if not AUTH_ENABLED:
        return {"username": "local", "role": "admin"}
    user = session.get("user")
    if user:
        if user.get("sso"):
            return user
        if user.get("username") != AUTH_USER:
            row = one("SELECT * FROM users WHERE username=? AND active=1", (user.get("username"),))
            if not row:
                session.pop("user", None)
                return None
            user = {"username": row["username"], "role": row["role"]}
            session["user"] = user
        return user
    sso_user = vhs_sso.read(SSO_SECRET)
    if sso_user:
        user = {"username": sso_user["username"], "role": sso_user.get("role", "admin")}
        session["user"] = user
        return user
    return None


@app.before_request
def _protect():
    if request.path == "/api/integrations/viewer/events":
        return
    # Домофон вызывает Security с сервисным ключом, без браузерной сессии/CSRF.
    if request.path == "/api/access/intercom/calls" and request.headers.get("X-VHS-Key"):
        return
    if request.path == "/login" and request.method == "POST":
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if origin and urlparse(origin).netloc != request.host:
            return "CSRF: external origin", 403
        return
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        provided = request.headers.get("X-CSRF-Token") or request.form.get("_csrf", "")
        expected = session.get("_csrf", "")
        if not expected or not hmac.compare_digest(str(provided).encode("utf-8"), str(expected).encode("utf-8")):
            if request.path.startswith("/api/"):
                return jsonify({"error": "csrf"}), 403
            return "CSRF token missing or invalid", 403


@app.after_request
def _no_cache_login(response):
    if request.path == "/login":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = _current_user()
        if not user:
            if request.path.startswith("/api/"):
                return jsonify({"error": "unauthorized"}), 401
            return redirect(url_for("login", next=request.path))
        g.user = user
        return view(*args, **kwargs)
    return wrapped


# ======================================================================
# Житель: домофон, гостевые пропуска, коллективные обращения
# ======================================================================
def _access_device_ok() -> bool:
    expected = get_ingest_token()
    provided = (request.headers.get("X-VHS-Key") or request.headers.get("X-Access-Token") or "").strip()
    return bool(expected and provided and hmac.compare_digest(str(expected).encode("utf-8"), str(provided).encode("utf-8")))


def _resident_record(username: str) -> dict:
    row = one("SELECT * FROM resident_accounts WHERE username=?", (username,))
    if row:
        return dict(row)
    now = time.time()
    db = get_db()
    db.execute(
        "INSERT INTO resident_accounts (username, apartment, phone, created_at) VALUES (?, '', '', ?)",
        (username, now),
    )
    db.commit()
    return dict(one("SELECT * FROM resident_accounts WHERE username=?", (username,)))


def _is_uk() -> bool:
    return (getattr(g, "user", None) or {}).get("role") == "admin"


def _expire_guest_passes() -> None:
    now = time.time()
    db = get_db()
    db.execute(
        "UPDATE guest_passes SET status='expired' "
        "WHERE status='active' AND valid_until <= ?",
        (now,),
    )
    db.execute(
        "UPDATE guest_passes SET status='used' "
        "WHERE status='active' AND used_count >= max_uses",
    )
    db.commit()


def _pass_state(row: dict) -> str:
    state = str(row.get("status") or "active")
    now = time.time()
    if state == "active":
        if row.get("valid_from") and float(row["valid_from"]) > now:
            return "scheduled"
        if row.get("valid_until") and float(row["valid_until"]) <= now:
            return "expired"
        if int(row.get("used_count") or 0) >= int(row.get("max_uses") or 1):
            return "used"
    return state


def _pass_json(row: dict) -> dict:
    item = dict(row)
    item["state"] = _pass_state(item)
    item["valid_from_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.get("valid_from") or 0))
    item["valid_until_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.get("valid_until") or 0))
    return item


def _access_log_add(action: str, source: str, detail: str = "", *,
                    apartment: str = "", resident_username: str = "",
                    call_id: int | None = None, pass_id: int | None = None) -> None:
    get_db().execute(
        "INSERT INTO access_log (ts, apartment, resident_username, action, source, detail, call_id, pass_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (time.time(), apartment, resident_username, action, source, detail, call_id, pass_id),
    )


def _call_visible(call: dict) -> bool:
    if _is_uk():
        return True
    user = (getattr(g, "user", None) or {}).get("username") or ""
    if call.get("resident_username") == user:
        return True
    profile = _resident_record(user) if user else {}
    return bool(profile.get("apartment") and call.get("apartment") == profile["apartment"])


def _call_json(row: dict) -> dict:
    item = dict(row)
    item["active"] = item.get("status") in ("ringing", "answered", "opened")
    item["created_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.get("created_at") or 0))
    return item


_CALL_SELECT = (
    "SELECT ic.*, c.name AS camera_name, c.stream_url AS stream_url "
    "FROM intercom_calls ic LEFT JOIN cameras c ON c.id=ic.camera_id "
)


@app.get("/resident")
@login_required
def resident_page():
    return render_template("resident.html")


@app.get("/pass")
def guest_pass_page():
    return render_template("pass.html")


@app.get("/api/access/profile")
@login_required
def api_access_profile():
    user = g.user
    return jsonify({"profile": _resident_record(user["username"]), "role": user.get("role")})


@app.post("/api/access/profile")
@login_required
def api_access_profile_save():
    data = request.get_json(silent=True) or {}
    username = g.user["username"]
    apartment = str(data.get("apartment") or "").strip()[:80]
    phone = str(data.get("phone") or "").strip()[:40]
    db = get_db()
    db.execute(
        "INSERT INTO resident_accounts (username, apartment, phone, created_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(username) DO UPDATE SET apartment=excluded.apartment, phone=excluded.phone",
        (username, apartment, phone, time.time()),
    )
    db.commit()
    return jsonify({"ok": True, "profile": _resident_record(username)})


@app.get("/api/access/intercom")
@login_required
def api_intercom_calls():
    profile = _resident_record(g.user["username"])
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), 200))
    except (TypeError, ValueError):
        limit = 50
    if _is_uk():
        calls = rows(_CALL_SELECT + "ORDER BY ic.created_at DESC LIMIT ?", (limit,))
    else:
        calls = rows(
            _CALL_SELECT + "WHERE ic.resident_username=? OR (ic.apartment!='' AND ic.apartment=?) "
            "ORDER BY ic.created_at DESC LIMIT ?",
            (g.user["username"], profile.get("apartment") or "", limit),
        )
    return jsonify({"calls": [_call_json(c) for c in calls], "profile": profile, "is_uk": _is_uk()})


@app.post("/api/access/intercom/calls")
def api_intercom_call_create():
    device = _access_device_ok()
    user = _current_user()
    if not device and not user:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    apartment = str(data.get("apartment") or "").strip()[:80]
    if not apartment and user:
        apartment = str(_resident_record(user["username"]).get("apartment") or "")
    if not apartment:
        return jsonify({"error": "apartment обязателен"}), 400
    camera_id = data.get("camera_id")
    if camera_id in (None, "", 0, "0"):
        camera_id = get_app_setting("intercom_camera_id", "")
    try:
        camera_id = int(camera_id) if camera_id not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        camera_id = None
    resident = one(
        "SELECT username FROM resident_accounts WHERE apartment=? ORDER BY id LIMIT 1",
        (apartment,),
    )
    db = get_db()
    cursor = db.execute(
        "INSERT INTO intercom_calls (apartment, camera_id, resident_username, status, created_at, source, metadata_json) "
        "VALUES (?, ?, ?, 'ringing', ?, ?, ?)",
        (apartment, camera_id, (resident or {}).get("username", ""), time.time(),
         "device" if device else "web", json.dumps(data, ensure_ascii=False)),
    )
    _access_log_add("intercom_ring", "device" if device else "web",
                    "Входящий вызов с домофона", apartment=apartment,
                    resident_username=(resident or {}).get("username", ""),
                    call_id=cursor.lastrowid)
    db.commit()
    call = one(_CALL_SELECT + "WHERE ic.id=?", (cursor.lastrowid,))
    return jsonify({"ok": True, "call": _call_json(call)}), 201


@app.post("/api/access/intercom/calls/<int:call_id>/answer")
@login_required
def api_intercom_call_answer(call_id: int):
    call = one("SELECT * FROM intercom_calls WHERE id=?", (call_id,))
    if not call:
        return jsonify({"error": "not found"}), 404
    if not _call_visible(call):
        return jsonify({"error": "forbidden"}), 403
    db = get_db()
    db.execute(
        "UPDATE intercom_calls SET status='answered', answered_at=COALESCE(answered_at, ?) WHERE id=?",
        (time.time(), call_id),
    )
    _access_log_add("intercom_answer", "smartphone", "Житель ответил на вызов",
                    apartment=call.get("apartment", ""), resident_username=call.get("resident_username", ""),
                    call_id=call_id)
    db.commit()
    return jsonify({"ok": True, "call": _call_json(one(_CALL_SELECT + "WHERE ic.id=?", (call_id,)))})


@app.post("/api/access/intercom/calls/<int:call_id>/open")
@login_required
def api_intercom_call_open(call_id: int):
    call = one("SELECT * FROM intercom_calls WHERE id=?", (call_id,))
    if not call:
        return jsonify({"error": "not found"}), 404
    if not _call_visible(call):
        return jsonify({"error": "forbidden"}), 403
    if get_app_setting("intercom_enabled", "1") in ("0", "false", "False"):
        return jsonify({"error": "домофон отключён в настройках"}), 409
    door_result = ""
    door_url = get_app_setting("intercom_door_url", "").strip()
    door_method = (get_app_setting("intercom_door_method", "POST") or "POST").upper()
    try:
        door_timeout = max(1, min(30, int(get_app_setting("intercom_timeout", "5") or 5)))
    except (TypeError, ValueError):
        door_timeout = 5
    if door_url:
        try:
            payload = {"call_id": call_id, "apartment": call.get("apartment", "")}
            if door_method == "GET":
                response = requests.get(door_url, params=payload, timeout=door_timeout)
            else:
                response = requests.post(door_url, json=payload, timeout=door_timeout)
            door_result = "ok" if response.ok else f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            door_result = str(exc)
    else:
        door_result = "door_url not configured"
    now = time.time()
    db = get_db()
    db.execute(
        "UPDATE intercom_calls SET door_opened=1, opened_at=COALESCE(opened_at, ?), status='opened' WHERE id=?",
        (now, call_id),
    )
    _access_log_add("door_open", "smartphone",
                    f"Дверь открыта удалённо ({door_result})",
                    apartment=call.get("apartment", ""), resident_username=call.get("resident_username", ""),
                    call_id=call_id)
    db.commit()
    return jsonify({"ok": True, "door": door_result,
                    "call": _call_json(one(_CALL_SELECT + "WHERE ic.id=?", (call_id,)))})


@app.post("/api/access/intercom/calls/<int:call_id>/end")
@login_required
def api_intercom_call_end(call_id: int):
    call = one("SELECT * FROM intercom_calls WHERE id=?", (call_id,))
    if not call:
        return jsonify({"error": "not found"}), 404
    if not _call_visible(call):
        return jsonify({"error": "forbidden"}), 403
    db = get_db()
    db.execute("UPDATE intercom_calls SET status='ended', ended_at=? WHERE id=?", (time.time(), call_id))
    _access_log_add("intercom_end", "smartphone", "Вызов завершён",
                    apartment=call.get("apartment", ""), resident_username=call.get("resident_username", ""),
                    call_id=call_id)
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/access/log")
@login_required
def api_access_log():
    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 500))
    except (TypeError, ValueError):
        limit = 100
    if _is_uk():
        logs = rows("SELECT * FROM access_log ORDER BY ts DESC LIMIT ?", (limit,))
    else:
        profile = _resident_record(g.user["username"])
        logs = rows(
            "SELECT * FROM access_log WHERE resident_username=? OR (apartment!='' AND apartment=?) "
            "ORDER BY ts DESC LIMIT ?",
            (g.user["username"], profile.get("apartment") or "", limit),
        )
    for item in logs:
        item["iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.get("ts") or 0))
    return jsonify({"entries": logs})


@app.get("/api/access/passes")
@login_required
def api_guest_passes():
    _expire_guest_passes()
    if _is_uk():
        items = rows("SELECT * FROM guest_passes ORDER BY created_at DESC LIMIT 200")
    else:
        profile = _resident_record(g.user["username"])
        items = rows(
            "SELECT * FROM guest_passes WHERE resident_username=? OR (apartment!='' AND apartment=?) "
            "ORDER BY created_at DESC LIMIT 200",
            (g.user["username"], profile.get("apartment") or ""),
        )
    return jsonify({"passes": [_pass_json(p) for p in items], "profile": _resident_record(g.user["username"])})


def _new_guest_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    db = get_db()
    for _ in range(20):
        code = "".join(secrets.choice(alphabet) for _ in range(7))
        if not one("SELECT id FROM guest_passes WHERE code=?", (code,)):
            return code
    raise RuntimeError("не удалось сгенерировать код")


@app.post("/api/access/passes")
@login_required
def api_guest_pass_create():
    data = request.get_json(silent=True) or {}
    profile = _resident_record(g.user["username"])
    apartment = str(data.get("apartment") or profile.get("apartment") or "").strip()[:80]
    if not _is_uk():
        apartment = str(profile.get("apartment") or "").strip()[:80]
    if not apartment:
        return jsonify({"error": "сначала укажите квартиру в профиле"}), 400
    try:
        minutes = max(1, min(int(data.get("valid_minutes", 60)), 10080))
    except (TypeError, ValueError):
        minutes = 60
    try:
        max_uses = max(1, min(int(data.get("max_uses", 1)), 1000))
    except (TypeError, ValueError):
        max_uses = 1
    now = time.time()
    code = _new_guest_code()
    db = get_db()
    cursor = db.execute(
        "INSERT INTO guest_passes (code, apartment, resident_username, visitor_name, valid_from, valid_until, "
        "max_uses, used_count, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'active', ?)",
        (code, apartment, g.user["username"], str(data.get("visitor_name") or "").strip()[:120],
         now, now + minutes * 60, max_uses, now),
    )
    _access_log_add("pass_created", "resident", f"Создан пропуск {code}",
                    apartment=apartment, resident_username=g.user["username"],
                    pass_id=cursor.lastrowid)
    db.commit()
    item = one("SELECT * FROM guest_passes WHERE id=?", (cursor.lastrowid,))
    return jsonify({"ok": True, "pass": _pass_json(item)}), 201


@app.post("/api/access/passes/<int:pass_id>/revoke")
@login_required
def api_guest_pass_revoke(pass_id: int):
    item = one("SELECT * FROM guest_passes WHERE id=?", (pass_id,))
    if not item:
        return jsonify({"error": "not found"}), 404
    if not _is_uk() and item.get("resident_username") != g.user["username"]:
        profile = _resident_record(g.user["username"])
        if not profile.get("apartment") or item.get("apartment") != profile["apartment"]:
            return jsonify({"error": "forbidden"}), 403
    db = get_db()
    db.execute("UPDATE guest_passes SET status='revoked', revoked_at=? WHERE id=? AND status='active'",
               (time.time(), pass_id))
    _access_log_add("pass_revoked", "resident", f"Пропуск {item.get('code')} отозван",
                    apartment=item.get("apartment", ""), resident_username=item.get("resident_username", ""),
                    pass_id=pass_id)
    db.commit()
    return jsonify({"ok": True, "pass": _pass_json(one("SELECT * FROM guest_passes WHERE id=?", (pass_id,)))})


@app.get("/api/access/passes/verify")
def api_guest_pass_verify():
    _expire_guest_passes()
    code = (request.args.get("code") or "").strip().upper()
    if not code:
        return jsonify({"ok": False, "error": "code обязателен"}), 400
    item = one("SELECT * FROM guest_passes WHERE code=?", (code,))
    if not item:
        return jsonify({"ok": False, "error": "код не найден"}), 404
    state = _pass_state(item)
    return jsonify({
        "ok": state == "active",
        "state": state,
        "code": item["code"],
        "apartment": item.get("apartment"),
        "visitor_name": item.get("visitor_name"),
        "valid_until": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(item.get("valid_until") or 0)),
        "remaining_uses": max(0, int(item.get("max_uses") or 1) - int(item.get("used_count") or 0)),
    })


@app.post("/api/access/passes/use")
def api_guest_pass_use():
    _expire_guest_passes()
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"ok": False, "error": "code обязателен"}), 400
    item = one("SELECT * FROM guest_passes WHERE code=?", (code,))
    if not item:
        return jsonify({"ok": False, "error": "код не найден"}), 404
    state = _pass_state(item)
    if state != "active":
        return jsonify({"ok": False, "state": state, "error": "пропуск недействителен"}), 409
    db = get_db()
    used = int(item.get("used_count") or 0) + 1
    next_status = "used" if used >= int(item.get("max_uses") or 1) else "active"
    db.execute("UPDATE guest_passes SET used_count=?, status=? WHERE id=?", (used, next_status, item["id"]))
    db.execute("INSERT INTO guest_pass_uses (pass_id, ts, action, detail) VALUES (?, ?, 'use', ?)",
               (item["id"], time.time(), f"Проход по коду {code}"))
    _access_log_add("pass_used", "courier", f"Проход по коду {code}",
                    apartment=item.get("apartment", ""), resident_username=item.get("resident_username", ""),
                    pass_id=item["id"])
    db.commit()
    return jsonify({"ok": True, "state": next_status, "remaining_uses": max(
        0, int(item.get("max_uses") or 1) - used)})


def _appeal_json(row: dict, signatures: list | None = None) -> dict:
    item = dict(row)
    item["created_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.get("created_at") or 0))
    item["status_label"] = {"open": "Открыто", "in_progress": "В работе", "resolved": "Решено"}.get(
        item.get("status"), item.get("status"))
    if signatures is not None:
        item["signatures"] = signatures
    return item


@app.get("/api/access/appeals")
@login_required
def api_appeals():
    username = g.user["username"]
    items = rows(
        "SELECT a.*, "
        "(SELECT COUNT(*) FROM appeal_signatures s WHERE s.appeal_id=a.id) AS signature_count, "
        "EXISTS(SELECT 1 FROM appeal_signatures s WHERE s.appeal_id=a.id AND s.username=?) AS signed "
        "FROM appeals a ORDER BY a.updated_at DESC LIMIT 200",
        (username,),
    )
    result = []
    for item in items:
        result.append(_appeal_json(item))
    return jsonify({"appeals": result, "profile": _resident_record(username), "is_uk": _is_uk()})


@app.post("/api/access/appeals")
@login_required
def api_appeal_create():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    if not title:
        return jsonify({"error": "title обязателен"}), 400
    profile = _resident_record(g.user["username"])
    apartment = str(data.get("apartment") or profile.get("apartment") or "").strip()[:80]
    category = str(data.get("category") or "other").strip()[:40]
    now = time.time()
    db = get_db()
    cursor = db.execute(
        "INSERT INTO appeals (title, body, category, author_username, apartment, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
        (title[:200], body[:4000], category, g.user["username"], apartment, now, now),
    )
    db.execute(
        "INSERT OR IGNORE INTO appeal_signatures (appeal_id, username, apartment, created_at) VALUES (?, ?, ?, ?)",
        (cursor.lastrowid, g.user["username"], apartment, now),
    )
    db.commit()
    item = one("SELECT a.*, 1 AS signature_count, 1 AS signed FROM appeals a WHERE id=?", (cursor.lastrowid,))
    return jsonify({"ok": True, "appeal": _appeal_json(item)}), 201


@app.post("/api/access/appeals/<int:appeal_id>/join")
@login_required
def api_appeal_join(appeal_id: int):
    appeal = one("SELECT * FROM appeals WHERE id=?", (appeal_id,))
    if not appeal:
        return jsonify({"error": "not found"}), 404
    profile = _resident_record(g.user["username"])
    db = get_db()
    db.execute(
        "INSERT OR IGNORE INTO appeal_signatures (appeal_id, username, apartment, created_at) VALUES (?, ?, ?, ?)",
        (appeal_id, g.user["username"], profile.get("apartment") or "", time.time()),
    )
    db.execute("UPDATE appeals SET updated_at=? WHERE id=?", (time.time(), appeal_id))
    db.commit()
    count = one("SELECT COUNT(*) AS n FROM appeal_signatures WHERE appeal_id=?", (appeal_id,))["n"]
    return jsonify({"ok": True, "signature_count": count, "signed": True})


@app.post("/api/access/appeals/<int:appeal_id>/leave")
@login_required
def api_appeal_leave(appeal_id: int):
    appeal = one("SELECT * FROM appeals WHERE id=?", (appeal_id,))
    if not appeal:
        return jsonify({"error": "not found"}), 404
    if appeal.get("author_username") == g.user["username"]:
        return jsonify({"error": "автор не может отозвать подпись"}), 400
    db = get_db()
    db.execute("DELETE FROM appeal_signatures WHERE appeal_id=? AND username=?", (appeal_id, g.user["username"]))
    db.execute("UPDATE appeals SET updated_at=? WHERE id=?", (time.time(), appeal_id))
    db.commit()
    count = one("SELECT COUNT(*) AS n FROM appeal_signatures WHERE appeal_id=?", (appeal_id,))["n"]
    return jsonify({"ok": True, "signature_count": count, "signed": False})


@app.post("/api/access/appeals/<int:appeal_id>/status")
@admin_required
def api_appeal_status(appeal_id: int):
    appeal = one("SELECT * FROM appeals WHERE id=?", (appeal_id,))
    if not appeal:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    status = str(data.get("status") or "open")
    if status not in ("open", "in_progress", "resolved"):
        return jsonify({"error": "некорректный статус"}), 400
    resolution = str(data.get("resolution") or "").strip()[:2000]
    db = get_db()
    db.execute(
        "UPDATE appeals SET status=?, resolution=?, resolved_at=?, updated_at=? WHERE id=?",
        (status, resolution, time.time() if status == "resolved" else None, time.time(), appeal_id),
    )
    db.commit()
    item = one("SELECT a.*, (SELECT COUNT(*) FROM appeal_signatures s WHERE s.appeal_id=a.id) AS signature_count "
               "FROM appeals a WHERE a.id=?", (appeal_id,))
    return jsonify({"ok": True, "appeal": _appeal_json(item)})


@app.get("/api/access/appeals/<int:appeal_id>/signatures")
@admin_required
def api_appeal_signatures(appeal_id: int):
    items = rows("SELECT username, apartment, created_at FROM appeal_signatures WHERE appeal_id=? ORDER BY created_at",
                 (appeal_id,))
    return jsonify({"signatures": items})


@app.get("/api/ptz/capabilities")
@login_required
def api_ptz_capabilities():
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify({"cameras": get_ptz_capabilities(force)})


@app.post("/api/ptz/<camera_id>/<path:action>")
@admin_required
def api_ptz_command(camera_id: str, action: str):
    status, body = viewer_ptz_request(camera_id, action, request.get_json(silent=True) or {})
    return jsonify(body), status


def _relay_config() -> dict:
    configured = _automation_setting("automation_relays", {"relays": []})
    return configured if isinstance(configured, dict) else {"relays": []}


def _messaging_config() -> dict:
    configured = _automation_setting("automation_messaging", {"channels": []})
    return configured if isinstance(configured, dict) else {"channels": []}


def _automation_log(name: str, limit: int = 120) -> list[str]:
    path = AUTOMATION_LOG_DIR / name
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(limit, 500)):]
    except OSError:
        return []


def _viewer_archive_headers(extra: dict | None = None) -> dict:
    token = get_ingest_token()
    headers = {"X-VHS-Key": token, "X-VHS-Service": "security", "X-Ingest-Token": token} if token else {}
    if extra:
        headers.update(extra)
    return headers


def _viewer_archive_json(path: str, *, method: str = "GET", payload=None, params=None):
    base = get_viewer_url()
    token = get_ingest_token()
    if not base or not token:
        return None, (jsonify({"error": "Viewer URL или ключ интеграции не настроены"}), 503)
    try:
        response = requests.request(
            method, base + path, headers=_viewer_archive_headers(),
            json=payload, params=params, timeout=15,
        )
    except requests.RequestException as exc:
        return None, (jsonify({"error": f"Viewer недоступен: {exc}"}), 502)
    try:
        data = response.json()
    except ValueError:
        data = {"error": response.text[:500]}
    if not response.ok:
        return None, (jsonify(data if isinstance(data, dict) else {"error": data}),
                      response.status_code if response.status_code >= 400 else 502)
    return data, None


@app.get("/archive")
@login_required
def security_archive_page():
    return render_template("archive.html", user=g.user)


@app.get("/api/security/archive/status")
@login_required
def api_security_archive_status():
    data, error = _viewer_archive_json("/api/integration/archive/status")
    return error if error else jsonify(data)


@app.get("/api/security/archive/clips")
@login_required
def api_security_archive_clips():
    params = {key: request.args[key] for key in ("camera", "category", "date", "limit")
              if request.args.get(key)}
    data, error = _viewer_archive_json("/api/integration/archive/clips", params=params)
    return error if error else jsonify(data)


@app.get("/api/security/archive/config")
@admin_required
def api_security_archive_config_get():
    data, error = _viewer_archive_json("/api/integration/archive/config")
    return error if error else jsonify(data)


@app.post("/api/security/archive/config")
@admin_required
def api_security_archive_config_save():
    payload = request.get_json(silent=True) or {}
    data, error = _viewer_archive_json(
        "/api/integration/archive/config", method="POST",
        payload={"archive": payload.get("archive", payload)},
    )
    return error if error else jsonify(data)


@app.get("/api/security/archive/file/<path:relative>")
@login_required
def api_security_archive_file(relative: str):
    base = get_viewer_url()
    token = get_ingest_token()
    if not base or not token:
        abort(404)
    headers = _viewer_archive_headers()
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    try:
        upstream = requests.get(
            base + "/api/integration/archive/file/" + quote(relative, safe="/"),
            headers=headers, stream=True, timeout=30,
        )
    except requests.RequestException:
        abort(502)
    if not upstream.ok:
        abort(upstream.status_code if upstream.status_code in (401, 403, 404, 416) else 502)
    out_headers = {}
    for name in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified"):
        if upstream.headers.get(name):
            out_headers[name] = upstream.headers[name]
    return Response(
        stream_with_context(upstream.iter_content(chunk_size=64 * 1024)),
        status=upstream.status_code,
        content_type=upstream.headers.get("Content-Type", "video/mp4"),
        headers=out_headers,
        direct_passthrough=True,
    )


@app.get("/automation")
@admin_required
def automation_page():
    return render_template("automation.html")


@app.get("/api/automation/relays")
@admin_required
def api_automation_relays():
    return jsonify({"relays": _relay_config().get("relays", [])})


@app.post("/api/automation/relays")
@admin_required
def api_automation_relays_save():
    payload = request.get_json(silent=True) or {}
    relays = payload.get("relays")
    if not isinstance(relays, list):
        return jsonify({"error": "relays должен быть списком"}), 400
    clean = []
    for item in relays:
        if not isinstance(item, dict):
            continue
        relay = dict(item)
        relay["id"] = str(relay.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", relay["id"] or ""):
            continue
        clean.append(relay)
    _save_automation_setting("automation_relays", {"relays": clean})
    reload_automation()
    return jsonify({"ok": True, "relays": clean})


@app.post("/api/automation/relays/<relay_id>/test")
@admin_required
def api_automation_relay_test(relay_id: str):
    relay, _ = _automation_managers()
    return jsonify(relay.test_relay(relay_id))


@app.get("/api/automation/relays/log")
@admin_required
def api_automation_relay_log():
    return jsonify({"lines": _automation_log("relay.log")})


@app.get("/api/automation/channels")
@admin_required
def api_automation_channels():
    return jsonify({"channels": _messaging_config().get("channels", [])})


@app.post("/api/automation/channels")
@admin_required
def api_automation_channels_save():
    payload = request.get_json(silent=True) or {}
    channels = payload.get("channels")
    if not isinstance(channels, list):
        return jsonify({"error": "channels должен быть списком"}), 400
    clean = []
    for item in channels:
        if not isinstance(item, dict):
            continue
        channel = dict(item)
        channel["id"] = str(channel.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", channel["id"] or ""):
            continue
        if channel.get("type") not in ("telegram", "max", "webhook"):
            channel["type"] = "telegram"
        clean.append(channel)
    _save_automation_setting("automation_messaging", {"channels": clean})
    reload_automation()
    return jsonify({"ok": True, "channels": clean})


@app.post("/api/automation/channels/<channel_id>/test")
@admin_required
def api_automation_channel_test(channel_id: str):
    _, messaging = _automation_managers()
    return jsonify(messaging.test_channel(channel_id))


@app.get("/api/automation/channels/log")
@admin_required
def api_automation_channel_log():
    return jsonify({"lines": _automation_log("messages.log")})


@app.context_processor
def _inject():
    return {
        "user": _current_user(),
        "streamer_url": get_streamer_url(),
        "viewer_url": get_viewer_url(),
        "auth_enabled": AUTH_ENABLED,
        "app_name": APP_NAME,
        "app_version": __version__,
        "app_author": __author__,
        "app_footer": APP_FOOTER,
    }



@app.get("/sso")
def sso_entry():
    """Вход в Security по подписанной ссылке из Streamer."""
    data = vhs_sso.load_token(SSO_SECRET, request.args.get("token", ""))
    if not data:
        return redirect(url_for("login"))
    session["user"] = {"username": data["username"], "role": data.get("role", "admin"), "sso": True}
    session["portal_floor"] = data.get("floor")
    session["portal_apartment"] = data.get("apartment")
    return redirect(url_for("index"))






@app.get("/api/geocode")
@admin_required
def api_geocode():
    """Поиск координат по адресу через Nominatim (OSM)."""
    query = (request.args.get("q") or "").strip()
    if len(query) < 3:
        return jsonify({"items": []})
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": query,
                "format": "jsonv2",
                "limit": 5,
                "accept-language": "ru",
                "addressdetails": 1,
            },
            headers={
                "User-Agent": "VHS-Security/1.2 (+https://github.com/andrey-geben/VHS-Security)",
            },
            timeout=10,
        )
        response.raise_for_status()
        items = []
        for item in response.json():
            items.append({
                "name": item.get("display_name") or "",
                "lat": item.get("lat"),
                "lon": item.get("lon"),
                "type": item.get("type") or "",
            })
        return jsonify({"items": items})
    except Exception as exc:
        return jsonify({"items": [], "error": str(exc)})


@app.get("/mobile")
@login_required
def mobile_page():
    cameras = rows(
        "SELECT c.id, c.name, c.camera_ref, c.stream_url, c.placed, f.name AS floor_name "
        "FROM cameras c LEFT JOIN floors f ON f.id=c.floor_id "
        "WHERE c.stream_url IS NOT NULL AND c.stream_url != '' "
        "ORDER BY f.level, c.name"
    )
    return render_template("mobile.html", cameras=cameras)


@app.get("/sw.js")
def service_worker():
    data = (Path(app.static_folder) / "sw.js").read_bytes()
    response = Response(data, mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/wizard")
@admin_required
def wizard():
    """Пошаговый мастер настройки объекта."""
    db = get_db()
    building = db.execute(
        "SELECT * FROM buildings WHERE kind='building' ORDER BY id LIMIT 1"
    ).fetchone()
    if not building:
        db.execute("INSERT INTO buildings (name, address) VALUES ('Объект', '')")
        db.commit()
        building = db.execute(
            "SELECT * FROM buildings WHERE kind='building' ORDER BY id LIMIT 1"
        ).fetchone()

    floors = [dict(row) for row in db.execute(
        "SELECT * FROM floors WHERE building_id=? ORDER BY level, id", (building["id"],)
    )]
    cameras = [dict(row) for row in db.execute("SELECT * FROM cameras ORDER BY name")]
    floor_names = {row["id"]: row["name"] for row in floors}
    for camera in cameras:
        camera["floor_name"] = floor_names.get(camera.get("floor_id"), "")
    by_floor = {}
    for camera in cameras:
        by_floor.setdefault(camera.get("floor_id"), []).append(camera)
    for floor in floors:
        floor["cameras"] = by_floor.get(floor["id"], [])

    try:
        step = max(1, min(4, int(request.args.get("step") or 1)))
    except ValueError:
        step = 1

    words = {
        "первый": 1, "второй": 2, "третий": 3, "четвертый": 4, "четвёртый": 4,
        "пятый": 5, "шестой": 6, "седьмой": 7, "восьмой": 8, "девятый": 9,
        "десятый": 10, "одиннадцатый": 11, "двенадцатый": 12, "тринадцатый": 13,
        "четырнадцатый": 14, "пятнадцатый": 15, "шестнадцатый": 16,
        "семнадцатый": 17, "восемнадцатый": 18, "девятнадцатый": 19, "двадцатый": 20,
    }
    numbers = []
    for floor in floors:
        name = (floor.get("name") or "").lower()
        match = re.search(r"(\d+)", name)
        if match:
            numbers.append(int(match.group(1)))
            continue
        for word, value in words.items():
            if word in name:
                numbers.append(value)
                break
    suggestion_text = "Выберите этаж-образец и количество копий."
    suggest_start = (max(numbers) + 1) if numbers else 2
    suggest_count = 1
    if numbers:
        biggest = max(numbers)
        missing = [n for n in range(1, biggest + 1) if n not in numbers]
        if missing:
            ranges = []
            start = missing[0]
            previous = missing[0]
            for number in missing[1:]:
                if number == previous + 1:
                    previous = number
                    continue
                ranges.append((start, previous))
                start = previous = number
            ranges.append((start, previous))
            parts = []
            for first, last in ranges:
                parts.append(str(first) if first == last else "%d–%d" % (first, last))
            suggestion_text = "Обнаружены пропуски: %s. Предлагаю создать %d копий с номерами %s." % (
                ", ".join(parts), len(missing),
                ", ".join(str(n) for n in missing),
            )
            suggest_start = missing[0]
            suggest_count = len(missing)
        else:
            suggestion_text = "Все номера заполнены, последний — %d. Предлагаю добавить №%d." % (
                biggest, biggest + 1,
            )
            suggest_start = biggest + 1
            suggest_count = 1

    return render_template(
        "wizard.html",
        step=step,
        building=dict(building),
        floors=floors,
        cameras=cameras,
        streamer_url=get_streamer_url(),
        has_streamer_token=bool(get_streamer_token()),
        suggestion_text=suggestion_text,
        suggest_start=suggest_start,
        suggest_count=suggest_count,
        error=(request.args.get("error") or "").strip(),
    )


@app.post("/wizard/object")
@admin_required
def wizard_object():
    name = (request.form.get("name") or "").strip()
    address = (request.form.get("address") or "").strip()
    try:
        center_lat = float(request.form.get("center_lat") or 0)
        center_lon = float(request.form.get("center_lon") or 0)
        geo_zoom = int(request.form.get("geo_zoom") or 16)
    except ValueError:
        center_lat, center_lon, geo_zoom = 0.0, 0.0, 16

    db = get_db()
    building = db.execute("SELECT id FROM buildings WHERE kind='building' ORDER BY id LIMIT 1").fetchone()
    if building:
        db.execute(
            "UPDATE buildings SET name=?, address=?, center_lat=?, center_lon=?, geo_zoom=? WHERE id=?",
            (name or "Объект", address, center_lat, center_lon, geo_zoom, building["id"]),
        )
    else:
        db.execute(
            "INSERT INTO buildings (name, address, center_lat, center_lon, geo_zoom) VALUES (?,?,?,?,?)",
            (name or "Объект", address, center_lat, center_lon, geo_zoom),
        )

    streamer_url = (request.form.get("streamer_url") or "").strip().rstrip("/")
    streamer_token = (request.form.get("streamer_token") or "").strip()
    if not streamer_token:
        row = get_db().execute("SELECT value FROM settings WHERE key='streamer_token'").fetchone()
        streamer_token = (row["value"] if row else "") or ""
    for key, value in (("streamer_url", streamer_url), ("streamer_token", streamer_token)):
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
        )
    db.commit()

    if streamer_url:
        if not streamer_token.isascii():
            bad = [ch for ch in streamer_token if not ch.isascii()][:3]
            return redirect(url_for(
                "wizard", step=1,
                error="Ключ содержит недопустимые символы (%s). Скопируйте ключ заново при английской раскладке." % ", ".join(bad),
            ))
        if not streamer_url.isascii():
            return redirect(url_for(
                "wizard", step=1,
                error="Адрес Streamer содержит недопустимые символы. Укажите адрес латиницей, например http://192.168.1.106:8100",
            ))
        try:
            check = requests.get(
                streamer_url + "/api/integration/streams",
                headers={"X-VHS-Key": streamer_token},
                timeout=8,
            )
            if check.status_code != 200:
                return redirect(url_for(
                    "wizard", step=1,
                    error="Streamer отклонил ключ (HTTP %s). Проверьте ключ интеграции." % check.status_code,
                ))
        except UnicodeEncodeError:
            return redirect(url_for(
                "wizard", step=1,
                error="Ключ или адрес содержат не-ASCII символы. Скопируйте ключ заново при английской раскладке.",
            ))
        except Exception as exc:
            return redirect(url_for(
                "wizard", step=1, error="Streamer недоступен: %s" % exc,
            ))
        try:
            sync_streamer_streams(_default_floor_id())
        except Exception as exc:
            return redirect(url_for(
                "wizard", step=1, error="Ошибка импорта камер: %s" % exc,
            ))
    return redirect(url_for("wizard", step=2))


def _wizard_save_plan(floor_id: int, file):
    if not file or not file.filename:
        return
    ext = Path(file.filename).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
        abort(400)
    filename = "%d-%s%s" % (floor_id, uuid.uuid4().hex, ext)
    file.save(str(PLAN_DIR / filename))
    db = get_db()
    db.execute("UPDATE floors SET plan_filename=? WHERE id=?", (filename, floor_id))
    db.commit()


@app.post("/wizard/floor")
@admin_required
def wizard_floor():
    db = get_db()
    building_id = request.form.get("building_id", type=int)
    if not building_id:
        row = db.execute("SELECT id FROM buildings WHERE kind='building' ORDER BY id LIMIT 1").fetchone()
        building_id = row["id"] if row else None
    name = (request.form.get("name") or "").strip()
    level = request.form.get("level", type=int) or 1
    if building_id and name:
        db.execute(
            "INSERT INTO floors (building_id, name, level) VALUES (?,?,?)",
            (building_id, name, level),
        )
        db.commit()
        floor_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        _wizard_save_plan(floor_id, request.files.get("plan"))
    return redirect(url_for("wizard", step=2))


@app.post("/wizard/floor/<int:floor_id>/duplicate-many")
@admin_required
def wizard_floor_duplicate_many(floor_id: int):
    """Создать N копий этажа: план, масштаб, стены и зоны; имена по шаблону."""
    db = get_db()
    floor = db.execute("SELECT * FROM floors WHERE id=?", (floor_id,)).fetchone()
    if not floor:
        abort(404)
    try:
        count = int(request.form.get("count") or 1)
    except ValueError:
        count = 1
    count = max(1, min(50, count))
    template = (request.form.get("name_tpl") or "").strip() or (floor["name"] + " {n}")
    try:
        start = int(request.form.get("start") or 1)
    except ValueError:
        start = 1
    start = max(1, min(500, start))
    max_level = db.execute(
        "SELECT MAX(level) FROM floors WHERE building_id=?", (floor["building_id"],)
    ).fetchone()[0]
    level = int(max_level if max_level is not None else floor["level"] or 0)
    source_plan = floor["plan_filename"] or ""
    created = []
    for index in range(1, count + 1):
        number = start + index - 1
        name = template.replace("{n}", str(number)) if "{n}" in template else "%s %d" % (template, number)
        level += 1
        plan_filename = ""
        if source_plan:
            ext = Path(source_plan).suffix.lower() or ".png"
            target_name = "copy-%s%s" % (uuid.uuid4().hex, ext)
            try:
                (PLAN_DIR / target_name).write_bytes((PLAN_DIR / source_plan).read_bytes())
                plan_filename = target_name
            except OSError:
                plan_filename = ""
        db.execute(
            "INSERT INTO floors (building_id, name, level, plan_filename, plan_width, plan_height, "
            "real_width_m, walls_json) VALUES (?,?,?,?,?,?,?,?)",
            (
                floor["building_id"], name, level, plan_filename,
                floor["plan_width"] or 0, floor["plan_height"] or 0,
                floor["real_width_m"] or 0, floor["walls_json"] or "[]",
            ),
        )
        new_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        for zone in db.execute("SELECT * FROM zones WHERE floor_id=?", (floor_id,)).fetchall():
            db.execute(
                "INSERT INTO zones (floor_id, name, geometry_json, armed, schedule_enabled, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (new_id, zone["name"], zone["geometry_json"] or "[]", 0, 0, time.time()),
            )
        created.append(name)
    db.commit()
    return redirect(url_for("wizard", step=2))


@app.post("/wizard/floor/<int:floor_id>/duplicate")
@admin_required
def wizard_floor_duplicate(floor_id: int):
    """Создать копию этажа: тот же план, масштаб, стены и зоны, другое имя."""
    db = get_db()
    floor = db.execute("SELECT * FROM floors WHERE id=?", (floor_id,)).fetchone()
    if not floor:
        abort(404)
    name = (request.form.get("name") or "").strip() or ("Копия " + floor["name"])
    max_level = db.execute(
        "SELECT MAX(level) FROM floors WHERE building_id=?", (floor["building_id"],)
    ).fetchone()[0]
    level = (max_level if max_level is not None else floor["level"] or 0) + 1
    plan_filename = floor["plan_filename"] or ""
    if plan_filename:
        source = PLAN_DIR / plan_filename
        ext = Path(plan_filename).suffix.lower() or ".png"
        target_name = "copy-%s%s" % (uuid.uuid4().hex, ext)
        try:
            (PLAN_DIR / target_name).write_bytes(source.read_bytes())
            plan_filename = target_name
        except OSError:
            plan_filename = ""
    db.execute(
        "INSERT INTO floors (building_id, name, level, plan_filename, plan_width, plan_height, "
        "real_width_m, walls_json) VALUES (?,?,?,?,?,?,?,?)",
        (
            floor["building_id"], name, level, plan_filename,
            floor["plan_width"] or 0, floor["plan_height"] or 0,
            floor["real_width_m"] or 0, floor["walls_json"] or "[]",
        ),
    )
    new_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    for zone in db.execute("SELECT * FROM zones WHERE floor_id=?", (floor_id,)).fetchall():
        db.execute(
            "INSERT INTO zones (floor_id, name, geometry_json, armed, schedule_enabled, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (new_id, zone["name"], zone["geometry_json"] or "[]", 0, 0, time.time()),
        )
    db.commit()
    return redirect(url_for("wizard", step=2))


@app.post("/wizard/floor/<int:floor_id>/edit")
@admin_required
def wizard_floor_edit(floor_id: int):
    name = (request.form.get("name") or "").strip()
    level = request.form.get("level", type=int)
    db = get_db()
    if name:
        db.execute("UPDATE floors SET name=? WHERE id=?", (name, floor_id))
    if level is not None:
        db.execute("UPDATE floors SET level=? WHERE id=?", (level, floor_id))
    db.commit()
    return redirect(url_for("wizard", step=2))


@app.post("/wizard/floor/<int:floor_id>/plan")
@admin_required
def wizard_floor_plan(floor_id: int):
    _wizard_save_plan(floor_id, request.files.get("plan"))
    return redirect(url_for("wizard", step=2))


@app.post("/wizard/camera-floor")
@admin_required
def wizard_camera_floor():
    camera_id = request.form.get("camera_id", type=int)
    floor_id = request.form.get("floor_id", type=int)
    if camera_id and floor_id:
        db = get_db()
        db.execute("UPDATE cameras SET floor_id=? WHERE id=?", (floor_id, camera_id))
        db.commit()
    return ("", 204)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        authenticated = _authenticate(username, password)
        if authenticated:
            session.clear()
            session["user"] = authenticated
            csrf_token()
            nxt = request.args.get("next") or url_for("index")
            response = redirect(nxt if nxt.startswith("/") else url_for("index"))
            return vhs_sso.set_cookie(response, SSO_SECRET, username, authenticated["role"])
        error = "Неверный логин или пароль."
    csrf_token()
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return vhs_sso.clear_cookie(redirect(url_for("login")))


@app.route("/api/sync", methods=["POST"])
@admin_required
def api_sync():
    floor_id = int((request.get_json(silent=True) or {}).get("floor_id") or _default_floor_id())
    # Камеры и живые потоки — только из дублированных потоков Streamer.
    streams, stream_error = sync_streamer_streams(floor_id)
    ensure_streamer_stream_urls(force=True)
    # Журнал: Streamer — всегда, Viewer — дополнительно, если он онлайн.
    viewer_events, event_error = sync_viewer_events_only(floor_id)
    streamer_events, event_source, viewer_warning = 0, "viewer", ""
    warnings = [
        e for e in (stream_error, event_error, viewer_warning) if e
    ]
    return jsonify({
        "ok": not stream_error and not event_error,
        "cameras": streams,
        "cameras_removed": 0,
        "viewer_cameras_removed": 0,
        "duplicate_cameras_removed": 0,
        "streams": streams,
        "streamer_events": streamer_events,
        "viewer_events": viewer_events,
        "event_source": event_source,
        "warnings": warnings,
    })


@app.route("/api/state")
@login_required
def api_state():
    ensure_streamer_stream_urls()
    floor_id = request.args.get("floor_id", type=int) or _default_floor_id()
    floor = one(
        "SELECT f.*, b.name AS building_name, b.kind AS building_kind, "
        "b.center_lat AS building_center_lat, b.center_lon AS building_center_lon, "
        "b.geo_zoom AS building_geo_zoom FROM floors f "
        "JOIN buildings b ON b.id=f.building_id WHERE f.id=?", (floor_id,)
    )
    if not floor:
        return jsonify({"error": "floor not found"}), 404
    portal_floor = _portal_floor_level()
    if portal_floor is not None and not _camera_floor_allowed(floor.get("level")):
        own = one("SELECT * FROM floors WHERE level=? ORDER BY id LIMIT 1", (portal_floor,))
        if own:
            floor = own
    floors = rows(
        "SELECT f.id, f.name, f.level, f.building_id, f.plan_filename, b.name AS building_name "
        "FROM floors f JOIN buildings b ON b.id=f.building_id "
        "ORDER BY b.id, f.level, f.id"
    )
    return jsonify({
        "floor": floor_payload(floor, include_events=True),
        "floors": floors,
        "buildings": rows("SELECT id, name, kind FROM buildings ORDER BY name"),
        "holidays": rows("SELECT * FROM holidays ORDER BY date"),
        "streamer_url": get_streamer_url(),
        "viewer_url": get_viewer_url(),
        "event_source": get_app_setting("event_source", ""),
        "event_source_ts": get_app_setting("event_source_ts", ""),
    })


@app.route("/api/events")
@login_required
def api_events():
    floor_id = request.args.get("floor_id", type=int) or _default_floor_id()
    sql = (
        "SELECT e.*, c.name AS camera_name, c.floor_id AS camera_floor_id, "
        "c.zone_id AS camera_zone_id, z.name AS zone_name, "
        "a.id AS alarm_id, a.status AS alarm_status FROM events e "
        "LEFT JOIN cameras c ON c.id=e.camera_id "
        "LEFT JOIN zones z ON z.id=c.zone_id "
        "LEFT JOIN alarms a ON a.event_id=e.id "
        "WHERE (c.floor_id=? OR c.floor_id IS NULL)"
    )
    params = [floor_id]
    sql += " ORDER BY e.ts DESC LIMIT 100"
    return jsonify({"events": [_event_with_snapshot(e) for e in rows(sql, params)]})


@app.get("/api/alarms")
@login_required
def api_alarms():
    status = request.args.get("status", "active")
    if status not in ("active", "resolved", "all"):
        status = "active"
    sql = (
        "SELECT a.*, c.name AS camera_name FROM alarms a "
        "LEFT JOIN cameras c ON c.id=a.camera_id"
    )
    params = ()
    if status != "all":
        sql += " WHERE a.status=?"
        params = (status,)
    sql += " ORDER BY a.created_at DESC LIMIT 200"
    return jsonify({"alarms": rows(sql, params)})


@app.get("/api/events/<int:event_id>/clip")
@login_required
def api_event_clip(event_id: int):
    """Проксирование клипа архива Viewer для события журнала."""
    event = one("SELECT * FROM events WHERE id=?", (event_id,))
    if not event:
        return jsonify({"error": "not found"}), 404
    try:
        metadata = json.loads(event.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    ref = str(metadata.get("camera_ref") or "")
    candidates = [str(metadata.get("camera_id") or ""), ref, (ref + "_s1") if ref else ""]
    ts = metadata.get("ts") or event.get("ts") or 0
    if not any(candidates) or not get_viewer_url() or not get_ingest_token():
        return jsonify({"error": "viewer not configured"}), 503
    response = None
    bases = [get_viewer_url()]
    if "127.0.0.1" not in get_viewer_url():
        bases.append("http://127.0.0.1:8200")
    for base in bases:
      for stream in [item for item in candidates if item]:
        try:
            candidate = requests.get(
                f"{base}/api/integration/clip",
                params={"stream": stream, "ts": ts, "window": 600},
                headers={"X-VHS-Key": get_ingest_token(), "X-Ingest-Token": get_ingest_token(),
                         "X-VHS-Service": "security"},
                timeout=30,
            )
        except requests.RequestException:
            continue
        if candidate.ok:
            response = candidate
            break
      if response is not None:
          break
    if response is None:
        return jsonify({"error": "clip not found"}), 404
    return app.response_class(response.content, status=200, mimetype="video/mp4")


@app.get("/api/events/<int:event_id>/snapshot")
@login_required
def api_event_snapshot(event_id: int):
    event = one("SELECT * FROM events WHERE id=?", (event_id,))
    if not event:
        return jsonify({"error": "not found"}), 404
    try:
        metadata = json.loads(event.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    path = str(metadata.get("snapshot") or "") if isinstance(metadata, dict) else ""
    if not path:
        return jsonify({"error": "snapshot not found"}), 404
    if not get_viewer_url() or not get_ingest_token():
        return jsonify({"error": "viewer not configured"}), 503
    try:
        response = requests.get(
            f"{get_viewer_url()}/api/integration/snapshot/{quote(path, safe='/')}",
            headers={"X-VHS-Key": get_ingest_token(), "X-VHS-Service": "security", "X-Ingest-Token": get_ingest_token()}, timeout=10,
        )
    except requests.RequestException as exc:
        return jsonify({"error": str(exc)}), 502
    if not response.ok:
        return jsonify({"error": "viewer snapshot error"}), 404
    return app.response_class(
        response.content,
        status=200,
        mimetype=response.headers.get("Content-Type", "image/jpeg"),
    )


@app.post("/api/events/clear")
@login_required
def api_clear_events():
    """Очистка оперативного журнала. all=1 — весь журнал, иначе текущий этаж."""
    if (getattr(g, "user", None) or {}).get("role") != "admin":
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(silent=True) or {}
    clear_all = bool(data.get("all"))
    if clear_all:
        cursor = get_db().execute("DELETE FROM events")
    else:
        floor_id = int(data.get("floor_id") or _default_floor_id())
        cursor = get_db().execute(
            "DELETE FROM events WHERE camera_id IN (SELECT id FROM cameras WHERE floor_id=?) "
            "OR camera_id IS NULL",
            (floor_id,),
        )
    get_db().commit()
    return jsonify({"ok": True, "deleted": cursor.rowcount, "all": clear_all})


@app.post("/api/zones/<int:zone_id>/arm")
@admin_required
def api_arm_zone(zone_id: int):
    data = request.get_json(silent=True) or {}
    armed = 1 if data.get("armed") else 0
    get_db().execute("UPDATE zones SET armed=? WHERE id=?", (armed, zone_id))
    get_db().commit()
    return jsonify({"ok": True, "armed": bool(armed)})


@app.get("/api/zones/<int:zone_id>/schedule")
@admin_required
def api_get_zone_schedule(zone_id: int):
    zone = one("SELECT * FROM zones WHERE id=?", (zone_id,))
    if not zone:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "zone": zone,
        "rules": rows("SELECT * FROM zone_schedules WHERE zone_id=? ORDER BY weekday", (zone_id,)),
        "holidays": rows("SELECT * FROM holidays ORDER BY date"),
    })


@app.post("/api/zones/<int:zone_id>/schedule")
@admin_required
def api_set_zone_schedule(zone_id: int):
    data = request.get_json(silent=True) or {}
    rules = data.get("rules") or []
    if not isinstance(rules, list):
        return jsonify({"error": "invalid rules"}), 400
    db = get_db()
    db.execute("DELETE FROM zone_schedules WHERE zone_id=?", (zone_id,))
    for rule in rules:
        try:
            weekday = int(rule.get("weekday"))
        except (TypeError, ValueError):
            continue
        if weekday not in range(1, 8) or not rule.get("enabled", True):
            continue
        arm = str(rule.get("arm_time") or "")
        disarm = str(rule.get("disarm_time") or "")
        if _parse_hhmm(arm) is None or _parse_hhmm(disarm) is None:
            continue
        db.execute(
            "INSERT INTO zone_schedules (zone_id, weekday, arm_time, disarm_time, enabled) "
            "VALUES (?, ?, ?, ?, 1)", (zone_id, weekday, arm, disarm),
        )
    mode = str(data.get("holiday_mode") or "weekday")
    if mode not in ("weekday", "weekend", "custom", "disarmed"):
        mode = "weekday"
    db.execute(
        "UPDATE zones SET schedule_enabled=?, holiday_mode=?, weekend_arm_time=?, "
        "weekend_disarm_time=?, holiday_arm_time=?, holiday_disarm_time=? WHERE id=?",
        (
            1 if data.get("enabled") else 0, mode,
            str(data.get("weekend_arm_time") or ""),
            str(data.get("weekend_disarm_time") or ""),
            str(data.get("holiday_arm_time") or ""),
            str(data.get("holiday_disarm_time") or ""),
            zone_id,
        ),
    )
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/cameras/<int:camera_id>/schedule")
@admin_required
def api_get_schedule(camera_id: int):
    camera = one("SELECT * FROM cameras WHERE id=?", (camera_id,))
    if not camera:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "enabled": bool(camera.get("guard_schedule_enabled")),
        "rules": rows("SELECT * FROM camera_schedules WHERE camera_id=? ORDER BY weekday", (camera_id,)),
        "holidays": rows("SELECT * FROM holidays ORDER BY date"),
    })


@app.post("/api/cameras/<int:camera_id>/schedule")
@admin_required
def api_set_schedule(camera_id: int):
    data = request.get_json(silent=True) or {}
    rules = data.get("rules") or []
    if not isinstance(rules, list):
        return jsonify({"error": "invalid rules"}), 400
    db = get_db()
    db.execute("DELETE FROM camera_schedules WHERE camera_id=?", (camera_id,))
    for rule in rules:
        try:
            weekday = int(rule.get("weekday"))
        except (TypeError, ValueError):
            continue
        if weekday not in range(1, 8) or not rule.get("enabled", True):
            continue
        arm = str(rule.get("arm_time") or "")
        disarm = str(rule.get("disarm_time") or "")
        if _parse_hhmm(arm) is None or _parse_hhmm(disarm) is None:
            continue
        db.execute(
            "INSERT OR REPLACE INTO camera_schedules (camera_id, weekday, arm_time, disarm_time, enabled) "
            "VALUES (?, ?, ?, ?, 1)",
            (camera_id, weekday, arm, disarm),
        )
    alarm_types = data.get("alarm_types")
    if isinstance(alarm_types, list):
        allowed = sorted({str(x).lower() for x in alarm_types if str(x).lower() in ALARM_TYPES})
        db.execute(
            "UPDATE cameras SET alarm_types_json=? WHERE id=?",
            (json.dumps(allowed), camera_id),
        )
    db.execute(
        "UPDATE cameras SET guard_schedule_enabled=? WHERE id=?",
        (1 if data.get("enabled") else 0, camera_id),
    )
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/holidays")
@login_required
def api_holidays():
    return jsonify({"holidays": rows("SELECT * FROM holidays ORDER BY date")})


@app.post("/api/holidays")
@admin_required
def api_add_holiday():
    data = request.get_json(silent=True) or {}
    date = str(data.get("date") or "").strip()
    name = str(data.get("name") or "").strip()
    try:
        from datetime import datetime as _dt
        _dt.strptime(date, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "invalid date"}), 400
    get_db().execute(
        "INSERT OR REPLACE INTO holidays (date, name, enabled) VALUES (?, ?, 1)",
        (date, name),
    )
    get_db().commit()
    return jsonify({"ok": True})


@app.delete("/api/holidays/<int:holiday_id>")
@admin_required
def api_delete_holiday(holiday_id: int):
    get_db().execute("DELETE FROM holidays WHERE id=?", (holiday_id,))
    get_db().commit()
    return jsonify({"ok": True})


@app.post("/api/cameras/<int:camera_id>/arm")
@admin_required
def api_arm_camera(camera_id: int):
    data = request.get_json(silent=True) or {}
    armed = 1 if data.get("armed") else 0
    get_db().execute("UPDATE cameras SET armed=? WHERE id=?", (armed, camera_id))
    get_db().commit()
    return jsonify({"ok": True, "armed": bool(armed)})


@app.route("/api/cameras/<int:camera_id>/position", methods=["POST"])
@admin_required
def api_position(camera_id: int):
    data = request.get_json(silent=True) or {}
    try:
        x = max(0.0, min(100.0, float(data.get("x"))))
        y = max(0.0, min(100.0, float(data.get("y"))))
        angle = float(data.get("angle", 0))
        fov = max(10.0, min(180.0, float(data.get("fov", 70))))
        view_range = max(5.0, min(100.0, float(data.get("view_range", 35))))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid position"}), 400
    get_db().execute(
        "UPDATE cameras SET x=?, y=?, angle=?, fov=?, view_range=?, placed=1 WHERE id=?",
        (x, y, angle, fov, view_range, camera_id),
    )
    db = get_db()
    db.commit()
    row = db.execute("SELECT floor_id FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if row and row["floor_id"]:
        _auto_link_camera_zone(db, camera_id, row["floor_id"])
    warning = ""
    camera = db.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if camera and camera["zone_id"]:
        zone = db.execute("SELECT * FROM zones WHERE id=?", (camera["zone_id"],)).fetchone()
        if zone:
            try:
                points = json.loads(zone["geometry_json"] or "[]")
            except ValueError:
                points = []
            if points and not _camera_sees_zone(dict(camera), points):
                warning = "Камера вышла из зоны «%s»: она больше не видит её контур." % zone["name"]
    return jsonify({"ok": True, "warning": warning, "out_of_zone": bool(warning)})


@app.route("/api/cameras", methods=["POST"])
@admin_required
def api_add_camera():
    data = request.get_json(silent=True) or {}
    ref = str(data.get("camera_ref") or "").strip()
    name = str(data.get("name") or ref).strip()
    floor_id = int(data.get("floor_id") or _default_floor_id())
    if not ref:
        return jsonify({"error": "camera_ref required"}), 400
    camera = _camera_for_ref(ref, name, data.get("source_url") or get_streamer_url() or "manual", floor_id)
    get_db().execute("UPDATE cameras SET placed=1 WHERE id=?", (camera["id"],))
    get_db().commit()
    return jsonify({"ok": True})


@app.route("/api/cameras/<int:camera_id>", methods=["DELETE"])
@admin_required
def api_delete_camera(camera_id: int):
    get_db().execute("DELETE FROM cameras WHERE id=?", (camera_id,))
    get_db().commit()
    return jsonify({"ok": True})


# ----------------------------------------------------------------------
# Планы, здания, этажи
# ----------------------------------------------------------------------
@app.route("/plans/<path:filename>")
@login_required
def plan_file(filename):
    return send_from_directory(PLAN_DIR, filename)


@app.post("/api/floors/<int:floor_id>/walls")
@admin_required
def api_floor_walls(floor_id: int):
    payload = request.get_json(silent=True) or {}
    walls = payload.get("walls")
    if not isinstance(walls, list) or len(walls) > 200:
        return jsonify({"error": "invalid walls"}), 400
    clean = []
    for wall in walls:
        if not isinstance(wall, (list, tuple)) or len(wall) != 4:
            return jsonify({"error": "wall must be [x1,y1,x2,y2]"}), 400
        try:
            x1, y1, x2, y2 = [max(0.0, min(100.0, float(v))) for v in wall]
        except (TypeError, ValueError):
            return jsonify({"error": "wall must be numeric"}), 400
        if abs(x1 - x2) + abs(y1 - y2) >= 0.5:
            clean.append([round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)])
    get_db().execute("UPDATE floors SET walls_json=? WHERE id=?", (json.dumps(clean), floor_id))
    get_db().commit()
    return jsonify({"ok": True, "walls": clean})


@app.route("/settings")
@admin_required
def settings():
    if request.args.get("tab") == "map":
        return render_template(
            "map_setup.html",
            active_tab="map",
            geo_provider=get_app_setting("geo_map_provider", GEO_MAP_PROVIDER),
            yandex_key=get_app_setting("yandex_maps_api_key", YANDEX_MAPS_API_KEY),
            geo_center=_geo_center(),
        )
    buildings = rows("SELECT * FROM buildings ORDER BY id")
    territories = [b for b in buildings if b.get("kind") == "territory"]
    objects = [b for b in buildings if b.get("kind") != "territory"]
    floors = rows(
        "SELECT f.*, b.name AS building_name, b.object_type AS building_type FROM floors f "
        "JOIN buildings b ON b.id=f.building_id ORDER BY b.id, f.level"
    )
    cameras = rows(
        "SELECT c.*, f.name AS floor_name, f.building_id AS building_id, z.name AS zone_name FROM cameras c "
        "JOIN floors f ON f.id=c.floor_id LEFT JOIN zones z ON z.id=c.zone_id "
        "ORDER BY c.name"
    )
    users = rows("SELECT id, username, role, active, created_at FROM users ORDER BY id")
    holidays = rows("SELECT * FROM holidays ORDER BY date")
    zones = rows(
        "SELECT z.*, (SELECT COUNT(*) FROM cameras c WHERE c.zone_id=z.id) AS camera_count "
        "FROM zones z ORDER BY z.floor_id, z.name"
    )
    notify = notifications.load_settings()
    jobs = rows(
        "SELECT j.*, a.title AS alarm_title FROM notification_jobs j "
        "LEFT JOIN alarms a ON a.id=j.alarm_id ORDER BY j.created_at DESC LIMIT 100"
    )
    geo_provider = get_app_setting("geo_map_provider", GEO_MAP_PROVIDER)
    yandex_key = get_app_setting("yandex_maps_api_key", YANDEX_MAPS_API_KEY)
    integration = {
        "viewer_url": get_viewer_url(),
        "viewer_ingest_token": get_ingest_token(),
        "streamer_url": get_streamer_url(),
        "streamer_token": get_streamer_token(),
    }
    try:
        intercom_timeout = int(get_app_setting("intercom_timeout", "5") or 5)
    except (TypeError, ValueError):
        intercom_timeout = 5
    intercom = {
        "enabled": get_app_setting("intercom_enabled", "1") not in ("0", "false", "False"),
        "door_url": get_app_setting("intercom_door_url", ""),
        "method": (get_app_setting("intercom_door_method", "POST") or "POST").upper(),
        "camera_id": get_app_setting("intercom_camera_id", ""),
        "timeout": max(1, min(30, intercom_timeout)),
    }
    return render_template(
        "settings.html", buildings=buildings, territories=territories, objects=objects,
        floors=floors, cameras=cameras,
        users=users, holidays=holidays, zones=zones, notify=notify, jobs=jobs,
        current_year=time.localtime().tm_year,
        geo_provider=geo_provider, yandex_key=yandex_key,
        integration=integration, intercom=intercom,
        active_tab="general",
    )


@app.post("/settings/integration")
@admin_required
def save_integration_settings():
    """URL и ключи обмена с Viewer/Streamer без правки .env."""
    viewer_url = (request.form.get("viewer_url") or "").strip().rstrip("/")
    streamer_url = (request.form.get("streamer_url") or "").strip().rstrip("/")
    viewer_key = (request.form.get("viewer_ingest_token") or "").strip()
    streamer_key = (request.form.get("streamer_token") or "").strip()
    if viewer_url and not viewer_url.startswith(("http://", "https://")):
        viewer_url = "http://" + viewer_url
    if streamer_url and not streamer_url.startswith(("http://", "https://")):
        streamer_url = "http://" + streamer_url
    set_viewer_url(viewer_url)
    set_streamer_url(streamer_url)
    db = get_db()
    for key, value in (("viewer_ingest_token", viewer_key), ("streamer_token", streamer_key)):
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
    db.commit()
    return redirect(url_for("settings"))


@app.post("/settings/intercom")
@admin_required
def save_intercom_settings():
    door_url = (request.form.get("intercom_door_url") or "").strip()
    method = (request.form.get("intercom_door_method") or "POST").upper()
    if method not in ("GET", "POST"):
        method = "POST"
    camera_id = (request.form.get("intercom_camera_id") or "").strip()
    try:
        timeout = max(1, min(30, int(request.form.get("intercom_timeout") or 5)))
    except (TypeError, ValueError):
        timeout = 5
    values = {
        "intercom_enabled": "1" if request.form.get("intercom_enabled") else "0",
        "intercom_door_url": door_url,
        "intercom_door_method": method,
        "intercom_camera_id": camera_id,
        "intercom_timeout": str(timeout),
    }
    db = get_db()
    for key, value in values.items():
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
    db.commit()
    return redirect(url_for("settings"))


@app.post("/settings/notifications")
@admin_required
def save_notification_settings():
    keys = (
        "telegram_bot_token", "telegram_chat_id", "max_bot_token", "max_chat_id",
        "max_webhook_url", "webhook_url", "webhook_secret", "gsm_phone",
        "gsm_com_port", "gsm_baud", "message_template", "sms_template",
        "voice_cooldown_sec", "voice_delay_sec", "voice_ring_seconds",
    )
    values = {key: request.form.get(key, "") for key in keys}
    values["message_template"] = values["message_template"].strip() or (
        "🚨 VHS-Security: {title}\nЗона: {zone}\nКамера: {camera}\nТип: {type}\nВремя: {time}"
    )
    values["sms_template"] = values["sms_template"].strip() or (
        "Тревога: {title}. Зона: {zone}. Камера: {camera}. {time}"
    )
    values["voice_delay_sec"] = values["voice_delay_sec"] or "60"
    values["voice_cooldown_sec"] = values["voice_cooldown_sec"] or "300"
    values["voice_ring_seconds"] = values["voice_ring_seconds"] or "15"
    for key in ("notify_enabled", "gsm_enabled", "sms_enabled", "voice_enabled"):
        values[key] = "1" if request.form.get(key) else "0"
    notifications.save_settings(values)
    return redirect(url_for("settings"))


@app.post("/settings/notifications/test")
@admin_required
def test_notification():
    channel = request.form.get("channel", "sms")
    notifications.enqueue_test(channel, "Тест VHS-Security")
    return redirect(url_for("settings"))


@app.get("/api/gsm/status")
@admin_required
def api_gsm_status():
    return jsonify(notifications.gsm_status())


@app.post("/settings/buildings/<int:building_id>/edit")
@admin_required
def edit_building(building_id: int):
    name = request.form.get("name", "").strip()
    address = request.form.get("address", "").strip()
    kind = request.form.get("kind", "building")
    if kind not in ("building", "territory"):
        kind = "building"
    object_type = request.form.get("object_type", "mkd")
    if object_type not in ("mkd", "other"):
        object_type = "mkd"
    try:
        center_lat = float(request.form.get("center_lat") or 55.751244)
        center_lon = float(request.form.get("center_lon") or 37.618423)
        geo_zoom = int(request.form.get("geo_zoom") or 16)
    except ValueError:
        center_lat, center_lon, geo_zoom = 55.751244, 37.618423, 16
    if name:
        db = get_db()
        parent_id = request.form.get("parent_id", type=int)
        if kind == "territory":
            parent_id = None
        elif not parent_id:
            row = db.execute(
                "SELECT id FROM buildings WHERE kind='territory' ORDER BY id LIMIT 1"
            ).fetchone()
            parent_id = row[0] if row else None
        else:
            valid = db.execute(
                "SELECT 1 FROM buildings WHERE id=? AND kind='territory'", (parent_id,)
            ).fetchone()
            if not valid:
                parent_id = None
        db.execute(
            "UPDATE buildings SET name=?, address=?, kind=?, parent_id=?, "
            "center_lat=?, center_lon=?, geo_zoom=?, object_type=? WHERE id=?",
            (name, address, kind, parent_id, center_lat, center_lon,
             max(2, min(20, geo_zoom)), object_type, building_id),
        )
        db.commit()
    return redirect(url_for("settings"))


@app.post("/settings/floors/<int:floor_id>/apartments")
@admin_required
def save_floor_apartments(floor_id: int):
    apartments = (request.form.get("apartments") or "").strip()[:500]
    db = get_db()
    db.execute("UPDATE floors SET apartments=? WHERE id=?", (apartments, floor_id))
    db.commit()
    return redirect(url_for("settings"))


@app.post("/settings/buildings/<int:building_id>/delete")
@admin_required
def delete_building(building_id: int):
    db = get_db()
    count = db.execute("SELECT COUNT(*) AS n FROM buildings").fetchone()["n"]
    if count <= 1:
        return redirect(url_for("settings", building_error="last"))
    db.execute("DELETE FROM buildings WHERE id=?", (building_id,))
    db.commit()
    return redirect(url_for("settings"))


@app.post("/settings/zones")
@admin_required
def add_zone_page():
    name = request.form.get("name", "").strip()
    floor_id = request.form.get("floor_id", type=int)
    if name and floor_id:
        get_db().execute(
            "INSERT INTO zones (floor_id, name, armed, schedule_enabled, created_at) VALUES (?, ?, 0, 0, ?)",
            (floor_id, name, time.time()),
        )
        get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/cameras/<int:camera_id>/zone")
@admin_required
def assign_camera_zone(camera_id: int):
    zone_id = request.form.get("zone_id", type=int)
    if zone_id:
        get_db().execute("UPDATE cameras SET zone_id=? WHERE id=?", (zone_id, camera_id))
        get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/cameras/<int:camera_id>/unplace")
@admin_required
def unplace_camera_page(camera_id: int):
    get_db().execute("UPDATE cameras SET placed=0 WHERE id=?", (camera_id,))
    get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/cameras/<int:camera_id>/delete")
@admin_required
def delete_camera_page(camera_id: int):
    get_db().execute("DELETE FROM cameras WHERE id=?", (camera_id,))
    get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/holidays")
@admin_required
def add_holiday_page():
    date = request.form.get("date", "").strip()
    name = request.form.get("name", "").strip()
    try:
        from datetime import datetime as _dt
        _dt.strptime(date, "%Y-%m-%d")
    except ValueError:
        return redirect(url_for("settings"))
    get_db().execute(
        "INSERT OR REPLACE INTO holidays (date, name, enabled) VALUES (?, ?, 1)",
        (date, name),
    )
    get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/holidays/import")
@admin_required
def import_holidays():
    from datetime import date, datetime, timedelta

    year = request.form.get("year", type=int) or datetime.now().year
    imported = 0
    db = get_db()
    try:
        response = requests.get(
            f"https://date.nager.at/api/v3/PublicHolidays/{year}/RU",
            timeout=10,
        )
        response.raise_for_status()
        for item in response.json():
            value = str(item.get("date") or "")
            name = str(item.get("localName") or item.get("name") or "Праздник")
            if len(value) != 10:
                continue
            cursor = db.execute(
                "INSERT OR IGNORE INTO holidays (date, name, enabled) VALUES (?, ?, 1)",
                (value, name),
            )
            imported += cursor.rowcount
    except Exception:
        # Резерв: isdayoff.ru, без названий.
        try:
            response = requests.get(
                "https://isdayoff.ru/api/getdata",
                params={"year": year, "cc": "ru"},
                timeout=10,
            )
            response.raise_for_status()
            data = response.text.strip()
            if len(data) in (365, 366) and set(data) <= set("012"):
                current = date(year, 1, 1)
                for index, flag in enumerate(data):
                    if flag == "1":
                        cursor = db.execute(
                            "INSERT OR IGNORE INTO holidays (date, name, enabled) VALUES (?, ?, 1)",
                            (current.isoformat(), "Праздничный день"),
                        )
                        imported += cursor.rowcount
                    current += timedelta(days=1)
        except Exception:
            imported = 0
    db.commit()
    return redirect(url_for("settings", imported=imported))


@app.post("/settings/holidays/<int:holiday_id>/delete")
@admin_required
def delete_holiday_page(holiday_id: int):
    get_db().execute("DELETE FROM holidays WHERE id=?", (holiday_id,))
    get_db().commit()
    return redirect(url_for("settings"))


@app.post("/settings/users")
@admin_required
def add_user():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "viewer")
    if not username or len(password) < 4 or role not in ("viewer", "admin"):
        return redirect(url_for("settings"))
    try:
        get_db().execute(
            "INSERT INTO users (username, password_hash, role, active, created_at) VALUES (?, ?, ?, 1, ?)",
            (username, generate_password_hash(password), role, time.time()),
        )
        get_db().commit()
    except sqlite3.IntegrityError:
        pass
    return redirect(url_for("settings"))


@app.post("/settings/users/<int:user_id>/delete")
@admin_required
def delete_user(user_id: int):
    get_db().execute("DELETE FROM users WHERE id=?", (user_id,))
    get_db().commit()
    return redirect(url_for("settings"))


@app.route("/settings/building", methods=["POST"])
@admin_required
def add_building():
    name = request.form.get("name", "").strip()
    address = request.form.get("address", "").strip()
    kind = request.form.get("kind", "building")
    if kind not in ("building", "territory"):
        kind = "building"
    object_type = request.form.get("object_type", "mkd")
    if object_type not in ("mkd", "other"):
        object_type = "mkd"
    try:
        center_lat = float(request.form.get("center_lat") or 55.751244)
        center_lon = float(request.form.get("center_lon") or 37.618423)
        geo_zoom = int(request.form.get("geo_zoom") or 16)
    except ValueError:
        center_lat, center_lon, geo_zoom = 55.751244, 37.618423, 16
    if name:
        db = get_db()
        parent_id = request.form.get("parent_id", type=int)
        if kind == "territory":
            parent_id = None
        elif not parent_id:
            row = db.execute(
                "SELECT id FROM buildings WHERE kind='territory' ORDER BY id LIMIT 1"
            ).fetchone()
            parent_id = row[0] if row else None
        else:
            valid = db.execute(
                "SELECT 1 FROM buildings WHERE id=? AND kind='territory'", (parent_id,)
            ).fetchone()
            if not valid:
                parent_id = None
        db.execute(
            "INSERT INTO buildings (name, address, kind, parent_id, center_lat, center_lon, geo_zoom, object_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, address, kind, parent_id, center_lat, center_lon,
             max(2, min(20, geo_zoom)), object_type),
        )
        db.commit()
    return redirect(url_for("settings"))


@app.route("/settings/floor", methods=["POST"])
@admin_required
def add_floor():
    building_id = request.form.get("building_id", type=int)
    name = request.form.get("name", "").strip()
    level = request.form.get("level", type=int) or 1
    if building_id and name:
        db = get_db()
        obj = db.execute(
            "SELECT id FROM buildings WHERE id=? AND kind='building'", (building_id,)
        ).fetchone()
        if obj:
            db.execute(
                "INSERT INTO floors (building_id, name, level) VALUES (?, ?, ?)",
                (building_id, name, level),
            )
            db.commit()
    return redirect(url_for("settings"))


@app.route("/settings/floor/<int:floor_id>/plan", methods=["POST"])
@admin_required
def upload_plan(floor_id: int):
    file = request.files.get("plan")
    if not file or not file.filename:
        return redirect(url_for("settings"))
    ext = Path(file.filename).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
        abort(400)
    filename = f"{floor_id}-{uuid.uuid4().hex}{ext}"
    file.save(PLAN_DIR / filename)
    get_db().execute("UPDATE floors SET plan_filename=? WHERE id=?", (filename, floor_id))
    get_db().commit()
    return redirect(url_for("settings"))


@app.route("/about")
@login_required
def about():
    return render_template(
        "about.html", name=APP_NAME, version=__version__, author=__author__,
        copyright=__copyright__, license=__license__, url=__url__,
    )


_STREAM_URL_SYNC = {"ts": 0.0}
_STREAM_URL_TTL = 15.0
_STREAMER_URL_SYNC = {"ts": 0.0}
_STREAMER_INVENTORY_SYNC = {"ts": 0.0}


def ensure_streamer_inventory():
    """Создать/обновить камеры Security из дублированных потоков Streamer."""
    if not get_streamer_url():
        return
    if time.time() - _STREAMER_INVENTORY_SYNC["ts"] < _STREAM_URL_TTL:
        return
    try:
        sync_streamer_streams(_default_floor_id())
    except Exception:
        pass
    _STREAMER_INVENTORY_SYNC["ts"] = time.time()


def ensure_streamer_stream_urls(force: bool = False):
    """Обновлять WHEP-URL камер напрямую из Streamer."""
    if not get_streamer_url():
        return
    if not force and time.time() - _STREAMER_URL_SYNC["ts"] < _STREAM_URL_TTL:
        return
    try:
        response = requests.get(
            f"{get_streamer_url()}/api/integration/streams",
            headers=_streamer_headers(), timeout=8,
        )
        response.raise_for_status()
        db = get_db()
        for item in response.json().get("streams", []):
            ref = str(item.get("camera_id") or item.get("id") or "").strip()
            url = str(item.get("webrtc_url") or "")
            if ref and url:
                name = str(item.get("camera_name") or item.get("name") or "")
                db.execute(
                    "UPDATE cameras SET stream_url=? WHERE camera_ref=? OR name=?",
                    (url, ref, name),
                )
        db.commit()
        _STREAMER_URL_SYNC["ts"] = time.time()
    except Exception:
        pass


def ensure_viewer_stream_urls(force: bool = False):
    """Обновлять WHEP-URL из Viewer: токены MediaMTX истекают."""
    if not get_viewer_url() or not get_ingest_token():
        return
    if not force and time.time() - _STREAM_URL_SYNC["ts"] < _STREAM_URL_TTL:
        return
    try:
        response = requests.get(
            f"{get_viewer_url()}/api/integration/state",
            headers={"X-VHS-Key": get_ingest_token(), "X-VHS-Service": "security", "X-Ingest-Token": get_ingest_token()}, timeout=8,
        )
        response.raise_for_status()
        db = get_db()
        for item in response.json().get("cameras", []):
            ref = str(item.get("id") or "").strip()
            streams = item.get("streams") or []
            url = str(streams[0].get("url") or "") if streams else ""
            if ref and url:
                name = str(item.get("name") or "")
                db.execute(
                    "UPDATE cameras SET stream_url=? WHERE camera_ref=? OR name=?",
                    (url, ref, name),
                )
        db.commit()
        _STREAM_URL_SYNC["ts"] = time.time()
    except Exception:
        pass


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon")


@app.route("/")
@login_required
def index():
    return render_template(
        "index.html",
        geo_provider=get_app_setting("geo_map_provider", GEO_MAP_PROVIDER),
        yandex_key=get_app_setting("yandex_maps_api_key", YANDEX_MAPS_API_KEY),
    )


@app.get("/api/geo/search")
@admin_required
def api_geo_search():
    """Поиск координат по адресу для формы объекта/территории."""
    query = (request.args.get("q") or "").strip()
    if len(query) < 3:
        return jsonify({"error": "Введите адрес (минимум 3 символа)"}), 400

    results = []
    provider = ""

    yandex_key = get_app_setting("yandex_maps_api_key", YANDEX_MAPS_API_KEY).strip()
    if yandex_key:
        try:
            response = requests.get(
                "https://geocode-maps.yandex.ru/1.x/",
                params={
                    "apikey": yandex_key,
                    "format": "json",
                    "geocode": query,
                    "results": 5,
                    "lang": "ru_RU",
                },
                headers={"User-Agent": "VHS-Security/1.0"},
                timeout=8,
            )
            response.raise_for_status()
            members = (
                response.json().get("response", {})
                .get("GeoObjectCollection", {})
                .get("featureMember", [])
            )
            for member in members:
                geo = member.get("GeoObject") or {}
                pos = ((geo.get("Point") or {}).get("pos") or "").split()
                if len(pos) != 2:
                    continue
                lon, lat = float(pos[0]), float(pos[1])
                meta = (
                    ((geo.get("metaDataProperty") or {}).get("GeocoderMetaData") or {})
                )
                label = meta.get("text") or geo.get("name") or query
                results.append({"label": label, "lat": lat, "lon": lon})
            if results:
                provider = "yandex"
        except Exception as exc:
            app.logger.warning("Yandex geocode failed: %s", exc)

    if not results:
        try:
            response = requests.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "q": query,
                    "format": "jsonv2",
                    "limit": 5,
                    "accept-language": "ru",
                },
                headers={"User-Agent": "VHS-Security/1.0 (local security service)"},
                timeout=8,
            )
            response.raise_for_status()
            for item in response.json() or []:
                results.append({
                    "label": item.get("display_name") or query,
                    "lat": float(item["lat"]),
                    "lon": float(item["lon"]),
                })
            provider = "nominatim" if results else ""
        except Exception as exc:
            app.logger.warning("Nominatim geocode failed: %s", exc)

    return jsonify({"query": query, "provider": provider, "results": results})


@app.route("/map-setup")
@admin_required
def map_setup_page():
    """Редактор карты и расстановки камер — отдельная страница."""
    return render_template(
        "map_setup.html",
        active_tab="map",
        geo_provider=get_app_setting("geo_map_provider", GEO_MAP_PROVIDER),
        yandex_key=get_app_setting("yandex_maps_api_key", YANDEX_MAPS_API_KEY),
        geo_center=_geo_center(),
    )

@app.post("/settings/maps")
@admin_required
def save_map_settings():
    provider = request.form.get("geo_map_provider", "leaflet")
    if provider not in ("leaflet", "yandex"):
        provider = "leaflet"
    key = request.form.get("yandex_maps_api_key", "").strip()
    db = get_db()
    for name, value in (("geo_map_provider", provider), ("yandex_maps_api_key", key)):
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (name, value),
        )
    db.commit()
    return redirect(url_for("settings"))


@app.get("/api/map-setup")
@admin_required
def api_map_setup():
    ensure_streamer_inventory()
    buildings = rows("SELECT * FROM buildings ORDER BY name")
    floors = rows(
        "SELECT f.*, b.name AS building_name FROM floors f "
        "JOIN buildings b ON b.id=f.building_id ORDER BY b.name, f.level, f.name"
    )
    for floor in floors:
        floor["plan_url"] = url_for("plan_file", filename=floor["plan_filename"]) if floor["plan_filename"] else ""
        try:
            floor["walls"] = json.loads(floor.get("walls_json") or "[]")
        except ValueError:
            floor["walls"] = []
    cameras = rows(
        "SELECT c.*, f.name AS floor_name, f.building_id AS building_id, "
        "b.name AS building_name, z.name AS zone_name "
        "FROM cameras c JOIN floors f ON f.id=c.floor_id "
        "JOIN buildings b ON b.id=f.building_id "
        "LEFT JOIN zones z ON z.id=c.zone_id ORDER BY b.name, f.level, c.name"
    )
    zones = rows(
        "SELECT z.*, f.name AS floor_name, f.building_id AS building_id, b.name AS building_name "
        "FROM zones z JOIN floors f ON f.id=z.floor_id JOIN buildings b ON b.id=f.building_id "
        "ORDER BY b.name, f.level, z.name"
    )
    for zone in zones:
        try:
            zone["points"] = json.loads(zone.get("geometry_json") or "[]")
        except ValueError:
            zone["points"] = []
    footprints = rows(
        "SELECT tb.*, b.name AS territory_name FROM territory_buildings tb "
        "JOIN buildings b ON b.id=tb.territory_id ORDER BY tb.id"
    )
    for footprint in footprints:
        try:
            footprint["points"] = json.loads(footprint.get("points_json") or "[]")
        except ValueError:
            footprint["points"] = []
    return jsonify({
        "buildings": buildings, "floors": floors, "cameras": cameras,
        "zones": zones, "footprints": footprints,
    })


def _segment_intersect(a, b, c, d) -> bool:
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1, d2 = cross(c, d, a), cross(c, d, b)
    d3, d4 = cross(a, b, c), cross(a, b, d)
    return ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4))


def _polygons_intersect(first, second) -> bool:
    for i in range(len(first)):
        p1, p2 = first[i], first[(i + 1) % len(first)]
        for j in range(len(second)):
            q1, q2 = second[j], second[(j + 1) % len(second)]
            if _segment_intersect(p1, p2, q1, q2):
                return True
    return (
        _point_in_polygon(first[0][0], first[0][1], second)
        or _point_in_polygon(second[0][0], second[0][1], first)
    )


def _sector_points(cx, cy, angle, fov, radius, steps=18):
    points = [(cx, cy)]
    for index in range(steps + 1):
        rad = math.radians(angle - fov / 2 + fov * index / steps)
        points.append((cx + radius * math.cos(rad), cy + radius * math.sin(rad)))
    return points


def _camera_sees_zone(camera: dict, points: list) -> bool:
    """Камера видит зону: точка установки внутри или сектор обзора пересекает контур."""
    try:
        cx = float(camera.get("x"))
        cy = float(camera.get("y"))
    except (TypeError, ValueError):
        return False
    polygon = []
    for point in points:
        try:
            polygon.append((float(point[0]), float(point[1])))
        except (TypeError, ValueError, IndexError):
            continue
    if len(polygon) < 3:
        return False
    if _point_in_polygon(cx, cy, polygon):
        return True
    try:
        angle = float(camera.get("angle") or 0)
        fov = max(10.0, min(180.0, float(camera.get("fov") or 70)))
        radius = max(1.0, float(camera.get("view_range") or 35))
    except (TypeError, ValueError):
        angle, fov, radius = 0.0, 70.0, 35.0
    return _polygons_intersect(_sector_points(cx, cy, angle, fov, radius), polygon)


def _auto_link_camera_zone(db, camera_id: int, floor_id: int) -> None:
    """Если камера без зоны — привязать к первой зоне, которую она видит."""
    camera = db.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if not camera or camera["zone_id"]:
        return
    for zone in db.execute("SELECT * FROM zones WHERE floor_id=?", (floor_id,)).fetchall():
        try:
            points = json.loads(zone["geometry_json"] or "[]")
        except ValueError:
            continue
        if _camera_sees_zone(dict(camera), points):
            db.execute("UPDATE cameras SET zone_id=? WHERE id=?", (zone["id"], camera_id))
            db.commit()
            return


def _geo_center():
    """Стартовый центр карты: объект с координатами, затем камера с геопривязкой."""
    db = get_db()
    for query in (
        "SELECT center_lat, center_lon, geo_zoom FROM buildings "
        "WHERE kind='building' AND center_lat IS NOT NULL AND ABS(center_lat) > 1 LIMIT 1",
        "SELECT center_lat, center_lon, geo_zoom FROM buildings "
        "WHERE center_lat IS NOT NULL AND ABS(center_lat) > 1 LIMIT 1",
        "SELECT geo_lat AS center_lat, geo_lon AS center_lon, NULL AS geo_zoom FROM cameras "
        "WHERE geo_lat IS NOT NULL LIMIT 1",
    ):
        try:
            row = db.execute(query).fetchone()
        except Exception:
            row = None
        if row:
            return {
                "lat": float(row["center_lat"]),
                "lon": float(row["center_lon"]),
                "zoom": int(row["geo_zoom"] or 16),
            }
    return None


def _image_size(path: Path):
    """Размер PNG/JPEG без внешних библиотек."""
    try:
        data = path.read_bytes()[:200000]
    except OSError:
        return 0, 0
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return 0, 0
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height = int.from_bytes(data[index + 5:index + 7], "big")
                width = int.from_bytes(data[index + 7:index + 9], "big")
                return width, height
            length = int.from_bytes(data[index + 2:index + 4], "big")
            index += 2 + length
    return 0, 0


def _floor_plan_ratio(floor) -> float:
    """Отношение высоты плана к ширине (для пересчёта % в метры)."""
    width = int(floor.get("plan_width") or 0)
    height = int(floor.get("plan_height") or 0)
    if width > 0 and height > 0:
        return height / width
    filename = floor.get("plan_filename")
    if filename:
        real_width, real_height = _image_size(PLAN_DIR / filename)
        if real_width > 0 and real_height > 0:
            return real_height / real_width
    return 1.0


def _point_in_polygon(x: float, y: float, points: list) -> bool:
    inside = False
    j = len(points) - 1
    for i, point in enumerate(points):
        try:
            xi, yi = float(point[0]), float(point[1])
            xj, yj = float(points[j][0]), float(points[j][1])
        except (TypeError, ValueError, IndexError):
            j = i
            continue
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
            inside = not inside
        j = i
    return inside


@app.post("/api/floors/<int:floor_id>/calibrate")
@admin_required
def api_floor_calibrate(floor_id: int):
    data = request.get_json(silent=True) or {}
    try:
        x1, y1 = float(data.get("x1")), float(data.get("y1"))
        x2, y2 = float(data.get("x2")), float(data.get("y2"))
        distance_m = float(data.get("distance_m"))
    except (TypeError, ValueError):
        return jsonify({"error": "нужны координаты отрезка и расстояние"}), 400
    if distance_m <= 0:
        return jsonify({"error": "расстояние должно быть больше нуля"}), 400
    db = get_db()
    floor = db.execute("SELECT * FROM floors WHERE id=?", (floor_id,)).fetchone()
    if not floor:
        return jsonify({"error": "этаж не найден"}), 404
    ratio = _floor_plan_ratio(dict(floor))
    dx = x2 - x1
    dy = (y2 - y1) * ratio
    length_percent = math.hypot(dx, dy)
    if length_percent < 0.5:
        return jsonify({"error": "отрезок слишком короткий"}), 400
    real_width_m = distance_m * 100.0 / length_percent
    real_width_m = max(1.0, min(10000.0, real_width_m))
    width, height = _image_size(PLAN_DIR / floor["plan_filename"]) if floor["plan_filename"] else (0, 0)
    db.execute(
        "UPDATE floors SET real_width_m=?, plan_width=?, plan_height=? WHERE id=?",
        (real_width_m, width, height, floor_id),
    )
    db.commit()
    return jsonify({
        "ok": True, "floor_id": floor_id, "real_width_m": round(real_width_m, 3),
        "plan_width": width, "plan_height": height,
    })


@app.post("/api/floors/<int:floor_id>/scale")
@admin_required
def api_floor_scale(floor_id: int):
    data = request.get_json(silent=True) or {}
    try:
        real_width_m = float(data.get("real_width_m") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "real_width_m должен быть числом"}), 400
    if real_width_m < 0 or real_width_m > 10000:
        return jsonify({"error": "Недопустимая ширина плана"}), 400
    db = get_db()
    if not db.execute("SELECT id FROM floors WHERE id=?", (floor_id,)).fetchone():
        return jsonify({"error": "этаж не найден"}), 404
    db.execute("UPDATE floors SET real_width_m=? WHERE id=?", (real_width_m, floor_id))
    db.commit()
    return jsonify({"ok": True, "floor_id": floor_id, "real_width_m": real_width_m})


@app.put("/api/zones/<int:zone_id>")
@admin_required
def api_update_zone(zone_id: int):
    data = request.get_json(silent=True) or {}
    points = data.get("points") or []
    name = str(data.get("name") or "").strip()
    clean = []
    for point in points:
        try:
            clean.append([max(0.0, min(100.0, float(point[0]))), max(0.0, min(100.0, float(point[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    if len(clean) < 3:
        return jsonify({"error": "нужно минимум 3 точки"}), 400
    db = get_db()
    zone = db.execute("SELECT * FROM zones WHERE id=?", (zone_id,)).fetchone()
    if not zone:
        return jsonify({"error": "зона не найдена"}), 404
    db.execute("UPDATE zones SET geometry_json=? WHERE id=?", (json.dumps(clean), zone_id))
    if name:
        db.execute("UPDATE zones SET name=? WHERE id=?", (name, zone_id))
    linked = []
    for camera in db.execute(
        "SELECT * FROM cameras WHERE floor_id=? AND x IS NOT NULL AND y IS NOT NULL",
        (zone["floor_id"],),
    ).fetchall():
        if _camera_sees_zone(dict(camera), clean):
            db.execute("UPDATE cameras SET zone_id=? WHERE id=?", (zone_id, camera["id"]))
            linked.append(camera["name"])
    db.commit()
    return jsonify({"ok": True, "zone_id": zone_id, "points": clean, "linked_cameras": linked})


@app.post("/api/floors/<int:floor_id>/zones")
@admin_required
def api_create_zone(floor_id: int):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    points = data.get("points") or []
    if not name or not isinstance(points, list) or len(points) < 3:
        return jsonify({"error": "нужно имя и минимум 3 точки"}), 400
    clean = []
    for point in points:
        try:
            clean.append([max(0.0, min(100.0, float(point[0]))), max(0.0, min(100.0, float(point[1])))])
        except (TypeError, ValueError, IndexError):
            continue
    if len(clean) < 3:
        return jsonify({"error": "некорректный контур"}), 400
    if not one("SELECT * FROM floors WHERE id=?", (floor_id,)):
        return jsonify({"error": "этаж не найден"}), 404
    db = get_db()
    db.execute(
        "INSERT INTO zones (floor_id, name, geometry_json, armed, schedule_enabled, created_at) "
        "VALUES (?, ?, ?, 0, 0, ?)",
        (floor_id, name, json.dumps(clean), time.time()),
    )
    zone_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    linked = []
    for camera in db.execute(
        "SELECT id, name, x, y FROM cameras WHERE floor_id=? AND x IS NOT NULL AND y IS NOT NULL",
        (floor_id,),
    ).fetchall():
        if _camera_sees_zone(dict(camera), clean):
            db.execute("UPDATE cameras SET zone_id=? WHERE id=?", (zone_id, camera["id"]))
            linked.append(camera["name"])
    db.commit()
    return jsonify({
        "ok": True, "zone_id": zone_id, "id": zone_id, "name": name,
        "points": clean, "linked_cameras": linked,
    })


@app.post("/api/buildings/<int:territory_id>/footprints")
@admin_required
def api_add_footprint(territory_id: int):
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    points = data.get("points") or []
    if not name or not isinstance(points, list) or len(points) < 3:
        return jsonify({"error": "нужно имя и минимум 3 точки"}), 400
    clean = []
    for point in points:
        try:
            lat, lon = float(point[0]), float(point[1])
        except (TypeError, ValueError, IndexError):
            continue
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            clean.append([lat, lon])
    if len(clean) < 3:
        return jsonify({"error": "некорректный контур"}), 400
    if not one("SELECT * FROM buildings WHERE id=?", (territory_id,)):
        return jsonify({"error": "объект не найден"}), 404
    db = get_db()
    db.execute(
        "INSERT INTO territory_buildings (territory_id, name, points_json, created_at) VALUES (?, ?, ?, ?)",
        (territory_id, name, json.dumps(clean), time.time()),
    )
    footprint_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.commit()
    return jsonify({"ok": True, "id": footprint_id, "name": name, "points": clean})


@app.delete("/api/buildings/<int:territory_id>/footprints/<int:footprint_id>")
@admin_required
def api_delete_footprint(territory_id: int, footprint_id: int):
    get_db().execute(
        "DELETE FROM territory_buildings WHERE id=? AND territory_id=?",
        (footprint_id, territory_id),
    )
    get_db().commit()
    return jsonify({"ok": True})


@app.post("/api/cameras/<int:camera_id>/place")
@admin_required
def api_place_camera(camera_id: int):
    data = request.get_json(silent=True) or {}
    try:
        floor_id = int(data.get("floor_id"))
        x = max(0.0, min(100.0, float(data.get("x"))))
        y = max(0.0, min(100.0, float(data.get("y"))))
    except (TypeError, ValueError):
        return jsonify({"error": "floor_id, x, y обязательны"}), 400
    floor = one("SELECT * FROM floors WHERE id=?", (floor_id,))
    camera = one("SELECT * FROM cameras WHERE id=?", (camera_id,))
    if not floor or not camera:
        return jsonify({"error": "камера или этаж не найдены"}), 404
    if camera.get("placed") and str(camera.get("floor_id")) != str(floor_id):
        return jsonify({"error": "Камера уже установлена на другом этаже. Сначала снимите её с карты."}), 409
    zone_id = data.get("zone_id")
    warning = ""
    if zone_id:
        try:
            zone_id = int(zone_id)
        except (TypeError, ValueError):
            zone_id = None
    if zone_id:
        zone = one("SELECT * FROM zones WHERE id=? AND floor_id=?", (zone_id, floor_id))
        if not zone:
            zone_id = None
        else:
            try:
                points = json.loads(zone.get("geometry_json") or "[]")
            except ValueError:
                points = []
            if len(points) >= 3 and not _camera_sees_zone(
                {"x": x, "y": y, "angle": camera.get("angle"), "fov": camera.get("fov"),
                 "view_range": camera.get("view_range")},
                points,
            ):
                warning = f"Камера вышла из зоны «{zone['name']}»."
    _auto_zone = zone_id is None
    get_db().execute(
        "UPDATE cameras SET floor_id=?, x=?, y=?, zone_id=?, placed=1 WHERE id=?",
        (floor_id, x, y, zone_id, camera_id),
    )
    db = get_db()
    db.commit()
    if _auto_zone:
        _auto_link_camera_zone(db, camera_id, floor_id)
        row = db.execute("SELECT zone_id FROM cameras WHERE id=?", (camera_id,)).fetchone()
        if row:
            zone_id = row["zone_id"]
    return jsonify({"ok": True, "camera_id": camera_id, "floor_id": floor_id, "x": x, "y": y, "zone_id": zone_id, "warning": warning})


@app.post("/api/cameras/<int:camera_id>/unplace")
@admin_required
def api_unplace_camera(camera_id: int):
    camera = one("SELECT * FROM cameras WHERE id=?", (camera_id,))
    if not camera:
        return jsonify({"error": "камера не найдена"}), 404
    get_db().execute("UPDATE cameras SET placed=0 WHERE id=?", (camera_id,))
    get_db().commit()
    return jsonify({"ok": True})


@app.post("/api/cameras/<int:camera_id>/place-geo")
@admin_required
def api_place_camera_geo(camera_id: int):
    data = request.get_json(silent=True) or {}
    try:
        floor_id = int(data.get("floor_id"))
        lat = float(data.get("lat"))
        lon = float(data.get("lon"))
        azimuth = float(data.get("azimuth", 0))
        fov = float(data.get("fov", 60))
        range_m = float(data.get("range_m", 80))
    except (TypeError, ValueError):
        return jsonify({"error": "floor_id, lat, lon обязательны"}), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify({"error": "некорректные координаты"}), 400
    floor = one("SELECT * FROM floors WHERE id=?", (floor_id,))
    camera = one("SELECT * FROM cameras WHERE id=?", (camera_id,))
    if not floor or not camera:
        return jsonify({"error": "камера или объект не найдены"}), 404
    get_db().execute(
        "UPDATE cameras SET floor_id=?, geo_lat=?, geo_lon=?, geo_azimuth=?, "
        "geo_fov=?, geo_range_m=?, placed=1 WHERE id=?",
        (floor_id, lat, lon, azimuth, max(5, min(180, fov)), max(5, min(2000, range_m)), camera_id),
    )
    get_db().commit()
    return jsonify({"ok": True, "camera_id": camera_id, "floor_id": floor_id, "lat": lat, "lon": lon})


@app.post("/api/cameras/<int:camera_id>/geo-view")
@admin_required
def api_set_camera_geo_view(camera_id: int):
    data = request.get_json(silent=True) or {}
    try:
        azimuth = float(data.get("azimuth", 0))
        fov = float(data.get("fov", 60))
        range_m = float(data.get("range_m", 80))
    except (TypeError, ValueError):
        return jsonify({"error": "некорректные параметры"}), 400
    get_db().execute(
        "UPDATE cameras SET geo_azimuth=?, geo_fov=?, geo_range_m=? WHERE id=?",
        (azimuth, max(5, min(180, fov)), max(5, min(2000, range_m)), camera_id),
    )
    get_db().commit()
    return jsonify({"ok": True})


@app.route("/mosaic")
@login_required
def mosaic_page():
    return render_template("mosaic.html")


@app.post("/api/whep")
@login_required
def api_whep():
    data = request.get_json(silent=True) or {}
    stream_url = str(data.get("url") or "").strip()
    sdp = str(data.get("sdp") or "")
    if not stream_url or not sdp:
        return jsonify({"ok": False, "error": "url и sdp обязательны"}), 400
    def request_whep(url: str):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("некорректный URL")
        host = parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        whep_url = f"{parsed.scheme}://{host}{port}{parsed.path.rstrip('/')}/whep"
        headers = {"Content-Type": "application/sdp", "Accept": "application/sdp"}
        if parsed.username or parsed.password:
            credentials = f"{parsed.username or ''}:{parsed.password or ''}"
            headers["Authorization"] = "Basic " + __import__("base64").b64encode(
                credentials.encode("utf-8")
            ).decode("ascii")
        return requests.post(whep_url, data=sdp.encode("utf-8"), headers=headers, timeout=15)

    def fresh_stream_url(old_url: str) -> str:
        # Основной источник видео — Streamer (raw-путь камеры).
        try:
            ensure_streamer_stream_urls(force=True)
            path = urlparse(old_url).path.strip("/")
            ref = path[6:] if path.startswith("__raw_") else path
            ref = re.sub(r"_s\d+$", "", ref)
            if ref:
                row = one(
                    "SELECT stream_url FROM cameras WHERE camera_ref=? "
                    "AND stream_url != '' ORDER BY id LIMIT 1",
                    (ref,),
                )
                if row and row["stream_url"]:
                    return str(row["stream_url"])
        except Exception:
            pass
        # Совместимость: если Streamer не дал URL, пробуем Viewer.
        try:
            ensure_viewer_stream_urls(force=True)
            path = urlparse(old_url).path.rstrip("/")
            if path:
                row = one(
                    "SELECT stream_url FROM cameras WHERE stream_url LIKE ? "
                    "ORDER BY (stream_url != '') DESC, id LIMIT 1",
                    (f"%{path}%",),
                )
                if row and row["stream_url"]:
                    return str(row["stream_url"])
        except Exception:
            pass
        return old_url

    try:
        stream_url = fresh_stream_url(stream_url)
        response = request_whep(stream_url)
        if response.status_code == 401:
            retry_url = fresh_stream_url(stream_url)
            if retry_url != stream_url:
                stream_url = retry_url
                response = request_whep(stream_url)
        if not response.ok:
            return jsonify({
                "ok": False,
                "error": f"MediaMTX WHEP HTTP {response.status_code}: {response.text[:200]}",
            }), 502
        return jsonify({"ok": True, "sdp": response.text})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@app.get("/api/mosaic")
@login_required
def api_mosaic():
    ensure_streamer_inventory()
    ensure_streamer_stream_urls()
    rows_data = rows(
        "SELECT c.*, f.name AS floor_name, f.level AS floor_level, "
        "f.building_id AS building_id, b.name AS building_name, "
        "z.name AS zone_name, z.armed AS zone_armed, z.schedule_enabled AS zone_schedule_enabled, "
        "z.holiday_mode AS zone_holiday_mode, "
        "(SELECT MAX(e.ts) FROM events e WHERE e.camera_id=c.id) AS last_event_ts, "
        "(SELECT COUNT(*) FROM alarms a WHERE a.camera_id=c.id AND a.status='active') AS active_alarms "
        "FROM cameras c JOIN floors f ON f.id=c.floor_id JOIN buildings b ON b.id=f.building_id "
        "LEFT JOIN zones z ON z.id=c.zone_id "
        # Мозаике не нужно положение на плане: камера из Streamer
        # должна быть видна даже до расстановки на карте. Камеры без
        # потока (старые placeholder-записи Viewer) не показываем.
        "WHERE c.enabled=1 AND c.stream_url <> '' ORDER BY b.name, f.level, f.name, c.name"
    )
    portal_floor = _portal_floor_level()
    if portal_floor is not None:
        rows_data = [c for c in rows_data if _camera_floor_allowed(c.get("floor_level"))]
    cameras = []
    for camera in rows_data:
        zone = one("SELECT * FROM zones WHERE id=?", (camera.get("zone_id"),)) if camera.get("zone_id") else None
        camera["effective_armed"] = _zone_effective(zone) if zone else bool(camera.get("armed"))
        camera["active_alarm"] = bool(camera.get("active_alarms"))
        camera["last_event_ts"] = camera.get("last_event_ts") or 0
        cameras.append(camera)
    return jsonify({"cameras": cameras})


def _ingest_viewer_event(ev: dict, floor_id: int | None = None):
    cam_ref = str(ev.get("camera_id") or "").strip()
    if not cam_ref:
        return None
    cam = _camera_for_ref(cam_ref, ev.get("camera_name") or cam_ref, get_viewer_url() or "viewer", floor_id or _default_floor_id())
    category = str(ev.get("category") or "object")
    label = ev.get("label") or ev.get("plate") or "объект"
    plate = str(ev.get("plate") or "")
    snapshot = ev.get("snapshot") or ""
    snapshot_url = f"{get_viewer_url()}/snapshot/{snapshot}" if get_viewer_url() and snapshot else ""
    ts = ev.get("ts") or time.time()
    external = f"viewer:{ts}:{cam_ref}:{label}"
    title = {
        "plate": f"Номер {plate or label}",
        "person": "Обнаружен человек",
        "vehicle": "Обнаружен транспорт",
        "animal": "Обнаружено животное",
    }.get(category, f"Объект: {label}")
    event_id = _insert_event(
        cam["id"], "viewer", external, category, title, ts,
        "warning" if category in ("plate", "person") else "info",
        description=f"Уверенность: {round(float(ev.get('confidence', 0)) * 100)}%",
        plate=plate, snapshot_url=snapshot_url, metadata=ev,
    )
    if event_id:
        _evaluate_alarm(event_id, cam, category, title, ts, ev)
        _automation_on_event(cam_ref, cam.get("name") or cam_ref, ev)
    return cam["id"]


@app.get("/api/integration/viewer/objects")
def integration_viewer_objects():
    """Объекты, этажи, зоны и камеры для Viewer (чтение, X-Ingest-Token)."""
    if not get_ingest_token():
        return jsonify({"error": "ingest disabled"}), 503
    token = (request.headers.get("X-VHS-Key") or request.headers.get("X-Ingest-Token") or "")
    if not hmac.compare_digest(token, get_ingest_token()):
        return jsonify({"error": "unauthorized"}), 401
    buildings = rows("SELECT id, name, address, kind, center_lat, center_lon, geo_zoom FROM buildings")
    floors = rows(
        "SELECT f.id, f.building_id, f.name, f.level, f.real_width_m, f.plan_filename, b.name AS building_name "
        "FROM floors f LEFT JOIN buildings b ON b.id=f.building_id ORDER BY f.building_id, f.level"
    )
    zones = []
    for zone in rows("SELECT id, floor_id, name, geometry_json, armed FROM zones ORDER BY id"):
        try:
            points = json.loads(zone.get("geometry_json") or "[]")
        except ValueError:
            points = []
        zones.append({
            "id": zone["id"], "floor_id": zone["floor_id"], "name": zone["name"],
            "armed": bool(zone.get("armed")), "points": points,
        })
    cameras = rows(
        "SELECT c.id, c.camera_ref, c.name, c.floor_id, c.zone_id, c.enabled, c.source_url "
        "FROM cameras c ORDER BY c.floor_id, c.name"
    )
    for camera in cameras:
        camera["stream_id"] = str(camera.get("camera_ref") or "")
    return jsonify({
        "ok": True,
        "buildings": buildings,
        "floors": floors,
        "zones": zones,
        "cameras": cameras,
        "source": "security",
    })


@app.post("/api/integrations/viewer/events")
def viewer_event_ingest():
    """Приём событий от VHS-Viewer (machine-to-machine, X-Ingest-Token)."""
    if not get_ingest_token():
        return jsonify({"error": "ingest disabled"}), 503
    token = (request.headers.get("X-VHS-Key") or request.headers.get("X-Ingest-Token") or "")
    if not hmac.compare_digest(token, get_ingest_token()):
        return jsonify({"error": "unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    events = payload if isinstance(payload, list) else payload.get("events", [payload])
    accepted = 0
    for ev in events:
        if isinstance(ev, dict) and _ingest_viewer_event(ev) is not None:
            accepted += 1
    return jsonify({"ok": True, "accepted": accepted})



# --- Внешние сервисы: кнопки только если связан и онлайн ---
_EXT_LINKS = {"ts": {}, "ok": {}}


def _external_online(base: str) -> bool:
    import time as _time

    base = (base or "").rstrip("/")
    if not base:
        return False
    now = _time.time()
    cached = _EXT_LINKS["ts"].get(base)
    if cached is not None and now - cached < 15:
        return bool(_EXT_LINKS["ok"].get(base))
    ok = False
    try:
        response = requests.get(base + "/api/integration/info", timeout=2)
        ok = response.status_code < 500
    except Exception:
        ok = False
    _EXT_LINKS["ts"][base] = now
    _EXT_LINKS["ok"][base] = ok
    return ok


@app.context_processor
def _external_links():
    streamer = get_streamer_url()
    viewer = get_viewer_url()
    return {
        "streamer_ui": streamer if streamer and _external_online(streamer) else "",
        "viewer_ui": viewer if viewer and _external_online(viewer) else "",
    }


with app.app_context():
    init_db()
    cleanup_phantom_zones()
notifications.configure(DB_PATH)




@app.route("/api/integration/info")
def integration_info():
    return jsonify({
        "app": "VHS-Security",
        "version": __version__,
        "role": "security",
        "auth": {"header": "X-VHS-Key", "aliases": ["X-Ingest-Token"]},
        "capabilities": ["map", "events", "alpr", "ack"],
        "endpoints": {"viewer_events": "/api/integrations/viewer/events"},
    })


@app.post("/api/discovery/viewers")
@admin_required
def api_discover_viewers():
    payload = request.get_json(silent=True) or {}
    subnet = str(payload.get("subnet") or "").strip() or None
    if subnet:
        try:
            ipaddress.ip_network(subnet, strict=False)
        except ValueError:
            return jsonify({"error": "invalid subnet"}), 400
    network, found = discover_viewers(subnet)
    return jsonify({"network": network, "viewers": found, "current": get_viewer_url()})


@app.post("/api/discovery/use-viewer")
@admin_required
def api_use_viewer():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip().rstrip("/")
    if not url:
        return jsonify({"error": "url required"}), 400
    probed = _probe_viewer(url)
    if not probed:
        return jsonify({"error": "VHS-Viewer not found at this URL"}), 400
    set_viewer_url(url)
    return jsonify({"ok": True, "viewer": probed})


_SEC_NET_STATE = {"ts": 0.0, "sent": 0, "recv": 0}


@app.get("/api/system/stats")
@login_required
def api_system_stats():
    """CPU/RAM/диски/сеть для live-мониторинга в подвале Security."""
    if psutil is None:
        return jsonify({"ok": False, "error": "psutil не установлен"}), 200
    try:
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        ram = {
            "percent": round(vm.percent, 1),
            "used_mb": round((vm.total - vm.available) / 1024 / 1024, 1),
            "total_mb": round(vm.total / 1024 / 1024, 1),
        }
        disks = []
        seen = set()
        for part in psutil.disk_partitions(all=False):
            if "cdrom" in (part.opts or "").lower() or part.mountpoint in seen:
                continue
            seen.add(part.mountpoint)
            try:
                usage = psutil.disk_usage(part.mountpoint)
            except (PermissionError, OSError):
                continue
            label = (part.device or part.mountpoint).rstrip("\\/")
            if label.endswith(":"):
                label = label[:-1]
            disks.append({"label": label, "mount": part.mountpoint,
                          "percent": round(usage.percent, 1)})

        counters = psutil.net_io_counters()
        now = time.time()
        sent = int(counters.bytes_sent or 0)
        recv = int(counters.bytes_recv or 0)
        elapsed = now - float(_SEC_NET_STATE.get("ts") or 0.0)
        sent_mbps = recv_mbps = None
        if elapsed > 0.05 and _SEC_NET_STATE.get("ts"):
            sent_mbps = round((sent - _SEC_NET_STATE["sent"]) * 8 / elapsed / 1_000_000, 2)
            recv_mbps = round((recv - _SEC_NET_STATE["recv"]) * 8 / elapsed / 1_000_000, 2)
        _SEC_NET_STATE.update({"ts": now, "sent": sent, "recv": recv})
        return jsonify({
            "ok": True,
            "cpu": {"percent": round(cpu, 1)},
            "ram": ram,
            "disks": disks,
            "network": {"sent_mbps": sent_mbps, "recv_mbps": recv_mbps},
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 200


@app.route("/system")
@login_required
def system_page():
    modules = [
        {"name": "VHS-Streamer", "role": "Камеры, потоки, запись, ONVIF-прокси",
         "url": get_streamer_url(), "key": get_streamer_token()},
        {"name": "VHS-Viewer", "role": "Аналитика, распознавание, архив",
         "url": get_viewer_url(), "key": ""},
    ]
    for module in modules:
        module["online"] = None
        if module["url"]:
            headers = {}
            if module.get("key"):
                headers = {"X-VHS-Key": module["key"], "X-Ingest-Token": module["key"]}
            try:
                response = requests.get(
                    module["url"].rstrip("/") + "/api/integration/info",
                    headers=headers, timeout=2,
                )
                # 401/403 = сервис жив, но требует ключ — это не «недоступен».
                module["online"] = response.status_code < 500
            except requests.RequestException:
                module["online"] = False
    return render_template("system.html", modules=modules)



def _restart_service_process(script_name: str) -> None:
    """Перезапуск сервиса: systemd сделает это сам, на Windows — новый процесс."""
    import os
    import subprocess
    import sys
    import time

    time.sleep(1.2)
    root = str(Path(__file__).resolve().parent)
    script = os.path.join(root, script_name)
    try:
        if os.name == "nt":
            code = ("import time, runpy; time.sleep(4.0); "
                    "runpy.run_path(%r, run_name='__main__')" % script)
            flags = 0x08000000 | 0x01000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([sys.executable, "-c", code], cwd=root,
                             creationflags=flags, close_fds=True)
        else:
            subprocess.Popen([sys.executable, script], cwd=root, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    os._exit(0)




@app.post("/api/system/restart")
@login_required
def api_system_restart():
    import threading
    if (getattr(g, "user", None) or {}).get("role") != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403

    threading.Thread(target=_restart_service_process, args=("app.py",), daemon=True).start()
    return jsonify({"ok": True, "message": "Сервис перезапускается…"})

if __name__ == "__main__":
    app.run(
        host=os.environ.get("VHS_SECURITY_HOST", "127.0.0.1"),
        port=int(os.environ.get("VHS_SECURITY_PORT", "8300")),
        debug=os.environ.get("VHS_SECURITY_DEBUG", "0") == "1",
    )



