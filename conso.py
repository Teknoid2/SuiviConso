#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Suivi personnel de consommation - Dashboard local autonome (stdlib Python).

Lancement :
    python3 conso.py
    python3 conso.py --port 8501 --db ./suivi_conso.db --no-browser
"""

from __future__ import annotations

import argparse
import calendar
import csv
import errno
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import webbrowser
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

def get_default_db_path() -> Path:
    """Détermine le chemin SQLite par défaut adapté à l'environnement d'exécution."""
    env_db = os.environ.get("SUIVI_CONSO_DB")
    if env_db:
        return Path(env_db).expanduser()

    # Exécutable packagé (ex. PyInstaller .exe sous Windows)
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            base = Path(
                os.environ.get("LOCALAPPDATA")
                or os.environ.get("APPDATA")
                or (Path.home() / "AppData" / "Local")
            )
            return base / "SuiviConso" / "suivi_conso.db"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "SuiviConso" / "suivi_conso.db"
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        return base / "suivi-conso" / "suivi_conso.db"

    # Installation système Linux (.deb dans /usr ou /opt) ou AppImage (montage en lecture seule)
    script_dir = Path(__file__).resolve().parent
    is_appimage = bool(os.environ.get("APPIMAGE") or os.environ.get("APPDIR"))
    if sys.platform.startswith("linux") and (
        is_appimage or str(script_dir).startswith(("/usr/", "/opt/"))
    ):
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        return base / "suivi-conso" / "suivi_conso.db"

    # Exécution directe portable : base à côté du script
    return script_dir / "suivi_conso.db"


DEFAULT_DB = get_default_db_path()
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8501

TRIGGER_CATEGORIES = [
    "Stress",
    "Solitude",
    "Ennui",
    "Soirée",
    "Fatigue",
    "Émotion forte",
    "Autre",
]

DEFAULT_PRODUCT_SUGGESTIONS = [
    "Alcool",
    "Cannabis",
    "Tabac",
    "Cocaïne",
    "Médicaments",
    "Autre",
]

ISO_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def open_browser_quietly(url: str) -> None:
    """Ouvre l'URL dans le navigateur sans polluer stdout/stderr du terminal."""
    if sys.platform.startswith("linux"):
        opener = shutil.which("xdg-open")
        if opener:
            try:
                subprocess.Popen(
                    [opener, url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
                return
            except OSError:
                pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


def normalize_month_param(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if MONTH_RE.match(text):
        return text
    return None


def parse_occurred_at(raw: str) -> datetime | None:
    text = raw.strip()
    if not ISO_DT_RE.match(text):
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def normalize_occurred_at(raw: str) -> str | None:
    dt = parse_occurred_at(raw)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M")


class Storage:
    """Stockage SQLite local (une connexion par opération pour le multi-thread)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    units REAL NOT NULL DEFAULT 1,
                    cost_eur REAL NOT NULL DEFAULT 0,
                    product_type TEXT NOT NULL DEFAULT '',
                    trigger_cat TEXT NOT NULL DEFAULT 'Autre',
                    notes TEXT NOT NULL DEFAULT '',
                    is_demo INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(entries)").fetchall()
            }
            if "product_type" not in existing_cols:
                conn.execute("ALTER TABLE entries ADD COLUMN product_type TEXT NOT NULL DEFAULT ''")
            if "is_demo" not in existing_cols:
                conn.execute("ALTER TABLE entries ADD COLUMN is_demo INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_occurred_at ON entries(occurred_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_is_demo ON entries(is_demo)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cravings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    product_type TEXT NOT NULL DEFAULT '',
                    trigger_cat TEXT NOT NULL DEFAULT 'Autre',
                    intensity INTEGER NOT NULL DEFAULT 3,
                    notes TEXT NOT NULL DEFAULT '',
                    is_demo INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cravings_occurred_at ON cravings(occurred_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def get_settings(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "monthly_budget_eur": None,
            "weekly_product_limits": {},
            "product_units": {},
        }
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for row in rows:
            key = row["key"]
            try:
                val = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                continue
            if key == "monthly_budget_eur":
                if val is None:
                    defaults[key] = None
                else:
                    try:
                        num = float(val)
                        defaults[key] = round(num, 2) if math.isfinite(num) and num > 0 else None
                    except (TypeError, ValueError):
                        defaults[key] = None
            elif key == "weekly_product_limits" and isinstance(val, dict):
                cleaned: dict[str, float] = {}
                for k, v in val.items():
                    name = str(k or "").strip()[:80]
                    if not name:
                        continue
                    try:
                        num = float(v)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(num) and num > 0:
                        cleaned[name] = round(num, 2)
                defaults[key] = cleaned
            elif key == "product_units" and isinstance(val, dict):
                cleaned_u: dict[str, str] = {}
                for k, v in val.items():
                    name = str(k or "").strip()[:80]
                    unit = str(v or "").strip()[:24]
                    if name and unit:
                        cleaned_u[name] = unit
                defaults[key] = cleaned_u
        return defaults

    def save_settings(self, raw: dict[str, Any]) -> dict[str, Any]:
        budget: float | None = None
        raw_budget = raw.get("monthly_budget_eur")
        if raw_budget not in (None, "", 0, "0"):
            num = float(raw_budget)
            if not math.isfinite(num) or num < 0:
                raise ValueError("Le budget mensuel doit être un nombre positif.")
            budget = round(num, 2) if num > 0 else None

        limits: dict[str, float] = {}
        raw_limits = raw.get("weekly_product_limits")
        if isinstance(raw_limits, dict):
            for k, v in raw_limits.items():
                name = str(k or "").strip()[:80]
                if not name or v in (None, "", 0, "0"):
                    continue
                num = float(v)
                if not math.isfinite(num) or num < 0:
                    raise ValueError(f"Plafond invalide pour {name}.")
                if num > 0:
                    limits[name] = round(num, 2)

        units: dict[str, str] = {}
        raw_units = raw.get("product_units")
        if isinstance(raw_units, dict):
            for k, v in raw_units.items():
                name = str(k or "").strip()[:80]
                unit = str(v or "").strip()[:24]
                if name and unit:
                    units[name] = unit

        saved = {
            "monthly_budget_eur": budget,
            "weekly_product_limits": limits,
            "product_units": units,
        }
        with self._lock, self._connect() as conn:
            for k, v in saved.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (k, json.dumps(v, ensure_ascii=False)),
                )
        return saved

    def backup_to_bytes(self) -> bytes:
        with self._lock:
            fd, tmp_name = tempfile.mkstemp(suffix=".db", prefix="conso_backup_")
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                src = sqlite3.connect(str(self.db_path), timeout=10.0)
                dst = sqlite3.connect(str(tmp_path), timeout=10.0)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                return tmp_path.read_bytes()
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def import_json_data(
        self,
        entries_raw: list[Any],
        cravings_raw: list[Any],
        mode: str = "merge",
        settings_raw: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        if mode not in ("merge", "replace"):
            raise ValueError("Mode d'import invalide (attendu : 'merge' ou 'replace').")

        norm_entries: list[tuple[str, float, float, str, str, str, int]] = []
        for item in entries_raw:
            if not isinstance(item, dict):
                continue
            occ_raw = item.get("occurred_at")
            if not isinstance(occ_raw, str):
                continue
            occ = normalize_occurred_at(occ_raw)
            if occ is None:
                continue
            try:
                u = float(item.get("units", 0))
                c = float(item.get("cost_eur", 0))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(u) or not math.isfinite(c) or u < 0 or c < 0:
                continue
            p = str(item.get("product_type", "") or "").strip()[:80]
            t = str(item.get("trigger_cat", "Autre") or "").strip()[:60] or "Autre"
            n = str(item.get("notes", "") or "").strip()[:500]
            demo = 1 if item.get("is_demo", 0) in (1, "1", True) else 0
            norm_entries.append((occ, round(u, 4), round(c, 2), p, t, n, demo))

        norm_cravings: list[tuple[str, str, str, int, str, int]] = []
        for item in cravings_raw:
            if not isinstance(item, dict):
                continue
            occ_raw = item.get("occurred_at")
            if not isinstance(occ_raw, str):
                continue
            occ = normalize_occurred_at(occ_raw)
            if occ is None:
                continue
            try:
                inten = int(float(item.get("intensity", 3)))
            except (TypeError, ValueError):
                continue
            inten = max(1, min(5, inten))
            p = str(item.get("product_type", "") or "").strip()[:80]
            t = str(item.get("trigger_cat", "Autre") or "").strip()[:60] or "Autre"
            n = str(item.get("notes", "") or "").strip()[:500]
            demo = 1 if item.get("is_demo", 0) in (1, "1", True) else 0
            norm_cravings.append((occ, p, t, inten, n, demo))

        imported_entries = 0
        skipped_entries = 0
        imported_cravings = 0
        skipped_cravings = 0

        with self._lock, self._connect() as conn:
            if mode == "replace":
                conn.execute("DELETE FROM entries")
                conn.execute("DELETE FROM cravings")
                existing_e_keys: set[tuple[Any, ...]] = set()
                existing_c_keys: set[tuple[Any, ...]] = set()
            else:
                existing_e_keys = {
                    (
                        r["occurred_at"],
                        round(float(r["units"]), 4),
                        round(float(r["cost_eur"]), 2),
                        str(r["product_type"] or "").strip().lower(),
                        str(r["trigger_cat"] or "").strip().lower(),
                        str(r["notes"] or "").strip(),
                    )
                    for r in conn.execute(
                        "SELECT occurred_at, units, cost_eur, product_type, trigger_cat, notes FROM entries"
                    ).fetchall()
                }
                existing_c_keys = {
                    (
                        r["occurred_at"],
                        str(r["product_type"] or "").strip().lower(),
                        str(r["trigger_cat"] or "").strip().lower(),
                        int(r["intensity"] or 3),
                        str(r["notes"] or "").strip(),
                    )
                    for r in conn.execute(
                        "SELECT occurred_at, product_type, trigger_cat, intensity, notes FROM cravings"
                    ).fetchall()
                }

            for row in norm_entries:
                key = (row[0], row[1], row[2], row[3].lower(), row[4].lower(), row[5])
                if mode == "merge" and key in existing_e_keys:
                    skipped_entries += 1
                    continue
                conn.execute(
                    """
                    INSERT INTO entries (occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
                existing_e_keys.add(key)
                imported_entries += 1

            for row in norm_cravings:
                key = (row[0], row[1].lower(), row[2].lower(), row[3], row[4])
                if mode == "merge" and key in existing_c_keys:
                    skipped_cravings += 1
                    continue
                conn.execute(
                    """
                    INSERT INTO cravings (occurred_at, product_type, trigger_cat, intensity, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
                existing_c_keys.add(key)
                imported_cravings += 1

            if isinstance(settings_raw, dict):
                try:
                    budget = settings_raw.get("monthly_budget_eur")
                    if budget is not None and budget != "":
                        bv = float(budget)
                        if math.isfinite(bv) and bv > 0:
                            conn.execute(
                                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                ("monthly_budget_eur", json.dumps(round(bv, 2))),
                            )
                    if isinstance(settings_raw.get("weekly_product_limits"), dict):
                        lim = {
                            str(k).strip()[:80]: round(float(v), 2)
                            for k, v in settings_raw["weekly_product_limits"].items()
                            if str(k).strip() and float(v) > 0
                        }
                        conn.execute(
                            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            ("weekly_product_limits", json.dumps(lim, ensure_ascii=False)),
                        )
                    if isinstance(settings_raw.get("product_units"), dict):
                        pu = {
                            str(k).strip()[:80]: str(v).strip()[:24]
                            for k, v in settings_raw["product_units"].items()
                            if str(k).strip() and str(v).strip()
                        }
                        conn.execute(
                            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            ("product_units", json.dumps(pu, ensure_ascii=False)),
                        )
                except (TypeError, ValueError):
                    pass

        return {
            "imported_entries": imported_entries,
            "skipped_entries": skipped_entries,
            "imported_cravings": imported_cravings,
            "skipped_cravings": skipped_cravings,
        }

    def import_sqlite_bytes(
        self,
        db_bytes: bytes,
        mode: str = "merge",
    ) -> dict[str, int]:
        if mode not in ("merge", "replace"):
            raise ValueError("Mode d'import invalide (attendu : 'merge' ou 'replace').")
        if not db_bytes or len(db_bytes) < 100 or not db_bytes.startswith(b"SQLite format 3\x00"):
            raise ValueError("Fichier SQLite (.db) invalide.")

        fd, tmp_name = tempfile.mkstemp(suffix=".db", prefix="conso_import_")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(db_bytes)

            try:
                conn = sqlite3.connect(f"file:{tmp_path.as_posix()}?mode=ro", uri=True, timeout=10.0)
            except sqlite3.Error:
                conn = sqlite3.connect(str(tmp_path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "entries" not in tables:
                    raise ValueError("Base SQLite invalide : table 'entries' introuvable.")

                def _read_rows(table: str, required_cols: tuple[str, ...], optional_cols: tuple[str, ...]) -> list[dict[str, Any]]:
                    cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if not all(c in cols for c in required_cols):
                        return []
                    selected = [c for c in (*required_cols, *optional_cols) if c in cols]
                    query = f"SELECT {', '.join(selected)} FROM {table}"
                    return [dict(r) for r in conn.execute(query).fetchall()]

                entries_raw = _read_rows(
                    "entries",
                    ("occurred_at", "units", "cost_eur"),
                    ("product_type", "trigger_cat", "notes", "is_demo"),
                )
                cravings_raw: list[dict[str, Any]] = []
                if "cravings" in tables:
                    cravings_raw = _read_rows(
                        "cravings",
                        ("occurred_at",),
                        ("product_type", "trigger_cat", "intensity", "notes", "is_demo"),
                    )

                settings_raw: dict[str, Any] | None = None
                if "settings" in tables:
                    s_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(settings)").fetchall()}
                    if {"key", "value"}.issubset(s_cols):
                        settings_raw = {}
                        for r in conn.execute("SELECT key, value FROM settings").fetchall():
                            k = str(r["key"])
                            raw_v = r["value"]
                            if isinstance(raw_v, str):
                                try:
                                    settings_raw[k] = json.loads(raw_v)
                                except json.JSONDecodeError:
                                    settings_raw[k] = raw_v
                            else:
                                settings_raw[k] = raw_v
            except sqlite3.DatabaseError as err:
                raise ValueError(f"Impossible de lire la base SQLite : {err}") from err
            finally:
                conn.close()
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

        return self.import_json_data(entries_raw, cravings_raw, mode=mode, settings_raw=settings_raw)

    def create_craving(
        self,
        occurred_at: str,
        product_type: str,
        trigger_cat: str,
        intensity: int,
        notes: str,
        is_demo: int = 0,
    ) -> dict[str, Any]:
        demo_flag = 1 if is_demo else 0
        clamped_intensity = max(1, min(5, int(intensity)))
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO cravings (occurred_at, product_type, trigger_cat, intensity, notes, is_demo)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (occurred_at, product_type, trigger_cat, clamped_intensity, notes, demo_flag),
            )
            row = conn.execute(
                """
                SELECT id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo
                FROM cravings
                WHERE id = ?
                """,
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def list_cravings(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo
                FROM cravings
                ORDER BY occurred_at DESC, id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_craving(
        self,
        craving_id: int,
        occurred_at: str,
        product_type: str,
        trigger_cat: str,
        intensity: int,
        notes: str,
    ) -> dict[str, Any] | None:
        clamped_intensity = max(1, min(5, int(intensity)))
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE cravings
                SET occurred_at = ?, product_type = ?, trigger_cat = ?, intensity = ?, notes = ?
                WHERE id = ?
                """,
                (occurred_at, product_type, trigger_cat, clamped_intensity, notes, craving_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo
                FROM cravings
                WHERE id = ?
                """,
                (craving_id,),
            ).fetchone()
            return dict(row) if row else None

    def delete_craving(self, craving_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo
                FROM cravings
                WHERE id = ?
                """,
                (craving_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM cravings WHERE id = ?", (craving_id,))
            return dict(row)

    def restore_craving(
        self,
        occurred_at: str,
        product_type: str,
        trigger_cat: str,
        intensity: int,
        notes: str,
        is_demo: int = 0,
        craving_id: int | None = None,
    ) -> dict[str, Any]:
        demo_flag = 1 if is_demo else 0
        clamped_intensity = max(1, min(5, int(intensity)))
        with self._lock, self._connect() as conn:
            target_id: int | None = craving_id if isinstance(craving_id, int) and craving_id > 0 else None
            if target_id is not None:
                exists = conn.execute("SELECT 1 FROM cravings WHERE id = ?", (target_id,)).fetchone()
                if exists is not None:
                    target_id = None
            if target_id is not None:
                conn.execute(
                    """
                    INSERT INTO cravings (id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (target_id, occurred_at, product_type, trigger_cat, clamped_intensity, notes, demo_flag),
                )
                restored_id = target_id
            else:
                cur = conn.execute(
                    """
                    INSERT INTO cravings (occurred_at, product_type, trigger_cat, intensity, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (occurred_at, product_type, trigger_cat, clamped_intensity, notes, demo_flag),
                )
                restored_id = cur.lastrowid
            row = conn.execute(
                """
                SELECT id, occurred_at, product_type, trigger_cat, intensity, notes, is_demo
                FROM cravings
                WHERE id = ?
                """,
                (restored_id,),
            ).fetchone()
            return dict(row)

    def create_entry(
        self,
        occurred_at: str,
        units: float,
        cost_eur: float,
        trigger_cat: str,
        notes: str,
        product_type: str = "",
        is_demo: int = 0,
    ) -> dict[str, Any]:
        demo_flag = 1 if is_demo else 0
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO entries (occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (occurred_at, units, cost_eur, product_type, trigger_cat, notes, demo_flag),
            )
            entry_id = cur.lastrowid
            row = conn.execute(
                """
                SELECT id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo
                FROM entries
                WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            return dict(row)

    def list_all(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo
                FROM entries
                ORDER BY occurred_at DESC, id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_entry(
        self,
        entry_id: int,
        occurred_at: str,
        units: float,
        cost_eur: float,
        trigger_cat: str,
        notes: str,
        product_type: str = "",
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE entries
                SET occurred_at = ?, units = ?, cost_eur = ?, product_type = ?, trigger_cat = ?, notes = ?
                WHERE id = ?
                """,
                (occurred_at, units, cost_eur, product_type, trigger_cat, notes, entry_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo
                FROM entries
                WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            return dict(row) if row else None

    def delete_entry(self, entry_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo
                FROM entries
                WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
            return dict(row)

    def restore_entry(
        self,
        occurred_at: str,
        units: float,
        cost_eur: float,
        trigger_cat: str,
        notes: str,
        product_type: str = "",
        is_demo: int = 0,
        entry_id: int | None = None,
    ) -> dict[str, Any]:
        demo_flag = 1 if is_demo else 0
        with self._lock, self._connect() as conn:
            target_id: int | None = entry_id if isinstance(entry_id, int) and entry_id > 0 else None
            if target_id is not None:
                exists = conn.execute("SELECT 1 FROM entries WHERE id = ?", (target_id,)).fetchone()
                if exists is not None:
                    target_id = None
            if target_id is not None:
                conn.execute(
                    """
                    INSERT INTO entries (id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (target_id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, demo_flag),
                )
                restored_id = target_id
            else:
                cur = conn.execute(
                    """
                    INSERT INTO entries (occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (occurred_at, units, cost_eur, product_type, trigger_cat, notes, demo_flag),
                )
                restored_id = cur.lastrowid
            row = conn.execute(
                """
                SELECT id, occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo
                FROM entries
                WHERE id = ?
                """,
                (restored_id,),
            ).fetchone()
            return dict(row)

    def count_by_kind(self) -> tuple[int, int]:
        """Retourne (personal_count, demo_count) sur entries + cravings."""
        with self._lock, self._connect() as conn:
            row_e = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN is_demo = 0 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN is_demo = 1 THEN 1 ELSE 0 END), 0)
                FROM entries
                """
            ).fetchone()
            row_c = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN is_demo = 0 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN is_demo = 1 THEN 1 ELSE 0 END), 0)
                FROM cravings
                """
            ).fetchone()
            return int(row_e[0]) + int(row_c[0]), int(row_e[1]) + int(row_c[1])

    def delete_demo_data(self) -> int:
        with self._lock, self._connect() as conn:
            cur_entries = conn.execute("DELETE FROM entries WHERE is_demo = 1")
            cur_cravings = conn.execute("DELETE FROM cravings WHERE is_demo = 1")
            return cur_entries.rowcount + cur_cravings.rowcount

    def delete_all(self) -> int:
        with self._lock, self._connect() as conn:
            cur_entries = conn.execute("DELETE FROM entries")
            cur_cravings = conn.execute("DELETE FROM cravings")
            return cur_entries.rowcount + cur_cravings.rowcount

    def insert_demo_data(self) -> int:
        now = datetime.now().replace(second=0, microsecond=0)

        def shift_month(base: datetime, months_back: int, day: int, hour: int, minute: int) -> datetime:
            total_months = base.year * 12 + (base.month - 1) - months_back
            year = total_months // 12
            month = total_months % 12 + 1
            safe_day = max(1, min(day, 28))
            return datetime(year, month, safe_day, hour, minute)

        # Format : (months_ago, day, hour, minute, units, cost, product_type, trigger, note)
        monthly_samples = [
            # Il y a 5 mois : reprise légère (3 épisodes, 4 prises)
            (5, 5, 20, 30, 1, 20.0, "Tabac", "Fatigue", "Semaine chargée"),
            (5, 16, 22, 10, 2, 40.0, "Alcool", "Soirée", "Sortie entre amis"),
            (5, 25, 19, 45, 1, 20.0, "Cannabis", "Ennui", "Dimanche soir calme"),
            # Il y a 4 mois : hausse modérée (4 épisodes, 6 prises)
            (4, 3, 21, 15, 2, 40.0, "Alcool", "Stress", "Pression au travail"),
            (4, 11, 23, 0, 1, 25.0, "Cannabis", "Solitude", "Soirée seul"),
            (4, 19, 20, 20, 2, 45.0, "Alcool", "Soirée", "Anniversaire"),
            (4, 26, 18, 50, 1, 20.0, "Tabac", "Fatigue", "Manque de sommeil"),
            # Il y a 3 mois : stabilisation (3 épisodes, 5 prises)
            (3, 6, 21, 40, 2, 35.0, "Cannabis", "Ennui", "Week-end sans plan"),
            (3, 15, 22, 20, 1, 25.0, "Tabac", "Émotion forte", "Contrariété"),
            (3, 24, 20, 5, 2, 40.0, "Alcool", "Stress", "Délai serré"),
            # Il y a 2 mois : PIC net (7 épisodes, 16 prises)
            (2, 2, 21, 10, 2, 45.0, "Alcool", "Stress", "Début de mois tendu"),
            (2, 6, 23, 15, 3, 65.0, "Alcool", "Soirée", "Soirée prolongée"),
            (2, 10, 19, 30, 2, 40.0, "Cannabis", "Solitude", "Moral en baisse"),
            (2, 14, 22, 45, 3, 60.0, "Alcool", "Soirée", "Sortie de fin de semaine"),
            (2, 18, 20, 15, 2, 40.0, "Cannabis", "Stress", "Accumulation de fatigue"),
            (2, 22, 21, 50, 2, 45.0, "Tabac", "Émotion forte", "Tension familiale"),
            (2, 26, 19, 20, 2, 35.0, "Alcool", "Ennui", "Fin de mois difficile"),
            # Il y a 1 mois : baisse (4 épisodes, 7 prises)
            (1, 5, 20, 30, 2, 40.0, "Alcool", "Stress", "Rentrée chargée"),
            (1, 12, 22, 5, 2, 40.0, "Alcool", "Soirée", "Dîner tardif"),
            (1, 19, 21, 0, 1, 20.0, "Cannabis", "Solitude", "Insomnie"),
            (1, 25, 19, 40, 2, 35.0, "Tabac", "Fatigue", "Baisse d'énergie"),
        ]

        # 5 entrées récentes dans les 25 derniers jours (vues 7j et 30j)
        recent_samples = [
            (22, 21, 15, 1, 25.0, "Cannabis", "Solitude", "Soirée calme à la maison"),
            (15, 20, 45, 2, 40.0, "Alcool", "Stress", "Fin de semaine chargée"),
            (9, 23, 5, 2, 45.0, "Alcool", "Soirée", "Sortie improviste"),
            (4, 19, 30, 1, 20.0, "Tabac", "Ennui", "Après-midi long"),
            (1, 21, 20, 1, 20.0, "Cannabis", "Fatigue", "Suivi régulier"),
        ]

        rows = []
        for months_ago, day, hour, minute, units, cost, product, trigger, note in monthly_samples:
            dt = shift_month(now, months_ago, day, hour, minute)
            rows.append((dt.strftime("%Y-%m-%dT%H:%M"), float(units), float(cost), product, trigger, note, 1))

        for days_ago, hour, minute, units, cost, product, trigger, note in recent_samples:
            dt = (now - timedelta(days=days_ago)).replace(hour=hour, minute=minute)
            rows.append((dt.strftime("%Y-%m-%dT%H:%M"), float(units), float(cost), product, trigger, note, 1))

        # Envies évitées d'exemple (is_demo = 1)
        craving_monthly_samples = [
            (2, 8, 21, 0, "Alcool", "Stress", 4, "Marche rapide de 20 min"),
            (1, 14, 19, 30, "Cannabis", "Solitude", 3, "Appel d'un ami"),
            (1, 22, 22, 15, "Tabac", "Fatigue", 3, "Respiration profonde"),
        ]
        craving_recent_samples = [
            (12, 20, 30, "Alcool", "Soirée", 5, "Quitté la soirée plus tôt"),
            (5, 18, 45, "Cannabis", "Ennui", 2, "Séance de sport"),
            (2, 21, 10, "Tabac", "Stress", 4, "Tisane et lecture"),
        ]

        craving_rows = []
        for months_ago, day, hour, minute, product, trigger, intensity, note in craving_monthly_samples:
            dt = shift_month(now, months_ago, day, hour, minute)
            craving_rows.append((dt.strftime("%Y-%m-%dT%H:%M"), product, trigger, int(intensity), note, 1))

        for days_ago, hour, minute, product, trigger, intensity, note in craving_recent_samples:
            dt = (now - timedelta(days=days_ago)).replace(hour=hour, minute=minute)
            craving_rows.append((dt.strftime("%Y-%m-%dT%H:%M"), product, trigger, int(intensity), note, 1))

        with self._lock, self._connect() as conn:
            # Opération idempotente : remplace uniquement les anciens exemples sans toucher aux données perso
            conn.execute("DELETE FROM entries WHERE is_demo = 1")
            conn.execute("DELETE FROM cravings WHERE is_demo = 1")
            conn.executemany(
                """
                INSERT INTO entries (occurred_at, units, cost_eur, product_type, trigger_cat, notes, is_demo)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.executemany(
                """
                INSERT INTO cravings (occurred_at, product_type, trigger_cat, intensity, notes, is_demo)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                craving_rows,
            )
        return len(rows) + len(craving_rows)


def _norm_product(entry: dict[str, Any]) -> str:
    return str(entry.get("product_type", "") or "").strip() or "Non précisé"


def _norm_trigger(entry: dict[str, Any]) -> str:
    return str(entry.get("trigger_cat", "") or "").strip() or "Autre"


def _build_daily_series(
    parsed_entries: list[tuple[datetime, dict[str, Any]]],
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    span_days = (end_date - start_date).days
    if span_days < 0:
        return []
    day_buckets: dict[str, dict[str, Any]] = {}
    day_product_maps: dict[str, dict[str, list[float]]] = {}
    for offset in range(span_days + 1):
        d = start_date + timedelta(days=offset)
        key = d.isoformat()
        day_buckets[key] = {"date": key, "count": 0, "units": 0.0, "cost": 0.0, "product_breakdown": []}
        day_product_maps[key] = {}

    for dt, entry in parsed_entries:
        day_key = dt.date().isoformat()
        if day_key not in day_buckets:
            continue
        units_val = float(entry["units"])
        cost_val = float(entry["cost_eur"])
        prod_name = _norm_product(entry)
        day_buckets[day_key]["count"] += 1
        day_buckets[day_key]["units"] = round(
            day_buckets[day_key]["units"] + units_val, 2
        )
        day_buckets[day_key]["cost"] = round(
            day_buckets[day_key]["cost"] + cost_val, 2
        )
        dp = day_product_maps[day_key].get(prod_name)
        if dp is None:
            day_product_maps[day_key][prod_name] = [units_val, cost_val]
        else:
            dp[0] = round(dp[0] + units_val, 2)
            dp[1] = round(dp[1] + cost_val, 2)

    for key, pmap in day_product_maps.items():
        day_buckets[key]["product_breakdown"] = [
            {"product": pname, "units": round(vals[0], 2), "cost": round(vals[1], 2)}
            for pname, vals in sorted(pmap.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0].lower()))
        ]

    return list(day_buckets.values())


def compute_dashboard_payload(
    all_entries: list[dict[str, Any]],
    days_param: str,
    month_param: str | None = None,
    product_param: str | None = None,
    trigger_param: str | None = None,
    cravings: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now()
    today = now.date()
    selected_month = normalize_month_param(month_param)
    raw_cravings_all = cravings if isinstance(cravings, list) else []
    safe_settings = settings if isinstance(settings, dict) else {
        "monthly_budget_eur": None,
        "weekly_product_limits": {},
        "product_units": {},
    }

    # Comptage données personnelles vs exemples (entries + cravings sur la base complète)
    entries_demo_count = sum(1 for e in all_entries if int(e.get("is_demo", 0) or 0) == 1)
    entries_personal_count = len(all_entries) - entries_demo_count
    cravings_demo_count = sum(1 for c in raw_cravings_all if int(c.get("is_demo", 0) or 0) == 1)
    cravings_personal_count = len(raw_cravings_all) - cravings_demo_count
    demo_count = entries_demo_count + cravings_demo_count
    personal_count = entries_personal_count + cravings_personal_count

    # Mois disponibles sur tout l'historique (pour le sélecteur mensuel global)
    available_months_set: set[str] = set()
    for e in all_entries:
        dt_all = parse_occurred_at(str(e.get("occurred_at", "")))
        if dt_all is not None:
            available_months_set.add(dt_all.strftime("%Y-%m"))
    available_months = sorted(available_months_set, reverse=True)

    # Produits connus sur tout l'historique (suggestions + filtre global)
    known_products_map: dict[str, str] = {}
    has_unspecified = False
    for e in all_entries:
        p_raw = str(e.get("product_type", "") or "").strip()
        if p_raw:
            if p_raw.lower() not in known_products_map:
                known_products_map[p_raw.lower()] = p_raw
        else:
            has_unspecified = True
    known_products = sorted(known_products_map.values(), key=lambda s: s.lower())
    filter_products = list(known_products)
    if has_unspecified:
        filter_products.append("Non précisé")

    selected_product: str | None = None
    if product_param:
        p_query = product_param.strip().lower()
        for fp in filter_products:
            if fp.lower() == p_query:
                selected_product = fp
                break

    if selected_product is not None:
        product_scoped_entries = [e for e in all_entries if _norm_product(e).lower() == selected_product.lower()]
    else:
        product_scoped_entries = all_entries

    # Déclencheurs connus sur tout l'historique (pour filtre global)
    known_triggers_map: dict[str, str] = {}
    for e in all_entries:
        t_norm = _norm_trigger(e)
        if t_norm.lower() not in known_triggers_map:
            known_triggers_map[t_norm.lower()] = t_norm
    filter_triggers = sorted(known_triggers_map.values(), key=lambda s: s.lower())

    selected_trigger: str | None = None
    if trigger_param:
        t_query = trigger_param.strip().lower()
        for ft in filter_triggers:
            if ft.lower() == t_query:
                selected_trigger = ft
                break

    if selected_trigger is not None:
        scoped_entries = [e for e in product_scoped_entries if _norm_trigger(e).lower() == selected_trigger.lower()]
    else:
        scoped_entries = product_scoped_entries

    # Coût cumulé total et jours depuis la dernière entrée (sur le périmètre filtré)
    total_cost = round(sum(float(e["cost_eur"]) for e in scoped_entries), 2)

    latest_dt: datetime | None = None
    product_parsed_entries: list[tuple[datetime, dict[str, Any]]] = []
    for entry in product_scoped_entries:
        dt = parse_occurred_at(str(entry["occurred_at"]))
        if dt is None:
            continue
        product_parsed_entries.append((dt, entry))

    if selected_trigger is not None:
        parsed_entries = [
            (dt, entry)
            for dt, entry in product_parsed_entries
            if _norm_trigger(entry).lower() == selected_trigger.lower()
        ]
    else:
        parsed_entries = product_parsed_entries

    for dt, _ in parsed_entries:
        if latest_dt is None or dt > latest_dt:
            latest_dt = dt

    days_since_last: int | None = None
    last_entry_at: str | None = None
    if latest_dt is not None:
        days_since_last = max(0, (now.date() - latest_dt.date()).days)
        last_entry_at = latest_dt.strftime("%Y-%m-%dT%H:%M")

    # Record personnel : plus long intervalle sans entrée sur tout l'historique (périmètre filtré)
    past_unique_dates = sorted({dt.date() for dt, _ in parsed_entries if dt.date() <= today})
    longest_sober_days: int | None = None
    longest_sober_start: str | None = None
    longest_sober_end: str | None = None
    longest_sober_is_current = False
    if past_unique_dates:
        best_gap = days_since_last if days_since_last is not None else 0
        best_start: date | None = past_unique_dates[-1]
        best_end: date | None = today
        best_is_current = True
        for prev_d, curr_d in zip(past_unique_dates, past_unique_dates[1:]):
            gap = (curr_d - prev_d).days
            if gap > best_gap:
                best_gap = gap
                best_start = prev_d
                best_end = curr_d
                best_is_current = False
        longest_sober_days = best_gap
        longest_sober_start = best_start.isoformat() if best_start else None
        longest_sober_end = best_end.isoformat() if best_end else None
        longest_sober_is_current = best_is_current

    # Agrégation mensuelle sur TOUT l'historique (filtré par produit si sélectionné)
    month_buckets: dict[str, dict[str, Any]] = {}
    all_product_totals: dict[str, list[float]] = {}
    for dt, entry in parsed_entries:
        mkey = dt.strftime("%Y-%m")
        if mkey not in month_buckets:
            month_buckets[mkey] = {
                "month": mkey,
                "count": 0,
                "units": 0.0,
                "cost": 0.0,
                "days_set": set(),
                "trigger_counts": {},
                "product_counts": {},
            }
        bucket = month_buckets[mkey]
        units_val = float(entry["units"])
        cost_val = float(entry["cost_eur"])
        cat = _norm_trigger(entry)
        prod = _norm_product(entry)

        bucket["count"] += 1
        bucket["units"] = round(bucket["units"] + units_val, 2)
        bucket["cost"] = round(bucket["cost"] + cost_val, 2)
        bucket["days_set"].add(dt.date().isoformat())

        t_info = bucket["trigger_counts"].get(cat)
        if t_info is None:
            bucket["trigger_counts"][cat] = [units_val, 1, cost_val]
        else:
            t_info[0] = round(t_info[0] + units_val, 2)
            t_info[1] += 1
            t_info[2] = round(t_info[2] + cost_val, 2)

        p_info = bucket["product_counts"].get(prod)
        if p_info is None:
            bucket["product_counts"][prod] = [units_val, 1, cost_val]
        else:
            p_info[0] = round(p_info[0] + units_val, 2)
            p_info[1] += 1
            p_info[2] = round(p_info[2] + cost_val, 2)

        tot_info = all_product_totals.get(prod)
        if tot_info is None:
            all_product_totals[prod] = [units_val, cost_val]
        else:
            tot_info[0] = round(tot_info[0] + units_val, 2)
            tot_info[1] = round(tot_info[1] + cost_val, 2)

    monthly_series: list[dict[str, Any]] = []
    prev_item: dict[str, Any] | None = None
    for mkey in sorted(month_buckets.keys()):
        b = month_buckets[mkey]
        count = b["count"]
        units = round(b["units"], 2)
        cost = round(b["cost"], 2)
        avg_cost_per_entry = round(cost / count, 2) if count > 0 else 0.0
        avg_cost_per_unit = round(cost / units, 2) if units > 0 else 0.0
        top_trigger = None
        if b["trigger_counts"]:
            top_trigger = sorted(
                b["trigger_counts"].items(),
                key=lambda kv: (-kv[1][0], -kv[1][1], -kv[1][2], kv[0].lower()),
            )[0][0]
        product_breakdown = [
            {"product": pname, "units": round(vals[0], 2), "cost": round(vals[2], 2)}
            for pname, vals in sorted(
                b["product_counts"].items(),
                key=lambda kv: (-kv[1][0], -kv[1][2], kv[0].lower()),
            )
        ]
        top_product = product_breakdown[0]["product"] if product_breakdown else None

        prev_month = prev_item["month"] if prev_item else None
        delta_units_pct: float | None = None
        delta_cost_pct: float | None = None
        if prev_item is not None:
            if prev_item["units"] > 0:
                delta_units_pct = round(((units - prev_item["units"]) / prev_item["units"]) * 100.0, 1)
            if prev_item["cost"] > 0:
                delta_cost_pct = round(((cost - prev_item["cost"]) / prev_item["cost"]) * 100.0, 1)

        item = {
            "month": mkey,
            "count": count,
            "units": units,
            "cost": cost,
            "active_days": len(b["days_set"]),
            "avg_cost_per_entry": avg_cost_per_entry,
            "avg_cost_per_unit": avg_cost_per_unit,
            "product_breakdown": product_breakdown,
            "top_product": top_product,
            "top_trigger": top_trigger,
            "prev_month": prev_month,
            "delta_units_pct": delta_units_pct,
            "delta_cost_pct": delta_cost_pct,
        }
        monthly_series.append(item)
        prev_item = item

    month_count = len(monthly_series)
    m_total_count = sum(m["count"] for m in monthly_series)
    m_total_units = round(sum(m["units"] for m in monthly_series), 2)
    m_total_cost = round(sum(m["cost"] for m in monthly_series), 2)

    if month_count > 0:
        avg_count = round(m_total_count / month_count, 2)
        avg_units = round(m_total_units / month_count, 2)
        avg_cost = round(m_total_cost / month_count, 2)
        peak_units_month = max(
            monthly_series,
            key=lambda m: (m["units"], m["count"], m["cost"], m["month"]),
        )
        peak_cost_month = max(
            monthly_series,
            key=lambda m: (m["cost"], m["units"], m["count"], m["month"]),
        )
        peak_count_month = max(
            monthly_series,
            key=lambda m: (m["count"], m["units"], m["cost"], m["month"]),
        )
        product_totals = [
            {
                "product": pname,
                "total_units": round(vals[0], 2),
                "avg_units": round(vals[0] / month_count, 2),
                "total_cost": round(vals[1], 2),
            }
            for pname, vals in sorted(
                all_product_totals.items(),
                key=lambda kv: (-kv[1][0], -kv[1][1], kv[0].lower()),
            )
        ]
    else:
        avg_count = 0.0
        avg_units = 0.0
        avg_cost = 0.0
        peak_units_month = None
        peak_cost_month = None
        peak_count_month = None
        product_totals = []

    monthly_stats = {
        "month_count": month_count,
        "total_count": m_total_count,
        "total_units": m_total_units,
        "total_cost": m_total_cost,
        "avg_count": avg_count,
        "avg_units": avg_units,
        "avg_cost": avg_cost,
        "product_totals": product_totals,
        "peak_units_month": peak_units_month,
        "peak_cost_month": peak_cost_month,
        "peak_count_month": peak_count_month,
    }

    days_window: int | None
    if days_param == "all":
        days_window = None
    elif days_param in ("7", "30", "90", "365"):
        days_window = int(days_param)
    else:
        days_window = 30
        days_param = "30"

    if selected_month is not None:
        sel_year, sel_month = map(int, selected_month.split("-"))
        last_day = calendar.monthrange(sel_year, sel_month)[1]
        start_date = date(sel_year, sel_month, 1)
        end_date = date(sel_year, sel_month, last_day)
        if sel_month == 1:
            prev_year, prev_month = sel_year - 1, 12
        else:
            prev_year, prev_month = sel_year, sel_month - 1
        prev_last_day = calendar.monthrange(prev_year, prev_month)[1]
        prev_start = date(prev_year, prev_month, 1)
        prev_end = date(prev_year, prev_month, prev_last_day)

        filtered_pairs = [(dt, e) for dt, e in parsed_entries if start_date <= dt.date() <= end_date]
        filtered = [e for _, e in filtered_pairs]
        prev_units = round(
            sum(float(e["units"]) for dt, e in parsed_entries if prev_start <= dt.date() <= prev_end),
            2,
        )
        curr_units = round(sum(float(e["units"]) for e in filtered), 2)
        if prev_units > 0:
            trend_pct = round(((curr_units - prev_units) / prev_units) * 100.0, 1)
        else:
            trend_pct = None
    elif days_window is None:
        filtered = [e for _, e in parsed_entries]
        filtered_pairs = parsed_entries
        trend_pct: float | None = None
        if parsed_entries:
            start_date = min(dt.date() for dt, _ in parsed_entries)
            end_date = max(today, max(dt.date() for dt, _ in parsed_entries))
        else:
            start_date = today - timedelta(days=29)
            end_date = today
    else:
        start_date = today - timedelta(days=days_window - 1)
        end_date = today
        prev_start = start_date - timedelta(days=days_window)
        prev_end = start_date - timedelta(days=1)

        filtered_pairs = [(dt, e) for dt, e in parsed_entries if start_date <= dt.date() <= end_date]
        filtered = [e for _, e in filtered_pairs]
        prev_units = round(
            sum(float(e["units"]) for dt, e in parsed_entries if prev_start <= dt.date() <= prev_end),
            2,
        )
        curr_units = round(sum(float(e["units"]) for e in filtered), 2)
        if prev_units > 0:
            trend_pct = round(((curr_units - prev_units) / prev_units) * 100.0, 1)
        else:
            trend_pct = None

    period_count = len(filtered)
    period_units = round(sum(float(e["units"]) for e in filtered), 2)
    period_cost = round(sum(float(e["cost_eur"]) for e in filtered), 2)

    # Série journalière ordonnée sur toute la période sélectionnée (sans troncature)
    daily_series = _build_daily_series(filtered_pairs, start_date, end_date)

    # Moyennes glissantes 7j et 30j calculées sur tout l'historique filtré (sans effet de bord)
    if daily_series:
        ma_start = start_date - timedelta(days=29)
        day_units_all: dict[date, float] = {}
        day_cost_all: dict[date, float] = {}
        for dt, entry in parsed_entries:
            d_key = dt.date()
            if ma_start <= d_key <= end_date:
                day_units_all[d_key] = day_units_all.get(d_key, 0.0) + float(entry["units"])
                day_cost_all[d_key] = day_cost_all.get(d_key, 0.0) + float(entry["cost_eur"])
        total_span = (end_date - ma_start).days + 1
        prefix_units = [0.0] * (total_span + 1)
        prefix_cost = [0.0] * (total_span + 1)
        for i in range(total_span):
            d_cur = ma_start + timedelta(days=i)
            prefix_units[i + 1] = prefix_units[i] + day_units_all.get(d_cur, 0.0)
            prefix_cost[i + 1] = prefix_cost[i] + day_cost_all.get(d_cur, 0.0)
        for idx, pt in enumerate(daily_series):
            end_i = 29 + idx + 1
            start_7 = max(0, end_i - 7)
            start_30 = max(0, end_i - 30)
            pt["ma7_units"] = round((prefix_units[end_i] - prefix_units[start_7]) / 7.0, 2)
            pt["ma30_units"] = round((prefix_units[end_i] - prefix_units[start_30]) / 30.0, 2)
            pt["ma7_cost"] = round((prefix_cost[end_i] - prefix_cost[start_7]) / 7.0, 2)
            pt["ma30_cost"] = round((prefix_cost[end_i] - prefix_cost[start_30]) / 30.0, 2)

    trigger_map: dict[str, dict[str, Any]] = {}
    trigger_product_maps: dict[str, dict[str, list[float]]] = {}
    product_map: dict[str, dict[str, Any]] = {}

    if selected_trigger is not None:
        if days_window is None and selected_month is None:
            trigger_pairs = product_parsed_entries
        else:
            trigger_pairs = [(dt, e) for dt, e in product_parsed_entries if start_date <= dt.date() <= end_date]
    else:
        trigger_pairs = filtered_pairs

    for dt, entry in trigger_pairs:
        units_val = float(entry["units"])
        cost_val = float(entry["cost_eur"])
        prod_name = _norm_product(entry)
        cat = _norm_trigger(entry)
        if cat not in trigger_map:
            trigger_map[cat] = {"category": cat, "count": 0, "units": 0.0, "cost": 0.0, "product_breakdown": []}
            trigger_product_maps[cat] = {}
        trigger_map[cat]["count"] += 1
        trigger_map[cat]["units"] = round(trigger_map[cat]["units"] + units_val, 2)
        trigger_map[cat]["cost"] = round(trigger_map[cat]["cost"] + cost_val, 2)
        tp = trigger_product_maps[cat].get(prod_name)
        if tp is None:
            trigger_product_maps[cat][prod_name] = [units_val, cost_val]
        else:
            tp[0] = round(tp[0] + units_val, 2)
            tp[1] = round(tp[1] + cost_val, 2)

    for dt, entry in filtered_pairs:
        units_val = float(entry["units"])
        cost_val = float(entry["cost_eur"])
        prod_name = _norm_product(entry)

        if prod_name not in product_map:
            product_map[prod_name] = {"product": prod_name, "count": 0, "units": 0.0, "cost": 0.0}
        product_map[prod_name]["count"] += 1
        product_map[prod_name]["units"] = round(product_map[prod_name]["units"] + units_val, 2)
        product_map[prod_name]["cost"] = round(product_map[prod_name]["cost"] + cost_val, 2)

    for cat, pmap in trigger_product_maps.items():
        trigger_map[cat]["product_breakdown"] = [
            {"product": pname, "units": round(vals[0], 2), "cost": round(vals[1], 2)}
            for pname, vals in sorted(pmap.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0].lower()))
        ]

    # Tri cohérent : priorité à la quantité consommée, puis fréquence, puis coût
    triggers = sorted(
        trigger_map.values(),
        key=lambda item: (-item["units"], -item["count"], -item["cost"], item["category"].lower()),
    )
    products = sorted(
        product_map.values(),
        key=lambda item: (-item["units"], -item["count"], -item["cost"], item["product"].lower()),
    )

    top_trigger = triggers[0]["category"] if triggers else None

    # Heatmap jour de la semaine (0=lundi..6=dimanche) × heure (0..23) sur la période filtrée
    heatmap_cells: dict[tuple[int, int], dict[str, Any]] = {}
    heatmap_products: dict[tuple[int, int], dict[str, list[float]]] = {}
    for dt, entry in filtered_pairs:
        key = (dt.weekday(), dt.hour)
        units_val = float(entry["units"])
        cost_val = float(entry["cost_eur"])
        prod_name = _norm_product(entry)
        cell = heatmap_cells.get(key)
        if cell is None:
            cell = {"weekday": key[0], "hour": key[1], "count": 0, "units": 0.0, "cost": 0.0}
            heatmap_cells[key] = cell
            heatmap_products[key] = {}
        cell["count"] += 1
        cell["units"] = round(cell["units"] + units_val, 2)
        cell["cost"] = round(cell["cost"] + cost_val, 2)
        hp = heatmap_products[key].get(prod_name)
        if hp is None:
            heatmap_products[key][prod_name] = [units_val, cost_val]
        else:
            hp[0] = round(hp[0] + units_val, 2)
            hp[1] = round(hp[1] + cost_val, 2)

    weekday_hour_heatmap: list[dict[str, Any]] = []
    for (wd, hr), cell in sorted(heatmap_cells.items()):
        pmap = heatmap_products[(wd, hr)]
        cell["product_breakdown"] = [
            {"product": pname, "units": round(vals[0], 2), "cost": round(vals[1], 2)}
            for pname, vals in sorted(pmap.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0].lower()))
        ]
        weekday_hour_heatmap.append(cell)

    # 1. Calendrier annuel (style GitHub) : 365 derniers jours jusqu'à aujourd'hui
    cal_start = today - timedelta(days=364)
    annual_calendar = _build_daily_series(parsed_entries, cal_start, today)

    # 2. Semaine type (lundi=0 .. dimanche=6) sur la période filtrée
    wd_counts_in_span = [0] * 7
    span_len = max(0, (end_date - start_date).days + 1)
    for offset in range(span_len):
        wd_counts_in_span[(start_date + timedelta(days=offset)).weekday()] += 1
    weekday_buckets: list[dict[str, Any]] = [
        {
            "weekday": wd,
            "count": 0,
            "units": 0.0,
            "cost": 0.0,
            "days_in_period": wd_counts_in_span[wd],
            "avg_count": 0.0,
            "avg_units": 0.0,
            "avg_cost": 0.0,
        }
        for wd in range(7)
    ]
    for dt, entry in filtered_pairs:
        wb = weekday_buckets[dt.weekday()]
        wb["count"] += 1
        wb["units"] = round(wb["units"] + float(entry["units"]), 2)
        wb["cost"] = round(wb["cost"] + float(entry["cost_eur"]), 2)
    for wb in weekday_buckets:
        denom = wb["days_in_period"]
        if denom > 0:
            wb["avg_count"] = round(wb["count"] / denom, 2)
            wb["avg_units"] = round(wb["units"] / denom, 2)
            wb["avg_cost"] = round(wb["cost"] / denom, 2)

    # 3. Corrélation déclencheur × produit (sur toute la période/mois, avant filtre produit/déclencheur)
    period_all_pairs: list[tuple[datetime, dict[str, Any]]] = []
    for entry in all_entries:
        dt_p = parse_occurred_at(str(entry.get("occurred_at", "")))
        if dt_p is None:
            continue
        if selected_month is not None or days_window is not None:
            if not (start_date <= dt_p.date() <= end_date):
                continue
        period_all_pairs.append((dt_p, entry))
    matrix_cells_map: dict[tuple[str, str], dict[str, Any]] = {}
    matrix_trig_totals: dict[str, float] = {}
    matrix_prod_totals: dict[str, float] = {}
    for _, entry in period_all_pairs:
        t_name = _norm_trigger(entry)
        p_name = _norm_product(entry)
        u_val = float(entry["units"])
        c_val = float(entry["cost_eur"])
        key = (t_name, p_name)
        mc = matrix_cells_map.get(key)
        if mc is None:
            mc = {"trigger": t_name, "product": p_name, "count": 0, "units": 0.0, "cost": 0.0}
            matrix_cells_map[key] = mc
        mc["count"] += 1
        mc["units"] = round(mc["units"] + u_val, 2)
        mc["cost"] = round(mc["cost"] + c_val, 2)
        matrix_trig_totals[t_name] = matrix_trig_totals.get(t_name, 0.0) + u_val
        matrix_prod_totals[p_name] = matrix_prod_totals.get(p_name, 0.0) + u_val
    matrix_triggers = sorted(matrix_trig_totals.keys(), key=lambda k: (-matrix_trig_totals[k], k.lower()))
    matrix_products = sorted(matrix_prod_totals.keys(), key=lambda k: (-matrix_prod_totals[k], k.lower()))
    trigger_product_matrix = {
        "triggers": matrix_triggers,
        "products": matrix_products,
        "cells": list(matrix_cells_map.values()),
    }

    # 4. Envies évitées (cravings) : filtrées selon les mêmes critères
    raw_cravings = cravings if isinstance(cravings, list) else []
    cravings_by_date: dict[str, int] = {}
    filtered_cravings: list[dict[str, Any]] = []
    craving_trigger_map: dict[str, list[int]] = {}
    for c in raw_cravings:
        dt_c = parse_occurred_at(str(c.get("occurred_at", "")))
        if dt_c is None:
            continue
        p_norm = _norm_product(c)
        t_norm = _norm_trigger(c)
        if selected_product is not None and p_norm.lower() != selected_product.lower():
            continue
        if selected_trigger is not None and t_norm.lower() != selected_trigger.lower():
            continue
        if cal_start <= dt_c.date() <= today:
            d_iso = dt_c.date().isoformat()
            cravings_by_date[d_iso] = cravings_by_date.get(d_iso, 0) + 1
        if selected_month is not None or days_window is not None:
            if not (start_date <= dt_c.date() <= end_date):
                continue
        filtered_cravings.append(c)
        intensity_val = max(1, min(5, int(c.get("intensity", 3) or 3)))
        info = craving_trigger_map.get(t_norm)
        if info is None:
            craving_trigger_map[t_norm] = [1, intensity_val]
        else:
            info[0] += 1
            info[1] += intensity_val

    craving_by_trigger = sorted(
        [
            {
                "trigger": t_name,
                "count": vals[0],
                "avg_intensity": round(vals[1] / vals[0], 1),
            }
            for t_name, vals in craving_trigger_map.items()
        ],
        key=lambda x: (-x["count"], -x["avg_intensity"], x["trigger"].lower()),
    )
    avg_craving_intensity = (
        round(
            sum(max(1, min(5, int(c.get("intensity", 3) or 3))) for c in filtered_cravings)
            / len(filtered_cravings),
            1,
        )
        if filtered_cravings
        else None
    )
    craving_stats = {
        "period_count": len(filtered_cravings),
        "total_count": len(raw_cravings),
        "avg_intensity": avg_craving_intensity,
        "by_trigger": craving_by_trigger,
        "by_date": cravings_by_date,
    }

    # 5. Taux de résistance & économies estimées
    global_cost_sum = 0.0
    global_entry_count = 0
    prod_cost_sums: dict[str, list[float]] = {}
    earliest_date: date | None = None
    for e in all_entries:
        dt_e = parse_occurred_at(str(e.get("occurred_at", "")))
        if dt_e is None:
            continue
        c_val = float(e.get("cost_eur", 0) or 0)
        global_cost_sum += c_val
        global_entry_count += 1
        pk = _norm_product(e).lower()
        acc = prod_cost_sums.get(pk)
        if acc is None:
            prod_cost_sums[pk] = [c_val, 1.0]
        else:
            acc[0] += c_val
            acc[1] += 1.0
        if earliest_date is None or dt_e.date() < earliest_date:
            earliest_date = dt_e.date()

    avg_cost_per_entry_global = (
        round(global_cost_sum / global_entry_count, 2) if global_entry_count > 0 else 0.0
    )
    span_days = max(1, (today - earliest_date).days + 1) if earliest_date is not None else 0
    avg_daily_cost_global = round(global_cost_sum / span_days, 2) if span_days > 0 else 0.0

    estimated_savings = 0.0
    for c in filtered_cravings:
        pk = _norm_product(c).lower()
        p_acc = prod_cost_sums.get(pk)
        if p_acc and p_acc[1] > 0:
            estimated_savings += p_acc[0] / p_acc[1]
        else:
            estimated_savings += avg_cost_per_entry_global
    estimated_savings = round(estimated_savings, 2)

    streak_savings = (
        round(days_since_last * avg_daily_cost_global, 2)
        if days_since_last is not None and days_since_last > 0 and avg_daily_cost_global > 0
        else 0.0
    )

    p_entries_cnt = len(filtered)
    p_cravings_cnt = len(filtered_cravings)
    p_total_events = p_entries_cnt + p_cravings_cnt
    resistance_rate_pct = (
        round((p_cravings_cnt / p_total_events) * 100.0, 1) if p_total_events > 0 else None
    )

    res_by_trig_map: dict[str, list[int]] = {}
    res_trig_labels: dict[str, str] = {}
    for e in filtered:
        t_lbl = _norm_trigger(e)
        tk = t_lbl.lower()
        res_trig_labels.setdefault(tk, t_lbl)
        slot = res_by_trig_map.setdefault(tk, [0, 0])
        slot[1] += 1
    for c in filtered_cravings:
        t_lbl = _norm_trigger(c)
        tk = t_lbl.lower()
        res_trig_labels.setdefault(tk, t_lbl)
        slot = res_by_trig_map.setdefault(tk, [0, 0])
        slot[0] += 1
    by_trigger_resistance = sorted(
        [
            {
                "trigger": res_trig_labels[tk],
                "cravings": vals[0],
                "entries": vals[1],
                "total": vals[0] + vals[1],
                "rate_pct": round((vals[0] / (vals[0] + vals[1])) * 100.0, 1),
            }
            for tk, vals in res_by_trig_map.items()
            if (vals[0] + vals[1]) > 0
        ],
        key=lambda x: (-x["total"], -x["rate_pct"], x["trigger"].lower()),
    )
    resistance_stats = {
        "period_entries": p_entries_cnt,
        "period_cravings": p_cravings_cnt,
        "rate_pct": resistance_rate_pct,
        "estimated_savings_eur": estimated_savings,
        "streak_savings_eur": streak_savings,
        "avg_cost_per_entry_global": avg_cost_per_entry_global,
        "avg_daily_cost_global": avg_daily_cost_global,
        "by_trigger": by_trigger_resistance,
    }

    # 6. Objectifs / plafonds personnels (mois courant & 7 derniers jours)
    current_month_key = today.strftime("%Y-%m")
    week_start = today - timedelta(days=6)
    current_month_cost = 0.0
    weekly_prod_units: dict[str, float] = {}
    for e in all_entries:
        dt_g = parse_occurred_at(str(e.get("occurred_at", "")))
        if dt_g is None:
            continue
        if dt_g.strftime("%Y-%m") == current_month_key:
            current_month_cost += float(e.get("cost_eur", 0) or 0)
        if week_start <= dt_g.date() <= today:
            pk = _norm_product(e).lower()
            weekly_prod_units[pk] = weekly_prod_units.get(pk, 0.0) + float(e.get("units", 0) or 0)
    current_month_cost = round(current_month_cost, 2)

    monthly_budget_goal = safe_settings.get("monthly_budget_eur")
    weekly_limits_cfg = safe_settings.get("weekly_product_limits") or {}
    weekly_limits_progress = []
    for pname, limit_val in sorted(weekly_limits_cfg.items(), key=lambda kv: kv[0].lower()):
        lim_f = float(limit_val)
        if lim_f <= 0:
            continue
        curr_u = round(weekly_prod_units.get(pname.lower(), 0.0), 2)
        weekly_limits_progress.append(
            {
                "product": pname,
                "limit": lim_f,
                "current_units": curr_u,
                "pct": round((curr_u / lim_f) * 100.0, 1),
            }
        )
    goals_progress = {
        "current_month_key": current_month_key,
        "monthly_budget_eur": monthly_budget_goal,
        "current_month_cost": current_month_cost,
        "monthly_budget_pct": (
            round((current_month_cost / float(monthly_budget_goal)) * 100.0, 1)
            if monthly_budget_goal and float(monthly_budget_goal) > 0
            else None
        ),
        "weekly_limits": weekly_limits_progress,
    }

    # Dernière entrée (pour le bouton « Reprendre la dernière saisie »)
    non_demo_entries = [e for e in all_entries if int(e.get("is_demo", 0) or 0) == 0]
    source_for_last = non_demo_entries if non_demo_entries else all_entries
    last_entry_obj: dict[str, Any] | None = source_for_last[0] if source_for_last else None

    if selected_month is not None:
        journal_entries = filtered
        selected_month_daily_series: list[dict[str, Any]] | None = daily_series
    else:
        journal_entries = filtered
        selected_month_daily_series = None

    return {
        "days": days_param,
        "selected_month": selected_month,
        "available_months": available_months,
        "selected_product": selected_product,
        "selected_trigger": selected_trigger,
        "summary": {
            "days_since_last": days_since_last,
            "last_entry_at": last_entry_at,
            "longest_sober_days": longest_sober_days,
            "longest_sober_start": longest_sober_start,
            "longest_sober_end": longest_sober_end,
            "longest_sober_is_current": longest_sober_is_current,
            "period_count": period_count,
            "period_units": period_units,
            "period_cost": period_cost,
            "total_cost": total_cost,
            "trend_pct": trend_pct,
            "top_trigger": top_trigger,
        },
        "daily_series": daily_series,
        "selected_month_daily_series": selected_month_daily_series,
        "monthly_series": monthly_series,
        "monthly_stats": monthly_stats,
        "triggers": triggers,
        "products": products,
        "weekday_hour_heatmap": weekday_hour_heatmap,
        "annual_calendar": annual_calendar,
        "weekday_series": weekday_buckets,
        "trigger_product_matrix": trigger_product_matrix,
        "cravings": filtered_cravings,
        "craving_stats": craving_stats,
        "resistance_stats": resistance_stats,
        "goals_progress": goals_progress,
        "settings": safe_settings,
        "last_entry": last_entry_obj,
        "known_products": known_products,
        "filter_products": filter_products,
        "filter_triggers": filter_triggers,
        "entries": journal_entries,
        "total_entries": len(all_entries),
        "demo_count": demo_count,
        "personal_count": personal_count,
        "entries_demo_count": entries_demo_count,
        "cravings_demo_count": cravings_demo_count,
    }


def _fmt_num_csv(val: float) -> str:
    return f"{float(val):.2f}".rstrip("0").rstrip(".") or "0"


def build_csv(entries: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        ["id", "date_heure", "type_produit", "quantite", "cout_eur", "declencheur", "notes", "exemple"]
    )
    for e in entries:
        writer.writerow(
            [
                e["id"],
                e["occurred_at"],
                e.get("product_type", ""),
                _fmt_num_csv(float(e["units"])),
                f"{float(e['cost_eur']):.2f}",
                e["trigger_cat"],
                e["notes"],
                "oui" if int(e.get("is_demo", 0) or 0) == 1 else "non",
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def build_cravings_csv(cravings: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        ["id", "date_heure", "type_produit", "declencheur", "intensite", "notes", "exemple"]
    )
    for c in cravings:
        writer.writerow(
            [
                c["id"],
                c["occurred_at"],
                c.get("product_type", ""),
                c.get("trigger_cat", "Autre"),
                int(c.get("intensity", 3) or 3),
                c.get("notes", ""),
                "oui" if int(c.get("is_demo", 0) or 0) == 1 else "non",
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def build_monthly_csv(monthly_series: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        [
            "mois",
            "quantites_par_produit",
            "cout_eur",
            "declencheur_principal",
        ]
    )
    for m in monthly_series:
        breakdown = m.get("product_breakdown") or []
        qty_str = " | ".join(
            f"{item['product']}: {_fmt_num_csv(float(item['units']))}" for item in breakdown
        )
        writer.writerow(
            [
                m["month"],
                qty_str,
                f"{float(m['cost']):.2f}",
                m["top_trigger"] or "",
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Suivi Conso</title>
  <script>
    (function () {
      try {
        if (localStorage.getItem("conso_theme_noir") === "light") {
          document.documentElement.setAttribute("data-theme", "light");
        } else {
          document.documentElement.removeAttribute("data-theme");
        }
      } catch (_) {}
    })();
  </script>
  <style>
    :root {
      color-scheme: dark;
      --bg: #09090b;
      --header-bg: rgba(9, 9, 11, 0.88);
      --surface: #111113;
      --surface-2: #18181b;
      --surface-3: #222226;
      --empty-cell: #1c1c20;
      --border: #242428;
      --border-strong: #323238;
      --text: #f4f4f5;
      --text-soft: #d4d4d8;
      --muted: #8a8a93;
      --primary-bg: #f4f4f5;
      --primary-fg: #09090b;
      --primary-hover: #e4e4e7;
      --blue: #60a5fa;
      --blue-soft: rgba(96, 165, 250, 0.14);
      --blue-text: #93c5fd;
      --indigo: #818cf8;
      --indigo-soft: rgba(129, 140, 248, 0.14);
      --indigo-text: #c7d2fe;
      --amber: #f59e0b;
      --amber-soft: rgba(245, 158, 11, 0.14);
      --amber-text: #fcd34d;
      --red: #ef4444;
      --red-soft: rgba(239, 68, 68, 0.14);
      --red-text: #fca5a5;
      --tooltip-bg: #050506;
      --tooltip-text: #f4f4f5;
      --tooltip-muted: #9ca3af;
      --backdrop: rgba(0, 0, 0, 0.72);
      --shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
      --radius: 12px;
      --radius-sm: 8px;
      --font: "Inter", "Segoe UI", system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
    }

    html[data-theme="light"] {
      color-scheme: light;
      --bg: #e6e4de;
      --header-bg: rgba(230, 228, 222, 0.92);
      --surface: #efede8;
      --surface-2: #e2dfd8;
      --surface-3: #d6d2c9;
      --empty-cell: #dbd8d0;
      --border: #d0ccc2;
      --border-strong: #beb9ad;
      --text: #2a2926;
      --text-soft: #4e4b45;
      --muted: #706c64;
      --primary-bg: #36342f;
      --primary-fg: #f0eee9;
      --primary-hover: #47443e;
      --blue: #3b6ea5;
      --blue-soft: rgba(59, 110, 165, 0.13);
      --blue-text: #2c5280;
      --indigo: #5b5ea6;
      --indigo-soft: rgba(91, 94, 166, 0.12);
      --indigo-text: #454785;
      --amber: #b8762d;
      --amber-soft: rgba(184, 118, 45, 0.14);
      --amber-text: #8c561c;
      --red: #b84b4b;
      --red-soft: rgba(184, 75, 75, 0.12);
      --red-text: #8f3434;
      --tooltip-bg: #2f2e2a;
      --tooltip-text: #edeae4;
      --tooltip-muted: #b0aca4;
      --backdrop: rgba(42, 41, 38, 0.42);
      --shadow: 0 8px 24px rgba(42, 41, 38, 0.12);
    }

    * { box-sizing: border-box; }

    body {
      margin: 0;
      font-family: var(--font);
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      min-height: 100vh;
      -webkit-font-smoothing: antialiased;
      transition: background-color 0.16s ease, color 0.16s ease;
    }

    /* ---------- Top Bar ---------- */
    .topbar {
      position: sticky;
      top: 0;
      z-index: 30;
      background: var(--header-bg);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
    }

    .topbar-inner {
      max-width: 1220px;
      margin: 0 auto;
      padding: 14px 28px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 11px;
    }

    .brand-mark {
      width: 30px;
      height: 30px;
      border-radius: 7px;
      background: var(--primary-bg);
      color: var(--primary-fg);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }

    .brand-title {
      margin: 0;
      font-size: 1rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.15;
    }

    .brand-sub {
      margin: 1px 0 0;
      font-size: 0.72rem;
      color: var(--muted);
      line-height: 1.2;
    }

    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    /* ---------- Container ---------- */
    .container {
      max-width: 1220px;
      margin: 0 auto;
      padding: 26px 28px 68px;
    }

    /* ---------- Segmented Controls ---------- */
    .period-group,
    .segmented {
      display: inline-flex;
      align-items: center;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: var(--radius-sm);
      padding: 2px;
      gap: 2px;
    }

    .period-btn,
    .segmented button {
      font-family: inherit;
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 5px 11px;
      border-radius: 6px;
      cursor: pointer;
      font-size: 0.79rem;
      font-weight: 600;
      transition: background 0.12s, color 0.12s;
      white-space: nowrap;
    }

    .segmented button {
      padding: 4px 10px;
      font-size: 0.76rem;
    }

    .period-btn:hover,
    .segmented button:hover { color: var(--text); }

    .period-btn.active,
    .segmented button.active {
      background: var(--surface-3);
      color: var(--text);
    }

    html[data-theme="light"] .period-btn.active,
    html[data-theme="light"] .segmented button.active {
      background: var(--surface);
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
    }

    /* ---------- Zoom Controls ---------- */
    .zoom-group {
      display: inline-flex;
      align-items: center;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      padding: 2px;
      gap: 1px;
    }

    .zoom-group button {
      font-family: inherit;
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 4px 8px;
      border-radius: 5px;
      cursor: pointer;
      font-size: 0.78rem;
      font-weight: 600;
      line-height: 1.2;
      font-variant-numeric: tabular-nums;
      transition: background 0.12s, color 0.12s;
      white-space: nowrap;
    }

    .zoom-group button:hover {
      background: var(--surface-3);
      color: var(--text);
    }

    .zoom-group button.zoom-value {
      min-width: 44px;
      text-align: center;
      color: var(--text-soft);
      font-size: 0.74rem;
      padding: 4px 6px;
    }

    /* ---------- Buttons ---------- */
    button.btn {
      font-family: inherit;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      padding: 7px 13px;
      font-size: 0.8rem;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.12s, border-color 0.12s, color 0.12s;
      white-space: nowrap;
    }

    button.btn:hover {
      background: var(--surface-3);
      border-color: var(--muted);
    }

    button.btn-sm {
      padding: 6px 11px;
      font-size: 0.78rem;
      border-radius: 7px;
    }

    button.btn-primary {
      background: var(--primary-bg);
      border-color: var(--primary-bg);
      color: var(--primary-fg);
      width: 100%;
      padding: 10px 14px;
      font-size: 0.84rem;
    }

    button.btn-primary:hover {
      background: var(--primary-hover);
      border-color: var(--primary-hover);
    }

    button.btn-demo-active {
      background: var(--surface-2);
      border-color: rgba(245, 158, 11, 0.4);
      color: var(--amber-text);
    }

    button.btn-demo-load {
      background: var(--primary-bg);
      border-color: var(--primary-bg);
      color: var(--primary-fg);
    }

    button.btn-danger:hover {
      background: var(--red-soft);
      border-color: rgba(239, 68, 68, 0.4);
      color: var(--red-text);
    }

    button.btn:disabled { opacity: 0.45; cursor: not-allowed; }

    /* ---------- Demo Banner ---------- */
    .demo-banner {
      display: none;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 20px;
      padding: 12px 16px;
      border-radius: var(--radius);
      background: var(--amber-soft);
      border: 1px solid rgba(245, 158, 11, 0.3);
      color: var(--amber-text);
      font-size: 0.85rem;
    }

    .demo-banner.visible { display: flex; }

    .demo-banner.is-empty {
      background: var(--surface);
      border-color: var(--border-strong);
      color: var(--text-soft);
    }

    .demo-banner strong { color: var(--text); }

    /* ---------- KPI Grid ---------- */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 16px;
      margin-bottom: 20px;
    }

    .kpi-cell {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px 20px;
      display: flex;
      flex-direction: column;
      min-width: 0;
    }

    .kpi-label {
      font-size: 0.72rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.055em;
      color: var(--muted);
      margin-bottom: 8px;
    }

    .kpi-value {
      font-size: 1.75rem;
      font-weight: 700;
      letter-spacing: -0.025em;
      color: var(--text);
      line-height: 1.15;
      font-variant-numeric: tabular-nums;
      word-break: break-word;
    }

    .kpi-sub {
      margin-top: 6px;
      font-size: 0.8rem;
      color: var(--muted);
      line-height: 1.4;
    }

    .kpi-record { margin-top: 4px; font-weight: 600; }

    .trend-down { color: var(--blue-text); }
    .trend-up { color: var(--amber-text); }
    .trend-peak { color: var(--red-text); }

    /* ---------- Cards ---------- */
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 22px 24px;
    }

    .card-spaced { margin-top: 20px; }

    .grid-2 {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 20px;
      margin-top: 20px;
    }

    .grid-2 .card-spaced { margin-top: 0; }

    .section-title {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin: 0 0 18px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }

    .section-heading {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 9px;
    }

    .section-title h2 {
      margin: 0;
      font-size: 0.98rem;
      font-weight: 650;
      letter-spacing: -0.01em;
      color: var(--text);
    }

    .section-controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    .scope-badge {
      display: inline-flex;
      align-items: center;
      padding: 2px 8px;
      border-radius: 5px;
      font-size: 0.71rem;
      font-weight: 600;
      background: var(--blue-soft);
      color: var(--blue-text);
    }

    .scope-badge.scope-period {
      background: var(--surface-2);
      color: var(--muted);
    }

    .badge-peak {
      display: inline-flex;
      align-items: center;
      margin-left: 7px;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 0.65rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      background: var(--red-soft);
      color: var(--red-text);
      vertical-align: middle;
    }

    .filter-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 2px 8px 2px 10px;
      border-radius: 5px;
      background: var(--red-soft);
      color: var(--red-text);
      font-size: 0.76rem;
      font-weight: 600;
    }

    .filter-pill button {
      background: transparent;
      border: none;
      color: inherit;
      cursor: pointer;
      padding: 0 2px;
      font-size: 0.85rem;
      line-height: 1;
    }

    /* ---------- Forms ---------- */
    .form-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px 14px;
      align-items: end;
    }

    .field-notes { grid-column: span 2; }

    .field label {
      display: block;
      font-size: 0.74rem;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 5px;
    }

    .field input,
    .field select,
    select.compact-select {
      width: 100%;
      font-family: inherit;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      color: var(--text);
      padding: 9px 11px;
      font-size: 0.86rem;
      outline: none;
      transition: border-color 0.12s, box-shadow 0.12s;
    }

    .field select option,
    select.compact-select option {
      background: var(--surface-2);
      color: var(--text);
    }

    select.compact-select {
      width: auto;
      padding: 6px 10px;
      font-size: 0.79rem;
      font-weight: 550;
      cursor: pointer;
    }

    select.compact-select.is-active {
      border-color: var(--blue);
      color: var(--blue-text);
    }

    .field input:focus,
    .field select:focus,
    select.compact-select:focus,
    .time-pair:focus-within {
      border-color: var(--text-soft);
      box-shadow: 0 0 0 2px var(--surface-3);
    }

    .datetime-split {
      display: flex;
      align-items: stretch;
      gap: 6px;
      min-width: 0;
    }

    .date-input-wrap {
      position: relative;
      display: flex;
      align-items: stretch;
      flex: 1 1 auto;
      min-width: 0;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      transition: border-color 0.12s, box-shadow 0.12s;
    }

    .date-input-wrap:focus-within {
      border-color: var(--text-soft);
      box-shadow: 0 0 0 2px var(--surface-3);
    }

    .date-input-wrap.is-invalid {
      border-color: rgba(239, 68, 68, 0.7);
      box-shadow: 0 0 0 2px var(--red-soft);
    }

    .date-input-wrap > input[type="text"] {
      flex: 1 1 auto;
      min-width: 0;
      width: 100%;
      background: transparent;
      border: none;
      box-shadow: none;
      padding: 9px 4px 9px 10px;
      font-variant-numeric: tabular-nums;
    }

    .date-input-wrap > input[type="text"]:focus {
      border: none;
      box-shadow: none;
      outline: none;
    }

    .date-cal-slot {
      position: relative;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex: 0 0 30px;
      width: 30px;
      color: var(--muted);
      border-left: 1px solid var(--border);
      border-radius: 0 calc(var(--radius-sm) - 1px) calc(var(--radius-sm) - 1px) 0;
      transition: background 0.12s, color 0.12s;
    }

    .date-cal-slot:hover {
      background: var(--surface-3);
      color: var(--text);
    }

    .date-cal-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 100%;
      height: 100%;
      background: transparent;
      border: none;
      color: inherit;
      cursor: pointer;
      padding: 0;
    }

    .date-picker-native {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      opacity: 0;
      cursor: pointer;
      border: none;
      padding: 0;
      margin: 0;
    }

    .date-picker-native::-webkit-calendar-picker-indicator {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      margin: 0;
      padding: 0;
      opacity: 0;
      cursor: pointer;
    }

    .time-pair {
      display: inline-flex;
      align-items: center;
      flex: 0 0 auto;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      padding: 0 5px;
      transition: border-color 0.12s, box-shadow 0.12s;
    }

    .time-pair input[type="number"] {
      width: 28px;
      min-width: 0;
      background: transparent;
      border: none;
      border-radius: 4px;
      color: var(--text);
      padding: 9px 0;
      text-align: center;
      font-variant-numeric: tabular-nums;
      -moz-appearance: textfield;
      appearance: textfield;
      box-shadow: none;
    }

    .time-pair input[type="number"]:focus {
      border: none;
      box-shadow: none;
      outline: none;
    }

    .time-pair input[type="number"]::-webkit-inner-spin-button,
    .time-pair input[type="number"]::-webkit-outer-spin-button {
      -webkit-appearance: none;
      margin: 0;
    }

    .time-sep {
      color: var(--muted);
      font-weight: 700;
      font-size: 0.86rem;
      user-select: none;
      padding: 0 1px;
    }

    /* ---------- Charts ---------- */
    .chart-wrap { position: relative; width: 100%; min-height: 270px; }
    svg.chart-svg { width: 100%; height: auto; display: block; }

    .chart-hint {
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 0.78rem;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }

    .chart-legend {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 10px;
    }

    .chart-legend:empty { display: none; }

    .legend-item {
      font-family: inherit;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 3px 9px;
      border-radius: 5px;
      font-size: 0.75rem;
      font-weight: 600;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text-soft);
      cursor: pointer;
      transition: border-color 0.12s, color 0.12s;
    }

    .legend-item:hover { border-color: var(--border-strong); color: var(--text); }

    .legend-item.active {
      background: var(--prod-soft, var(--blue-soft));
      border-color: var(--prod-color, var(--blue));
      color: var(--prod-text, var(--blue-text));
    }

    .tooltip {
      position: absolute;
      background: var(--tooltip-bg);
      color: var(--tooltip-text);
      border: 1px solid var(--border-strong);
      border-radius: 8px;
      padding: 9px 12px;
      font-size: 0.8rem;
      pointer-events: none;
      box-shadow: var(--shadow);
      z-index: 25;
      display: none;
      white-space: nowrap;
      line-height: 1.5;
    }

    .tooltip-title { font-weight: 650; margin-bottom: 2px; color: #fff; }
    .tooltip-muted { color: var(--tooltip-muted); font-size: 0.74rem; }
    .tooltip-row { display: flex; align-items: center; gap: 6px; }

    /* ---------- Breakdown ---------- */
    .trigger-list {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px 28px;
    }

    .trigger-list .empty-state { grid-column: 1 / -1; }

    .breakdown-row {
      padding: 8px 10px;
      margin: -4px -10px;
      border-radius: 8px;
      border: 1px solid transparent;
      cursor: pointer;
      transition: background 0.12s, border-color 0.12s, opacity 0.12s;
    }

    .breakdown-row:hover { background: var(--surface-2); }

    .breakdown-row.is-active {
      background: var(--blue-soft);
      border-color: rgba(96, 165, 250, 0.35);
    }

    .breakdown-row.is-dimmed { opacity: 0.38; }
    .breakdown-row.is-dimmed:hover { opacity: 0.85; }

    .trigger-row-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
      font-size: 0.87rem;
      font-weight: 600;
      margin-bottom: 6px;
    }

    .trigger-meta {
      color: var(--muted);
      font-size: 0.77rem;
      font-weight: 500;
      text-align: right;
      line-height: 1.35;
    }

    .bar-track {
      height: 6px;
      background: var(--surface-2);
      border-radius: 999px;
      overflow: hidden;
    }

    .bar-fill {
      height: 100%;
      border-radius: 999px;
      background: var(--blue);
    }

    .bar-fill.is-product { background: var(--indigo); }

    /* ---------- Product Chips ---------- */
    .prod-chip-list {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      align-items: center;
    }

    .kpi-cell .prod-chip-list { margin-top: 2px; min-height: 30px; }

    .prod-chip {
      font-family: inherit;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 5px;
      font-size: 0.76rem;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      background: var(--prod-soft, var(--surface-2));
      border: 1px solid var(--prod-border, var(--border));
      color: var(--prod-text, var(--text));
      white-space: nowrap;
      cursor: pointer;
      transition: border-color 0.12s, background 0.12s, box-shadow 0.12s;
    }

    .prod-chip:hover {
      border-color: var(--prod-color, var(--border-strong));
      box-shadow: 0 0 0 1px var(--prod-border, transparent);
    }

    .prod-chip.active {
      background: var(--prod-soft, var(--blue-soft));
      border-color: var(--prod-color, var(--blue));
      color: var(--prod-text, var(--blue-text));
      box-shadow: 0 0 0 1px var(--prod-color, var(--blue));
    }

    .prod-chip.is-static { cursor: default; }
    .prod-chip.is-static:hover {
      border-color: var(--prod-border, var(--border));
      box-shadow: none;
    }

    .prod-dot {
      display: inline-block;
      width: 7px;
      height: 7px;
      border-radius: 50%;
      flex-shrink: 0;
    }

    /* ---------- Tables ---------- */
    .table-wrap { overflow-x: auto; }

    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.87rem;
    }

    th, td {
      text-align: left;
      padding: 12px 12px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
    }

    th {
      color: var(--muted);
      font-weight: 650;
      font-size: 0.7rem;
      text-transform: uppercase;
      letter-spacing: 0.055em;
      white-space: nowrap;
      background: var(--surface-2);
      border-bottom-color: var(--border-strong);
    }

    th:first-child { border-top-left-radius: 6px; }
    th:last-child { border-top-right-radius: 6px; }

    td.num, th.num {
      text-align: right;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }

    tbody tr:last-child td { border-bottom: none; }
    tbody tr:hover { background: var(--surface-2); }

    tbody tr.month-row { cursor: pointer; transition: background 0.1s; }
    tbody tr.month-row.is-peak { background: var(--red-soft); }
    tbody tr.month-row.is-selected {
      background: var(--blue-soft);
      box-shadow: inset 2px 0 0 var(--blue);
    }
    tbody tr.month-row.is-selected.is-peak {
      box-shadow: inset 2px 0 0 var(--red);
    }

    tfoot tr { background: var(--surface-2); font-weight: 650; }
    tfoot tr.avg-row { background: transparent; color: var(--text-soft); font-weight: 500; }
    tfoot td {
      border-bottom: none;
      border-top: 1px solid var(--border-strong);
      padding: 11px 12px;
      font-size: 0.84rem;
    }
    tfoot tr.avg-row td { border-top: 1px dashed var(--border-strong); }

    /* ---------- Journal Search, Sort & Pagination ---------- */
    .search-box {
      position: relative;
      display: inline-flex;
      align-items: center;
    }

    .search-icon {
      position: absolute;
      left: 10px;
      color: var(--muted);
      pointer-events: none;
    }

    input.compact-input {
      width: 260px;
      max-width: 100%;
      font-family: inherit;
      background: var(--surface-2);
      border: 1px solid var(--border-strong);
      border-radius: var(--radius-sm);
      color: var(--text);
      padding: 6px 28px 6px 30px;
      font-size: 0.79rem;
      outline: none;
      transition: border-color 0.12s, box-shadow 0.12s;
    }

    input.compact-input::placeholder { color: var(--muted); }

    input.compact-input:focus {
      border-color: var(--text-soft);
      box-shadow: 0 0 0 2px var(--surface-3);
    }

    input.compact-input::-webkit-search-cancel-button {
      -webkit-appearance: none;
      appearance: none;
      display: none;
    }

    .search-clear {
      position: absolute;
      right: 6px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 20px;
      height: 20px;
      border: none;
      border-radius: 4px;
      background: transparent;
      color: var(--muted);
      cursor: pointer;
      font-size: 0.78rem;
      line-height: 1;
      padding: 0;
    }

    .search-clear:hover {
      color: var(--text);
      background: var(--surface-3);
    }

    .search-clear[hidden] { display: none; }

    .th-sort-btn {
      font: inherit;
      color: inherit;
      text-transform: inherit;
      letter-spacing: inherit;
      background: transparent;
      border: none;
      padding: 0;
      margin: 0;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      cursor: pointer;
      transition: color 0.12s;
    }

    th.num .th-sort-btn {
      justify-content: flex-end;
      width: 100%;
    }

    .th-sort-btn:hover { color: var(--text); }

    .th-sort-btn.is-sorted { color: var(--text); }

    .th-sort-btn .sort-indicator {
      display: inline-block;
      width: 10px;
      text-align: center;
      font-size: 0.68rem;
      line-height: 1;
      opacity: 0.35;
      transition: opacity 0.12s, color 0.12s;
    }

    .th-sort-btn .sort-indicator::before { content: "↕"; }
    .th-sort-btn:hover .sort-indicator { opacity: 0.75; }

    .th-sort-btn.is-sorted .sort-indicator {
      opacity: 1;
      color: var(--blue-text);
    }

    .th-sort-btn.is-sorted[data-sort-dir="asc"] .sort-indicator::before { content: "▲"; }
    .th-sort-btn.is-sorted[data-sort-dir="desc"] .sort-indicator::before { content: "▼"; }

    .journal-footer {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
    }

    .journal-footer[hidden] { display: none; }

    .journal-footer-info {
      font-size: 0.79rem;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
    }

    .journal-footer-actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }

    .journal-footer-actions button[hidden] { display: none; }

    /* ---------- Badges ---------- */
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 5px;
      font-size: 0.75rem;
      font-weight: 600;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text-soft);
      white-space: nowrap;
    }

    .badge-trigger {
      font-family: inherit;
      cursor: pointer;
      transition: all 0.12s;
    }

    .badge-trigger:hover { border-color: var(--blue); color: var(--blue-text); }

    .badge-trigger.is-active {
      background: var(--blue-soft);
      border-color: var(--blue);
      color: var(--blue-text);
    }

    .badge-product {
      font-family: inherit;
      cursor: pointer;
      background: var(--prod-soft, var(--indigo-soft));
      border-color: var(--prod-border, rgba(129, 140, 248, 0.28));
      color: var(--prod-text, var(--indigo-text));
      transition: border-color 0.12s, box-shadow 0.12s, filter 0.12s;
    }

    .badge-product:hover {
      border-color: var(--prod-color, var(--indigo));
      box-shadow: 0 0 0 1px var(--prod-border, rgba(129, 140, 248, 0.35));
    }

    .badge-product.is-active {
      border-color: var(--prod-color, var(--indigo));
      box-shadow: 0 0 0 1px var(--prod-color, var(--indigo));
    }

    .filter-pill.is-product {
      background: var(--prod-soft, var(--indigo-soft));
      color: var(--prod-text, var(--indigo-text));
      border: 1px solid var(--prod-border, rgba(129, 140, 248, 0.28));
    }

    .badge-demo {
      display: inline-block;
      margin-left: 7px;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 0.65rem;
      font-weight: 700;
      background: var(--amber-soft);
      color: var(--amber-text);
      vertical-align: middle;
    }

    .badge-perso {
      display: inline-block;
      margin-left: 7px;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 0.65rem;
      font-weight: 700;
      background: var(--blue-soft);
      color: var(--blue-text);
      vertical-align: middle;
    }

    .delta-pill {
      display: inline-block;
      padding: 2px 7px;
      border-radius: 5px;
      font-size: 0.74rem;
      font-weight: 650;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }

    .delta-up { background: var(--amber-soft); color: var(--amber-text); }
    .delta-down { background: var(--blue-soft); color: var(--blue-text); }
    .delta-flat { background: var(--surface-2); color: var(--muted); }

    /* ---------- Row Actions ---------- */
    .row-actions {
      display: inline-flex;
      align-items: center;
      justify-content: flex-end;
      gap: 4px;
      white-space: nowrap;
    }

    .btn-edit, .btn-del {
      font-family: inherit;
      background: transparent;
      border: 1px solid transparent;
      color: var(--muted);
      border-radius: 6px;
      padding: 4px 8px;
      cursor: pointer;
      font-size: 0.78rem;
      font-weight: 600;
      transition: background 0.12s, color 0.12s;
    }

    .btn-edit:hover { background: var(--surface-3); color: var(--text); }
    .btn-del:hover { background: var(--red-soft); color: var(--red-text); }

    /* ---------- Heatmap & Calendar ---------- */
    .heatmap-outer { position: relative; }
    .heatmap-scroll, .cal-scroll, .matrix-scroll { overflow-x: auto; padding-bottom: 4px; }

    .heatmap-grid {
      display: grid;
      grid-template-columns: 46px repeat(24, minmax(22px, 1fr));
      gap: 3px;
      min-width: 660px;
      align-items: center;
    }

    .heatmap-hour-lbl {
      text-align: center;
      font-size: 0.68rem;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      padding-bottom: 3px;
      user-select: none;
    }

    .heatmap-day-lbl {
      font-size: 0.76rem;
      font-weight: 600;
      color: var(--text-soft);
      padding-right: 7px;
      text-align: right;
      user-select: none;
    }

    .heatmap-day-lbl.is-weekend { color: var(--blue-text); }

    .heatmap-cell {
      aspect-ratio: 1 / 0.85;
      min-height: 22px;
      border-radius: 4px;
      background: var(--empty-cell);
      border: 1px solid transparent;
      transition: transform 0.1s ease, border-color 0.1s ease;
    }

    .heatmap-cell.is-peak {
      border-color: var(--red);
      box-shadow: 0 0 0 1px var(--red);
    }

    .heatmap-cell:hover {
      transform: scale(1.14);
      border-color: var(--text);
      z-index: 2;
      position: relative;
    }

    .heatmap-scale {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 0.74rem;
      color: var(--muted);
    }

    .heatmap-swatch {
      width: 11px;
      height: 11px;
      border-radius: 3px;
      border: 1px solid var(--border);
    }

    .cal-svg { display: block; width: 100%; min-width: 700px; height: auto; }

    /* ---------- Matrix ---------- */
    table.corr-matrix {
      width: 100%;
      border-collapse: separate;
      border-spacing: 3px;
      font-size: 0.8rem;
    }

    table.corr-matrix th,
    table.corr-matrix td {
      border: none;
      padding: 7px 9px;
      text-align: center;
      background: transparent;
    }

    table.corr-matrix th {
      font-size: 0.72rem;
      color: var(--muted);
      font-weight: 600;
      text-transform: none;
      letter-spacing: 0;
      white-space: nowrap;
    }

    table.corr-matrix th.row-head {
      text-align: right;
      color: var(--text-soft);
      padding-right: 9px;
    }

    table.corr-matrix td.matrix-cell {
      border-radius: 5px;
      background: var(--empty-cell);
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      cursor: pointer;
      min-width: 54px;
      border: 1px solid transparent;
      transition: border-color 0.12s, opacity 0.12s;
    }

    table.corr-matrix td.matrix-cell.has-val { color: var(--text); font-weight: 650; }

    table.corr-matrix td.matrix-cell.is-selected {
      border-color: var(--text);
      box-shadow: 0 0 0 1px var(--text);
    }

    table.corr-matrix td.matrix-cell.is-dimmed { opacity: 0.3; }
    table.corr-matrix td.matrix-cell:hover { border-color: var(--text); }

    /* ---------- Modals & Toast ---------- */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: var(--backdrop);
      backdrop-filter: blur(4px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 18px;
      z-index: 60;
    }

    .modal-backdrop.open { display: flex; }

    .modal-card {
      width: 100%;
      max-width: 540px;
      background: var(--surface);
      border: 1px solid var(--border-strong);
      border-radius: 14px;
      padding: 22px 24px;
      box-shadow: var(--shadow);
    }

    .modal-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 16px;
    }

    .modal-header h3 { margin: 0; font-size: 1.02rem; font-weight: 650; }

    .modal-close {
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--muted);
      border-radius: 7px;
      width: 30px;
      height: 30px;
      font-size: 0.9rem;
      cursor: pointer;
    }

    .modal-close:hover { color: var(--text); border-color: var(--border-strong); }

    .modal-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }

    .modal-grid .field-full { grid-column: span 2; }

    .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 8px;
      margin-top: 20px;
    }

    .modal-actions .btn-primary { width: auto; padding: 8px 18px; }

    .status-toast {
      position: fixed;
      right: 22px;
      bottom: 22px;
      display: flex;
      align-items: center;
      gap: 12px;
      background: var(--tooltip-bg);
      color: var(--tooltip-text);
      border: 1px solid var(--border-strong);
      padding: 11px 15px;
      border-radius: 10px;
      box-shadow: var(--shadow);
      font-size: 0.85rem;
      font-weight: 500;
      opacity: 0;
      pointer-events: none;
      transform: translateY(8px);
      transition: opacity 0.16s, transform 0.16s;
      z-index: 50;
    }

    .status-toast.visible { opacity: 1; pointer-events: auto; transform: translateY(0); }

    .toast-action-btn {
      font-family: inherit;
      background: rgba(255, 255, 255, 0.12);
      border: 1px solid rgba(255, 255, 255, 0.22);
      color: #fff;
      border-radius: 6px;
      padding: 4px 10px;
      font-size: 0.78rem;
      font-weight: 600;
      cursor: pointer;
    }

    .toast-action-btn:hover { background: rgba(255, 255, 255, 0.22); }
    .toast-action-btn:disabled { opacity: 0.5; cursor: default; }

    .empty-state {
      color: var(--muted);
      font-size: 0.87rem;
      padding: 32px 14px;
      text-align: center;
    }

    /* ---------- Discrete Mode ---------- */
    button.btn-discrete.active {
      background: var(--amber-soft);
      border-color: rgba(245, 158, 11, 0.45);
      color: var(--amber-text);
    }

    html[data-discrete="1"] .note-sensitive {
      filter: blur(5px);
      user-select: none;
      transition: filter 0.14s ease;
    }

    html[data-discrete="1"] .note-sensitive:hover {
      filter: none;
      user-select: auto;
    }

    /* ---------- Import Modal ---------- */
    .import-mode-group {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-top: 8px;
    }

    .import-mode-option {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      padding: 9px 11px;
      border-radius: var(--radius-sm);
      background: var(--surface-2);
      border: 1px solid var(--border);
      font-size: 0.82rem;
      cursor: pointer;
    }

    .import-mode-option input { margin-top: 3px; }
    .import-mode-option strong { display: block; color: var(--text); }
    .import-mode-option span { color: var(--muted); font-size: 0.75rem; }

    .unit-hint {
      font-weight: 500;
      color: var(--muted);
      font-size: 0.71rem;
      margin-left: 4px;
    }

    /* ---------- Responsive ---------- */
    @media (max-width: 1060px) {
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .grid-2 { grid-template-columns: 1fr; }
    }

    @media (max-width: 768px) {
      .topbar-inner { padding: 12px 16px; }
      .container { padding: 18px 16px 52px; }
      .trigger-list { grid-template-columns: 1fr; }
      .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .field-notes { grid-column: span 2; }
    }

    @media (max-width: 600px) {
      .kpi-grid { grid-template-columns: 1fr; }
      .form-grid { grid-template-columns: 1fr; }
      .field-notes { grid-column: span 1; }
      .modal-grid { grid-template-columns: 1fr; }
      .modal-grid .field-full { grid-column: span 1; }
      .card { padding: 18px; }
      .search-box, input.compact-input { width: 100%; }
      #journal-section .section-controls { width: 100%; }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M4 18V12"></path>
            <path d="M10 18V6"></path>
            <path d="M16 18V10"></path>
            <path d="M22 18V14"></path>
          </svg>
        </span>
        <div>
          <h1 class="brand-title">Suivi Conso</h1>
          <p class="brand-sub">Stockage local · SQLite</p>
        </div>
      </div>

      <div class="toolbar">
        <div class="period-group" role="tablist" aria-label="Période d'analyse">
          <button class="period-btn" data-days="7">7j</button>
          <button class="period-btn active" data-days="30">30j</button>
          <button class="period-btn" data-days="90">90j</button>
          <button class="period-btn" data-days="365">12m</button>
          <button class="period-btn" data-days="all">Tout</button>
        </div>
        <select class="compact-select" id="month-filter" aria-label="Filtrer par mois">
          <option value="">Par mois…</option>
        </select>
        <select class="compact-select" id="product-filter" aria-label="Filtrer par produit">
          <option value="">Tous les produits</option>
        </select>
        <button class="btn btn-sm" id="btn-header-export" type="button" title="Exporter les données (.db, .json ou .csv)">Exporter</button>
        <button class="btn btn-sm" id="btn-header-import" type="button" title="Importer une sauvegarde (.json ou .db)">Importer</button>
        <button class="btn btn-sm btn-discrete" id="btn-discrete-toggle" type="button" aria-pressed="false" title="Masquer les noms de produits et flouter les notes">Discret</button>
        <div class="zoom-group" role="group" aria-label="Zoom de l'affichage">
          <button type="button" id="btn-zoom-out" title="Dézoomer (Ctrl + -)" aria-label="Dézoomer">−</button>
          <button type="button" id="btn-zoom-reset" class="zoom-value" title="Réinitialiser le zoom à 100 % (Ctrl + 0)" aria-label="Zoom actuel, cliquer pour réinitialiser à 100 %">100%</button>
          <button type="button" id="btn-zoom-in" title="Zoomer (Ctrl + +)" aria-label="Zoomer">+</button>
        </div>
        <button class="btn btn-sm" id="btn-theme-toggle" type="button" aria-label="Changer de thème" title="Changer de thème">☀ Clair</button>
      </div>
    </div>
  </header>

  <main class="container">
    <div class="demo-banner" id="demo-banner" role="status" aria-live="polite">
      <div id="demo-banner-text"></div>
      <button class="btn btn-sm btn-demo-active" id="btn-remove-demo-banner" type="button">Effacer les exemples</button>
      <button class="btn btn-sm btn-demo-load" id="btn-load-demo" type="button" style="display: none;">Charger des exemples</button>
    </div>

    <section class="kpi-grid" aria-label="Indicateurs clés">
      <div class="kpi-cell">
        <div class="kpi-label">Jours sans conso</div>
        <div class="kpi-value" id="kpi-days-since">—</div>
        <div class="kpi-sub" id="kpi-days-sub">Aucune entrée enregistrée</div>
        <div class="kpi-sub kpi-record" id="kpi-days-record"></div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-label">Mois le plus élevé</div>
        <div class="kpi-value" id="kpi-peak-month">—</div>
        <div class="kpi-sub" id="kpi-peak-sub">En attente de données</div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-label">Quantité par produit</div>
        <div class="prod-chip-list" id="kpi-units">—</div>
        <div class="kpi-sub" id="kpi-trend">En attente de données</div>
      </div>
      <div class="kpi-cell">
        <div class="kpi-label">Dépenses (période)</div>
        <div class="kpi-value" id="kpi-cost">0 €</div>
        <div class="kpi-sub" id="kpi-total-cost">Cumul : 0 € · Moy. 0 € / mois</div>
      </div>
    </section>

    <section class="card" aria-label="Ajouter une entrée">
      <div class="section-title">
        <h2>Ajouter une entrée</h2>
        <div class="section-controls">
          <button class="btn btn-sm" id="btn-repeat-last" type="button" title="Pré-remplir avec la dernière saisie" disabled>Reprendre la dernière</button>
        </div>
      </div>
      <form id="entry-form" class="form-grid">
        <div class="field">
          <label for="f-date">Date et heure</label>
          <div class="datetime-split">
            <div class="date-input-wrap" id="f-date-wrap">
              <input id="f-date" type="text" inputmode="numeric" maxlength="10" placeholder="JJ/MM/AAAA" autocomplete="off" required aria-label="Date (JJ/MM/AAAA ou AAAA-MM-JJ)" title="Saisir la date au format JJ/MM/AAAA (ex. 26/12/2026) ou AAAA-MM-JJ">
              <div class="date-cal-slot" title="Ouvrir le calendrier">
                <button type="button" class="date-cal-btn" id="f-date-cal-btn" aria-label="Ouvrir le calendrier">
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect>
                    <line x1="16" y1="2" x2="16" y2="6"></line>
                    <line x1="8" y1="2" x2="8" y2="6"></line>
                    <line x1="3" y1="10" x2="21" y2="10"></line>
                  </svg>
                </button>
                <input id="f-date-picker" class="date-picker-native" type="date" tabindex="-1" aria-hidden="true">
              </div>
            </div>
            <div class="time-pair" role="group" aria-label="Heure (format 24h)">
              <input id="f-hour" type="number" min="0" max="23" step="1" required inputmode="numeric" aria-label="Heures" title="Heures (00–23)">
              <span class="time-sep" aria-hidden="true">:</span>
              <input id="f-minute" type="number" min="0" max="59" step="1" required inputmode="numeric" aria-label="Minutes" title="Minutes (00–59)">
            </div>
          </div>
        </div>
        <div class="field">
          <label for="f-product">Type de produit</label>
          <input id="f-product" name="product_type" type="text" list="product-suggestions" maxlength="80" placeholder="Ex. Alcool, Cannabis, Tabac…">
          <datalist id="product-suggestions"></datalist>
        </div>
        <div class="field">
          <label for="f-units">Quantité<span class="unit-hint" id="f-units-unit"></span></label>
          <input id="f-units" name="units" type="number" min="0" step="0.01" value="1" required>
        </div>
        <div class="field">
          <label for="f-cost">Coût (€)</label>
          <input id="f-cost" name="cost_eur" type="number" min="0" step="0.01" value="0" required>
        </div>
        <div class="field">
          <label for="f-trigger">Contexte / déclencheur</label>
          <select id="f-trigger" name="trigger_cat">
            <option value="Stress">Stress</option>
            <option value="Solitude">Solitude</option>
            <option value="Ennui">Ennui</option>
            <option value="Soirée">Soirée</option>
            <option value="Fatigue">Fatigue</option>
            <option value="Émotion forte">Émotion forte</option>
            <option value="Autre">Autre</option>
          </select>
        </div>
        <div class="field field-notes">
          <label for="f-notes">Note (optionnel)</label>
          <input id="f-notes" name="notes" type="text" maxlength="500" placeholder="Humeur, situation, contexte…">
        </div>
        <div>
          <button class="btn btn-primary" type="submit">Enregistrer</button>
        </div>
      </form>
    </section>

    <section class="card card-spaced" id="timeline-section" aria-label="Consommation dans le temps">
      <div class="section-title">
        <div class="section-heading">
          <h2>Évolution</h2>
          <span class="scope-badge scope-period" id="timeline-scope">30 jours</span>
          <span class="trigger-meta" id="timeline-meta">0 / 0 jour actif</span>
        </div>
        <div class="section-controls">
          <div class="segmented" id="timeline-granularity" role="group" aria-label="Affichage du graphique">
            <button type="button" class="active" data-granularity="day">Par jour</button>
            <button type="button" data-granularity="month">Par mois</button>
            <button type="button" data-granularity="top">Top mois</button>
          </div>
          <div class="segmented" id="timeline-ma" role="group" aria-label="Moyenne glissante">
            <button type="button" class="active" data-ma="0">Moy. mobile : Non</button>
            <button type="button" data-ma="7">7j</button>
            <button type="button" data-ma="30">30j</button>
          </div>
          <div class="segmented" id="timeline-metric" role="group" aria-label="Métrique">
            <button type="button" class="active" data-metric="units">Quantité</button>
            <button type="button" data-metric="cost">Dépenses (€)</button>
          </div>
        </div>
      </div>
      <div class="chart-wrap" id="timeline-wrap">
        <svg class="chart-svg" id="timeline-svg" viewBox="0 0 1120 275" preserveAspectRatio="xMidYMid meet" aria-label="Graphique de consommation"></svg>
        <div class="tooltip" id="timeline-tooltip"></div>
      </div>
      <div class="chart-legend" id="timeline-legend"></div>
      <div class="chart-hint">
        <span id="timeline-caption"></span>
        <span id="timeline-summary-hint"></span>
      </div>
    </section>

    <section class="card card-spaced" id="calendar-section" aria-label="Calendrier annuel">
      <div class="section-title">
        <div class="section-heading">
          <h2>Calendrier annuel</h2>
          <span class="scope-badge">12 derniers mois</span>
          <span class="trigger-meta" id="calendar-meta"></span>
        </div>
        <div class="section-controls">
          <div class="segmented" id="calendar-metric" role="group" aria-label="Métrique calendrier">
            <button type="button" class="active" data-metric="units">Quantité</button>
            <button type="button" data-metric="count">Entrées</button>
            <button type="button" data-metric="cost">Dépenses (€)</button>
          </div>
        </div>
      </div>
      <div class="heatmap-outer" id="calendar-wrap">
        <div class="cal-scroll">
          <svg class="cal-svg" id="calendar-svg" viewBox="0 0 1060 152" preserveAspectRatio="xMidYMid meet" aria-label="Calendrier annuel des consommations"></svg>
        </div>
        <div class="tooltip" id="calendar-tooltip"></div>
      </div>
      <div class="chart-hint">
        <span id="calendar-summary-hint">Survolez un jour pour voir le détail.</span>
        <span class="heatmap-scale" aria-hidden="true">
          <span>0</span>
          <span class="heatmap-swatch" style="background: var(--empty-cell);"></span>
          <span style="margin-left: 6px;">Conso :</span>
          <span class="heatmap-swatch" style="background: rgba(96, 165, 250, 0.34);"></span>
          <span class="heatmap-swatch" style="background: rgba(129, 140, 248, 0.56);"></span>
          <span class="heatmap-swatch" style="background: rgba(245, 158, 11, 0.72);"></span>
          <span class="heatmap-swatch" style="background: rgba(239, 68, 68, 0.90);"></span>
        </span>
      </div>
    </section>

    <section class="card card-spaced" aria-label="Déclencheurs et produits">
      <div class="section-title">
        <div class="section-heading">
          <h2 id="breakdown-title">Déclencheurs &amp; contextes</h2>
          <span class="scope-badge scope-period" id="triggers-scope">30 jours</span>
        </div>
        <div class="section-controls">
          <div class="segmented" id="trigger-sort-toggle" role="group" aria-label="Trier les déclencheurs par">
            <button type="button" class="active" data-sort="units">Quantité</button>
            <button type="button" data-sort="count">Entrées</button>
            <button type="button" data-sort="cost">Dépenses (€)</button>
          </div>
          <div class="segmented" id="breakdown-mode-toggle" role="group" aria-label="Type de répartition">
            <button type="button" class="active" data-mode="triggers">Déclencheurs</button>
            <button type="button" data-mode="products">Produits</button>
          </div>
        </div>
      </div>
      <div id="trigger-list" class="trigger-list">
        <div class="empty-state">Aucune donnée sur cette période.</div>
      </div>
      <div class="chart-hint">
        <span id="breakdown-hint">Cliquez sur un déclencheur pour filtrer les consommations (recliquez pour tout afficher).</span>
      </div>
    </section>

    <section class="card card-spaced" id="heatmap-section" aria-label="Créneaux à risque par jour et heure">
      <div class="section-title">
        <div class="section-heading">
          <h2>Créneaux à risque (Jour × Heure)</h2>
          <span class="scope-badge scope-period" id="heatmap-scope">30 jours</span>
          <span class="trigger-meta" id="heatmap-meta"></span>
        </div>
        <div class="section-controls">
          <div class="segmented" id="heatmap-metric" role="group" aria-label="Métrique de la heatmap">
            <button type="button" class="active" data-metric="units">Quantité</button>
            <button type="button" data-metric="count">Entrées</button>
            <button type="button" data-metric="cost">Dépenses (€)</button>
          </div>
        </div>
      </div>
      <div class="heatmap-outer" id="heatmap-wrap">
        <div class="heatmap-scroll">
          <div class="heatmap-grid" id="heatmap-grid" role="img" aria-label="Grille 7 jours par 24 heures des consommations"></div>
        </div>
        <div class="tooltip" id="heatmap-tooltip"></div>
      </div>
      <div class="chart-hint">
        <span id="heatmap-summary-hint">Survolez une case pour voir le détail du créneau.</span>
        <span class="heatmap-scale" aria-hidden="true">
          <span>Moins</span>
          <span class="heatmap-swatch" style="background: var(--empty-cell);"></span>
          <span class="heatmap-swatch" style="background: rgba(96, 165, 250, 0.34);"></span>
          <span class="heatmap-swatch" style="background: rgba(129, 140, 248, 0.56);"></span>
          <span class="heatmap-swatch" style="background: rgba(245, 158, 11, 0.72);"></span>
          <span class="heatmap-swatch" style="background: rgba(239, 68, 68, 0.90);"></span>
          <span>Plus</span>
        </span>
      </div>
    </section>

    <div class="grid-2">
      <section class="card card-spaced" id="weekday-section" aria-label="Semaine type">
        <div class="section-title">
          <div class="section-heading">
            <h2>Semaine type (Lun. → Dim.)</h2>
            <span class="scope-badge scope-period" id="weekday-scope">30 jours</span>
          </div>
          <div class="section-controls">
            <div class="segmented" id="weekday-mode" role="group" aria-label="Mode semaine type">
              <button type="button" class="active" data-mode="total">Total</button>
              <button type="button" data-mode="avg">Moy./jour</button>
            </div>
            <div class="segmented" id="weekday-metric" role="group" aria-label="Métrique semaine type">
              <button type="button" class="active" data-metric="units">Qté</button>
              <button type="button" data-metric="count">Entrées</button>
              <button type="button" data-metric="cost">€</button>
            </div>
          </div>
        </div>
        <div class="chart-wrap" id="weekday-wrap" style="min-height: 215px;">
          <svg class="chart-svg" id="weekday-svg" viewBox="0 0 540 215" preserveAspectRatio="xMidYMid meet" aria-label="Graphique semaine type"></svg>
          <div class="tooltip" id="weekday-tooltip"></div>
        </div>
        <div class="chart-hint">
          <span id="weekday-summary-hint">Barres indigo = week-ends (sam./dim.).</span>
        </div>
      </section>

      <section class="card card-spaced" id="matrix-section" aria-label="Corrélation déclencheur par produit">
        <div class="section-title">
          <div class="section-heading">
            <h2>Déclencheur × Produit</h2>
            <span class="scope-badge scope-period" id="matrix-scope">30 jours</span>
          </div>
          <div class="section-controls">
            <div class="segmented" id="matrix-metric" role="group" aria-label="Métrique matrice">
              <button type="button" class="active" data-metric="units">Qté</button>
              <button type="button" data-metric="count">Entrées</button>
              <button type="button" data-metric="cost">€</button>
            </div>
          </div>
        </div>
        <div class="matrix-scroll" id="matrix-wrap"></div>
        <div class="chart-hint">
          <span id="matrix-hint">Cliquez sur une cellule pour filtrer le couple déclencheur / produit.</span>
        </div>
      </section>
    </div>

    <section class="card card-spaced" id="monthly-section" aria-label="Tableau de consommation par mois">
      <div class="section-title">
        <div class="section-heading">
          <h2>Bilan par mois</h2>
          <span class="scope-badge">Historique complet</span>
          <span class="trigger-meta" id="monthly-meta">0 mois</span>
        </div>
        <div class="section-controls">
          <select class="compact-select" id="monthly-sort" aria-label="Trier les mois">
            <option value="recent">Plus récents</option>
            <option value="units">Plus consommés (quantité)</option>
            <option value="cost">Plus coûteux (€)</option>
          </select>
          <button class="btn btn-sm" id="btn-export-monthly" type="button">CSV mensuel</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Mois</th>
              <th>Quantité par produit</th>
              <th class="num">Dépenses</th>
              <th>Déclencheur dominant</th>
              <th class="num">Évolution</th>
            </tr>
          </thead>
          <tbody id="monthly-tbody">
            <tr><td colspan="5" class="empty-state">Aucune donnée mensuelle enregistrée.</td></tr>
          </tbody>
          <tfoot id="monthly-tfoot"></tfoot>
        </table>
      </div>
    </section>

    <section class="card card-spaced" id="journal-section" aria-label="Journal des entrées">
      <div class="section-title">
        <div class="section-heading">
          <h2>Journal</h2>
          <span class="trigger-meta" id="journal-meta">0 entrée</span>
          <span id="journal-filter-slot"></span>
        </div>
        <div class="section-controls">
          <button class="btn btn-sm" id="btn-open-export" type="button" title="Exporter les données (.db, .json ou .csv)">Exporter</button>
          <button class="btn btn-sm" id="btn-open-import" type="button" title="Importer des données (JSON ou SQLite .db)">Importer</button>
          <div class="search-box">
            <svg class="search-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <circle cx="11" cy="11" r="8"></circle>
              <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
            </svg>
            <input type="search" id="journal-search" class="compact-input" placeholder="Rechercher (produit, déclencheur, note)…" aria-label="Rechercher dans le journal" autocomplete="off">
            <button type="button" id="journal-search-clear" class="search-clear" aria-label="Effacer la recherche" title="Effacer la recherche" hidden>✕</button>
          </div>
        </div>
      </div>
      <div class="table-wrap">
        <table id="journal-table">
          <thead>
            <tr>
              <th scope="col" aria-sort="descending"><button type="button" class="th-sort-btn is-sorted" data-sort-key="occurred_at" data-sort-dir="desc">Date &amp; heure<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" aria-sort="none"><button type="button" class="th-sort-btn" data-sort-key="product_type">Produit<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" class="num" aria-sort="none"><button type="button" class="th-sort-btn" data-sort-key="units">Quantité<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" class="num" aria-sort="none"><button type="button" class="th-sort-btn" data-sort-key="cost_eur">Coût<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" aria-sort="none"><button type="button" class="th-sort-btn" data-sort-key="trigger_cat">Déclencheur<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" aria-sort="none"><button type="button" class="th-sort-btn" data-sort-key="notes">Note<span class="sort-indicator" aria-hidden="true"></span></button></th>
              <th scope="col" class="num">Action</th>
            </tr>
          </thead>
          <tbody id="entries-tbody">
            <tr><td colspan="7" class="empty-state">Aucune entrée enregistrée.</td></tr>
          </tbody>
        </table>
      </div>
      <div class="journal-footer" id="journal-footer" hidden>
        <span class="journal-footer-info" id="journal-footer-info"></span>
        <div class="journal-footer-actions">
          <button type="button" class="btn btn-sm" id="btn-journal-collapse" hidden>Réduire</button>
          <button type="button" class="btn btn-sm" id="btn-journal-all" hidden>Tout afficher</button>
          <button type="button" class="btn btn-sm" id="btn-journal-more" hidden>Afficher plus</button>
        </div>
      </div>
    </section>
  </main>

  <div class="modal-backdrop" id="export-modal" role="dialog" aria-modal="true" aria-labelledby="export-modal-title">
    <div class="modal-card" style="max-width: 500px;">
      <div class="modal-header">
        <h3 id="export-modal-title">Exporter les données</h3>
        <button class="modal-close" id="btn-export-close" type="button" aria-label="Fermer">✕</button>
      </div>
      <form id="export-form">
        <div class="import-mode-group">
          <label class="import-mode-option">
            <input type="radio" name="export-format" value="db" checked>
            <div>
              <strong>Sauvegarde SQLite (.db) — recommandé</strong>
              <span>Copie complète à chaud (entrées, envies et réglages), idéale pour sauvegarder ou transférer.</span>
            </div>
          </label>
          <label class="import-mode-option">
            <input type="radio" name="export-format" value="json">
            <div>
              <strong>Export JSON (.json)</strong>
              <span>Format structuré réimportable (entrées, envies et réglages).</span>
            </div>
          </label>
          <label class="import-mode-option">
            <input type="radio" name="export-format" value="csv">
            <div>
              <strong>Export CSV (.csv)</strong>
              <span>Journal des prises pour Excel / LibreOffice.</span>
            </div>
          </label>
          <label class="import-mode-option">
            <input type="radio" name="export-format" value="monthly-csv">
            <div>
              <strong>CSV mensuel (.csv)</strong>
              <span>Résumé agrégé mois par mois.</span>
            </div>
          </label>
          <label class="import-mode-option">
            <input type="radio" name="export-format" value="cravings-csv">
            <div>
              <strong>CSV des envies évitées (.csv)</strong>
              <span>Historique des envies enregistrées.</span>
            </div>
          </label>
        </div>
        <label class="import-mode-option" id="export-filter-wrap" style="margin-top: 10px; opacity: 0.55;">
          <input type="checkbox" id="export-only-filtered" disabled>
          <div>
            <strong>Limiter aux filtres actifs</strong>
            <span id="export-filter-hint">Désactivé pour la sauvegarde SQLite complète.</span>
          </div>
        </label>
        <div class="modal-actions">
          <button class="btn" id="btn-export-cancel" type="button">Annuler</button>
          <button class="btn btn-primary" type="submit">Exporter</button>
        </div>
      </form>
    </div>
  </div>

  <div class="modal-backdrop" id="import-modal" role="dialog" aria-modal="true" aria-labelledby="import-modal-title">
    <div class="modal-card" style="max-width: 500px;">
      <div class="modal-header">
        <h3 id="import-modal-title">Importer des données</h3>
        <button class="modal-close" id="btn-import-close" type="button" aria-label="Fermer">✕</button>
      </div>
      <form id="import-form">
        <div class="field">
          <label for="import-file">Fichier exporté depuis Suivi Conso (.json ou .db)</label>
          <input id="import-file" type="file" accept=".json,.db,.sqlite,.sqlite3,application/json,application/x-sqlite3" required>
        </div>
        <div class="import-mode-group">
          <label class="import-mode-option">
            <input type="radio" name="import-mode" value="merge" checked>
            <div>
              <strong>Fusionner (recommandé)</strong>
              <span>Ajoute les nouvelles entrées et envies sans écraser l'existant (doublons exacts ignorés).</span>
            </div>
          </label>
          <label class="import-mode-option">
            <input type="radio" name="import-mode" value="replace">
            <div>
              <strong>Remplacer toute la base</strong>
              <span>Efface toutes les entrées et envies actuelles puis importe le fichier.</span>
            </div>
          </label>
        </div>
        <div class="modal-actions">
          <button class="btn" id="btn-import-cancel" type="button">Annuler</button>
          <button class="btn btn-primary" type="submit">Importer</button>
        </div>
      </form>
    </div>
  </div>

  <div class="modal-backdrop" id="edit-modal" role="dialog" aria-modal="true" aria-labelledby="edit-modal-title">
    <div class="modal-card">
      <div class="modal-header">
        <h3 id="edit-modal-title">Modifier l'entrée</h3>
        <button class="modal-close" id="btn-edit-close" type="button" aria-label="Fermer">✕</button>
      </div>
      <form id="edit-form">
        <div class="modal-grid">
          <div class="field">
            <label for="edit-date">Date et heure</label>
            <div class="datetime-split">
              <div class="date-input-wrap" id="edit-date-wrap">
                <input id="edit-date" type="text" inputmode="numeric" maxlength="10" placeholder="JJ/MM/AAAA" autocomplete="off" required aria-label="Date (JJ/MM/AAAA ou AAAA-MM-JJ)" title="Saisir la date au format JJ/MM/AAAA (ex. 26/12/2026) ou AAAA-MM-JJ">
                <div class="date-cal-slot" title="Ouvrir le calendrier">
                  <button type="button" class="date-cal-btn" id="edit-date-cal-btn" aria-label="Ouvrir le calendrier">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect>
                      <line x1="16" y1="2" x2="16" y2="6"></line>
                      <line x1="8" y1="2" x2="8" y2="6"></line>
                      <line x1="3" y1="10" x2="21" y2="10"></line>
                    </svg>
                  </button>
                  <input id="edit-date-picker" class="date-picker-native" type="date" tabindex="-1" aria-hidden="true">
                </div>
              </div>
              <div class="time-pair" role="group" aria-label="Heure (format 24h)">
                <input id="edit-hour" type="number" min="0" max="23" step="1" required inputmode="numeric" aria-label="Heures" title="Heures (00–23)">
                <span class="time-sep" aria-hidden="true">:</span>
                <input id="edit-minute" type="number" min="0" max="59" step="1" required inputmode="numeric" aria-label="Minutes" title="Minutes (00–59)">
              </div>
            </div>
          </div>
          <div class="field">
            <label for="edit-product">Type de produit</label>
            <input id="edit-product" name="product_type" type="text" list="product-suggestions" maxlength="80" placeholder="Ex. Alcool, Cannabis, Tabac…">
          </div>
          <div class="field">
            <label for="edit-units">Quantité</label>
            <input id="edit-units" name="units" type="number" min="0" step="0.01" required>
          </div>
          <div class="field">
            <label for="edit-cost">Coût (€)</label>
            <input id="edit-cost" name="cost_eur" type="number" min="0" step="0.01" required>
          </div>
          <div class="field field-full">
            <label for="edit-trigger">Contexte / déclencheur</label>
            <select id="edit-trigger" name="trigger_cat">
              <option value="Stress">Stress</option>
              <option value="Solitude">Solitude</option>
              <option value="Ennui">Ennui</option>
              <option value="Soirée">Soirée</option>
              <option value="Fatigue">Fatigue</option>
              <option value="Émotion forte">Émotion forte</option>
              <option value="Autre">Autre</option>
            </select>
          </div>
          <div class="field field-full">
            <label for="edit-notes">Note (optionnel)</label>
            <input id="edit-notes" name="notes" type="text" maxlength="500" placeholder="Humeur, situation, contexte…">
          </div>
        </div>
        <div class="modal-actions">
          <button class="btn" id="btn-edit-cancel" type="button">Annuler</button>
          <button class="btn btn-primary" type="submit">Enregistrer</button>
        </div>
      </form>
    </div>
  </div>

  <div class="status-toast" id="toast" role="status" aria-live="polite"></div>

  <script>
    const state = {
      days: "30",
      selectedMonth: null,
      selectedProduct: "",
      selectedTrigger: "",
      breakdownMode: "triggers",
      triggerSort: "units",
      monthlySort: "recent",
      timelineGranularity: "day",
      timelineMetric: "units",
      timelineMa: 0,
      heatmapMetric: "units",
      weekdayMode: "total",
      weekdayMetric: "units",
      matrixMetric: "units",
      calendarMetric: "units",
      journalSearch: "",
      journalSortKey: "occurred_at",
      journalSortDir: "desc",
      journalPageSize: 50,
      journalVisibleCount: 50,
      journalFilterKey: "",
      discreteMode: false,
      payload: null,
    };

    const PRODUCT_PALETTE_DARK = [
      { color: "#22c55e", soft: "rgba(34, 197, 94, 0.14)", border: "rgba(34, 197, 94, 0.38)", text: "#86efac" },   // Vert
      { color: "#3b82f6", soft: "rgba(59, 130, 246, 0.15)", border: "rgba(59, 130, 246, 0.40)", text: "#93c5fd" },  // Bleu
      { color: "#f59e0b", soft: "rgba(245, 158, 11, 0.14)", border: "rgba(245, 158, 11, 0.38)", text: "#fcd34d" },  // Ambre
      { color: "#f43f5e", soft: "rgba(244, 63, 94, 0.14)", border: "rgba(244, 63, 94, 0.38)", text: "#fda4af" },    // Rose / Rouge
      { color: "#a855f7", soft: "rgba(168, 85, 247, 0.15)", border: "rgba(168, 85, 247, 0.40)", text: "#d8b4fe" },  // Violet
      { color: "#06b6d4", soft: "rgba(6, 182, 212, 0.14)", border: "rgba(6, 182, 212, 0.38)", text: "#67e8f9" },    // Cyan
      { color: "#fb923c", soft: "rgba(251, 146, 60, 0.14)", border: "rgba(251, 146, 60, 0.38)", text: "#fdba74" },  // Orange
      { color: "#818cf8", soft: "rgba(129, 140, 248, 0.15)", border: "rgba(129, 140, 248, 0.40)", text: "#c7d2fe" },// Indigo
      { color: "#a3e635", soft: "rgba(163, 230, 53, 0.14)", border: "rgba(163, 230, 53, 0.38)", text: "#d9f99d" },  // Lime
      { color: "#e879f9", soft: "rgba(232, 121, 249, 0.14)", border: "rgba(232, 121, 249, 0.38)", text: "#f5d0fe" },// Fuchsia
    ];

    const PRODUCT_PALETTE_LIGHT = [
      { color: "#3f8258", soft: "rgba(63, 130, 88, 0.13)", border: "rgba(63, 130, 88, 0.34)", text: "#2e6342" },    // Vert sauge
      { color: "#3d6da8", soft: "rgba(61, 109, 168, 0.13)", border: "rgba(61, 109, 168, 0.34)", text: "#2b5180" },  // Bleu ardoise
      { color: "#b8762d", soft: "rgba(184, 118, 45, 0.13)", border: "rgba(184, 118, 45, 0.34)", text: "#8c561c" },  // Ocre chaud
      { color: "#b34a62", soft: "rgba(179, 74, 98, 0.12)", border: "rgba(179, 74, 98, 0.32)", text: "#8a3347" },    // Rose fané
      { color: "#75569e", soft: "rgba(117, 86, 158, 0.12)", border: "rgba(117, 86, 158, 0.32)", text: "#583d7a" },  // Prune doux
      { color: "#2f7f8c", soft: "rgba(47, 127, 140, 0.13)", border: "rgba(47, 127, 140, 0.34)", text: "#21616c" },  // Canard doux
      { color: "#be663a", soft: "rgba(190, 102, 58, 0.13)", border: "rgba(190, 102, 58, 0.34)", text: "#914824" },  // Terracotta
      { color: "#5b5ea6", soft: "rgba(91, 94, 166, 0.12)", border: "rgba(91, 94, 166, 0.32)", text: "#454785" },    // Indigo doux
      { color: "#6e8532", soft: "rgba(110, 133, 50, 0.13)", border: "rgba(110, 133, 50, 0.34)", text: "#4f6120" },  // Olive
      { color: "#9a4f8e", soft: "rgba(154, 79, 142, 0.12)", border: "rgba(154, 79, 142, 0.32)", text: "#75376b" },  // Orchidée douce
    ];

    function isLightTheme() {
      return document.documentElement.getAttribute("data-theme") === "light";
    }

    function getChartTheme() {
      if (isLightTheme()) {
        return {
          axis: "#bfb9ad",
          grid: "#ddd9d1",
          muted: "#706c64",
          text: "#2a2926",
          textSoft: "#4e4b45",
          emptyCell: "#dbd8d0",
          emptyBar: "#d6d2c9",
          cellStroke: "rgba(42, 41, 38, 0.08)",
          weekendLabel: "#454785",
          weekendBand: "rgba(91, 94, 166, 0.06)",
          peakText: "#8f3434",
          peakSub: "#8f3434",
          peakStroke: "#2a2926",
          badgeBg: "rgba(239, 237, 232, 0.96)",
          avgColor: "#2c5280",
          avgStroke: "rgba(59, 110, 165, 0.45)",
          rankFill: "#706c64",
          soberCell: "#dbd8d0",
          soberStroke: "#c6c1b6",
          cravDot: "#5b5ea6",
          hoverStroke: "#2a2926",
          baseUnits: "#3d6da8",
          baseCost: "#b8762d",
          ma7: "#5b5ea6",
          ma30: "#b84b4b",
          selectedRing: "#2a2926",
        };
      }
      return {
        axis: "#323238",
        grid: "#1d1d22",
        muted: "#8a8a93",
        text: "#f4f4f5",
        textSoft: "#d4d4d8",
        emptyCell: "#1c1c20",
        emptyBar: "#222226",
        cellStroke: "rgba(255, 255, 255, 0.06)",
        weekendLabel: "#c7d2fe",
        weekendBand: "rgba(129, 140, 248, 0.06)",
        peakText: "#fca5a5",
        peakSub: "#fca5a5",
        peakStroke: "#f4f4f5",
        badgeBg: "rgba(9, 9, 11, 0.94)",
        avgColor: "#93c5fd",
        avgStroke: "rgba(96, 165, 250, 0.48)",
        rankFill: "#8a8a93",
        soberCell: "#1c1c20",
        soberStroke: "#27272d",
        cravDot: "#c7d2fe",
        hoverStroke: "#f4f4f5",
        baseUnits: "#60a5fa",
        baseCost: "#f59e0b",
        ma7: "#818cf8",
        ma30: "#ef4444",
        selectedRing: "#f4f4f5",
      };
    }

    function syncThemeButton() {
      const btn = document.getElementById("btn-theme-toggle");
      if (!btn) return;
      const light = isLightTheme();
      btn.textContent = light ? "☾ Sombre" : "☀ Clair";
      btn.title = light ? "Passer en mode sombre" : "Passer en mode clair";
    }

    function applyTheme(theme) {
      if (theme === "light") {
        document.documentElement.setAttribute("data-theme", "light");
      } else {
        document.documentElement.removeAttribute("data-theme");
      }
      try {
        localStorage.setItem("conso_theme_noir", theme === "light" ? "light" : "dark");
      } catch (_) {}
      syncThemeButton();
      if (state.payload) {
        renderTimeline();
        renderBreakdown(state.payload);
        renderHeatmap(state.payload);
        renderWeekdayChart(state.payload);
        renderTriggerProductMatrix(state.payload);
        renderAnnualCalendar(state.payload);
        renderMonthlyTable(state.payload.monthly_series || [], state.payload.monthly_stats || {});
        rerenderJournal();
      }
    }

    function getProductUnit(name) {
      const unitsMap = (state.payload && state.payload.settings && state.payload.settings.product_units) || {};
      const key = String(name || "").trim().toLowerCase();
      if (!key) return "";
      for (const [k, v] of Object.entries(unitsMap)) {
        if (k.toLowerCase() === key) return String(v || "").trim();
      }
      return "";
    }

    function formatProductQty(product, qty) {
      const numStr = numFmt.format(qty);
      const unit = getProductUnit(product);
      return unit ? `${numStr} ${unit}` : numStr;
    }

    function displayProductName(name) {
      const raw = String(name || "").trim() || "Non précisé";
      if (!state.discreteMode) return raw;
      const list = (state.payload && Array.isArray(state.payload.filter_products))
        ? state.payload.filter_products
        : [];
      let idx = list.findIndex((p) => p.toLowerCase() === raw.toLowerCase());
      if (idx < 0) {
        let hash = 0;
        for (let i = 0; i < raw.length; i++) hash = (hash * 31 + raw.charCodeAt(i)) >>> 0;
        idx = hash % 26;
      }
      const letter = String.fromCharCode(65 + (idx % 26));
      return idx >= 26 ? `Produit ${letter}${Math.floor(idx / 26) + 1}` : `Produit ${letter}`;
    }

    function syncDiscreteControls() {
      if (state.discreteMode) {
        document.documentElement.setAttribute("data-discrete", "1");
      } else {
        document.documentElement.removeAttribute("data-discrete");
      }
      const btn = document.getElementById("btn-discrete-toggle");
      if (btn) {
        btn.classList.toggle("active", Boolean(state.discreteMode));
        btn.setAttribute("aria-pressed", String(Boolean(state.discreteMode)));
        btn.textContent = state.discreteMode ? "Discret : ON" : "Discret";
      }
    }

    function syncFormUnitHint() {
      const hint = document.getElementById("f-units-unit");
      const prodInput = document.getElementById("f-product");
      if (!hint || !prodInput) return;
      const u = getProductUnit(prodInput.value);
      hint.textContent = u ? `(${u})` : "";
    }

    function getProductStyle(name) {
      const palette = isLightTheme() ? PRODUCT_PALETTE_LIGHT : PRODUCT_PALETTE_DARK;
      const key = String(name || "Non précisé").trim() || "Non précisé";
      const list = (state.payload && Array.isArray(state.payload.filter_products))
        ? state.payload.filter_products
        : [];
      const idx = list.findIndex((p) => p.toLowerCase() === key.toLowerCase());
      if (idx >= 0) return palette[idx % palette.length];
      let hash = 0;
      for (let i = 0; i < key.length; i++) {
        hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
      }
      return palette[hash % palette.length];
    }

    function getProductColor(name) {
      return getProductStyle(name).color;
    }

    function applyProductStyle(el, name) {
      const st = getProductStyle(name);
      el.style.setProperty("--prod-color", st.color);
      el.style.setProperty("--prod-soft", st.soft);
      el.style.setProperty("--prod-border", st.border);
      el.style.setProperty("--prod-text", st.text);
    }

    function createProductChip(product, qty, opts = {}) {
      const { interactive = true, active = false } = opts;
      const chip = document.createElement(interactive ? "button" : "span");
      if (interactive) chip.type = "button";
      chip.className = "prod-chip";
      if (!interactive) chip.classList.add("is-static");
      if (active) chip.classList.add("active");
      applyProductStyle(chip, product);

      const dot = document.createElement("span");
      dot.className = "prod-dot";
      dot.style.background = getProductColor(product);

      const text = document.createTextNode(`${displayProductName(product)} : ${formatProductQty(product, qty)}`);
      chip.append(dot, text);

      if (interactive) {
        chip.title = active
          ? `Afficher tous les produits`
          : `Filtrer sur ${displayProductName(product)}`;
        chip.addEventListener("click", async (ev) => {
          ev.stopPropagation();
          await toggleProductFilter(product);
        });
      }
      return chip;
    }

    function renderLegend(containerId, productNames) {
      const el = document.getElementById(containerId);
      if (!el) return;
      el.innerHTML = "";
      if (!productNames || !productNames.length) return;
      productNames.forEach((pname) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "legend-item";
        applyProductStyle(item, pname);
        if (state.selectedProduct && state.selectedProduct.toLowerCase() === pname.toLowerCase()) {
          item.classList.add("active");
        }
        const dot = document.createElement("span");
        dot.className = "prod-dot";
        dot.style.background = getProductColor(pname);
        item.append(dot, document.createTextNode(displayProductName(pname)));
        item.title = state.selectedProduct && state.selectedProduct.toLowerCase() === pname.toLowerCase()
          ? "Afficher tous les produits"
          : `Filtrer sur ${displayProductName(pname)}`;
        item.addEventListener("click", () => toggleProductFilter(pname));
        el.appendChild(item);
      });
    }

    function collectOrderedProducts(seriesList) {
      const seen = new Map();
      seriesList.forEach((item) => {
        (item.product_breakdown || []).forEach((pb) => {
          const prev = seen.get(pb.product) || 0;
          seen.set(pb.product, prev + Number(pb.units || 0));
        });
      });
      return [...seen.entries()]
        .sort((a, b) => (b[1] - a[1]) || a[0].toLowerCase().localeCompare(b[0].toLowerCase()))
        .map(([name]) => name);
    }

    function isSingleProductView(data) {
      if (!data) return true;
      if (data.selected_product) return true;
      const totals = data.monthly_stats && data.monthly_stats.product_totals ? data.monthly_stats.product_totals : [];
      return totals.length <= 1;
    }

    const DEFAULT_PRODUCT_SUGGESTIONS = [
      "Alcool", "Cannabis", "Tabac", "Cocaïne", "Médicaments", "Autre",
    ];

    const MONTHS_FULL = [
      "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
      "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
    ];

    const MONTHS_SHORT = [
      "Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
      "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc.",
    ];

    const PERIOD_LABELS = {
      "7": "7 jours",
      "30": "30 jours",
      "90": "90 jours",
      "365": "12 mois",
      "all": "Tout",
    };

    const eurFmt = new Intl.NumberFormat("fr-FR", {
      style: "currency",
      currency: "EUR",
      maximumFractionDigits: 2,
    });

    const eurIntFmt = new Intl.NumberFormat("fr-FR", {
      style: "currency",
      currency: "EUR",
      maximumFractionDigits: 0,
    });

    const numFmt = new Intl.NumberFormat("fr-FR", {
      maximumFractionDigits: 2,
    });

    function pad2(n) {
      return String(n).padStart(2, "0");
    }

    function isoDateToFr(isoDate) {
      const m = String(isoDate || "").trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
      if (!m) return "";
      return `${m[3]}/${m[2]}/${m[1]}`;
    }

    function isValidYmd(y, m, d) {
      if (!Number.isInteger(y) || !Number.isInteger(m) || !Number.isInteger(d)) return false;
      if (y < 1900 || y > 2199 || m < 1 || m > 12 || d < 1 || d > 31) return false;
      const dt = new Date(y, m - 1, d);
      return dt.getFullYear() === y && dt.getMonth() === m - 1 && dt.getDate() === d;
    }

    function parseManualDate(raw) {
      const text = String(raw || "").trim();
      if (!text) return "";
      // Format ISO : AAAA-MM-JJ ou AAAA/MM/JJ
      let m = text.match(/^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/);
      if (m) {
        const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
        return isValidYmd(y, mo, d) ? `${String(y).padStart(4, "0")}-${pad2(mo)}-${pad2(d)}` : "";
      }
      // Format FR : JJ/MM/AAAA, JJ-MM-AAAA, JJ.MM.AAAA (ou année sur 2 chiffres)
      m = text.match(/^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$/);
      if (m) {
        let y = Number(m[3]);
        if (m[3].length === 2) y += 2000;
        const mo = Number(m[2]), d = Number(m[1]);
        return isValidYmd(y, mo, d) ? `${String(y).padStart(4, "0")}-${pad2(mo)}-${pad2(d)}` : "";
      }
      // Format compact : JJMMAAAA (ex. 26122026)
      m = text.match(/^(\d{2})(\d{2})(\d{4})$/);
      if (m) {
        const d = Number(m[1]), mo = Number(m[2]), y = Number(m[3]);
        return isValidYmd(y, mo, d) ? `${String(y).padStart(4, "0")}-${pad2(mo)}-${pad2(d)}` : "";
      }
      return "";
    }

    function setDateTimeFields(prefix, isoValue) {
      const dateEl = document.getElementById(`${prefix}-date`);
      const pickerEl = document.getElementById(`${prefix}-date-picker`);
      const wrapEl = document.getElementById(`${prefix}-date-wrap`);
      const hourEl = document.getElementById(`${prefix}-hour`);
      const minEl = document.getElementById(`${prefix}-minute`);
      const match = String(isoValue || "").trim().match(/^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/);
      let isoDate = "";
      if (match) {
        isoDate = match[1];
        hourEl.value = match[2];
        minEl.value = match[3];
      } else {
        const now = new Date();
        isoDate = `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`;
        hourEl.value = pad2(now.getHours());
        minEl.value = pad2(now.getMinutes());
      }
      dateEl.value = isoDateToFr(isoDate);
      if (pickerEl) pickerEl.value = isoDate;
      if (wrapEl) wrapEl.classList.remove("is-invalid");
    }

    function getDateTimeFields(prefix) {
      const dateEl = document.getElementById(`${prefix}-date`);
      const wrapEl = document.getElementById(`${prefix}-date-wrap`);
      const isoDate = parseManualDate(dateEl ? dateEl.value : "");
      if (!isoDate) {
        if (wrapEl) wrapEl.classList.add("is-invalid");
        return "";
      }
      if (wrapEl) wrapEl.classList.remove("is-invalid");
      const rawH = Number(document.getElementById(`${prefix}-hour`).value);
      const rawM = Number(document.getElementById(`${prefix}-minute`).value);
      if (!Number.isFinite(rawH) || !Number.isFinite(rawM)) return "";
      const h = Math.max(0, Math.min(23, Math.trunc(rawH)));
      const m = Math.max(0, Math.min(59, Math.trunc(rawM)));
      return `${isoDate}T${pad2(h)}:${pad2(m)}`;
    }

    function bindDateInputHelpers(prefix) {
      const dateEl = document.getElementById(`${prefix}-date`);
      const pickerEl = document.getElementById(`${prefix}-date-picker`);
      const calBtn = document.getElementById(`${prefix}-date-cal-btn`);
      const wrapEl = document.getElementById(`${prefix}-date-wrap`);
      if (!dateEl) return;

      const syncFromText = (formatOnValid) => {
        const raw = dateEl.value.trim();
        if (!raw) {
          if (wrapEl) wrapEl.classList.remove("is-invalid");
          return;
        }
        const iso = parseManualDate(raw);
        if (iso) {
          if (wrapEl) wrapEl.classList.remove("is-invalid");
          if (pickerEl) pickerEl.value = iso;
          if (formatOnValid) dateEl.value = isoDateToFr(iso);
        } else if (formatOnValid && wrapEl) {
          wrapEl.classList.add("is-invalid");
        }
      };

      dateEl.addEventListener("input", () => syncFromText(false));
      dateEl.addEventListener("blur", () => syncFromText(true));
      dateEl.addEventListener("change", () => syncFromText(true));

      if (pickerEl) {
        pickerEl.addEventListener("change", () => {
          const iso = String(pickerEl.value || "").trim();
          if (iso && /^\d{4}-\d{2}-\d{2}$/.test(iso)) {
            dateEl.value = isoDateToFr(iso);
            if (wrapEl) wrapEl.classList.remove("is-invalid");
          }
        });
      }

      if (calBtn && pickerEl) {
        calBtn.addEventListener("click", (ev) => {
          ev.preventDefault();
          const currentIso = parseManualDate(dateEl.value);
          if (currentIso) pickerEl.value = currentIso;
          if (typeof pickerEl.showPicker === "function") {
            try {
              pickerEl.showPicker();
              return;
            } catch (_e) {}
          }
          pickerEl.focus();
          pickerEl.click();
        });
      }
    }

    function bindTimeInputFormatting(prefix) {
      [
        { id: `${prefix}-hour`, max: 23 },
        { id: `${prefix}-minute`, max: 59 },
      ].forEach(({ id, max }) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.addEventListener("focus", () => el.select());
        const normalize = () => {
          const raw = el.value.trim();
          if (raw === "") return;
          const num = Number(raw);
          if (!Number.isFinite(num)) {
            el.value = "00";
            return;
          }
          el.value = pad2(Math.max(0, Math.min(max, Math.trunc(num))));
        };
        el.addEventListener("blur", normalize);
        el.addEventListener("change", normalize);
      });
    }

    bindDateInputHelpers("f");
    bindDateInputHelpers("edit");
    bindTimeInputFormatting("f");
    bindTimeInputFormatting("edit");

    function setDefaultDateTime() {
      setDateTimeFields("f", "");
    }

    let toastTimer = null;
    function showToast(message, opts = {}) {
      const { duration = 2600, actionLabel = "", onAction = null } = opts;
      const el = document.getElementById("toast");
      el.innerHTML = "";
      const text = document.createElement("span");
      text.textContent = message;
      el.appendChild(text);

      if (actionLabel && typeof onAction === "function") {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "toast-action-btn";
        btn.textContent = actionLabel;
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          clearTimeout(toastTimer);
          el.classList.remove("visible");
          await onAction();
        });
        el.appendChild(btn);
      }

      el.classList.add("visible");
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => el.classList.remove("visible"), duration);
    }

    function formatDisplayDate(iso) {
      if (!iso || iso.length < 16) return iso || "";
      const [datePart, timePart] = iso.split("T");
      const [y, m, d] = datePart.split("-");
      return `${d}/${m}/${y} ${timePart.slice(0, 5)}`;
    }

    const DAYS_SHORT = ["Dim.", "Lun.", "Mar.", "Mer.", "Jeu.", "Ven.", "Sam."];

    function parseIsoDateLocal(dateIso) {
      const [y, m, d] = dateIso.split("-").map(Number);
      return new Date(y, m - 1, d);
    }

    function formatShortDate(dateIso) {
      const [, m, d] = dateIso.split("-");
      return `${d}/${m}`;
    }

    function formatDayFull(dateIso) {
      const [y, m, d] = dateIso.split("-");
      const dt = parseIsoDateLocal(dateIso);
      return `${DAYS_SHORT[dt.getDay()]} ${d}/${m}/${y}`;
    }

    function formatDayAxis(dateIso, includeWeekday) {
      const shortDate = formatShortDate(dateIso);
      if (!includeWeekday) return shortDate;
      const dt = parseIsoDateLocal(dateIso);
      return `${DAYS_SHORT[dt.getDay()]} ${shortDate}`;
    }

    function formatMonthLabel(monthKey) {
      if (!monthKey || !monthKey.includes("-")) return monthKey || "";
      const [y, m] = monthKey.split("-");
      const idx = Number(m) - 1;
      return `${MONTHS_FULL[idx] || m} ${y}`;
    }

    function formatMonthShort(monthKey) {
      if (!monthKey || !monthKey.includes("-")) return monthKey || "";
      const [y, m] = monthKey.split("-");
      const idx = Number(m) - 1;
      return `${MONTHS_SHORT[idx] || m} ${y.slice(2)}`;
    }

    function formatMetricValue(val, metric, compact = false) {
      const v = Number(val || 0);
      if (metric === "cost") {
        return compact && Math.abs(v) >= 100 ? eurIntFmt.format(Math.round(v)) : eurFmt.format(v);
      }
      return numFmt.format(v);
    }

    function metricLabel(metric) {
      if (metric === "cost") return "Dépenses";
      return "Quantité";
    }

    function metricUnitSuffix(val, metric) {
      if (metric === "cost") return eurFmt.format(val);
      return `Quantité : ${numFmt.format(val)}`;
    }

    function svgEl(tag, attrs = {}) {
      const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, String(v));
      }
      return el;
    }

    function positionTooltip(tooltip, wrap, ev) {
      const bounds = wrap.getBoundingClientRect();
      const left = ev.clientX - bounds.left + 14;
      const top = ev.clientY - bounds.top - 10;
      const maxLeft = Math.max(8, bounds.width - tooltip.offsetWidth - 8);
      tooltip.style.left = `${Math.min(maxLeft, Math.max(8, left))}px`;
      tooltip.style.top = `${Math.max(4, top - tooltip.offsetHeight)}px`;
    }

    function buildFilterParams(includeDays = true) {
      const params = new URLSearchParams();
      if (includeDays) {
        params.set("days", state.days);
      }
      if (state.selectedMonth) {
        params.set("month", state.selectedMonth);
      }
      if (state.selectedProduct) {
        params.set("product", state.selectedProduct);
      }
      if (state.selectedTrigger) {
        params.set("trigger", state.selectedTrigger);
      }
      return params;
    }

    const UI_STATE_KEY = "conso_ui_state_v1";
    const VALID_DAYS = new Set(["7", "30", "90", "365", "all"]);
    const VALID_GRANULARITIES = new Set(["day", "month", "top"]);
    const VALID_METRICS = new Set(["units", "count", "cost"]);
    const VALID_TIMELINE_METRICS = new Set(["units", "cost"]);
    const VALID_MA = new Set([0, 7, 30]);
    const VALID_WEEKDAY_MODES = new Set(["total", "avg"]);
    const VALID_BREAKDOWN_MODES = new Set(["triggers", "products"]);
    const VALID_MONTHLY_SORTS = new Set(["recent", "units", "cost"]);
    const VALID_SORT_KEYS = new Set(["occurred_at", "product_type", "units", "cost_eur", "trigger_cat", "notes"]);
    const VALID_SORT_DIRS = new Set(["asc", "desc"]);

    function saveUiState() {
      try {
        localStorage.setItem(
          UI_STATE_KEY,
          JSON.stringify({
            days: state.days,
            selectedMonth: state.selectedMonth,
            selectedProduct: state.selectedProduct,
            selectedTrigger: state.selectedTrigger,
            timelineGranularity: state.timelineGranularity,
            timelineMetric: state.timelineMetric,
            timelineMa: state.timelineMa,
            heatmapMetric: state.heatmapMetric,
            weekdayMode: state.weekdayMode,
            weekdayMetric: state.weekdayMetric,
            matrixMetric: state.matrixMetric,
            calendarMetric: state.calendarMetric,
            breakdownMode: state.breakdownMode,
            triggerSort: state.triggerSort,
            monthlySort: state.monthlySort,
            journalSortKey: state.journalSortKey,
            journalSortDir: state.journalSortDir,
            discreteMode: Boolean(state.discreteMode),
          })
        );
      } catch (_) {}
    }

    function restoreUiState() {
      try {
        const raw = localStorage.getItem(UI_STATE_KEY);
        if (!raw) return;
        const saved = JSON.parse(raw);
        if (!saved || typeof saved !== "object") return;
        if (typeof saved.days === "string" && VALID_DAYS.has(saved.days)) state.days = saved.days;
        if (typeof saved.selectedMonth === "string" && /^\d{4}-\d{2}$/.test(saved.selectedMonth)) {
          state.selectedMonth = saved.selectedMonth;
        } else if (saved.selectedMonth === null) {
          state.selectedMonth = null;
        }
        if (typeof saved.selectedProduct === "string") state.selectedProduct = saved.selectedProduct;
        if (typeof saved.selectedTrigger === "string") state.selectedTrigger = saved.selectedTrigger;
        if (typeof saved.timelineGranularity === "string" && VALID_GRANULARITIES.has(saved.timelineGranularity)) {
          state.timelineGranularity = saved.timelineGranularity;
        }
        if (typeof saved.timelineMetric === "string" && VALID_TIMELINE_METRICS.has(saved.timelineMetric)) {
          state.timelineMetric = saved.timelineMetric;
        }
        if (VALID_MA.has(Number(saved.timelineMa))) state.timelineMa = Number(saved.timelineMa);
        if (typeof saved.heatmapMetric === "string" && VALID_METRICS.has(saved.heatmapMetric)) state.heatmapMetric = saved.heatmapMetric;
        if (typeof saved.weekdayMode === "string" && VALID_WEEKDAY_MODES.has(saved.weekdayMode)) state.weekdayMode = saved.weekdayMode;
        if (typeof saved.weekdayMetric === "string" && VALID_METRICS.has(saved.weekdayMetric)) state.weekdayMetric = saved.weekdayMetric;
        if (typeof saved.matrixMetric === "string" && VALID_METRICS.has(saved.matrixMetric)) state.matrixMetric = saved.matrixMetric;
        if (typeof saved.calendarMetric === "string" && VALID_METRICS.has(saved.calendarMetric)) state.calendarMetric = saved.calendarMetric;
        if (typeof saved.breakdownMode === "string" && VALID_BREAKDOWN_MODES.has(saved.breakdownMode)) state.breakdownMode = saved.breakdownMode;
        if (typeof saved.triggerSort === "string" && VALID_METRICS.has(saved.triggerSort)) state.triggerSort = saved.triggerSort;
        if (typeof saved.monthlySort === "string" && VALID_MONTHLY_SORTS.has(saved.monthlySort)) state.monthlySort = saved.monthlySort;
        if (typeof saved.journalSortKey === "string" && VALID_SORT_KEYS.has(saved.journalSortKey)) state.journalSortKey = saved.journalSortKey;
        if (typeof saved.journalSortDir === "string" && VALID_SORT_DIRS.has(saved.journalSortDir)) state.journalSortDir = saved.journalSortDir;
        if (typeof saved.discreteMode === "boolean") state.discreteMode = saved.discreteMode;
      } catch (_) {}
    }

    function syncSegmented(selector, attr, value) {
      document.querySelectorAll(`${selector} button`).forEach((b) => {
        b.classList.toggle("active", String(b.dataset[attr]) === String(value));
      });
    }

    function syncGranularityControls() {
      syncSegmented("#timeline-granularity", "granularity", state.timelineGranularity);
    }

    function syncAllUiControls() {
      syncPeriodControls();
      syncGranularityControls();
      syncSegmented("#timeline-metric", "metric", state.timelineMetric);
      syncSegmented("#timeline-ma", "ma", state.timelineMa);
      syncSegmented("#heatmap-metric", "metric", state.heatmapMetric);
      syncSegmented("#weekday-mode", "mode", state.weekdayMode);
      syncSegmented("#weekday-metric", "metric", state.weekdayMetric);
      syncSegmented("#matrix-metric", "metric", state.matrixMetric);
      syncSegmented("#calendar-metric", "metric", state.calendarMetric);
      syncSegmented("#breakdown-mode-toggle", "mode", state.breakdownMode);
      syncSegmented("#trigger-sort-toggle", "sort", state.triggerSort);
      const msel = document.getElementById("monthly-sort");
      if (msel) msel.value = state.monthlySort;
      syncJournalSortHeaders();
      syncDiscreteControls();
    }

    async function loadData() {
      const params = buildFilterParams(true);
      const res = await fetch(`/api/entries?${params.toString()}`);
      if (!res.ok) {
        showToast("Erreur lors du chargement des données.");
        return;
      }
      state.payload = await res.json();
      state.selectedMonth = state.payload.selected_month || null;
      state.selectedProduct = state.payload.selected_product || "";
      state.selectedTrigger = state.payload.selected_trigger || "";
      saveUiState();
      render();
    }

    async function toggleMonthFilter(monthKey) {
      state.selectedMonth = state.selectedMonth === monthKey ? null : monthKey;
      await loadData();
      if (state.selectedMonth) {
        showToast(`Période filtrée : ${formatMonthLabel(state.selectedMonth)}`);
      }
    }

    async function toggleProductFilter(productName) {
      const isSame = state.selectedProduct && state.selectedProduct.toLowerCase() === productName.toLowerCase();
      state.selectedProduct = isSame ? "" : productName;
      await loadData();
      if (state.selectedProduct) {
        showToast(`Filtré sur : ${state.selectedProduct}`);
      } else {
        showToast("Tous les produits affichés.");
      }
    }

    async function toggleTriggerFilter(triggerCat) {
      const isSame = state.selectedTrigger && state.selectedTrigger.toLowerCase() === String(triggerCat || "").toLowerCase();
      state.selectedTrigger = isSame ? "" : triggerCat;
      await loadData();
      if (state.selectedTrigger) {
        showToast(`Filtré par déclencheur : ${state.selectedTrigger}`);
      } else {
        showToast("Tous les déclencheurs affichés.");
      }
    }

    function syncPeriodControls() {
      document.querySelectorAll(".period-btn").forEach((b) => {
        b.classList.toggle("active", !state.selectedMonth && b.dataset.days === state.days);
      });
      const monthSel = document.getElementById("month-filter");
      if (monthSel) {
        monthSel.classList.toggle("is-active", Boolean(state.selectedMonth));
      }
    }

    function updateMonthFilterSelect(availableMonths, selectedMonth) {
      const sel = document.getElementById("month-filter");
      if (!sel) return;
      const merged = new Set(availableMonths || []);
      if (selectedMonth) merged.add(selectedMonth);
      const sorted = [...merged].sort((a, b) => b.localeCompare(a));

      sel.innerHTML = "";
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "Par mois…";
      sel.appendChild(optAll);
      sorted.forEach((mkey) => {
        const opt = document.createElement("option");
        opt.value = mkey;
        opt.textContent = formatMonthLabel(mkey);
        sel.appendChild(opt);
      });
      sel.value = selectedMonth || "";
      syncPeriodControls();
    }

    function updateProductFilterSelect(filterProducts, selectedProduct) {
      const sel = document.getElementById("product-filter");
      if (!sel) return;
      sel.innerHTML = "";
      const optAll = document.createElement("option");
      optAll.value = "";
      optAll.textContent = "Tous les produits";
      sel.appendChild(optAll);
      (filterProducts || []).forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p;
        opt.textContent = displayProductName(p);
        sel.appendChild(opt);
      });
      sel.value = selectedProduct || "";
    }

    function render() {
      const data = state.payload;
      if (!data) return;

      const s = data.summary;
      const ms = data.monthly_stats || {};
      const periodProducts = data.products || [];
      const singlePeriodProd = Boolean(data.selected_product) || periodProducts.length <= 1;

      updateMonthFilterSelect(data.available_months || [], data.selected_month || null);
      updateProductFilterSelect(data.filter_products || [], data.selected_product || "");

      // KPI 1 : Jours sans consommation
      const daysSinceEl = document.getElementById("kpi-days-since");
      const daysSubEl = document.getElementById("kpi-days-sub");
      const daysRecordEl = document.getElementById("kpi-days-record");
      if (s.days_since_last === null) {
        daysSinceEl.textContent = "—";
        daysSubEl.textContent = "Aucune entrée enregistrée";
      } else {
        daysSinceEl.textContent = `${s.days_since_last} j`;
        daysSubEl.textContent = s.last_entry_at
          ? `Dernière entrée : ${formatDisplayDate(s.last_entry_at)}`
          : "Depuis la dernière entrée";
      }
      if (daysRecordEl) {
        if (s.longest_sober_days === null || s.longest_sober_days === undefined) {
          daysRecordEl.textContent = "";
          daysRecordEl.removeAttribute("title");
          daysRecordEl.className = "kpi-sub kpi-record";
        } else if (s.longest_sober_is_current && s.longest_sober_days > 0) {
          daysRecordEl.className = "kpi-sub kpi-record trend-down";
          daysRecordEl.textContent = `Record : ${s.longest_sober_days} j (série en cours)`;
          daysRecordEl.title = s.longest_sober_start && s.longest_sober_end
            ? `Du ${formatShortDate(s.longest_sober_start)} au ${formatShortDate(s.longest_sober_end)}`
            : "";
        } else {
          daysRecordEl.className = "kpi-sub kpi-record";
          const periodTxt = (s.longest_sober_start && s.longest_sober_end && s.longest_sober_days > 0)
            ? ` (${formatShortDate(s.longest_sober_start)} → ${formatShortDate(s.longest_sober_end)})`
            : "";
          daysRecordEl.textContent = `Record : ${s.longest_sober_days} j${periodTxt}`;
          if (s.longest_sober_start && s.longest_sober_end) {
            daysRecordEl.title = `Du ${formatDayFull(s.longest_sober_start)} au ${formatDayFull(s.longest_sober_end)}`;
          } else {
            daysRecordEl.removeAttribute("title");
          }
        }
      }

      // KPI 2 : Mois le plus consommateur
      const peakEl = document.getElementById("kpi-peak-month");
      const peakSubEl = document.getElementById("kpi-peak-sub");
      if (ms.peak_units_month) {
        const p = ms.peak_units_month;
        peakEl.textContent = formatMonthLabel(p.month);
        peakSubEl.className = "kpi-sub trend-peak";
        const pbText = (p.product_breakdown || [])
          .map((item) => `${displayProductName(item.product)} : ${formatProductQty(item.product, item.units)}`)
          .join(" · ");
        peakSubEl.textContent = pbText
          ? `${pbText} · ${eurFmt.format(p.cost)}`
          : eurFmt.format(p.cost);
      } else {
        peakEl.textContent = "—";
        peakSubEl.className = "kpi-sub";
        peakSubEl.textContent = "En attente de données";
      }

      // KPI 3 : Quantité par produit (période)
      const unitsEl = document.getElementById("kpi-units");
      unitsEl.innerHTML = "";
      if (!periodProducts.length) {
        unitsEl.textContent = "—";
      } else {
        periodProducts.forEach((p) => {
          const isActive = Boolean(data.selected_product && data.selected_product.toLowerCase() === p.product.toLowerCase());
          unitsEl.appendChild(createProductChip(p.product, p.units, { interactive: true, active: isActive }));
        });
      }
      const trendEl = document.getElementById("kpi-trend");
      trendEl.className = "kpi-sub";
      const cmpSuffix = data.selected_month ? "vs mois préc." : "vs période préc.";
      if (!singlePeriodProd || s.trend_pct === null) {
        trendEl.textContent = data.selected_month ? formatMonthLabel(data.selected_month) : "Période sélectionnée";
      } else if (s.trend_pct < 0) {
        trendEl.classList.add("trend-down");
        trendEl.textContent = `${numFmt.format(s.trend_pct)}% ${cmpSuffix}`;
      } else if (s.trend_pct > 0) {
        trendEl.classList.add("trend-up");
        trendEl.textContent = `+${numFmt.format(s.trend_pct)}% ${cmpSuffix}`;
      } else {
        trendEl.textContent = `Stable ${cmpSuffix}`;
      }

      // KPI 4 : Dépenses (période)
      document.getElementById("kpi-cost").textContent = eurFmt.format(s.period_cost);
      document.getElementById("kpi-total-cost").textContent =
        `Cumul : ${eurFmt.format(s.total_cost)} · Moy. ${eurFmt.format(ms.avg_cost || 0)} / mois`;

      const scopeLabel = data.selected_month
        ? formatMonthLabel(data.selected_month)
        : (PERIOD_LABELS[data.days] || "30 jours");
      const triggersScopeEl = document.getElementById("triggers-scope");
      triggersScopeEl.textContent = scopeLabel;
      triggersScopeEl.className = data.selected_month ? "scope-badge" : "scope-badge scope-period";
      const heatmapScopeEl = document.getElementById("heatmap-scope");
      if (heatmapScopeEl) {
        heatmapScopeEl.textContent = scopeLabel;
        heatmapScopeEl.className = data.selected_month ? "scope-badge" : "scope-badge scope-period";
      }
      ["weekday-scope", "matrix-scope"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) {
          el.textContent = scopeLabel;
          el.className = data.selected_month ? "scope-badge" : "scope-badge scope-period";
        }
      });

      const repeatBtn = document.getElementById("btn-repeat-last");
      if (repeatBtn) {
        repeatBtn.disabled = !data.last_entry;
      }
      syncFormUnitHint();

      updateDemoControls(data.demo_count || 0, data.personal_count || 0);
      updateProductSuggestions(data.known_products || []);

      const hasMainFilter = Boolean(
        data.selected_month || data.selected_product || data.selected_trigger || data.days !== "all"
      );
      const hasMonthlyFilter = Boolean(data.selected_month || data.selected_product || data.selected_trigger);
      const btnExportMonthly = document.getElementById("btn-export-monthly");
      if (btnExportMonthly) {
        btnExportMonthly.textContent = hasMonthlyFilter ? "CSV mensuel (filtré)" : "CSV mensuel";
        btnExportMonthly.title = hasMonthlyFilter
          ? "Exporter le résumé mensuel selon les filtres actifs"
          : "Exporter tout l'historique mensuel en CSV";
      }
      window.__hasMainExportFilter = hasMainFilter;
      window.__hasMonthlyExportFilter = hasMonthlyFilter;

      renderTimeline();
      renderBreakdown(data);
      renderHeatmap(data);
      renderWeekdayChart(data);
      renderTriggerProductMatrix(data);
      renderAnnualCalendar(data);
      renderMonthlyTable(data.monthly_series || [], ms);
      renderTable(data.entries || [], data.selected_month, data.selected_trigger);
    }

    function updateDemoControls(demoCount, personalCount) {
      const banner = document.getElementById("demo-banner");
      const bannerText = document.getElementById("demo-banner-text");
      const removeBtn = document.getElementById("btn-remove-demo-banner");
      const loadBtn = document.getElementById("btn-load-demo");
      if (!banner || !bannerText) return;

      bannerText.innerHTML = "";
      if (demoCount > 0) {
        banner.classList.add("visible");
        banner.classList.remove("is-empty");
        if (removeBtn) removeBtn.style.display = "";
        if (loadBtn) loadBtn.style.display = "none";
        const strong = document.createElement("strong");
        strong.textContent = "Mode exemple actif : ";
        const eDemo = Number((state.payload && state.payload.entries_demo_count) || demoCount);
        const detail = `${eDemo} entrée${eDemo > 1 ? "s" : ""} d'exemple affichée${eDemo > 1 ? "s" : ""}`;
        const persoLabel = personalCount > 1 ? "données personnelles sont protégées" : "donnée personnelle est protégée";
        const msg = document.createTextNode(
          `${detail} — vos ${personalCount} ${persoLabel}.`
        );
        bannerText.append(strong, msg);
      } else if (personalCount === 0) {
        banner.classList.add("visible", "is-empty");
        if (removeBtn) removeBtn.style.display = "none";
        if (loadBtn) loadBtn.style.display = "";
        const strong = document.createElement("strong");
        strong.textContent = "Base vide : ";
        const msg = document.createTextNode(
          "ajoutez votre première entrée ci-dessous ou chargez des données d'exemple pour explorer le tableau de bord."
        );
        bannerText.append(strong, msg);
      } else {
        banner.classList.remove("visible", "is-empty");
      }
    }

    function updateProductSuggestions(knownProducts) {
      const datalist = document.getElementById("product-suggestions");
      if (!datalist) return;
      const seen = new Set();
      const merged = [];
      [...DEFAULT_PRODUCT_SUGGESTIONS, ...knownProducts].forEach((raw) => {
        const val = String(raw || "").trim();
        if (!val) return;
        const key = val.toLowerCase();
        if (!seen.has(key)) {
          seen.add(key);
          merged.push(val);
        }
      });
      datalist.innerHTML = "";
      merged.forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p;
        datalist.appendChild(opt);
      });
    }

    function renderEmptySvg(svg, width, height, message) {
      const th = getChartTheme();
      svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      const txt = svgEl("text", {
        x: width / 2,
        y: height / 2,
        "text-anchor": "middle",
        fill: th.muted,
        "font-size": 14,
      });
      txt.textContent = message;
      svg.appendChild(txt);
    }

    function renderBreakdown(data) {
      const titleEl = document.getElementById("breakdown-title");
      const container = document.getElementById("trigger-list");
      const sortToggle = document.getElementById("trigger-sort-toggle");
      const hintEl = document.getElementById("breakdown-hint");
      container.innerHTML = "";

      const products = data.products || [];

      if (state.breakdownMode === "products") {
        titleEl.textContent = "Répartition par produit";
        if (sortToggle) sortToggle.style.display = "none";
        if (hintEl) hintEl.textContent = "Cliquez sur un produit pour filtrer les consommations (recliquez pour tout afficher).";
        if (!products.length) {
          const empty = document.createElement("div");
          empty.className = "empty-state";
          empty.textContent = "Aucune donnée sur cette période.";
          container.appendChild(empty);
          return;
        }
        const maxCost = Math.max(...products.map((p) => Number(p.cost || 0)));
        const maxUnits = Math.max(...products.map((p) => Number(p.units || 0)));
        const activeProdLower = (data.selected_product || "").toLowerCase();

        products.forEach((p) => {
          const width = maxUnits > 0
            ? (Number(p.units || 0) / maxUnits) * 100
            : (maxCost > 0 ? (Number(p.cost || 0) / maxCost) * 100 : 0);
          const isActive = Boolean(activeProdLower && p.product.toLowerCase() === activeProdLower);

          const row = document.createElement("div");
          row.className = "breakdown-row" + (isActive ? " is-active" : (activeProdLower ? " is-dimmed" : ""));
          row.setAttribute("role", "button");
          row.tabIndex = 0;
          row.setAttribute("aria-pressed", String(isActive));
          row.title = isActive ? "Afficher tous les produits" : `Filtrer sur ${displayProductName(p.product)}`;
          row.addEventListener("click", () => toggleProductFilter(p.product));
          row.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" || ev.key === " ") {
              ev.preventDefault();
              toggleProductFilter(p.product);
            }
          });

          const head = document.createElement("div");
          head.className = "trigger-row-head";

          const name = document.createElement("span");
          name.className = "tooltip-row";
          const dot = document.createElement("span");
          dot.className = "prod-dot";
          dot.style.background = getProductColor(p.product);
          name.append(dot, document.createTextNode(displayProductName(p.product)));

          const meta = document.createElement("span");
          meta.className = "trigger-meta";
          meta.textContent = `Qté : ${formatProductQty(p.product, p.units)} · ${eurFmt.format(p.cost)}`;

          head.append(name, meta);

          const track = document.createElement("div");
          track.className = "bar-track";
          const fill = document.createElement("div");
          fill.className = "bar-fill";
          fill.style.background = getProductColor(p.product);
          fill.style.width = `${Math.max(4, width)}%`;
          track.appendChild(fill);

          row.append(head, track);
          container.appendChild(row);
        });
        return;
      }

      titleEl.textContent = "Déclencheurs & contextes";
      if (sortToggle) sortToggle.style.display = "inline-flex";
      const triggers = [...(data.triggers || [])];
      if (!triggers.length) {
        if (hintEl) hintEl.textContent = "Ajoutez des entrées pour voir la répartition par déclencheur.";
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "Aucune donnée sur cette période.";
        container.appendChild(empty);
        return;
      }

      const sortKey = state.triggerSort || "units";
      triggers.sort((a, b) => {
        if (sortKey === "cost") {
          return (Number(b.cost || 0) - Number(a.cost || 0))
            || (Number(b.units || 0) - Number(a.units || 0))
            || (Number(b.count || 0) - Number(a.count || 0))
            || a.category.toLowerCase().localeCompare(b.category.toLowerCase());
        }
        if (sortKey === "count") {
          return (Number(b.count || 0) - Number(a.count || 0))
            || (Number(b.units || 0) - Number(a.units || 0))
            || (Number(b.cost || 0) - Number(a.cost || 0))
            || a.category.toLowerCase().localeCompare(b.category.toLowerCase());
        }
        return (Number(b.units || 0) - Number(a.units || 0))
          || (Number(b.count || 0) - Number(a.count || 0))
          || (Number(b.cost || 0) - Number(a.cost || 0))
          || a.category.toLowerCase().localeCompare(b.category.toLowerCase());
      });

      const activeTrigLower = (data.selected_trigger || "").toLowerCase();
      if (hintEl) {
        hintEl.textContent = activeTrigLower
          ? `Filtre actif : ${data.selected_trigger} · cliquez à nouveau sur ce déclencheur pour tout afficher.`
          : "Classés par " + (sortKey === "cost" ? "dépenses" : (sortKey === "count" ? "nombre d'entrées" : "quantité consommée")) + " · cliquez pour filtrer les consommations.";
      }

      const maxUnits = Math.max(...triggers.map((t) => Number(t.units || 0)));
      const maxCount = Math.max(...triggers.map((t) => Number(t.count || 0)));
      const maxCost = Math.max(...triggers.map((t) => Number(t.cost || 0)));
      const barMetric = sortKey === "cost" && maxCost > 0
        ? "cost"
        : (sortKey === "count" && maxCount > 0
            ? "count"
            : (maxUnits > 0 ? "units" : (maxCount > 0 ? "count" : "cost")));
      const maxVal = barMetric === "cost" ? maxCost : (barMetric === "count" ? maxCount : maxUnits);

      triggers.forEach((t) => {
        const val = Number(t[barMetric] || 0);
        const width = maxVal > 0 ? (val / maxVal) * 100 : 0;
        const isActive = Boolean(activeTrigLower && t.category.toLowerCase() === activeTrigLower);

        const row = document.createElement("div");
        row.className = "breakdown-row" + (isActive ? " is-active" : (activeTrigLower ? " is-dimmed" : ""));
        row.setAttribute("role", "button");
        row.tabIndex = 0;
        row.setAttribute("aria-pressed", String(isActive));
        row.title = isActive
          ? "Retirer le filtre sur ce déclencheur"
          : `Filtrer les consommations sur ${t.category}`;
        row.addEventListener("click", () => toggleTriggerFilter(t.category));
        row.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            toggleTriggerFilter(t.category);
          }
        });

        const head = document.createElement("div");
        head.className = "trigger-row-head";

        const name = document.createElement("span");
        name.textContent = t.category;

        const meta = document.createElement("span");
        meta.className = "trigger-meta";
        const pbList = t.product_breakdown || [];
        const pbText = pbList
          .map((item) => `${displayProductName(item.product)} : ${formatProductQty(item.product, item.units)}`)
          .join(" · ");
        const countLabel = `${t.count} entrée${t.count > 1 ? "s" : ""}`;
        const qtyLine = document.createElement("div");
        qtyLine.textContent = pbText || `Qté : ${numFmt.format(t.units)}`;
        const detailsLine = document.createElement("div");
        detailsLine.textContent = `${countLabel} · ${eurFmt.format(t.cost)}`;
        meta.append(qtyLine, detailsLine);

        head.append(name, meta);

        const track = document.createElement("div");
        track.className = "bar-track";
        const fill = document.createElement("div");
        fill.className = "bar-fill";
        fill.style.width = `${Math.max(4, width)}%`;
        track.appendChild(fill);

        row.append(head, track);
        container.appendChild(row);
      });
    }

    const WEEKDAYS_SHORT = ["Lun.", "Mar.", "Mer.", "Jeu.", "Ven.", "Sam.", "Dim."];
    const WEEKDAYS_FULL = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"];

    function getHeatColor(ratio) {
      if (ratio <= 0) return getChartTheme().emptyCell;
      if (ratio <= 0.25) return "rgba(96, 165, 250, 0.34)";
      if (ratio <= 0.50) return "rgba(129, 140, 248, 0.56)";
      if (ratio <= 0.75) return "rgba(245, 158, 11, 0.72)";
      return "rgba(239, 68, 68, 0.90)";
    }

    function renderHeatmap(data) {
      const grid = document.getElementById("heatmap-grid");
      const wrap = document.getElementById("heatmap-wrap");
      const tooltip = document.getElementById("heatmap-tooltip");
      const metaEl = document.getElementById("heatmap-meta");
      const summaryEl = document.getElementById("heatmap-summary-hint");
      if (!grid || !wrap || !tooltip) return;

      grid.innerHTML = "";
      tooltip.style.display = "none";

      const metric = state.heatmapMetric || "units";
      const cells = Array.isArray(data && data.weekday_hour_heatmap) ? data.weekday_hour_heatmap : [];
      const cellMap = new Map();
      let maxVal = 0;
      let peakCell = null;
      let totalEntries = 0;

      cells.forEach((c) => {
        cellMap.set(`${c.weekday}-${c.hour}`, c);
        totalEntries += Number(c.count || 0);
        const v = Number(c[metric] || 0);
        if (v > maxVal) {
          maxVal = v;
          peakCell = c;
        }
      });

      const fmtVal = (v) => {
        if (metric === "cost") return eurFmt.format(v);
        if (metric === "count") return `${v} entrée${v > 1 ? "s" : ""}`;
        return `Qté : ${numFmt.format(v)}`;
      };

      // Corner + hour headers (00..23)
      grid.appendChild(document.createElement("div"));
      for (let h = 0; h < 24; h++) {
        const hdr = document.createElement("div");
        hdr.className = "heatmap-hour-lbl";
        hdr.textContent = `${String(h).padStart(2, "0")}h`;
        grid.appendChild(hdr);
      }

      // 7 rows (Lundi..Dimanche) × 24 hours
      for (let wd = 0; wd < 7; wd++) {
        const dayLbl = document.createElement("div");
        dayLbl.className = "heatmap-day-lbl" + (wd >= 5 ? " is-weekend" : "");
        dayLbl.textContent = WEEKDAYS_SHORT[wd];
        grid.appendChild(dayLbl);

        for (let h = 0; h < 24; h++) {
          const item = cellMap.get(`${wd}-${h}`) || null;
          const v = item ? Number(item[metric] || 0) : 0;
          const ratio = maxVal > 0 && v > 0 ? v / maxVal : 0;
          const isPeak = maxVal > 0 && v === maxVal;

          const cellEl = document.createElement("div");
          cellEl.className = "heatmap-cell"
            + (v > 0 ? " has-value" : "")
            + (isPeak ? " is-peak" : "");
          cellEl.style.background = getHeatColor(ratio);

          const hRange = `${String(h).padStart(2, "0")}h–${String((h + 1) % 24).padStart(2, "0")}h`;
          cellEl.addEventListener("mouseenter", () => {
            tooltip.innerHTML = "";
            const title = document.createElement("div");
            title.className = "tooltip-title";
            title.textContent = `${WEEKDAYS_FULL[wd]} · ${hRange}`;
            tooltip.appendChild(title);

            if (item && Number(item.count || 0) > 0) {
              const pbList = item.product_breakdown || [];
              pbList.forEach((pb) => {
                const row = document.createElement("div");
                row.className = "tooltip-row";
                const dot = document.createElement("span");
                dot.className = "prod-dot";
                dot.style.background = getProductColor(pb.product);
                row.append(dot, document.createTextNode(`${displayProductName(pb.product)} : ${formatProductQty(pb.product, pb.units)}`));
                tooltip.appendChild(row);
              });
              const footer = document.createElement("div");
              footer.className = "tooltip-muted";
              footer.style.marginTop = "3px";
              const cnt = Number(item.count || 0);
              footer.textContent = `${cnt} entrée${cnt > 1 ? "s" : ""} · ${eurFmt.format(item.cost || 0)}`;
              tooltip.appendChild(footer);
            } else {
              const empty = document.createElement("div");
              empty.className = "tooltip-muted";
              empty.textContent = "Aucune consommation";
              tooltip.appendChild(empty);
            }
            tooltip.style.display = "block";
          });
          cellEl.addEventListener("mousemove", (ev) => positionTooltip(tooltip, wrap, ev));
          cellEl.addEventListener("mouseleave", () => {
            tooltip.style.display = "none";
          });

          grid.appendChild(cellEl);
        }
      }

      if (metaEl) {
        if (totalEntries === 0) {
          metaEl.textContent = "0 entrée sur la période";
        } else {
          metaEl.textContent = `${cells.length} créneau${cells.length > 1 ? "x" : ""} actif${cells.length > 1 ? "s" : ""}`;
        }
      }
      if (summaryEl) {
        if (peakCell && maxVal > 0) {
          const ph = `${String(peakCell.hour).padStart(2, "0")}h–${String((peakCell.hour + 1) % 24).padStart(2, "0")}h`;
          summaryEl.textContent = `Créneau le plus chargé : ${WEEKDAYS_FULL[peakCell.weekday]} ${ph} (${fmtVal(maxVal)}).`;
        } else {
          summaryEl.textContent = "Aucune consommation enregistrée sur cette période.";
        }
      }
    }

    function renderWeekdayChart(data) {
      const svg = document.getElementById("weekday-svg");
      const wrap = document.getElementById("weekday-wrap");
      const tooltip = document.getElementById("weekday-tooltip");
      const hintEl = document.getElementById("weekday-summary-hint");
      if (!svg || !wrap || !tooltip) return;

      svg.innerHTML = "";
      tooltip.style.display = "none";

      const series = Array.isArray(data && data.weekday_series) ? data.weekday_series : [];
      const mode = state.weekdayMode || "total";
      const metric = state.weekdayMetric || "units";
      const field = mode === "avg"
        ? (metric === "cost" ? "avg_cost" : (metric === "count" ? "avg_count" : "avg_units"))
        : metric;

      const W = 540;
      const H = 215;
      svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

      const values = series.map((d) => Number(d[field] || 0));
      const rawMax = values.length ? Math.max(...values) : 0;
      if (rawMax <= 0) {
        if (hintEl) hintEl.textContent = "Aucune donnée sur cette période.";
        renderEmptySvg(svg, W, H, "Aucune consommation sur cette période.");
        return;
      }

      const maxVal = rawMax * 1.24;
      const padL = metric === "cost" ? 48 : 36;
      const padR = 14;
      const padT = 24;
      const padB = 34;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const slotW = plotW / 7;
      const barW = Math.min(44, slotW * 0.62);

      let peakIdx = 0;
      values.forEach((v, i) => {
        if (v > values[peakIdx]) peakIdx = i;
      });

      const fmtWdVal = (v) => {
        if (metric === "cost") return eurFmt.format(v);
        return numFmt.format(v);
      };

      const th = getChartTheme();
      for (let i = 0; i <= 3; i++) {
        const y = padT + (plotH * i) / 3;
        const val = maxVal - (maxVal * i) / 3;
        svg.appendChild(svgEl("line", {
          x1: padL, y1: y, x2: W - padR, y2: y,
          stroke: i === 3 ? th.axis : th.grid, "stroke-width": 1,
        }));
        const lbl = svgEl("text", {
          x: padL - 7, y: y + 4, "text-anchor": "end", fill: th.muted, "font-size": 10,
        });
        lbl.textContent = metric === "cost" ? `${Math.round(val)}€` : numFmt.format(Math.round(val * 10) / 10);
        svg.appendChild(lbl);
      }

      series.forEach((d, idx) => {
        const v = Number(d[field] || 0);
        const barH = (v / maxVal) * plotH;
        const cx = padL + idx * slotW + slotW / 2;
        const isWknd = idx >= 5;
        const isPeak = idx === peakIdx && v > 0;
        const fill = isPeak ? (isLightTheme() ? "#dc2626" : "#ef4444") : (isWknd ? th.ma7 : th.baseUnits);

        const rect = svgEl("rect", {
          x: cx - barW / 2,
          y: v > 0 ? padT + plotH - barH : padT + plotH - 1.5,
          width: barW,
          height: v > 0 ? Math.max(2, barH) : 1.5,
          rx: 5,
          fill: v > 0 ? fill : th.emptyBar,
          opacity: v > 0 ? 0.92 : 0.65,
        });
        svg.appendChild(rect);

        if (v > 0) {
          const valLbl = svgEl("text", {
            x: cx, y: Math.max(12, padT + plotH - barH - 5),
            "text-anchor": "middle",
            fill: isPeak ? th.peakText : th.textSoft,
            "font-size": 10,
            "font-weight": isPeak ? "700" : "600",
          });
          valLbl.textContent = metric === "cost" ? `${Math.round(v)}€` : numFmt.format(Math.round(v * 100) / 100);
          svg.appendChild(valLbl);
        }

        const dayLbl = svgEl("text", {
          x: cx, y: H - 12,
          "text-anchor": "middle",
          fill: isWknd ? th.weekendLabel : th.muted,
          "font-size": 11,
          "font-weight": isPeak ? "700" : "500",
        });
        dayLbl.textContent = WEEKDAYS_SHORT[idx];
        svg.appendChild(dayLbl);

        const hit = svgEl("rect", {
          x: padL + idx * slotW, y: padT, width: slotW, height: plotH + padB,
          fill: "transparent",
        });
        hit.addEventListener("mouseenter", () => {
          rect.setAttribute("opacity", "1");
          tooltip.innerHTML = "";
          const t = document.createElement("div");
          t.className = "tooltip-title";
          t.textContent = WEEKDAYS_FULL[idx] + (isWknd ? " (week-end)" : "");
          tooltip.appendChild(t);
          const l1 = document.createElement("div");
          l1.textContent = `Total : ${numFmt.format(d.units)} · ${d.count} entrée${d.count > 1 ? "s" : ""} · ${eurFmt.format(d.cost)}`;
          const l2 = document.createElement("div");
          l2.className = "tooltip-muted";
          l2.textContent = `Moy. sur ${d.days_in_period} ${WEEKDAYS_FULL[idx].toLowerCase()}(s) : ${numFmt.format(d.avg_units)} · ${eurFmt.format(d.avg_cost)}`;
          tooltip.append(l1, l2);
          tooltip.style.display = "block";
        });
        hit.addEventListener("mousemove", (ev) => positionTooltip(tooltip, wrap, ev));
        hit.addEventListener("mouseleave", () => {
          rect.setAttribute("opacity", v > 0 ? "0.92" : "0.65");
          tooltip.style.display = "none";
        });
        svg.appendChild(hit);
      });

      if (hintEl) {
        const modeTxt = mode === "avg" ? "en moyenne par jour" : "au total";
        hintEl.textContent = `Jour le plus chargé ${modeTxt} : ${WEEKDAYS_FULL[peakIdx]} (${fmtWdVal(values[peakIdx])}).`;
      }
    }

    function renderTriggerProductMatrix(data) {
      const wrap = document.getElementById("matrix-wrap");
      const hintEl = document.getElementById("matrix-hint");
      if (!wrap) return;
      wrap.innerHTML = "";

      const matrix = data && data.trigger_product_matrix ? data.trigger_product_matrix : {};
      const trigs = matrix.triggers || [];
      const prods = matrix.products || [];
      const cells = matrix.cells || [];
      const metric = state.matrixMetric || "units";

      if (!trigs.length || !prods.length) {
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "Aucune donnée sur cette période.";
        wrap.appendChild(empty);
        return;
      }

      const cellMap = new Map();
      let maxVal = 0;
      cells.forEach((c) => {
        cellMap.set(`${c.trigger}||${c.product}`, c);
        const v = Number(c[metric] || 0);
        if (v > maxVal) maxVal = v;
      });

      const activeTrig = (data.selected_trigger || "").toLowerCase();
      const activeProd = (data.selected_product || "").toLowerCase();
      const hasAnyFilter = Boolean(activeTrig || activeProd);

      const tbl = document.createElement("table");
      tbl.className = "corr-matrix";
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      hr.appendChild(document.createElement("th"));
      prods.forEach((p) => {
        const th = document.createElement("th");
        const dot = document.createElement("span");
        dot.className = "prod-dot";
        dot.style.background = getProductColor(p);
        dot.style.marginRight = "4px";
        dot.style.verticalAlign = "middle";
        th.append(dot, document.createTextNode(displayProductName(p)));
        hr.appendChild(th);
      });
      thead.appendChild(hr);
      tbl.appendChild(thead);

      const tbody = document.createElement("tbody");
      trigs.forEach((tg) => {
        const tr = document.createElement("tr");
        const th = document.createElement("th");
        th.className = "row-head";
        th.textContent = tg;
        tr.appendChild(th);

        prods.forEach((pr) => {
          const item = cellMap.get(`${tg}||${pr}`) || null;
          const v = item ? Number(item[metric] || 0) : 0;
          const ratio = maxVal > 0 && v > 0 ? v / maxVal : 0;
          const td = document.createElement("td");
          td.className = "matrix-cell" + (v > 0 ? " has-val" : "");
          const isMatch = (!activeTrig || activeTrig === tg.toLowerCase()) && (!activeProd || activeProd === pr.toLowerCase());
          const isExact = Boolean(activeTrig === tg.toLowerCase() && activeProd === pr.toLowerCase());
          if (isExact) td.classList.add("is-selected");
          else if (hasAnyFilter && !isMatch) td.classList.add("is-dimmed");

          if (v > 0) {
            td.style.background = getHeatColor(ratio);
            td.textContent = metric === "cost"
              ? `${Math.round(v)}€`
              : numFmt.format(v);
            td.title = `${tg} × ${pr} : Qté ${numFmt.format(item.units)} · ${item.count} entrée${item.count > 1 ? "s" : ""} · ${eurFmt.format(item.cost)}`;
          } else {
            td.textContent = "·";
            td.title = `${tg} × ${pr} : aucune entrée`;
          }
          td.addEventListener("click", async () => {
            if (isExact) {
              state.selectedTrigger = "";
              state.selectedProduct = "";
            } else {
              state.selectedTrigger = tg;
              state.selectedProduct = pr;
            }
            await loadData();
          });
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      wrap.appendChild(tbl);

      if (hintEl) {
        hintEl.textContent = hasAnyFilter
          ? "Filtre croisé actif · recliquez sur la cellule pour réinitialiser."
          : "Cliquez sur une cellule pour filtrer le couple déclencheur / produit.";
      }
    }

    function renderAnnualCalendar(data) {
      const svg = document.getElementById("calendar-svg");
      const wrap = document.getElementById("calendar-wrap");
      const tooltip = document.getElementById("calendar-tooltip");
      const metaEl = document.getElementById("calendar-meta");
      const summaryEl = document.getElementById("calendar-summary-hint");
      if (!svg || !wrap || !tooltip) return;

      svg.innerHTML = "";
      tooltip.style.display = "none";

      const series = Array.isArray(data && data.annual_calendar) ? data.annual_calendar : [];
      if (!series.length) return;
      const metric = state.calendarMetric || "units";
      const cravByDate = (data && data.craving_stats && data.craving_stats.by_date) ? data.craving_stats.by_date : {};

      const values = series.map((d) => Number(d[metric] || 0));
      const maxVal = Math.max(0, ...values);
      const soberDays = series.filter((d) => Number(d.count || 0) === 0).length;

      const cellSize = 14;
      const gap = 3;
      const step = cellSize + gap;
      const padL = 34;
      const padT = 22;

      const firstDt = parseIsoDateLocal(series[0].date);
      const startOffset = (firstDt.getDay() + 6) % 7; // 0=Mon..6=Sun
      const totalCols = Math.ceil((startOffset + series.length) / 7);
      const W = padL + totalCols * step + 8;
      const H = padT + 7 * step + 8;
      svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

      const th = getChartTheme();
      // Weekday labels
      [0, 2, 4, 6].forEach((wd) => {
        const lbl = svgEl("text", {
          x: padL - 6, y: padT + wd * step + cellSize - 2,
          "text-anchor": "end", fill: th.muted, "font-size": 10,
        });
        lbl.textContent = WEEKDAYS_SHORT[wd];
        svg.appendChild(lbl);
      });

      let lastMonth = "";
      series.forEach((d, idx) => {
        const absIdx = startOffset + idx;
        const col = Math.floor(absIdx / 7);
        const row = absIdx % 7;
        const x = padL + col * step;
        const y = padT + row * step;

        const mKey = d.date.slice(0, 7);
        if (mKey !== lastMonth && (idx === 0 || d.date.slice(8, 10) <= "07")) {
          lastMonth = mKey;
          const mLbl = svgEl("text", {
            x, y: 14, fill: th.muted, "font-size": 10,
          });
          mLbl.textContent = MONTHS_SHORT[Number(mKey.slice(5, 7)) - 1] || mKey;
          svg.appendChild(mLbl);
        }

        const count = Number(d.count || 0);
        const v = Number(d[metric] || 0);
        const ratio = maxVal > 0 && v > 0 ? v / maxVal : 0;
        const cravCnt = Number(cravByDate[d.date] || 0);

        let fill = th.soberCell;
        let stroke = th.soberStroke;
        if (count > 0) {
          fill = getHeatColor(ratio);
          stroke = th.cellStroke;
        }

        const rect = svgEl("rect", {
          x, y, width: cellSize, height: cellSize, rx: 3,
          fill, stroke, "stroke-width": 1,
        });
        svg.appendChild(rect);

        rect.addEventListener("mouseenter", () => {
          rect.setAttribute("stroke", th.hoverStroke);
          tooltip.innerHTML = "";
          const t = document.createElement("div");
          t.className = "tooltip-title";
          t.textContent = formatDayFull(d.date);
          tooltip.appendChild(t);
          if (count > 0) {
            (d.product_breakdown || []).forEach((pb) => {
              const r = document.createElement("div");
              r.className = "tooltip-row";
              const dot = document.createElement("span");
              dot.className = "prod-dot";
              dot.style.background = getProductColor(pb.product);
              r.append(dot, document.createTextNode(`${displayProductName(pb.product)} : ${formatProductQty(pb.product, pb.units)}`));
              tooltip.appendChild(r);
            });
            const f = document.createElement("div");
            f.className = "tooltip-muted";
            f.textContent = `${count} entrée${count > 1 ? "s" : ""} · ${eurFmt.format(d.cost || 0)}`;
            tooltip.appendChild(f);
          } else {
            const ok = document.createElement("div");
            ok.style.color = "#d4d4d8";
            ok.textContent = "Jour sans consommation";
            tooltip.appendChild(ok);
          }
          tooltip.style.display = "block";
        });
        rect.addEventListener("mousemove", (ev) => positionTooltip(tooltip, wrap, ev));
        rect.addEventListener("mouseleave", () => {
          rect.setAttribute("stroke", stroke);
          tooltip.style.display = "none";
        });
      });

      if (metaEl) {
        metaEl.textContent = `${soberDays} / ${series.length} j sans conso (${Math.round((soberDays / series.length) * 100)} %)`;
      }
      if (summaryEl) {
        summaryEl.textContent = "Survolez un jour pour voir le détail (gris foncé = sans consommation).";
      }
    }

    function renderMonthlyTable(monthlySeries, monthlyStats) {
      const tbody = document.getElementById("monthly-tbody");
      const tfoot = document.getElementById("monthly-tfoot");
      const meta = document.getElementById("monthly-meta");

      meta.textContent = `${monthlySeries.length} mois`;
      tbody.innerHTML = "";
      tfoot.innerHTML = "";

      if (!monthlySeries.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 5;
        td.className = "empty-state";
        td.textContent = "Aucune donnée mensuelle enregistrée.";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }

      const rows = [...monthlySeries];
      if (state.monthlySort === "units") {
        rows.sort((a, b) => (b.units - a.units) || (b.count - a.count) || (b.cost - a.cost) || b.month.localeCompare(a.month));
      } else if (state.monthlySort === "cost") {
        rows.sort((a, b) => (b.cost - a.cost) || (b.units - a.units) || (b.count - a.count) || b.month.localeCompare(a.month));
      } else {
        rows.sort((a, b) => b.month.localeCompare(a.month));
      }

      const singleProd = isSingleProductView(state.payload);
      const peakKey = monthlyStats.peak_units_month ? monthlyStats.peak_units_month.month : null;

      rows.forEach((m) => {
        const isPeak = m.month === peakKey;
        const isSelected = state.selectedMonth === m.month;

        const tr = document.createElement("tr");
        tr.className = "month-row";
        if (isPeak) tr.classList.add("is-peak");
        if (isSelected) tr.classList.add("is-selected");
        tr.title = `Cliquer pour ${isSelected ? "retirer le filtre" : "filtrer la période sur"} ${formatMonthLabel(m.month)}`;
        tr.addEventListener("click", () => toggleMonthFilter(m.month));

        // 1. Mois
        const tdMonth = document.createElement("td");
        tdMonth.style.fontWeight = isPeak || isSelected ? "650" : "500";
        tdMonth.style.whiteSpace = "nowrap";
        const mName = document.createTextNode(formatMonthLabel(m.month));
        tdMonth.appendChild(mName);
        if (isPeak) {
          const picBadge = document.createElement("span");
          picBadge.className = "badge-peak";
          picBadge.textContent = "Pic";
          tdMonth.appendChild(picBadge);
        }

        // 2. Quantité par produit
        const tdProducts = document.createElement("td");
        const chipsWrap = document.createElement("div");
        chipsWrap.className = "prod-chip-list";
        const breakdown = m.product_breakdown || [];
        if (!breakdown.length) {
          tdProducts.style.color = "var(--muted)";
          tdProducts.textContent = "—";
        } else {
          breakdown.forEach((pb) => {
            const isActive = Boolean(
              state.selectedProduct && state.selectedProduct.toLowerCase() === pb.product.toLowerCase()
            );
            chipsWrap.appendChild(createProductChip(pb.product, pb.units, { interactive: true, active: isActive }));
          });
          tdProducts.appendChild(chipsWrap);
        }

        // 3. Dépenses (coûts moyens en infobulle uniquement pour garder la cellule épurée)
        const tdCost = document.createElement("td");
        tdCost.className = "num";
        tdCost.textContent = eurFmt.format(m.cost);
        if ((m.count || 0) > 0) {
          const avgEntry = Number(m.avg_cost_per_entry || 0);
          const avgUnit = Number(m.avg_cost_per_unit || 0);
          tdCost.title = (m.units || 0) > 0
            ? `Moy. : ${eurFmt.format(avgEntry)} / entrée · ${eurFmt.format(avgUnit)} / unité`
            : `Moy. : ${eurFmt.format(avgEntry)} / entrée`;
        }

        // 4. Déclencheur dominant
        const tdTrig = document.createElement("td");
        if (m.top_trigger) {
          const b = document.createElement("span");
          b.className = "badge";
          b.textContent = m.top_trigger;
          tdTrig.appendChild(b);
        } else {
          tdTrig.textContent = "—";
        }

        // 5. Évolution (quantité si produit unique, sinon dépenses)
        const tdDelta = document.createElement("td");
        tdDelta.className = "num";
        const deltaVal = singleProd ? m.delta_units_pct : m.delta_cost_pct;
        if (deltaVal === null || deltaVal === undefined) {
          tdDelta.style.color = "var(--muted)";
          tdDelta.textContent = "—";
          tdDelta.title = m.prev_month
            ? `Aucune base comparable sur ${formatMonthLabel(m.prev_month)}`
            : "Premier mois enregistré";
        } else {
          const pill = document.createElement("span");
          const d = Number(deltaVal);
          if (d > 0) {
            pill.className = "delta-pill delta-up";
            pill.textContent = `+${numFmt.format(d)} %`;
          } else if (d < 0) {
            pill.className = "delta-pill delta-down";
            pill.textContent = `${numFmt.format(d)} %`;
          } else {
            pill.className = "delta-pill delta-flat";
            pill.textContent = "0 %";
          }
          if (m.prev_month) {
            pill.title = singleProd
              ? `Quantité comparée à ${formatMonthLabel(m.prev_month)}`
              : `Dépenses comparées à ${formatMonthLabel(m.prev_month)}`;
          }
          tdDelta.appendChild(pill);
        }

        tr.append(tdMonth, tdProducts, tdCost, tdTrig, tdDelta);
        tbody.appendChild(tr);
      });

      const productTotals = monthlyStats.product_totals || [];

      // Pied de tableau : Total historique
      const trTotal = document.createElement("tr");
      const tdTotLbl = document.createElement("td");
      tdTotLbl.textContent = "Total historique";
      const tdTotProds = document.createElement("td");
      if (productTotals.length) {
        const w = document.createElement("div");
        w.className = "prod-chip-list";
        productTotals.forEach((pt) => {
          const isActive = Boolean(
            state.selectedProduct && state.selectedProduct.toLowerCase() === pt.product.toLowerCase()
          );
          w.appendChild(createProductChip(pt.product, pt.total_units, { interactive: true, active: isActive }));
        });
        tdTotProds.appendChild(w);
      } else {
        tdTotProds.textContent = "—";
      }
      const tdTotCost = document.createElement("td");
      tdTotCost.className = "num";
      tdTotCost.textContent = eurFmt.format(monthlyStats.total_cost || 0);
      const tdTotTrig = document.createElement("td");
      tdTotTrig.textContent = "—";
      const tdTotDelta = document.createElement("td");
      tdTotDelta.className = "num";
      tdTotDelta.textContent = "—";
      trTotal.append(tdTotLbl, tdTotProds, tdTotCost, tdTotTrig, tdTotDelta);
      tfoot.appendChild(trTotal);

      // Pied de tableau : Moyenne mensuelle
      const trAvg = document.createElement("tr");
      trAvg.className = "avg-row";
      const tdAvgLbl = document.createElement("td");
      tdAvgLbl.textContent = "Moyenne mensuelle";
      const tdAvgProds = document.createElement("td");
      if (productTotals.length) {
        const w = document.createElement("div");
        w.className = "prod-chip-list";
        productTotals.forEach((pt) => {
          const isActive = Boolean(
            state.selectedProduct && state.selectedProduct.toLowerCase() === pt.product.toLowerCase()
          );
          w.appendChild(createProductChip(pt.product, pt.avg_units, { interactive: true, active: isActive }));
        });
        tdAvgProds.appendChild(w);
      } else {
        tdAvgProds.textContent = "—";
      }
      const tdAvgCost = document.createElement("td");
      tdAvgCost.className = "num";
      tdAvgCost.textContent = eurFmt.format(monthlyStats.avg_cost || 0);
      const tdAvgTrig = document.createElement("td");
      tdAvgTrig.textContent = "—";
      const tdAvgDelta = document.createElement("td");
      tdAvgDelta.className = "num";
      tdAvgDelta.textContent = "—";
      trAvg.append(tdAvgLbl, tdAvgProds, tdAvgCost, tdAvgTrig, tdAvgDelta);
      tfoot.appendChild(trAvg);
    }

    function renderTimeline() {
      const data = state.payload;
      if (!data) return;

      const svg = document.getElementById("timeline-svg");
      const wrap = document.getElementById("timeline-wrap");
      const tooltip = document.getElementById("timeline-tooltip");
      const scopeEl = document.getElementById("timeline-scope");
      const metaEl = document.getElementById("timeline-meta");
      const captionEl = document.getElementById("timeline-caption");
      const summaryHintEl = document.getElementById("timeline-summary-hint");
      svg.innerHTML = "";
      tooltip.style.display = "none";

      const metric = state.timelineMetric;
      const gran = state.timelineGranularity;
      const isTop = gran === "top";
      const isMonth = gran === "month" || isTop;
      const isMonthFiltered = Boolean(data.selected_month && Array.isArray(data.selected_month_daily_series));
      const allMonthly = data.monthly_series || [];
      const sortedMonthly = isTop
        ? [...allMonthly].sort((a, b) => {
            const diff = Number(b[metric]) - Number(a[metric]);
            if (diff !== 0) return diff;
            if (b.units !== a.units) return b.units - a.units;
            if (b.count !== a.count) return b.count - a.count;
            return b.month.localeCompare(a.month);
          })
        : allMonthly;
      const series = isTop
        ? sortedMonthly.slice(0, 12)
        : (isMonth
            ? allMonthly
            : (isMonthFiltered ? data.selected_month_daily_series : (data.daily_series || [])));

      scopeEl.textContent = isMonth
        ? "Historique complet"
        : (isMonthFiltered ? formatMonthLabel(data.selected_month) : (PERIOD_LABELS[data.days] || "30 jours"));
      scopeEl.className = (isMonth || isMonthFiltered) ? "scope-badge" : "scope-badge scope-period";

      const totalItems = series.length;
      const activeDays = isMonth ? 0 : series.filter((d) => Number(d.count || 0) > 0).length;
      if (isTop) {
        metaEl.textContent = allMonthly.length > 12 ? `Top 12 / ${allMonthly.length} mois` : `${totalItems} mois`;
      } else if (isMonth) {
        metaEl.textContent = `${totalItems} mois`;
      } else {
        metaEl.textContent = `${activeDays} / ${totalItems} jour${activeDays > 1 ? "s" : ""} actif${activeDays > 1 ? "s" : ""}`;
      }

      const W = 1120;
      const H = 275;
      svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

      if (!totalItems) {
        renderLegend("timeline-legend", []);
        captionEl.textContent = "";
        summaryHintEl.textContent = "";
        renderEmptySvg(svg, W, H, "Aucune donnée sur cette période.");
        return;
      }

      const isStackedUnits = metric === "units";
      const orderedProducts = isStackedUnits ? collectOrderedProducts(series) : [];
      const singleProd = isSingleProductView(data) || (isStackedUnits && orderedProducts.length <= 1);
      renderLegend("timeline-legend", isStackedUnits ? orderedProducts : []);
      const showAxisValues = metric === "cost" || singleProd;

      const padL = metric === "cost" ? 58 : 46;
      const padR = 20;
      const padT = isTop ? 36 : 28;
      const padB = isTop ? 46 : 40;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;

      const values = series.map((d) => Number(d[metric] || 0));
      const ms = data.monthly_stats || {};
      const avgVal = isMonth
        ? (Number(metric === "cost" ? ms.avg_cost : ms.avg_units) || 0)
        : (totalItems > 0 ? values.reduce((acc, v) => acc + v, 0) / totalItems : 0);
      const maToggle = document.getElementById("timeline-ma");
      if (maToggle) {
        maToggle.style.display = isMonth ? "none" : "inline-flex";
      }
      const maWin = (!isMonth && (state.timelineMa === 7 || state.timelineMa === 30)) ? state.timelineMa : 0;
      const maField = maWin === 7
        ? (metric === "cost" ? "ma7_cost" : "ma7_units")
        : (maWin === 30 ? (metric === "cost" ? "ma30_cost" : "ma30_units") : null);
      const maValues = maField ? series.map((d) => Number(d[maField] || 0)) : [];
      const rawMax = Math.max(showAxisValues && isTop ? avgVal : 0, ...values, ...maValues);
      const maxVal = rawMax <= 0 ? 1 : rawMax * 1.18;

      let peakItem = null;
      let peakVal = 0;
      series.forEach((d) => {
        const v = Number(d[metric] || 0);
        if (v > peakVal) {
          peakVal = v;
          peakItem = d;
        }
      });
      const peakKey = peakItem ? (isMonth ? peakItem.month : peakItem.date) : null;

      const slotW = plotW / totalItems;
      const minBarW = isMonth ? 16 : (totalItems > 365 ? 1 : 2.5);
      const barW = Math.max(minBarW, Math.min(isMonth ? 56 : 44, slotW * (isMonth ? 0.56 : 0.72)));

      const th = getChartTheme();
      // Trame discrète pour les week-ends (samedi / dimanche) en vue journalière
      if (!isMonth && totalItems <= 62) {
        series.forEach((d, idx) => {
          const dt = parseIsoDateLocal(d.date);
          const dayOfWeek = dt.getDay();
          if (dayOfWeek === 0 || dayOfWeek === 6) {
            svg.appendChild(
              svgEl("rect", {
                x: padL + idx * slotW,
                y: padT,
                width: slotW,
                height: plotH,
                fill: th.weekendBand,
                "pointer-events": "none",
              })
            );
          }
        });
      }

      // Grille horizontale
      const gridSteps = 4;
      for (let i = 0; i <= gridSteps; i++) {
        const y = padT + (plotH * i) / gridSteps;
        const val = maxVal - (maxVal * i) / gridSteps;
        svg.appendChild(
          svgEl("line", {
            x1: padL,
            y1: y,
            x2: W - padR,
            y2: y,
            stroke: i === gridSteps ? th.axis : th.grid,
            "stroke-width": 1,
          })
        );
        if (showAxisValues || i === gridSteps) {
          const label = svgEl("text", {
            x: padL - 9,
            y: y + 4,
            "text-anchor": "end",
            fill: th.muted,
            "font-size": 11,
          });
          label.textContent = metric === "cost" ? `${Math.round(val)}€` : numFmt.format(Math.round(val * 10) / 10);
          svg.appendChild(label);
        }
      }

      const baseColor = metric === "cost" ? th.baseCost : th.baseUnits;
      const includeWeekday = !isMonth && totalItems <= 7;
      const labelStep = isMonth
        ? Math.max(1, Math.ceil(totalItems / 14))
        : (totalItems <= 15 ? 1 : Math.ceil(totalItems / 14));
      let lastLabelIdx = -999;

      series.forEach((d, idx) => {
        const v = Number(d[metric] || 0);
        const barH = maxVal > 0 ? (v / maxVal) * plotH : 0;
        const cx = padL + idx * slotW + slotW / 2;
        const x = cx - barW / 2;
        const yTop = padT + plotH - barH;
        const itemKey = isMonth ? d.month : d.date;
        const isSelected = isMonth && state.selectedMonth === d.month;
        const isPeak = v > 0 && itemKey === peakKey && showAxisValues;

        const barNodes = [];
        if (isStackedUnits && v > 0 && (d.product_breakdown || []).length > 0) {
          let cursorY = padT + plotH;
          const byOrder = [...(d.product_breakdown || [])].sort((a, b) => {
            const ia = orderedProducts.indexOf(a.product);
            const ib = orderedProducts.indexOf(b.product);
            return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
          });
          byOrder.forEach((pb) => {
            const pv = Number(pb.units || 0);
            if (pv <= 0) return;
            const rawSegH = Math.max(2, (pv / maxVal) * plotH);
            const nextY = Math.max(padT, cursorY - rawSegH);
            const segH = Math.max(0, cursorY - nextY);
            if (segH <= 0) return;
            cursorY = nextY;
            const seg = svgEl("rect", {
              x,
              y: cursorY,
              width: barW,
              height: segH,
              rx: Math.min(2.5, barW / 2),
              fill: getProductColor(pb.product),
              opacity: 0.9,
            });
            svg.appendChild(seg);
            barNodes.push({ el: seg, baseOpacity: 0.9 });
          });
          if (isSelected) {
            svg.appendChild(
              svgEl("rect", {
                x: x - 1,
                y: cursorY - 1,
                width: barW + 2,
                height: Math.max(4, padT + plotH - cursorY + 2),
                rx: 4,
                fill: "none",
                stroke: th.selectedRing,
                "stroke-width": 2,
              })
            );
          }
        } else {
          const rect = svgEl("rect", {
            x,
            y: v > 0 ? yTop : padT + plotH - 1.5,
            width: barW,
            height: v > 0 ? Math.max(2, barH) : 1.5,
            rx: Math.min(5, barW / 2),
            fill: v > 0 ? (isPeak ? (isLightTheme() ? "#dc2626" : "#ef4444") : baseColor) : th.emptyBar,
            opacity: v > 0 ? 0.92 : 0.65,
            stroke: isSelected ? th.selectedRing : "none",
            "stroke-width": isSelected ? 2 : 0,
          });
          svg.appendChild(rect);
          barNodes.push({ el: rect, baseOpacity: v > 0 ? 0.92 : 0.65 });
        }

        const showValueLabel = showAxisValues && v > 0 && (isMonth ? totalItems <= 18 : totalItems <= 31);
        if (showValueLabel) {
          const valLbl = svgEl("text", {
            x: cx,
            y: Math.max(14, yTop - 6),
            "text-anchor": "middle",
            fill: isPeak ? th.peakText : th.textSoft,
            "font-size": isMonth ? 11 : (totalItems > 20 ? 9.5 : 10.5),
            "font-weight": isPeak ? "700" : "600",
          });
          valLbl.textContent = formatMetricValue(v, metric, true);
          svg.appendChild(valLbl);
        }

        if (isTop && isPeak && showAxisValues) {
          const badgeY = Math.max(4, yTop - 34);
          const pill = svgEl("rect", {
            x: cx - 14,
            y: badgeY,
            width: 28,
            height: 15,
            rx: 7.5,
            fill: "rgba(240, 109, 91, 0.24)",
            stroke: "rgba(240, 109, 91, 0.65)",
            "stroke-width": 1,
          });
          const pillTxt = svgEl("text", {
            x: cx,
            y: badgeY + 11,
            "text-anchor": "middle",
            fill: th.peakText,
            "font-size": 9.5,
            "font-weight": "700",
          });
          pillTxt.textContent = "#1";
          svg.append(pill, pillTxt);
        }

        const shouldLabel = isMonth
          ? (isTop || idx % labelStep === 0 || idx === totalItems - 1)
          : (idx % labelStep === 0 || (
            idx === totalItems - 1 && (idx - lastLabelIdx) >= Math.max(1, Math.ceil(labelStep * 0.6))
          ));
        if (shouldLabel) {
          lastLabelIdx = idx;
          const t = svgEl("text", {
            x: cx,
            y: isTop ? H - 22 : H - 13,
            "text-anchor": "middle",
            fill: isSelected ? th.text : (isPeak ? th.peakSub : th.muted),
            "font-size": includeWeekday ? 10.5 : 11,
            "font-weight": (isSelected || isPeak) ? "650" : "400",
          });
          t.textContent = isMonth ? formatMonthShort(d.month) : formatDayAxis(d.date, includeWeekday);
          svg.appendChild(t);
          if (isTop) {
            const rankLbl = svgEl("text", {
              x: cx,
              y: H - 8,
              "text-anchor": "middle",
              fill: th.rankFill,
              "font-size": 9.5,
            });
            rankLbl.textContent = `#${idx + 1}`;
            svg.appendChild(rankLbl);
          }
        }

        const hit = svgEl("rect", {
          x: padL + idx * slotW,
          y: padT,
          width: slotW,
          height: plotH + padB,
          fill: "transparent",
          style: isMonth ? "cursor: pointer" : "cursor: default",
        });

        hit.addEventListener("mouseenter", () => {
          if (v > 0) barNodes.forEach((n) => n.el.setAttribute("opacity", "1"));
          tooltip.innerHTML = "";
          const title = document.createElement("div");
          title.className = "tooltip-title";
          title.textContent = isTop
            ? `#${idx + 1} · ${formatMonthLabel(d.month)}`
            : (isMonth ? formatMonthLabel(d.month) : formatDayFull(d.date));
          tooltip.appendChild(title);

          const pbList = d.product_breakdown || [];
          if (pbList.length) {
            pbList.forEach((pb) => {
              const row = document.createElement("div");
              row.className = "tooltip-row";
              const dot = document.createElement("span");
              dot.className = "prod-dot";
              dot.style.background = getProductColor(pb.product);
              row.append(dot, document.createTextNode(`${displayProductName(pb.product)} : ${formatProductQty(pb.product, pb.units)}`));
              tooltip.appendChild(row);
            });
          } else {
            const none = document.createElement("div");
            none.className = "tooltip-muted";
            none.textContent = isMonth ? "Aucune quantité" : "Aucune consommation";
            tooltip.appendChild(none);
          }

          const footer = document.createElement("div");
          footer.className = "tooltip-muted";
          footer.style.marginTop = "3px";
          const countVal = Number(d.count || 0);
          let fTxt = countVal > 0
            ? `Dépenses : ${eurFmt.format(d.cost)} · ${countVal} entrée${countVal > 1 ? "s" : ""}`
            : `Dépenses : ${eurFmt.format(d.cost)}`;
          if (maField && d[maField] !== undefined) {
            fTxt += ` · Moy. ${maWin}j : ${formatMetricValue(d[maField], metric, true)}`;
          }
          footer.textContent = fTxt;
          tooltip.appendChild(footer);

          tooltip.style.display = "block";
        });

        hit.addEventListener("mousemove", (ev) => positionTooltip(tooltip, wrap, ev));
        hit.addEventListener("mouseleave", () => {
          barNodes.forEach((n) => n.el.setAttribute("opacity", String(n.baseOpacity)));
          tooltip.style.display = "none";
        });
        if (isMonth) {
          hit.addEventListener("click", () => toggleMonthFilter(d.month));
        }

        svg.appendChild(hit);
      });

      if (rawMax === 0) {
        const note = svgEl("text", {
          x: padL + plotW / 2,
          y: padT + plotH / 2,
          "text-anchor": "middle",
          fill: th.muted,
          "font-size": 13,
          "pointer-events": "none",
        });
        note.textContent = "Aucune consommation enregistrée sur cette fenêtre.";
        svg.appendChild(note);
      }

      if (showAxisValues && avgVal > 0) {
        const avgY = padT + plotH - (avgVal / maxVal) * plotH;
        svg.appendChild(
          svgEl("line", {
            x1: padL,
            y1: avgY,
            x2: W - padR,
            y2: avgY,
            stroke: th.baseUnits,
            "stroke-width": 1.5,
            "stroke-dasharray": "5 4",
            opacity: 0.9,
            "pointer-events": "none",
          })
        );
        const unitSuffix = isMonth ? "/mois" : "/j";
        const avgTxt = `Moy. ${formatMetricValue(avgVal, metric, true)}${unitSuffix}`;
        const tagW = Math.max(76, avgTxt.length * 6.4 + 12);
        const tagX = W - padR - tagW;
        const tagY = Math.max(padT, avgY - 19);
        svg.appendChild(
          svgEl("rect", {
            x: tagX,
            y: tagY,
            width: tagW,
            height: 16,
            rx: 5,
            fill: th.badgeBg,
            stroke: th.avgStroke,
            "stroke-width": 1,
            "pointer-events": "none",
          })
        );
        const avgLabel = svgEl("text", {
          x: tagX + tagW / 2,
          y: tagY + 11.5,
          "text-anchor": "middle",
          fill: th.avgColor,
          "font-size": 10,
          "font-weight": "600",
          "pointer-events": "none",
        });
        avgLabel.textContent = avgTxt;
        svg.appendChild(avgLabel);
      }

      if (maField && series.length > 1) {
        const maColor = maWin === 7 ? th.ma7 : th.ma30;
        const pathPts = series.map((d, idx) => {
          const cx = padL + idx * slotW + slotW / 2;
          const mv = Number(d[maField] || 0);
          const py = padT + plotH - (mv / maxVal) * plotH;
          return `${idx === 0 ? "M" : "L"}${cx.toFixed(1)},${py.toFixed(1)}`;
        }).join(" ");
        svg.appendChild(svgEl("path", {
          d: pathPts,
          fill: "none",
          stroke: maColor,
          "stroke-width": 2.2,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
          opacity: 0.95,
          "pointer-events": "none",
        }));
        const maTagTxt = `Moy. ${maWin}j`;
        const maTagW = maTagTxt.length * 6.5 + 14;
        const maTagX = padL + 4;
        const maTagY = padT + 2;
        svg.appendChild(svgEl("rect", {
          x: maTagX, y: maTagY, width: maTagW, height: 16, rx: 5,
          fill: th.badgeBg,
          stroke: maColor, "stroke-width": 1, "pointer-events": "none",
        }));
        const maLbl = svgEl("text", {
          x: maTagX + maTagW / 2, y: maTagY + 11.5, "text-anchor": "middle",
          fill: maColor, "font-size": 10, "font-weight": "600", "pointer-events": "none",
        });
        maLbl.textContent = maTagTxt;
        svg.appendChild(maLbl);
      }

      if (isTop) {
        captionEl.textContent = (isStackedUnits && !singleProd)
          ? "Mois classés du plus consommateur au moins consommateur · cliquez sur une barre pour filtrer le mois."
          : `Top ${totalItems} mois classés par ${metricLabel(metric).toLowerCase()} · cliquez sur une barre pour filtrer.`;
        summaryHintEl.textContent = (peakItem && showAxisValues)
          ? `Pic : ${formatMonthShort(peakItem.month)} (${formatMetricValue(peakItem[metric], metric, true)})`
          : "";
      } else if (isMonth) {
        captionEl.textContent = (isStackedUnits && !singleProd)
          ? "Quantités empilées par produit · cliquez sur une barre pour filtrer un mois (ou sur un produit pour filtrer)."
          : "Cliquez sur une barre pour filtrer le tableau et le journal sur un mois.";
        summaryHintEl.textContent = (peakItem && showAxisValues)
          ? `Pic : ${formatMonthShort(peakItem.month)} (${formatMetricValue(peakItem[metric], metric, true)})`
          : "";
      } else {
        if (isStackedUnits && !singleProd) {
          captionEl.textContent = totalItems <= 62
            ? "Quantités empilées par produit · bandes légèrement bleutées = week-ends (cliquez sur un produit pour filtrer)."
            : "Quantités empilées par produit (cliquez sur un produit pour filtrer).";
        } else {
          captionEl.textContent = totalItems <= 62
            ? "Détail quotidien · bandes légèrement bleutées = week-ends (sam./dim.)."
            : "Vue quotidienne sur la période sélectionnée.";
        }
        const soberDays = Math.max(0, totalItems - activeDays);
        let summaryText = `Jours sans conso : ${soberDays} / ${totalItems}`;
        if (peakItem && showAxisValues) {
          summaryText += ` · Pic : ${formatShortDate(peakItem.date)} (${formatMetricValue(peakItem[metric], metric, true)})`;
        }
        summaryHintEl.textContent = summaryText;
      }
    }

    function normalizeSearchText(value) {
      return String(value || "")
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase();
    }

    function filterJournalEntries(entries, query) {
      const normalizedQuery = normalizeSearchText(query).trim();
      if (!normalizedQuery) return entries.slice();
      const terms = normalizedQuery.split(/\s+/).filter(Boolean);
      return entries.filter((e) => {
        const trig = String(e.trigger_cat || "").trim() || "Autre";
        const haystack = normalizeSearchText(
          `${e.product_type || ""} ${trig} ${e.notes || ""}`
        );
        return terms.every((term) => haystack.includes(term));
      });
    }

    function sortJournalEntries(entries, sortKey, sortDir) {
      const factor = sortDir === "asc" ? 1 : -1;
      const compareDateDesc = (a, b) => {
        const da = String(a.occurred_at || "");
        const db = String(b.occurred_at || "");
        if (da !== db) return da < db ? 1 : -1;
        return (Number(b.id) || 0) - (Number(a.id) || 0);
      };

      return entries.slice().sort((a, b) => {
        let cmp = 0;
        if (sortKey === "units" || sortKey === "cost_eur") {
          cmp = (Number(a[sortKey]) || 0) - (Number(b[sortKey]) || 0);
          if (cmp !== 0) return cmp * factor;
        } else if (sortKey === "occurred_at") {
          const da = String(a.occurred_at || "");
          const db = String(b.occurred_at || "");
          if (da !== db) return (da < db ? -1 : 1) * factor;
          return ((Number(a.id) || 0) - (Number(b.id) || 0)) * factor;
        } else if (sortKey === "product_type" || sortKey === "notes") {
          const va = String(a[sortKey] || "").trim();
          const vb = String(b[sortKey] || "").trim();
          if (!va && vb) return 1;
          if (va && !vb) return -1;
          if (va && vb) {
            cmp = va.localeCompare(vb, "fr", { sensitivity: "base" });
            if (cmp !== 0) return cmp * factor;
          }
        } else if (sortKey === "trigger_cat") {
          const va = String(a.trigger_cat || "").trim() || "Autre";
          const vb = String(b.trigger_cat || "").trim() || "Autre";
          cmp = va.localeCompare(vb, "fr", { sensitivity: "base" });
          if (cmp !== 0) return cmp * factor;
        }
        return compareDateDesc(a, b);
      });
    }

    function syncJournalSortHeaders() {
      document.querySelectorAll("#journal-table .th-sort-btn").forEach((btn) => {
        const key = btn.dataset.sortKey;
        const th = btn.closest("th");
        const isActive = key === state.journalSortKey;
        btn.classList.toggle("is-sorted", isActive);
        if (isActive) {
          btn.dataset.sortDir = state.journalSortDir;
          if (th) th.setAttribute("aria-sort", state.journalSortDir === "asc" ? "ascending" : "descending");
        } else {
          delete btn.dataset.sortDir;
          if (th) th.setAttribute("aria-sort", "none");
        }
      });
    }

    function rerenderJournal() {
      if (!state.payload) return;
      renderTable(
        state.payload.entries || [],
        state.payload.selected_month,
        state.payload.selected_trigger
      );
    }

    function renderTable(entries, selectedMonth, selectedTrigger) {
      const tbody = document.getElementById("entries-tbody");
      const meta = document.getElementById("journal-meta");
      const filterSlot = document.getElementById("journal-filter-slot");
      const footer = document.getElementById("journal-footer");
      const footerInfo = document.getElementById("journal-footer-info");
      const btnMore = document.getElementById("btn-journal-more");
      const btnAll = document.getElementById("btn-journal-all");
      const btnCollapse = document.getElementById("btn-journal-collapse");
      const clearSearchBtn = document.getElementById("journal-search-clear");

      const filterKey = `${state.days}|${selectedMonth || ""}|${state.selectedProduct || ""}|${selectedTrigger || ""}`;
      if (state.journalFilterKey !== filterKey) {
        state.journalFilterKey = filterKey;
        state.journalVisibleCount = state.journalPageSize;
      }

      const rawQuery = state.journalSearch.trim();
      if (clearSearchBtn) {
        clearSearchBtn.hidden = !rawQuery;
      }

      const searchedEntries = filterJournalEntries(entries, rawQuery);
      const sortedEntries = sortJournalEntries(
        searchedEntries,
        state.journalSortKey,
        state.journalSortDir
      );
      syncJournalSortHeaders();

      if (rawQuery) {
        meta.textContent = `${sortedEntries.length} sur ${entries.length} entrée${entries.length > 1 ? "s" : ""}`;
      } else {
        meta.textContent = `${entries.length} entrée${entries.length > 1 ? "s" : ""}`;
      }

      const selectedProduct = (state.payload && state.payload.selected_product) || state.selectedProduct || "";
      filterSlot.innerHTML = "";
      if (selectedMonth) {
        const pill = document.createElement("span");
        pill.className = "filter-pill";
        const label = document.createTextNode(`Mois : ${formatMonthLabel(selectedMonth)} `);
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.setAttribute("aria-label", "Retirer le filtre mensuel");
        clearBtn.textContent = "✕";
        clearBtn.addEventListener("click", async () => {
          state.selectedMonth = null;
          await loadData();
        });
        pill.append(label, clearBtn);
        filterSlot.appendChild(pill);
      }
      if (selectedProduct) {
        const pill = document.createElement("span");
        pill.className = "filter-pill is-product";
        applyProductStyle(pill, selectedProduct);
        const label = document.createTextNode(`Produit : ${displayProductName(selectedProduct)} `);
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.setAttribute("aria-label", "Retirer le filtre par produit");
        clearBtn.textContent = "✕";
        clearBtn.addEventListener("click", async () => {
          state.selectedProduct = "";
          await loadData();
        });
        pill.append(label, clearBtn);
        filterSlot.appendChild(pill);
      }
      if (selectedTrigger) {
        const pill = document.createElement("span");
        pill.className = "filter-pill";
        const label = document.createTextNode(`Déclencheur : ${selectedTrigger} `);
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.setAttribute("aria-label", "Retirer le filtre par déclencheur");
        clearBtn.textContent = "✕";
        clearBtn.addEventListener("click", async () => {
          state.selectedTrigger = "";
          await loadData();
        });
        pill.append(label, clearBtn);
        filterSlot.appendChild(pill);
      }

      tbody.innerHTML = "";

      if (!sortedEntries.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 7;
        td.className = "empty-state";
        if (rawQuery && entries.length > 0) {
          td.textContent = `Aucune entrée ne correspond à « ${rawQuery} ».`;
        } else if (selectedProduct || selectedTrigger || selectedMonth) {
          const parts = [];
          if (selectedProduct) parts.push(`produit « ${selectedProduct} »`);
          if (selectedTrigger) parts.push(`déclencheur « ${selectedTrigger} »`);
          const where = selectedMonth ? ` en ${formatMonthLabel(selectedMonth)}` : " sur cette période";
          td.textContent = parts.length
            ? `Aucune entrée (${parts.join(", ")})${where}.`
            : `Aucune entrée${where}.`;
        } else {
          td.textContent = "Aucune entrée sur cette période.";
        }
        tr.appendChild(td);
        tbody.appendChild(tr);
        if (footer) footer.hidden = true;
        return;
      }

      const visibleCount = Math.min(sortedEntries.length, state.journalVisibleCount);
      const visibleEntries = sortedEntries.slice(0, visibleCount);
      const remaining = sortedEntries.length - visibleCount;

      const hasDemo = Boolean(state.payload && (state.payload.demo_count || 0) > 0);
      const frag = document.createDocumentFragment();
      visibleEntries.forEach((e) => {
        const tr = document.createElement("tr");

        const tdDate = document.createElement("td");
        tdDate.style.whiteSpace = "nowrap";
        tdDate.appendChild(document.createTextNode(formatDisplayDate(e.occurred_at)));
        if (Number(e.is_demo) === 1) {
          const demoBadge = document.createElement("span");
          demoBadge.className = "badge-demo";
          demoBadge.textContent = "Exemple";
          tdDate.appendChild(demoBadge);
        } else if (hasDemo) {
          const persoBadge = document.createElement("span");
          persoBadge.className = "badge-perso";
          persoBadge.textContent = "Perso";
          tdDate.appendChild(persoBadge);
        }

        const tdProduct = document.createElement("td");
        const prodText = String(e.product_type || "").trim();
        if (prodText) {
          const isProdActive = Boolean(
            selectedProduct && prodText.toLowerCase() === selectedProduct.toLowerCase()
          );
          const prodBadge = document.createElement("button");
          prodBadge.type = "button";
          prodBadge.className = "badge badge-product" + (isProdActive ? " is-active" : "");
          applyProductStyle(prodBadge, prodText);
          prodBadge.setAttribute("aria-pressed", String(isProdActive));
          prodBadge.textContent = displayProductName(prodText);
          prodBadge.title = isProdActive
            ? "Retirer le filtre sur ce produit"
            : `Filtrer sur le produit ${displayProductName(prodText)}`;
          prodBadge.addEventListener("click", () => toggleProductFilter(prodText));
          tdProduct.appendChild(prodBadge);
        } else {
          tdProduct.style.color = "var(--muted)";
          tdProduct.textContent = "—";
        }

        const tdUnits = document.createElement("td");
        tdUnits.className = "num";
        tdUnits.textContent = formatProductQty(e.product_type, e.units);

        const tdCost = document.createElement("td");
        tdCost.className = "num";
        tdCost.textContent = eurFmt.format(e.cost_eur);

        const tdTrigger = document.createElement("td");
        const trigText = String(e.trigger_cat || "").trim() || "Autre";
        const isTrigActive = Boolean(
          selectedTrigger && trigText.toLowerCase() === selectedTrigger.toLowerCase()
        );
        const badge = document.createElement("button");
        badge.type = "button";
        badge.className = "badge badge-trigger" + (isTrigActive ? " is-active" : "");
        badge.textContent = trigText;
        badge.title = isTrigActive
          ? "Retirer le filtre sur ce déclencheur"
          : `Filtrer sur le déclencheur ${trigText}`;
        badge.addEventListener("click", () => toggleTriggerFilter(trigText));
        tdTrigger.appendChild(badge);

        const tdNotes = document.createElement("td");
        tdNotes.style.color = e.notes ? "var(--text)" : "var(--muted)";
        if (e.notes) tdNotes.className = "note-sensitive";
        tdNotes.textContent = e.notes || "—";

        const tdAct = document.createElement("td");
        tdAct.className = "num";
        const actions = document.createElement("div");
        actions.className = "row-actions";

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn-edit";
        editBtn.textContent = "Modifier";
        editBtn.addEventListener("click", () => openEditModal(e));

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn-del";
        delBtn.textContent = "Supprimer";
        delBtn.addEventListener("click", async () => {
          delBtn.disabled = true;
          const res = await fetch(`/api/entries/${e.id}`, { method: "DELETE" });
          if (res.ok) {
            const info = await res.json().catch(() => ({}));
            const snapshot = info.entry || { ...e };
            await loadData();
            showToast("Entrée supprimée.", {
              duration: 6000,
              actionLabel: "Annuler",
              onAction: async () => {
                const restoreRes = await fetch("/api/entries/restore", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify(snapshot),
                });
                if (restoreRes.ok) {
                  showToast("Suppression annulée.");
                  await loadData();
                } else {
                  showToast("Impossible de restaurer cette entrée.");
                }
              },
            });
          } else {
            delBtn.disabled = false;
            showToast("Impossible de supprimer cette entrée.");
          }
        });

        actions.append(editBtn, delBtn);
        tdAct.appendChild(actions);

        tr.append(tdDate, tdProduct, tdUnits, tdCost, tdTrigger, tdNotes, tdAct);
        frag.appendChild(tr);
      });
      tbody.appendChild(frag);

      if (footer && footerInfo && btnMore && btnAll && btnCollapse) {
        if (sortedEntries.length <= state.journalPageSize) {
          footer.hidden = true;
        } else {
          footer.hidden = false;
          footerInfo.textContent = `Affichage de ${visibleCount} sur ${sortedEntries.length} entrée${sortedEntries.length > 1 ? "s" : ""}`;
          if (remaining > 0) {
            const nextBatch = Math.min(state.journalPageSize, remaining);
            btnMore.hidden = false;
            btnMore.textContent = remaining <= state.journalPageSize
              ? `Afficher les ${nextBatch} restante${nextBatch > 1 ? "s" : ""}`
              : `Afficher plus (+${nextBatch})`;
            btnAll.hidden = remaining <= state.journalPageSize;
          } else {
            btnMore.hidden = true;
            btnAll.hidden = true;
          }
          btnCollapse.hidden = visibleCount <= state.journalPageSize;
        }
      }
    }

    document.getElementById("journal-search").addEventListener("input", (ev) => {
      state.journalSearch = ev.target.value;
      state.journalVisibleCount = state.journalPageSize;
      rerenderJournal();
    });

    document.getElementById("journal-search-clear").addEventListener("click", () => {
      const input = document.getElementById("journal-search");
      input.value = "";
      state.journalSearch = "";
      state.journalVisibleCount = state.journalPageSize;
      rerenderJournal();
      input.focus();
    });

    document.querySelectorAll("#journal-table .th-sort-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.sortKey;
        if (!key) return;
        if (state.journalSortKey === key) {
          state.journalSortDir = state.journalSortDir === "asc" ? "desc" : "asc";
        } else {
          state.journalSortKey = key;
          const descFirst = key === "occurred_at" || key === "units" || key === "cost_eur";
          state.journalSortDir = descFirst ? "desc" : "asc";
        }
        state.journalVisibleCount = state.journalPageSize;
        saveUiState();
        rerenderJournal();
      });
    });

    document.getElementById("btn-journal-more").addEventListener("click", () => {
      state.journalVisibleCount += state.journalPageSize;
      rerenderJournal();
    });

    document.getElementById("btn-journal-all").addEventListener("click", () => {
      if (!state.payload) return;
      state.journalVisibleCount = Math.max(
        state.journalPageSize,
        (state.payload.entries || []).length
      );
      rerenderJournal();
    });

    document.getElementById("btn-journal-collapse").addEventListener("click", () => {
      state.journalVisibleCount = state.journalPageSize;
      rerenderJournal();
      const section = document.getElementById("journal-section");
      if (section && section.getBoundingClientRect().top < 0) {
        section.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    document.getElementById("month-filter").addEventListener("change", async (ev) => {
      state.selectedMonth = ev.target.value || null;
      syncPeriodControls();
      await loadData();
    });

    document.getElementById("product-filter").addEventListener("change", async (ev) => {
      state.selectedProduct = ev.target.value;
      await loadData();
    });

    document.querySelectorAll(".period-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.days = btn.dataset.days;
        state.selectedMonth = null;
        syncPeriodControls();
        await loadData();
      });
    });

    document.getElementById("monthly-sort").addEventListener("change", (ev) => {
      state.monthlySort = ev.target.value;
      saveUiState();
      if (state.payload) renderMonthlyTable(state.payload.monthly_series || [], state.payload.monthly_stats || {});
    });

    document.querySelectorAll("#timeline-granularity button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#timeline-granularity button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.timelineGranularity = btn.dataset.granularity;
        saveUiState();
        renderTimeline();
      });
    });

    document.querySelectorAll("#timeline-metric button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#timeline-metric button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.timelineMetric = btn.dataset.metric;
        saveUiState();
        renderTimeline();
      });
    });

    document.querySelectorAll("#timeline-ma button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#timeline-ma button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.timelineMa = Number(btn.dataset.ma || 0);
        saveUiState();
        renderTimeline();
      });
    });

    document.querySelectorAll("#weekday-mode button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#weekday-mode button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.weekdayMode = btn.dataset.mode;
        saveUiState();
        if (state.payload) renderWeekdayChart(state.payload);
      });
    });

    document.querySelectorAll("#weekday-metric button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#weekday-metric button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.weekdayMetric = btn.dataset.metric;
        saveUiState();
        if (state.payload) renderWeekdayChart(state.payload);
      });
    });

    document.querySelectorAll("#matrix-metric button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#matrix-metric button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.matrixMetric = btn.dataset.metric;
        saveUiState();
        if (state.payload) renderTriggerProductMatrix(state.payload);
      });
    });

    document.querySelectorAll("#calendar-metric button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#calendar-metric button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.calendarMetric = btn.dataset.metric;
        saveUiState();
        if (state.payload) renderAnnualCalendar(state.payload);
      });
    });

    document.querySelectorAll("#trigger-sort-toggle button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#trigger-sort-toggle button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.triggerSort = btn.dataset.sort;
        saveUiState();
        if (state.payload) renderBreakdown(state.payload);
      });
    });

    document.querySelectorAll("#breakdown-mode-toggle button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#breakdown-mode-toggle button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.breakdownMode = btn.dataset.mode;
        saveUiState();
        if (state.payload) renderBreakdown(state.payload);
      });
    });

    document.querySelectorAll("#heatmap-metric button").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#heatmap-metric button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.heatmapMetric = btn.dataset.metric;
        saveUiState();
        if (state.payload) renderHeatmap(state.payload);
      });
    });

    document.getElementById("entry-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const occurredAt = getDateTimeFields("f");
      if (!occurredAt) {
        showToast("Date invalide (format attendu : JJ/MM/AAAA ou AAAA-MM-JJ).");
        const dEl = document.getElementById("f-date");
        if (dEl) { dEl.focus(); dEl.select(); }
        return;
      }
      const payload = {
        occurred_at: occurredAt,
        product_type: document.getElementById("f-product").value.trim(),
        units: Number(document.getElementById("f-units").value),
        cost_eur: Number(document.getElementById("f-cost").value),
        trigger_cat: document.getElementById("f-trigger").value,
        notes: document.getElementById("f-notes").value.trim(),
      };
      const res = await fetch("/api/entries", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        document.getElementById("f-product").value = "";
        document.getElementById("f-notes").value = "";
        setDefaultDateTime();
        showToast("Entrée enregistrée.");
        await loadData();
      } else {
        const err = await res.json().catch(() => ({}));
        showToast(err.error || "Données invalides.");
      }
    });

    async function loadDemoData() {
      const btn = document.getElementById("btn-load-demo");
      if (btn) btn.disabled = true;
      try {
        const res = await fetch("/api/demo", { method: "POST" });
        if (res.ok) {
          const info = await res.json();
          state.selectedMonth = null;
          showToast(`${info.inserted} élément(s) d'exemple chargé(s).`);
          await loadData();
        } else {
          showToast("Erreur lors du chargement des données d'exemple.");
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function removeDemoData() {
      const res = await fetch("/api/demo", { method: "DELETE" });
      if (res.ok) {
        const info = await res.json();
        state.selectedMonth = null;
        showToast(`${info.deleted} élément(s) d'exemple retiré(s). Vos données personnelles sont intactes.`);
        await loadData();
      } else {
        showToast("Erreur lors du retrait des données d'exemple.");
      }
    }

    document.getElementById("btn-load-demo").addEventListener("click", loadDemoData);
    document.getElementById("btn-remove-demo-banner").addEventListener("click", removeDemoData);

    document.getElementById("btn-export-monthly").addEventListener("click", () => {
      const qs = buildFilterParams(false).toString();
      window.location.href = qs ? `/api/export-monthly.csv?${qs}` : "/api/export-monthly.csv";
    });

    let editingEntryId = null;

    function openEditModal(entry) {
      editingEntryId = entry.id;
      const dtVal = String(entry.occurred_at || "").slice(0, 16);
      setDateTimeFields("edit", dtVal);
      document.getElementById("edit-product").value = entry.product_type || "";
      document.getElementById("edit-units").value = entry.units;
      document.getElementById("edit-cost").value = entry.cost_eur;
      document.getElementById("edit-notes").value = entry.notes || "";

      const triggerSel = document.getElementById("edit-trigger");
      const trigVal = String(entry.trigger_cat || "Autre");
      const hasOption = [...triggerSel.options].some((o) => o.value === trigVal);
      if (!hasOption) {
        const opt = document.createElement("option");
        opt.value = trigVal;
        opt.textContent = trigVal;
        opt.dataset.custom = "1";
        triggerSel.appendChild(opt);
      }
      triggerSel.value = trigVal;

      const modal = document.getElementById("edit-modal");
      modal.classList.add("open");
      document.getElementById("edit-product").focus();
    }

    function closeEditModal() {
      editingEntryId = null;
      document.getElementById("edit-modal").classList.remove("open");
      const triggerSel = document.getElementById("edit-trigger");
      [...triggerSel.querySelectorAll('option[data-custom="1"]')].forEach((o) => o.remove());
    }

    document.getElementById("btn-edit-close").addEventListener("click", closeEditModal);
    document.getElementById("btn-edit-cancel").addEventListener("click", closeEditModal);
    document.getElementById("edit-modal").addEventListener("click", (ev) => {
      if (ev.target.id === "edit-modal") closeEditModal();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (editingEntryId !== null) {
          closeEditModal();
        } else if (
          document.activeElement &&
          document.activeElement.id === "journal-search" &&
          state.journalSearch
        ) {
          document.activeElement.value = "";
          state.journalSearch = "";
          state.journalVisibleCount = state.journalPageSize;
          rerenderJournal();
        }
      }
    });

    document.getElementById("edit-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (editingEntryId === null) return;
      const occurredAt = getDateTimeFields("edit");
      if (!occurredAt) {
        showToast("Date invalide (format attendu : JJ/MM/AAAA ou AAAA-MM-JJ).");
        const dEl = document.getElementById("edit-date");
        if (dEl) { dEl.focus(); dEl.select(); }
        return;
      }
      const payload = {
        occurred_at: occurredAt,
        product_type: document.getElementById("edit-product").value.trim(),
        units: Number(document.getElementById("edit-units").value),
        cost_eur: Number(document.getElementById("edit-cost").value),
        trigger_cat: document.getElementById("edit-trigger").value,
        notes: document.getElementById("edit-notes").value.trim(),
      };
      const res = await fetch(`/api/entries/${editingEntryId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        closeEditModal();
        showToast("Entrée modifiée.");
        await loadData();
      } else {
        const err = await res.json().catch(() => ({}));
        showToast(err.error || "Données invalides.");
      }
    });

    document.getElementById("btn-theme-toggle").addEventListener("click", () => {
      applyTheme(isLightTheme() ? "dark" : "light");
    });

    // Zoom controls (délègue au WebKit2 natif si disponible, sinon zoom CSS persistant)
    const ZOOM_STORAGE_KEY = "suivi_conso_zoom";
    const ZOOM_MIN = 0.5;
    const ZOOM_MAX = 3.0;
    const ZOOM_STEP = 0.1;
    let currentCssZoom = 1.0;

    function getNativeZoomHandler() {
      return (
        window.webkit &&
        window.webkit.messageHandlers &&
        window.webkit.messageHandlers.suiviConsoZoom
      ) || null;
    }

    function updateZoomBadge(pct) {
      const resetBtn = document.getElementById("btn-zoom-reset");
      if (resetBtn) {
        const rounded = Math.max(50, Math.min(300, Math.round(Number(pct) || 100)));
        resetBtn.textContent = `${rounded}%`;
      }
    }

    window.__syncNativeZoom = function (pct) {
      updateZoomBadge(pct);
    };

    function applyCssZoom(level) {
      const clamped = Math.round(Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, Number(level) || 1.0)) * 100) / 100;
      currentCssZoom = clamped;
      document.documentElement.style.zoom = clamped === 1 ? "" : String(clamped);
      updateZoomBadge(clamped * 100);
      try { localStorage.setItem(ZOOM_STORAGE_KEY, String(clamped)); } catch (_e) {}
    }

    function triggerZoomAction(action) {
      const nativeHandler = getNativeZoomHandler();
      if (nativeHandler) {
        nativeHandler.postMessage(action);
        return;
      }
      if (action === "in") applyCssZoom(currentCssZoom + ZOOM_STEP);
      else if (action === "out") applyCssZoom(currentCssZoom - ZOOM_STEP);
      else applyCssZoom(1.0);
    }

    if (!getNativeZoomHandler()) {
      try {
        const savedZoom = Number(localStorage.getItem(ZOOM_STORAGE_KEY));
        if (Number.isFinite(savedZoom) && savedZoom >= ZOOM_MIN && savedZoom <= ZOOM_MAX) {
          applyCssZoom(savedZoom);
        }
      } catch (_e) {}
      document.addEventListener("keydown", (ev) => {
        if (!(ev.ctrlKey || ev.metaKey)) return;
        if (ev.key === "+" || ev.key === "=") {
          ev.preventDefault();
          applyCssZoom(currentCssZoom + ZOOM_STEP);
        } else if (ev.key === "-" || ev.key === "_") {
          ev.preventDefault();
          applyCssZoom(currentCssZoom - ZOOM_STEP);
        } else if (ev.key === "0") {
          ev.preventDefault();
          applyCssZoom(1.0);
        }
      });
      document.addEventListener("wheel", (ev) => {
        if (!(ev.ctrlKey || ev.metaKey)) return;
        ev.preventDefault();
        if (ev.deltaY < 0) applyCssZoom(currentCssZoom + ZOOM_STEP);
        else if (ev.deltaY > 0) applyCssZoom(currentCssZoom - ZOOM_STEP);
      }, { passive: false });
    }

    const btnZoomIn = document.getElementById("btn-zoom-in");
    const btnZoomOut = document.getElementById("btn-zoom-out");
    const btnZoomReset = document.getElementById("btn-zoom-reset");
    if (btnZoomIn) btnZoomIn.addEventListener("click", () => triggerZoomAction("in"));
    if (btnZoomOut) btnZoomOut.addEventListener("click", () => triggerZoomAction("out"));
    if (btnZoomReset) btnZoomReset.addEventListener("click", () => triggerZoomAction("reset"));

    // Discrete mode
    document.getElementById("btn-discrete-toggle").addEventListener("click", () => {
      state.discreteMode = !state.discreteMode;
      syncDiscreteControls();
      saveUiState();
      if (state.payload) render();
    });

    // Repeat last entry preset
    document.getElementById("btn-repeat-last").addEventListener("click", () => {
      const last = state.payload && state.payload.last_entry;
      if (!last) return;
      document.getElementById("f-product").value = last.product_type || "";
      document.getElementById("f-units").value = last.units;
      document.getElementById("f-cost").value = last.cost_eur;
      const trigSel = document.getElementById("f-trigger");
      const trigVal = String(last.trigger_cat || "Autre");
      if ([...trigSel.options].some((o) => o.value === trigVal)) {
        trigSel.value = trigVal;
      }
      setDefaultDateTime();
      syncFormUnitHint();
      document.getElementById("f-units").focus();
      showToast("Dernière saisie reprise (date mise à jour).");
    });

    document.getElementById("f-product").addEventListener("input", syncFormUnitHint);

    // Feedback natif pour les téléchargements (WebKit2GTK / AppImage)
    window.__onNativeDownloadDone = function (ok, message) {
      if (ok) {
        showToast(message || "Export enregistré.", { duration: 3200 });
      } else {
        showToast(message || "Échec de l'export du fichier.", { duration: 4000 });
      }
    };

    // Export modal (.db, .json, .csv, mensuel, envies)
    let exportModalOpen = false;
    function syncExportFilterOption() {
      const fmtInput = document.querySelector('input[name="export-format"]:checked');
      const fmt = fmtInput ? fmtInput.value : "db";
      const wrap = document.getElementById("export-filter-wrap");
      const chk = document.getElementById("export-only-filtered");
      const hint = document.getElementById("export-filter-hint");
      if (!wrap || !chk || !hint) return;
      if (fmt === "db") {
        chk.checked = false;
        chk.disabled = true;
        wrap.style.opacity = "0.55";
        hint.textContent = "Désactivé pour la sauvegarde SQLite complète.";
      } else {
        const hasFilter = fmt === "monthly-csv"
          ? Boolean(window.__hasMonthlyExportFilter)
          : Boolean(window.__hasMainExportFilter);
        chk.disabled = !hasFilter;
        if (!hasFilter) chk.checked = false;
        wrap.style.opacity = hasFilter ? "1" : "0.6";
        hint.textContent = hasFilter
          ? "N'exporter que les données correspondant aux filtres actuellement sélectionnés."
          : "Aucun filtre actif : toutes les données seront exportées.";
      }
    }
    function openExportModal() {
      syncExportFilterOption();
      exportModalOpen = true;
      document.getElementById("export-modal").classList.add("open");
    }
    function closeExportModal() {
      exportModalOpen = false;
      document.getElementById("export-modal").classList.remove("open");
    }
    document.getElementById("btn-open-export").addEventListener("click", openExportModal);
    const btnHeaderExport = document.getElementById("btn-header-export");
    if (btnHeaderExport) btnHeaderExport.addEventListener("click", openExportModal);
    document.getElementById("btn-export-close").addEventListener("click", closeExportModal);
    document.getElementById("btn-export-cancel").addEventListener("click", closeExportModal);
    document.getElementById("export-modal").addEventListener("click", (ev) => {
      if (ev.target.id === "export-modal") closeExportModal();
    });
    document.querySelectorAll('input[name="export-format"]').forEach((el) => {
      el.addEventListener("change", syncExportFilterOption);
    });
    document.getElementById("export-form").addEventListener("submit", (ev) => {
      ev.preventDefault();
      const fmtInput = document.querySelector('input[name="export-format"]:checked');
      const fmt = fmtInput ? fmtInput.value : "db";
      const onlyFiltered = Boolean(document.getElementById("export-only-filtered").checked);
      let url = "/api/backup.db";
      if (fmt === "json") {
        const qs = onlyFiltered ? buildFilterParams(true).toString() : "days=all";
        url = qs ? `/api/export.json?${qs}` : "/api/export.json?days=all";
      } else if (fmt === "csv") {
        const qs = onlyFiltered ? buildFilterParams(true).toString() : "days=all";
        url = qs ? `/api/export.csv?${qs}` : "/api/export.csv?days=all";
      } else if (fmt === "monthly-csv") {
        const qs = onlyFiltered ? buildFilterParams(false).toString() : "";
        url = qs ? `/api/export-monthly.csv?${qs}` : "/api/export-monthly.csv";
      } else if (fmt === "cravings-csv") {
        const qs = onlyFiltered ? buildFilterParams(true).toString() : "days=all";
        url = qs ? `/api/export-cravings.csv?${qs}` : "/api/export-cravings.csv?days=all";
      }
      closeExportModal();
      window.location.href = url;
    });

    // Import modal (.json ou .db)
    let importModalOpen = false;
    function openImportModal() {
      document.getElementById("import-file").value = "";
      importModalOpen = true;
      document.getElementById("import-modal").classList.add("open");
    }
    function closeImportModal() {
      importModalOpen = false;
      document.getElementById("import-modal").classList.remove("open");
    }
    document.getElementById("btn-open-import").addEventListener("click", openImportModal);
    const btnHeaderImport = document.getElementById("btn-header-import");
    if (btnHeaderImport) btnHeaderImport.addEventListener("click", openImportModal);
    document.getElementById("btn-import-close").addEventListener("click", closeImportModal);
    document.getElementById("btn-import-cancel").addEventListener("click", closeImportModal);
    document.getElementById("import-modal").addEventListener("click", (ev) => {
      if (ev.target.id === "import-modal") closeImportModal();
    });
    document.getElementById("import-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const fileInput = document.getElementById("import-file");
      const file = fileInput.files && fileInput.files[0];
      if (!file) {
        showToast("Choisissez un fichier .json ou .db.");
        return;
      }
      const modeInput = document.querySelector('input[name="import-mode"]:checked');
      const mode = modeInput ? modeInput.value : "merge";
      const lowerName = String(file.name || "").toLowerCase();
      const isSqlite = lowerName.endsWith(".db") || lowerName.endsWith(".sqlite") || lowerName.endsWith(".sqlite3");

      let res;
      if (isSqlite) {
        const buf = await file.arrayBuffer();
        res = await fetch(`/api/import.db?mode=${encodeURIComponent(mode)}`, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: buf,
        });
      } else {
        let parsed;
        try {
          parsed = JSON.parse(await file.text());
        } catch (_) {
          showToast("Fichier JSON invalide.");
          return;
        }
        if (!parsed || typeof parsed !== "object") {
          showToast("Structure JSON invalide.");
          return;
        }
        const body = {
          mode,
          entries: Array.isArray(parsed.entries) ? parsed.entries : [],
          cravings: Array.isArray(parsed.cravings) ? parsed.cravings : [],
          settings: parsed.settings && typeof parsed.settings === "object" ? parsed.settings : undefined,
        };
        res = await fetch("/api/import.json", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      }

      if (res.ok) {
        const info = await res.json();
        closeImportModal();
        const parts = [`${info.imported_entries} entrée(s) importée(s)`];
        if (info.skipped_entries > 0) {
          parts.push(`${info.skipped_entries} doublon(s) ignoré(s)`);
        }
        if (info.imported_cravings > 0) {
          parts.push(`${info.imported_cravings} envie(s)`);
        }
        showToast(`Import terminé : ${parts.join(", ")}.`, { duration: 3600 });
        await loadData();
      } else {
        const err = await res.json().catch(() => ({}));
        showToast(err.error || "Échec de l'import.");
      }
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && importModalOpen) closeImportModal();
      if (ev.key === "Escape" && exportModalOpen) closeExportModal();
    });

    restoreUiState();
    syncAllUiControls();
    syncThemeButton();
    setDefaultDateTime();
    loadData();
  </script>
</body>
</html>
"""


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    # Sous Windows, SO_REUSEADDR permettrait à deux instances d'écouter le même port
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def make_handler(storage: Storage, debug: bool = False):
    local_hosts = {"127.0.0.1", "localhost", "::1"}

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            if debug:
                super().log_message(format, *args)
            return

        def _is_allowed_local_host(self) -> bool:
            host_header = (self.headers.get("Host") or "").strip()
            if not host_header:
                return True
            try:
                parsed_host = urlparse(f"http://{host_header}")
                hostname = (parsed_host.hostname or "").lower()
            except ValueError:
                return False
            return hostname in local_hosts

        def _require_local_host(self) -> bool:
            if not self._is_allowed_local_host():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "En-tête Host non autorisé."})
                return False
            return True

        def _is_allowed_local_request(self) -> bool:
            if not self._is_allowed_local_host():
                return False

            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                return False

            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    return False
                try:
                    parsed_origin = urlparse(origin)
                except ValueError:
                    return False
                if parsed_origin.scheme not in ("http", "https"):
                    return False
                origin_host = (parsed_origin.hostname or "").lower()
                if origin_host not in local_hosts:
                    return False
                expected_port = getattr(self.server, "server_port", None)
                if expected_port is not None:
                    origin_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
                    if origin_port != expected_port:
                        return False

            return True

        def _require_local_origin(self) -> bool:
            if not self._is_allowed_local_request():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Requête cross-origin refusée."})
                return False
            return True

        def _send_bytes(
            self,
            status: int,
            content: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _read_json_body(self, max_bytes: int = 1_000_000) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length < 0 or length > max_bytes:
                return None
            raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            return parsed if isinstance(parsed, dict) else None

        def do_GET(self) -> None:
            if not self._require_local_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self._send_bytes(HTTPStatus.OK, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, storage.get_settings())
                return

            if path == "/api/backup.db":
                db_bytes = storage.backup_to_bytes()
                stamp = datetime.now().strftime("%Y%m%d_%H%M")
                self._send_bytes(
                    HTTPStatus.OK,
                    db_bytes,
                    "application/octet-stream",
                    {"Content-Disposition": f'attachment; filename="suivi_conso_backup_{stamp}.db"'},
                )
                return

            if path == "/api/entries":
                qs = parse_qs(parsed.query)
                days = qs.get("days", ["30"])[0]
                month = qs.get("month", [None])[0]
                product = qs.get("product", [None])[0]
                trigger = qs.get("trigger", [None])[0]
                all_entries = storage.list_all()
                payload = compute_dashboard_payload(
                    all_entries,
                    days,
                    month_param=month,
                    product_param=product,
                    trigger_param=trigger,
                    cravings=storage.list_cravings(),
                    settings=storage.get_settings(),
                )
                self._send_json(HTTPStatus.OK, payload)
                return

            if path == "/api/export.csv":
                qs = parse_qs(parsed.query)
                days = qs.get("days", ["all"])[0]
                month = qs.get("month", [None])[0]
                product = qs.get("product", [None])[0]
                trigger = qs.get("trigger", [None])[0]
                all_entries = storage.list_all()
                payload = compute_dashboard_payload(
                    all_entries,
                    days,
                    month_param=month,
                    product_param=product,
                    trigger_param=trigger,
                )
                csv_bytes = build_csv(payload["entries"])
                self._send_bytes(
                    HTTPStatus.OK,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="suivi_conso.csv"'},
                )
                return

            if path == "/api/export-monthly.csv":
                qs = parse_qs(parsed.query)
                month = qs.get("month", [None])[0]
                product = qs.get("product", [None])[0]
                trigger = qs.get("trigger", [None])[0]
                all_entries = storage.list_all()
                payload = compute_dashboard_payload(
                    all_entries,
                    "all",
                    month_param=month,
                    product_param=product,
                    trigger_param=trigger,
                )
                monthly_rows = payload["monthly_series"]
                if payload["selected_month"] is not None:
                    monthly_rows = [
                        m for m in monthly_rows if m["month"] == payload["selected_month"]
                    ]
                csv_bytes = build_monthly_csv(monthly_rows)
                self._send_bytes(
                    HTTPStatus.OK,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="suivi_conso_mensuel.csv"'},
                )
                return

            if path == "/api/export-cravings.csv":
                qs = parse_qs(parsed.query)
                days = qs.get("days", ["all"])[0]
                month = qs.get("month", [None])[0]
                product = qs.get("product", [None])[0]
                trigger = qs.get("trigger", [None])[0]
                all_entries = storage.list_all()
                payload = compute_dashboard_payload(
                    all_entries,
                    days,
                    month_param=month,
                    product_param=product,
                    trigger_param=trigger,
                    cravings=storage.list_cravings(),
                )
                csv_bytes = build_cravings_csv(payload["cravings"])
                self._send_bytes(
                    HTTPStatus.OK,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="suivi_conso_envies.csv"'},
                )
                return

            if path == "/api/export.json":
                qs = parse_qs(parsed.query)
                days = qs.get("days", ["all"])[0]
                month = qs.get("month", [None])[0]
                product = qs.get("product", [None])[0]
                trigger = qs.get("trigger", [None])[0]
                all_entries = storage.list_all()
                payload = compute_dashboard_payload(
                    all_entries,
                    days,
                    month_param=month,
                    product_param=product,
                    trigger_param=trigger,
                    cravings=storage.list_cravings(),
                )
                export_obj = {
                    "exported_at": datetime.now().isoformat(timespec="seconds"),
                    "filters": {
                        "days": payload["days"],
                        "month": payload["selected_month"],
                        "product": payload["selected_product"],
                        "trigger": payload["selected_trigger"],
                    },
                    "settings": storage.get_settings(),
                    "entries": payload["entries"],
                    "cravings": payload["cravings"],
                }
                body = json.dumps(export_obj, ensure_ascii=False, indent=2).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    body,
                    "application/json; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="suivi_conso.json"'},
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ressource introuvable"})

        def _parse_entry_payload(self, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
            if body is None:
                body = self._read_json_body()
            if body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON invalide"})
                return None

            occurred_raw = body.get("occurred_at")
            if not isinstance(occurred_raw, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Le champ 'occurred_at' est requis."})
                return None
            occurred_at = normalize_occurred_at(occurred_raw)
            if occurred_at is None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Format de date invalide (attendu : YYYY-MM-DDTHH:MM)."},
                )
                return None

            try:
                units = float(body.get("units", 1))
                cost_eur = float(body.get("cost_eur", 0))
            except (TypeError, ValueError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Les champs 'units' et 'cost_eur' doivent être numériques."},
                )
                return None

            if not math.isfinite(units) or not math.isfinite(cost_eur) or units < 0 or cost_eur < 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Les valeurs 'units' et 'cost_eur' doivent être positives ou nulles."},
                )
                return None

            product_type = str(body.get("product_type", "") or "").strip()[:80]
            trigger_raw = body.get("trigger_cat", "Autre")
            trigger_cat = str(trigger_raw).strip()[:60] or "Autre"
            notes = str(body.get("notes", "")).strip()[:500]
            return {
                "occurred_at": occurred_at,
                "units": round(units, 2),
                "cost_eur": round(cost_eur, 2),
                "trigger_cat": trigger_cat,
                "notes": notes,
                "product_type": product_type,
            }

        def _parse_craving_payload(self, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
            if body is None:
                body = self._read_json_body()
            if body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON invalide"})
                return None

            occurred_raw = body.get("occurred_at")
            if not isinstance(occurred_raw, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Le champ 'occurred_at' est requis."})
                return None
            occurred_at = normalize_occurred_at(occurred_raw)
            if occurred_at is None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Format de date invalide (attendu : YYYY-MM-DDTHH:MM)."},
                )
                return None

            try:
                raw_int = float(body.get("intensity", 3))
            except (TypeError, ValueError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "L'intensité doit être un entier entre 1 et 5."},
                )
                return None
            if not math.isfinite(raw_int) or raw_int != int(raw_int) or not (1 <= int(raw_int) <= 5):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "L'intensité doit être comprise entre 1 et 5."},
                )
                return None

            product_type = str(body.get("product_type", "") or "").strip()[:80]
            trigger_raw = body.get("trigger_cat", "Autre")
            trigger_cat = str(trigger_raw).strip()[:60] or "Autre"
            notes = str(body.get("notes", "")).strip()[:500]
            return {
                "occurred_at": occurred_at,
                "product_type": product_type,
                "trigger_cat": trigger_cat,
                "intensity": int(raw_int),
                "notes": notes,
            }

        def do_POST(self) -> None:
            if not self._require_local_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/cravings":
                data = self._parse_craving_payload()
                if data is None:
                    return
                created = storage.create_craving(**data, is_demo=0)
                self._send_json(HTTPStatus.CREATED, created)
                return

            if path == "/api/cravings/restore":
                body = self._read_json_body()
                if body is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON invalide"})
                    return
                data = self._parse_craving_payload(body)
                if data is None:
                    return
                raw_id = body.get("id")
                craving_id: int | None = None
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                    craving_id = raw_id
                raw_demo = body.get("is_demo", 0)
                is_demo = 1 if raw_demo in (1, "1", True) else 0
                restored = storage.restore_craving(**data, is_demo=is_demo, craving_id=craving_id)
                self._send_json(HTTPStatus.CREATED, restored)
                return

            if path == "/api/entries":
                data = self._parse_entry_payload()
                if data is None:
                    return
                created = storage.create_entry(**data, is_demo=0)
                self._send_json(HTTPStatus.CREATED, created)
                return

            if path == "/api/entries/restore":
                body = self._read_json_body()
                if body is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON invalide"})
                    return
                data = self._parse_entry_payload(body)
                if data is None:
                    return
                raw_id = body.get("id")
                entry_id: int | None = None
                if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                    entry_id = raw_id
                raw_demo = body.get("is_demo", 0)
                is_demo = 1 if raw_demo in (1, "1", True) else 0
                restored = storage.restore_entry(**data, is_demo=is_demo, entry_id=entry_id)
                self._send_json(HTTPStatus.CREATED, restored)
                return

            if path == "/api/import.json":
                body = self._read_json_body(max_bytes=10_000_000)
                if body is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON d'import invalide ou trop volumineux."})
                    return
                mode = str(body.get("mode", "merge")).strip().lower()
                if mode not in ("merge", "replace"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Mode invalide (attendu : merge ou replace)."})
                    return
                entries_in = body.get("entries", [])
                cravings_in = body.get("cravings", [])
                if not isinstance(entries_in, list) or not isinstance(cravings_in, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Les champs 'entries' et 'cravings' doivent être des listes."})
                    return
                settings_in = body.get("settings") if isinstance(body.get("settings"), dict) else None
                try:
                    result = storage.import_json_data(entries_in, cravings_in, mode=mode, settings_raw=settings_in)
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
                    return
                self._send_json(HTTPStatus.OK, {"mode": mode, **result})
                return

            if path == "/api/import.db":
                qs = parse_qs(parsed.query)
                mode = str(qs.get("mode", ["merge"])[0]).strip().lower()
                if mode not in ("merge", "replace"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Mode invalide (attendu : merge ou replace)."})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "En-tête Content-Length invalide."})
                    return
                if length <= 0 or length > 50_000_000:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Fichier .db vide ou trop volumineux (max 50 Mo)."})
                    return
                db_bytes = self.rfile.read(length)
                try:
                    result = storage.import_sqlite_bytes(db_bytes, mode=mode)
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
                    return
                self._send_json(HTTPStatus.OK, {"mode": mode, **result})
                return

            if path == "/api/demo":
                inserted = storage.insert_demo_data()
                self._send_json(HTTPStatus.OK, {"inserted": inserted})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ressource introuvable"})

        def do_PUT(self) -> None:
            if not self._require_local_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/settings":
                body = self._read_json_body()
                if body is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON invalide"})
                    return
                try:
                    saved = storage.save_settings(body)
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
                    return
                self._send_json(HTTPStatus.OK, saved)
                return

            m = re.match(r"^/api/entries/(\d+)$", path)
            if m:
                entry_id = int(m.group(1))
                data = self._parse_entry_payload()
                if data is None:
                    return
                updated = storage.update_entry(entry_id=entry_id, **data)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Entrée introuvable"})
                    return
                self._send_json(HTTPStatus.OK, updated)
                return

            mc = re.match(r"^/api/cravings/(\d+)$", path)
            if mc:
                craving_id = int(mc.group(1))
                data = self._parse_craving_payload()
                if data is None:
                    return
                updated = storage.update_craving(craving_id=craving_id, **data)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Envie introuvable"})
                    return
                self._send_json(HTTPStatus.OK, updated)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ressource introuvable"})

        def do_DELETE(self) -> None:
            if not self._require_local_origin():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            mc = re.match(r"^/api/cravings/(\d+)$", path)
            if mc:
                craving_id = int(mc.group(1))
                deleted_craving = storage.delete_craving(craving_id)
                if deleted_craving is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Envie introuvable"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": craving_id, "craving": deleted_craving})
                return

            if path == "/api/demo":
                deleted = storage.delete_demo_data()
                self._send_json(HTTPStatus.OK, {"deleted": deleted})
                return

            if path == "/api/entries":
                qs = parse_qs(parsed.query)
                confirm_personal = qs.get("confirm_personal", ["0"])[0] == "1"
                personal_count, demo_count = storage.count_by_kind()
                if demo_count > 0 and not confirm_personal:
                    # Garde-fou absolu : tant que des exemples sont présents, un DELETE sans
                    # confirmation explicite ne supprime JAMAIS les données personnelles.
                    deleted = storage.delete_demo_data()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "deleted": deleted,
                            "scope": "demo_only",
                            "personal_preserved": personal_count,
                        },
                    )
                    return
                deleted = storage.delete_all()
                self._send_json(
                    HTTPStatus.OK,
                    {"deleted": deleted, "scope": "all", "personal_preserved": 0},
                )
                return

            m = re.match(r"^/api/entries/(\d+)$", path)
            if m:
                entry_id = int(m.group(1))
                deleted_entry = storage.delete_entry(entry_id)
                if deleted_entry is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Entrée introuvable"})
                    return
                self._send_json(HTTPStatus.OK, {"deleted": entry_id, "entry": deleted_entry})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ressource introuvable"})

    return DashboardHandler


def find_app_icon() -> Path | None:
    """Recherche l'icône de l'application selon le mode d'exécution."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.extend([Path(meipass) / "icon.ico", Path(meipass) / "icon.png"])
    script_dir = Path(__file__).resolve().parent
    candidates.extend(
        [
            script_dir / "icon.png",
            script_dir / "icon.ico",
            Path("/usr/share/icons/hicolor/256x256/apps/suivi-conso.png"),
        ]
    )
    for c in candidates:
        if c.is_file():
            return c
    return None


def get_webview_storage_dir(db_path: Path) -> Path:
    """Dossier persistant pour le cache / localStorage de la fenêtre intégrée."""
    is_appimage = bool(os.environ.get("APPIMAGE") or os.environ.get("APPDIR"))
    if (
        getattr(sys, "frozen", False)
        or is_appimage
        or (
            sys.platform.startswith("linux")
            and str(Path(__file__).resolve().parent).startswith(("/usr/", "/opt/"))
        )
    ):
        return db_path.parent / "webview"
    return db_path.parent / ".suivi_conso_webview"


def show_fatal_error(message: str, title: str = "Suivi Conso — Erreur") -> None:
    """Affiche une erreur lisible même sans console (mode fenêtre intégrée)."""
    if sys.stderr is not None:
        try:
            print(message, file=sys.stderr)
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
            return
        except Exception:
            pass
    if sys.platform.startswith("linux"):
        try:
            import gi

            gi.require_version("Gtk", "3.0")
            from gi.repository import Gtk

            dialog = Gtk.MessageDialog(
                transient_for=None,
                flags=0,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=title,
            )
            dialog.format_secondary_text(message)
            dialog.run()
            dialog.destroy()
        except Exception:
            pass


def run_linux_webkit_window(
    url: str,
    icon_path: Path | None,
    storage_dir: Path,
    debug: bool = False,
) -> bool:
    """Ouvre le tableau de bord dans une fenêtre GTK3 + WebKit2 native (sans navigateur externe)."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        webkit_ver = None
        for ver in ("4.1", "4.0"):
            try:
                gi.require_version("WebKit2", ver)
                webkit_ver = ver
                break
            except ValueError:
                continue
        if webkit_ver is None:
            return False
        from gi.repository import GLib, Gdk, Gtk, WebKit2
    except Exception:
        return False

    storage_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = storage_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    GLib.set_prgname("suivi-conso")
    GLib.set_application_name("Suivi Conso")

    window = Gtk.Window(title="Suivi Conso")
    window.set_default_size(1340, 860)
    window.set_size_request(720, 520)
    window.set_position(Gtk.WindowPosition.CENTER)
    window.set_role("suivi-conso")
    if icon_path is not None and icon_path.suffix.lower() == ".png":
        try:
            window.set_icon_from_file(str(icon_path))
        except Exception:
            pass

    data_manager = WebKit2.WebsiteDataManager(
        base_data_directory=str(storage_dir),
        base_cache_directory=str(cache_dir),
    )
    web_context = WebKit2.WebContext.new_with_website_data_manager(data_manager)

    default_download_dir = (
        GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        or str(Path.home())
    )
    dialog_state: dict[str, Any] = {"last_dir": default_download_dir}
    active_downloads: set[Any] = set()
    webview_ref: dict[str, Any] = {"wv": None}

    def run_js(script: str) -> None:
        wv = webview_ref.get("wv")
        if wv is None:
            return
        try:
            if hasattr(wv, "evaluate_javascript"):
                wv.evaluate_javascript(script, -1, None, None, None, None, None)
            elif hasattr(wv, "run_javascript"):
                wv.run_javascript(script, None, None, None)
        except Exception:
            pass

    def notify_js_download(ok: bool, message: str) -> None:
        ok_lit = "true" if ok else "false"
        msg_lit = json.dumps(message, ensure_ascii=False)
        run_js(
            f"if (window.__onNativeDownloadDone) window.__onNativeDownloadDone({ok_lit}, {msg_lit});"
        )

    def _add_save_filters(dialog: Any, filename: str) -> None:
        lower = filename.lower()
        if lower.endswith(".csv"):
            flt = Gtk.FileFilter()
            flt.set_name("Fichiers CSV (*.csv)")
            flt.add_pattern("*.csv")
            dialog.add_filter(flt)
        elif lower.endswith(".json"):
            flt = Gtk.FileFilter()
            flt.set_name("Fichiers JSON (*.json)")
            flt.add_pattern("*.json")
            dialog.add_filter(flt)
        elif lower.endswith((".db", ".sqlite", ".sqlite3")):
            flt = Gtk.FileFilter()
            flt.set_name("Bases SQLite (*.db, *.sqlite)")
            for pat in ("*.db", "*.sqlite", "*.sqlite3"):
                flt.add_pattern(pat)
            dialog.add_filter(flt)
        all_flt = Gtk.FileFilter()
        all_flt.set_name("Tous les fichiers")
        all_flt.add_pattern("*")
        dialog.add_filter(all_flt)

    def on_download_started(_ctx: Any, download: Any) -> None:
        active_downloads.add(download)
        state = {"decided": False, "cancelled": False, "chosen_name": ""}

        def on_decide_destination(dl: Any, suggested_filename: str) -> bool:
            if state["decided"]:
                return True
            state["decided"] = True

            fallback_name = ""
            try:
                resp = dl.get_response()
                if resp is not None:
                    fallback_name = str(resp.get_suggested_filename() or "")
            except Exception:
                fallback_name = ""
            default_name = (suggested_filename or fallback_name or "export").strip() or "export"

            dialog = Gtk.FileChooserDialog(
                title="Enregistrer le fichier",
                parent=window,
                action=Gtk.FileChooserAction.SAVE,
            )
            dialog.set_modal(True)
            dialog.add_buttons(
                Gtk.STOCK_CANCEL,
                Gtk.ResponseType.CANCEL,
                Gtk.STOCK_SAVE,
                Gtk.ResponseType.ACCEPT,
            )
            dialog.set_do_overwrite_confirmation(True)
            last_dir = dialog_state.get("last_dir")
            if last_dir and os.path.isdir(last_dir):
                dialog.set_current_folder(last_dir)
            dialog.set_current_name(default_name)
            _add_save_filters(dialog, default_name)

            response = dialog.run()
            chosen_uri = None
            chosen_path = None
            chosen_dir = None
            if response == Gtk.ResponseType.ACCEPT:
                chosen_uri = dialog.get_uri()
                chosen_path = dialog.get_filename()
                chosen_dir = dialog.get_current_folder()
            dialog.destroy()

            if chosen_dir and os.path.isdir(chosen_dir):
                dialog_state["last_dir"] = chosen_dir
            if not chosen_uri and chosen_path:
                chosen_uri = Path(chosen_path).resolve().as_uri()

            if chosen_uri:
                state["chosen_name"] = os.path.basename(chosen_path) if chosen_path else default_name
                if hasattr(dl, "set_allow_overwrite"):
                    dl.set_allow_overwrite(True)
                dl.set_destination(chosen_uri)
            else:
                state["cancelled"] = True
                dl.cancel()
            return True

        def on_finished(dl: Any) -> None:
            active_downloads.discard(dl)
            if not state["cancelled"]:
                name = state["chosen_name"] or "export"
                notify_js_download(True, f"Fichier enregistré : {name}")

        def on_failed(dl: Any, error: Any) -> None:
            active_downloads.discard(dl)
            if state["cancelled"]:
                return
            err_text = str(error or "")
            if "cancel" in err_text.lower():
                return
            notify_js_download(False, f"Échec de l'export : {err_text or 'erreur inconnue'}")

        download.connect("decide-destination", on_decide_destination)
        download.connect("finished", on_finished)
        download.connect("failed", on_failed)

    web_context.connect("download-started", on_download_started)

    ZOOM_MIN = 0.5
    ZOOM_MAX = 3.0
    ZOOM_STEP = 0.1
    zoom_prefs_path = storage_dir / "zoom.json"

    def clamp_zoom(value: float) -> float:
        return round(max(ZOOM_MIN, min(ZOOM_MAX, float(value))), 2)

    def load_saved_zoom() -> float:
        try:
            data = json.loads(zoom_prefs_path.read_text(encoding="utf-8"))
            val = float(data.get("zoom", 1.0)) if isinstance(data, dict) else 1.0
            if math.isfinite(val):
                return clamp_zoom(val)
        except Exception:
            pass
        return 1.0

    def save_zoom(value: float) -> None:
        try:
            zoom_prefs_path.write_text(json.dumps({"zoom": clamp_zoom(value)}), encoding="utf-8")
        except Exception:
            pass

    ucm = WebKit2.UserContentManager()
    has_zoom_bridge = False
    try:
        has_zoom_bridge = bool(ucm.register_script_message_handler("suiviConsoZoom"))
    except Exception:
        has_zoom_bridge = False

    if has_zoom_bridge:
        webview = WebKit2.WebView(web_context=web_context, user_content_manager=ucm)
    else:
        webview = WebKit2.WebView.new_with_context(web_context)
    webview_ref["wv"] = webview

    def on_run_file_chooser(_wv: Any, request: Any) -> bool:
        allow_multiple = False
        try:
            allow_multiple = bool(request.get_select_multiple())
        except Exception:
            allow_multiple = False

        dialog = Gtk.FileChooserDialog(
            title="Choisir un fichier à importer",
            parent=window,
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.set_modal(True)
        dialog.set_select_multiple(allow_multiple)
        dialog.add_buttons(
            Gtk.STOCK_CANCEL,
            Gtk.ResponseType.CANCEL,
            Gtk.STOCK_OPEN,
            Gtk.ResponseType.ACCEPT,
        )
        last_dir = dialog_state.get("last_dir")
        if last_dir and os.path.isdir(last_dir):
            dialog.set_current_folder(last_dir)

        data_flt = Gtk.FileFilter()
        data_flt.set_name("Sauvegardes Suivi Conso (*.json, *.db)")
        for pat in ("*.json", "*.db", "*.sqlite", "*.sqlite3"):
            data_flt.add_pattern(pat)
        dialog.add_filter(data_flt)

        all_flt = Gtk.FileFilter()
        all_flt.set_name("Tous les fichiers")
        all_flt.add_pattern("*")
        dialog.add_filter(all_flt)

        response = dialog.run()
        chosen_files: list[str] = []
        chosen_dir = None
        if response == Gtk.ResponseType.ACCEPT:
            chosen_files = list(dialog.get_filenames() or [])
            chosen_dir = dialog.get_current_folder()
        dialog.destroy()

        if chosen_dir and os.path.isdir(chosen_dir):
            dialog_state["last_dir"] = chosen_dir

        if chosen_files:
            request.select_files(chosen_files)
        else:
            request.cancel()
        return True

    webview.connect("run-file-chooser", on_run_file_chooser)

    settings = webview.get_settings()
    settings.set_enable_javascript(True)
    settings.set_enable_developer_extras(bool(debug))
    settings.set_enable_smooth_scrolling(True)

    # Fond sombre par défaut pour éviter un flash blanc au démarrage
    rgba = Gdk.RGBA()
    if rgba.parse("#09090b"):
        webview.set_background_color(rgba)

    zoom_state = {"level": load_saved_zoom(), "scroll_accum": 0.0}
    webview.set_zoom_level(zoom_state["level"])

    def sync_zoom_to_js() -> None:
        pct = int(round(zoom_state["level"] * 100))
        run_js(f"if (window.__syncNativeZoom) window.__syncNativeZoom({pct});")

    def apply_zoom(target_level: float) -> None:
        clamped = clamp_zoom(target_level)
        zoom_state["level"] = clamped
        webview.set_zoom_level(clamped)
        save_zoom(clamped)
        sync_zoom_to_js()

    def handle_zoom_action(action: str) -> None:
        if action == "in":
            apply_zoom(zoom_state["level"] + ZOOM_STEP)
        elif action == "out":
            apply_zoom(zoom_state["level"] - ZOOM_STEP)
        elif action == "reset":
            apply_zoom(1.0)
        else:
            try:
                val = float(action)
                if math.isfinite(val):
                    apply_zoom(val)
            except (TypeError, ValueError):
                pass

    if has_zoom_bridge:
        def on_zoom_message(_ucm: Any, js_result: Any) -> None:
            action = ""
            try:
                if hasattr(js_result, "get_js_value"):
                    action = js_result.get_js_value().to_string()
                elif hasattr(js_result, "get_value"):
                    action = js_result.get_value().to_string()
            except Exception:
                action = ""
            handle_zoom_action(str(action or "").strip().lower())

        ucm.connect("script-message-received::suiviConsoZoom", on_zoom_message)

    def on_load_changed(_wv: Any, load_event: Any) -> None:
        if load_event == WebKit2.LoadEvent.FINISHED:
            sync_zoom_to_js()

    webview.connect("load-changed", on_load_changed)

    def on_scroll(_wv: Any, event: Any) -> bool:
        if not (event.state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if event.direction == Gdk.ScrollDirection.UP:
            apply_zoom(zoom_state["level"] + ZOOM_STEP)
            return True
        if event.direction == Gdk.ScrollDirection.DOWN:
            apply_zoom(zoom_state["level"] - ZOOM_STEP)
            return True
        if event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = event.get_scroll_deltas()
            if ok and dy != 0:
                zoom_state["scroll_accum"] += dy
                if abs(zoom_state["scroll_accum"]) >= 0.5:
                    if zoom_state["scroll_accum"] < 0:
                        apply_zoom(zoom_state["level"] + ZOOM_STEP)
                    else:
                        apply_zoom(zoom_state["level"] - ZOOM_STEP)
                    zoom_state["scroll_accum"] = 0.0
            return True
        return False

    webview.connect("scroll-event", on_scroll)

    window.add(webview)
    window.connect("destroy", Gtk.main_quit)

    def on_key_press(_win: Any, event: Any) -> bool:
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if not ctrl:
            return False
        if event.keyval in (Gdk.KEY_q, Gdk.KEY_Q, Gdk.KEY_w, Gdk.KEY_W):
            window.destroy()
            return True
        if event.keyval in (Gdk.KEY_r, Gdk.KEY_R):
            webview.reload()
            return True
        if event.keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            apply_zoom(zoom_state["level"] + ZOOM_STEP)
            return True
        if event.keyval in (Gdk.KEY_minus, Gdk.KEY_underscore, Gdk.KEY_KP_Subtract):
            apply_zoom(zoom_state["level"] - ZOOM_STEP)
            return True
        if event.keyval in (Gdk.KEY_0, Gdk.KEY_agrave, Gdk.KEY_KP_0):
            apply_zoom(1.0)
            return True
        return False

    window.connect("key-press-event", on_key_press)
    webview.load_uri(url)
    window.show_all()
    Gtk.main()
    return True


def run_windows_app_window(url: str, storage_dir: Path) -> bool:
    """Repli Windows : ouvre une fenêtre dédiée sans barre d'adresse ni onglets via Edge/Chrome."""
    if sys.platform != "win32":
        return False
    candidates: list[Path] = []
    for name in ("msedge.exe", "chrome.exe", "brave.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    env_roots = [
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramFiles"),
        os.environ.get("LOCALAPPDATA"),
    ]
    rel_paths = [
        ("Microsoft", "Edge", "Application", "msedge.exe"),
        ("Google", "Chrome", "Application", "chrome.exe"),
        ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ]
    for root in env_roots:
        if not root:
            continue
        for parts in rel_paths:
            p = Path(root).joinpath(*parts)
            if p.is_file() and p not in candidates:
                candidates.append(p)
    if not candidates:
        return False

    profile_dir = storage_dir / "app_window_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(candidates[0]),
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--new-window",
        "--window-size=1340,860",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc.wait()
    return True


def write_startup_log(storage_dir: Path | None, text: str) -> Path | None:
    """Écrit un journal de diagnostic lisible en cas d'erreur de lancement."""
    target_dir = storage_dir
    if target_dir is None:
        if sys.platform == "win32":
            base = Path(
                os.environ.get("LOCALAPPDATA")
                or os.environ.get("APPDATA")
                or (Path.home() / "AppData" / "Local")
            )
            target_dir = base / "SuiviConso"
        else:
            target_dir = Path.home() / ".local" / "share" / "suivi-conso"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        log_path = target_dir / "startup.log"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{stamp}] {text.rstrip()}\n")
        return log_path
    except Exception:
        return None


def run_pywebview_window(
    url: str,
    icon_path: Path | None,
    storage_dir: Path,
    debug: bool = False,
) -> bool:
    """Ouvre le tableau de bord via pywebview (Edge WebView2 sous Windows)."""
    import webview

    storage_dir.mkdir(parents=True, exist_ok=True)
    try:
        if hasattr(webview, "settings") and isinstance(webview.settings, dict):
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    except Exception:
        pass

    webview.create_window(
        title="Suivi Conso",
        url=url,
        width=1340,
        height=860,
        min_size=(720, 520),
        background_color="#09090b",
    )
    start_kwargs: dict[str, Any] = {
        "private_mode": False,
        "storage_path": str(storage_dir),
        "debug": bool(debug),
    }
    if sys.platform == "win32":
        # Sur Windows, forcer edgechromium et laisser WinForms utiliser l'icône intégrée de l'EXE
        start_kwargs["gui"] = "edgechromium"
    elif icon_path is not None:
        start_kwargs["icon"] = str(icon_path)
    try:
        webview.start(**start_kwargs)
    except TypeError:
        start_kwargs.pop("icon", None)
        start_kwargs.pop("gui", None)
        webview.start(**start_kwargs)
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dashboard local de suivi personnel de consommation.")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Port local (défaut : {DEFAULT_PORT}, bascule automatique sur le port libre suivant si occupé)",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"Chemin de la base SQLite (défaut : {DEFAULT_DB})")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Ouvrir dans le navigateur web externe au lieu de la fenêtre intégrée",
    )
    parser.add_argument("--no-browser", action="store_true", help="Mode serveur seul (sans fenêtre ni navigateur)")
    parser.add_argument("--debug", action="store_true", help="Afficher les logs HTTP détaillés / outils développeur")
    return parser.parse_args()


def bind_server(host: str, requested_port: int | None, handler: Any) -> tuple[ReusableThreadingHTTPServer, int]:
    if requested_port is not None:
        try:
            return ReusableThreadingHTTPServer((host, requested_port), handler), requested_port
        except OSError as err:
            if err.errno == errno.EADDRINUSE:
                cmd_name = Path(sys.argv[0]).name if sys.argv else "suivi-conso"
                launch_hint = cmd_name if getattr(sys, "frozen", False) else f"python3 {cmd_name}"
                show_fatal_error(
                    f"Erreur : le port {requested_port} est déjà utilisé par une autre instance.\n"
                    f"Fermez l'instance existante ou relancez avec un autre port, "
                    f"par exemple : {launch_hint} --port {requested_port + 1}",
                )
                sys.exit(1)
            raise

    last_err: OSError | None = None
    for port in range(DEFAULT_PORT, DEFAULT_PORT + 21):
        try:
            server = ReusableThreadingHTTPServer((host, port), handler)
            if port != DEFAULT_PORT:
                print(f"Note : le port {DEFAULT_PORT} est déjà occupé, démarrage automatique sur le port {port}.")
            return server, port
        except OSError as err:
            if err.errno == errno.EADDRINUSE:
                last_err = err
                continue
            raise

    show_fatal_error(
        f"Erreur : aucun port libre trouvé entre {DEFAULT_PORT} et {DEFAULT_PORT + 20}."
        + (f" ({last_err})" if last_err else ""),
    )
    sys.exit(1)


def main() -> None:
    if sys.platform == "win32":
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
    args = parse_args()
    storage = Storage(args.db)
    handler = make_handler(storage, debug=args.debug)
    server, bound_port = bind_server(DEFAULT_HOST, args.port, handler)
    url = f"http://{DEFAULT_HOST}:{bound_port}/"

    if sys.stdout is not None:
        try:
            print(f"Dashboard lancé sur {url}")
            print(f"Base locale : {storage.db_path}")
            if args.debug:
                print("Mode debug actif : logs HTTP activés.")
        except Exception:
            pass

    use_window = not args.browser and not args.no_browser
    if use_window:
        import traceback

        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        icon_path = find_app_icon()
        storage_dir = get_webview_storage_dir(storage.db_path)
        opened = False
        window_err: str | None = None
        try:
            if sys.platform.startswith("linux"):
                opened = run_linux_webkit_window(url, icon_path, storage_dir, debug=args.debug)
            if not opened:
                try:
                    opened = run_pywebview_window(url, icon_path, storage_dir, debug=args.debug)
                except Exception:
                    window_err = traceback.format_exc()
                    write_startup_log(storage.db_path.parent, f"pywebview failed:\n{window_err}")
                    if sys.platform == "win32":
                        opened = run_windows_app_window(url, storage_dir)
        except Exception:
            window_err = traceback.format_exc()
            write_startup_log(storage.db_path.parent, f"window startup failed:\n{window_err}")
            opened = False
        finally:
            try:
                server.shutdown()
            except Exception:
                pass
            server.server_close()

        if opened:
            return

        log_path = write_startup_log(
            storage.db_path.parent,
            window_err or "Aucun moteur de fenêtre intégrée disponible.",
        )
        detail = f"\n\nJournal : {log_path}" if log_path else ""
        show_fatal_error(
            "Impossible d'ouvrir la fenêtre intégrée (WebKit2GTK / WebView2)."
            + detail
            + "\nVous pouvez aussi lancer l'application avec l'option --browser.",
        )
        sys.exit(1)

    if sys.stdout is not None:
        try:
            print("Appuyez sur Ctrl+C pour arrêter.")
        except Exception:
            pass

    if args.browser:
        threading.Timer(0.4, lambda: open_browser_quietly(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if sys.stdout is not None:
            print("\nArrêt du serveur.")
    finally:
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        import traceback

        tb = traceback.format_exc()
        log_path = write_startup_log(None, f"Unhandled fatal error:\n{tb}")
        msg = "Une erreur inattendue est survenue au démarrage."
        if log_path:
            msg += f"\n\nJournal : {log_path}"
        show_fatal_error(msg)
        sys.exit(1)
