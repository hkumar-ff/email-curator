import base64
import io
import json
import os
import re
import subprocess
import secrets as _secrets
import threading
import shutil
import sqlite3
import smtplib
import ssl
import tempfile
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
import requests as _requests
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, date as _date, timedelta, timezone as _tz

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    def _make_tz(name):
        try:    return ZoneInfo(name)
        except ZoneInfoNotFoundError: return _tz.utc
except ImportError:
    # Fallback: UTC only (install tzdata for proper timezone support)
    def _make_tz(_name): return _tz.utc

from flask import (
    Flask, render_template, request, jsonify,
    redirect, url_for, send_from_directory, session,
)
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)

_key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".secret_key")
if not os.path.exists(_key_file):
    with open(_key_file, "w") as _f:
        _f.write(_secrets.token_hex(32))
with open(_key_file) as _f:
    app.secret_key = _f.read().strip()

DB_PATH        = os.path.join(os.path.dirname(os.path.abspath(__file__)), "emails.db")
PROPOSALS_DIR  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "proposals")
os.makedirs(PROPOSALS_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {".ppt", ".pptx"}

login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to access this page."


# ── Jinja globals / context processor ────────────────────────────────────────

@app.context_processor
def inject_template_globals():
    return {
        "today_str":    _date.today().isoformat(),
        "country_list": COUNTRY_LIST,
    }


# ── Jinja filter ──────────────────────────────────────────────────────────────

@app.template_filter("date_display")
def date_display(value):
    if not value:
        return "—"
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").strftime("%m/%d/%Y")
    except Exception:
        return value


# ── User model ────────────────────────────────────────────────────────────────

class User(UserMixin):
    def __init__(self, id, email, name, password_hash, role="Account Manager"):
        self.id = id
        self.email = email
        self.name = name
        self.password_hash = password_hash
        self.role = role


@login_manager.user_loader
def load_user(user_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    if row:
        return User(row["id"], row["email"], row["name"], row["password_hash"],
                    row["role"] or "Account Manager")
    return None


# ── DB helpers ────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def query_distinct(column):
    conn = get_db()
    rows = conn.execute(
        f"SELECT DISTINCT {column} FROM emails ORDER BY {column}"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


_ROLE_SEEDS = {
    "kvaswani@controlcase.com":  "Administrator",
    "hakumar@controlcase.com":   "Account Manager",
    "asedwards@controlcase.com": "Account Manager",
}


def ensure_user_work_hours():
    conn = get_db()
    existing = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    migrations = [
        ("work_start",       "TEXT DEFAULT '09:00'"),
        ("work_end",         "TEXT DEFAULT '17:00'"),
        ("work_days",        "TEXT DEFAULT 'Mon,Tue,Wed,Thu,Fri'"),
        ("timezone",         "TEXT DEFAULT 'America/New_York'"),
        ("calendar_ics_url",  "TEXT"),
        ("calendar_link_text","TEXT"),
        ("calendar_link_url", "TEXT"),
        ("salesforce_id",     "TEXT"),
        ("work_email",        "TEXT"),
        ("role",              "TEXT DEFAULT 'Account Manager'"),
        ("preferences",       "TEXT"),
        ("smtp_host",         "TEXT DEFAULT 'smtp.office365.com'"),
        ("smtp_port",         "TEXT DEFAULT '587'"),
        ("smtp_password",     "TEXT"),
        ("ms_client_id",      "TEXT"),
        ("ms_tenant_id",      "TEXT"),
        ("ms_client_secret",  "TEXT"),
        ("ms_refresh_token",  "TEXT"),
        ("download_folder",   "TEXT"),
    ]
    for col, definition in migrations:
        if col not in existing:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")
    # Seed roles for known accounts
    for email, role in _ROLE_SEEDS.items():
        conn.execute("UPDATE users SET role=? WHERE LOWER(email)=?", (role, email))
    conn.commit()
    conn.close()


ensure_user_work_hours()


def ensure_emails_table():
    """Add columns to the emails table that init_db.py did not create."""
    conn = get_db()
    existing = {r[1] for r in conn.execute("PRAGMA table_info(emails)").fetchall()}
    migrations = [
        ("attach_proposal", "INTEGER DEFAULT 1"),
    ]
    for col, definition in migrations:
        if col not in existing:
            conn.execute(f"ALTER TABLE emails ADD COLUMN {col} {definition}")
    conn.commit()
    conn.close()


ensure_emails_table()


def ensure_leads_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name            TEXT NOT NULL,
            last_name             TEXT NOT NULL,
            company_name          TEXT,
            email                 TEXT,
            lead_comments         TEXT,
            lead_form_request     TEXT,
            proposal_filename     TEXT,
            lead_bdr              TEXT,
            company_size          TEXT,
            lead_type             TEXT,
            readiness             TEXT,
            estimated_target_date TEXT,
            country               TEXT,
            compliance_standard   TEXT,
            region                TEXT,
            created_by            INTEGER REFERENCES users(id),
            created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Migrate existing tables that predate these columns
    existing = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    for col in ("country", "compliance_standard", "region", "received_date", "lead_status"):
        if col not in existing:
            conn.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")
    if "archived" not in existing:
        conn.execute("ALTER TABLE leads ADD COLUMN archived INTEGER DEFAULT 0")
    if "is_hot" not in existing:
        conn.execute("ALTER TABLE leads ADD COLUMN is_hot INTEGER DEFAULT 0")
    if "cc_emails" not in existing:
        conn.execute("ALTER TABLE leads ADD COLUMN cc_emails TEXT")
    if "salesforce_url" not in existing:
        conn.execute("ALTER TABLE leads ADD COLUMN salesforce_url TEXT")
    conn.commit()
    conn.close()


ensure_leads_table()


def ensure_email_sends_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_sends (
            lead_id         INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            email_id        INTEGER NOT NULL,
            sent_by         INTEGER REFERENCES users(id),
            account_manager TEXT,
            sent_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (lead_id, email_id)
        )
    """)
    existing = {r[1] for r in conn.execute("PRAGMA table_info(email_sends)").fetchall()}
    for col, defn in [("account_manager", "TEXT"), ("meeting_slots", "TEXT"),
                      ("booking_link_text", "TEXT"), ("booking_link_url", "TEXT"),
                      ("frozen_vars", "TEXT")]:
        if col not in existing:
            conn.execute(f"ALTER TABLE email_sends ADD COLUMN {col} {defn}")
    conn.commit()
    conn.close()


ensure_email_sends_table()


_BDR_SEEDS = [
    {"name": "Pedro Bedoy",    "email": "pbedoy@controlcase.com"},
    {"name": "Jaya Padwal",    "email": "jpadwal@controlcase.com"},
    {"name": "Urvashi Sharma", "email": "usharma@controlcase.com"},
    {"name": "Harish Kumar",   "email": "hakumar@controlcase.com"},
    {"name": "Brian McArdle",  "email": "bmcardle@controlcase.com"},
    {"name": "Austin Edwards", "email": "asedwards@controlcase.com"},
]


def ensure_bdrs_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bdrs (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            name  TEXT UNIQUE NOT NULL,
            email TEXT DEFAULT ''
        )
    """)
    conn.commit()
    seed_names   = [b["name"] for b in _BDR_SEEDS]
    placeholders = ",".join("?" * len(seed_names))
    conn.execute(f"DELETE FROM bdrs WHERE name NOT IN ({placeholders})", seed_names)
    for b in _BDR_SEEDS:
        conn.execute(
            "INSERT INTO bdrs (name, email) VALUES (?, ?)"
            " ON CONFLICT(name) DO UPDATE SET email=excluded.email WHERE excluded.email != ''",
            (b["name"], b["email"])
        )
    conn.commit()
    conn.close()


ensure_bdrs_table()


def ensure_variables_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS variables (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT UNIQUE NOT NULL,
            source     TEXT NOT NULL,
            field      TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


ensure_variables_table()


def ensure_schedule_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lead_email_schedule (
            lead_id      INTEGER NOT NULL,
            email_number INTEGER NOT NULL,
            sent_on      DATE,
            due_on       DATE,
            PRIMARY KEY (lead_id, email_number)
        )
    """)
    conn.commit()
    conn.close()


ensure_schedule_table()


def ensure_comments_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lead_comments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id    INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            user_id    INTEGER REFERENCES users(id),
            user_name  TEXT,
            comment    TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


ensure_comments_table()


def ensure_bulk_templates_table():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bulk_upload_templates (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            mapping    TEXT NOT NULL,
            created_by INTEGER REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


ensure_bulk_templates_table()


def _add_working_days(d, n):
    """Return date d + n working days (Mon–Fri)."""
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


# ── Derivation helpers ────────────────────────────────────────────────────────

def _resolve_range(s):
    s = s.strip()
    m = re.match(r"less\s+than\s+(\d+)", s, re.IGNORECASE)
    if m:
        return (0, int(m.group(1)) - 1)
    m = re.match(r"more\s+than\s+(\d+)", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)) + 1, float("inf"))
    m = re.search(r"(\d+)\s+to\s+(\d+)", s, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = re.match(r"^(\d+)$", s)
    if m:
        return (int(m.group(1)), int(m.group(1)))
    return None


def derive_company_size(text):
    text = text or ""
    assets_r = emp_r = None
    m = re.search(r"Assets\s*:\s*([^,\n]+)", text, re.IGNORECASE)
    if m:
        assets_r = _resolve_range(m.group(1))
    m = re.search(r"Employees\s*:\s*([^,\n]+)", text, re.IGNORECASE)
    if m:
        emp_r = _resolve_range(m.group(1))

    if assets_r and assets_r[1] < 50:
        return "Small"
    if emp_r and emp_r[1] < 25:
        return "Small"

    am = assets_r and assets_r[0] >= 51 and assets_r[1] <= 250
    em = emp_r and emp_r[0] >= 26 and emp_r[1] <= 100
    if am or em:
        return "Medium"

    if assets_r or emp_r:
        return "Large"
    return ""


def derive_readiness(text):
    text = text or ""
    m = re.search(r"Requirement\s+Ready\s*:\s*([\d.]+)\s*%", text, re.IGNORECASE)
    if m:
        return "Ready" if float(m.group(1)) > 60 else "Not Ready"
    return ""


def derive_lead_type(text):
    text = text or ""
    if "However, they were blocked" in text:
        return "Medium-Intent"
    if "This user was successful in creating an account." in text:
        return "High-Intent"
    if "completed an additional assessment" in text:
        return "High-Intent"
    if "Assistance required" in text:
        return "Standard-Intent"
    if text.strip():
        return "Standard-Intent"
    return ""


_CERT_MAP = {
    "cmmc":      "CMMC",
    "iso 27001": "ISO 27001",
    "iso27001":  "ISO 27001",
    "iso-27001": "ISO 27001",
    "pci dss":   "PCI DSS",
    "pci-dss":   "PCI DSS",
    "pcidss":    "PCI DSS",
    "soc 2":     "SOC 2",
    "soc2":      "SOC 2",
    "soc-2":     "SOC 2",
}

def derive_compliance_standard(text):
    text = text or ""
    m = re.search(r"Certification\s*:\s*([^,\n]+)", text, re.IGNORECASE)
    if not m:
        return ""
    raw = m.group(1).strip()
    key = raw.lower()
    if key in _CERT_MAP:
        return _CERT_MAP[key]
    for k, v in _CERT_MAP.items():
        if k in key:
            return v
    return raw   # return as-is if unrecognised


_US_NAMES = {
    "us", "usa", "u.s.", "u.s.a.", "united states", "united states of america", "america",
}

_EUROPEAN = {
    "albania", "andorra", "austria", "belarus", "belgium", "bosnia", "herzegovina",
    "bulgaria", "croatia", "cyprus", "czech republic", "czechia", "denmark",
    "estonia", "finland", "france", "germany", "greece", "hungary", "iceland",
    "ireland", "italy", "kosovo", "latvia", "liechtenstein", "lithuania",
    "luxembourg", "malta", "moldova", "monaco", "montenegro", "netherlands",
    "north macedonia", "norway", "poland", "portugal", "romania", "russia",
    "san marino", "serbia", "slovakia", "slovenia", "spain", "sweden",
    "switzerland", "ukraine", "united kingdom", "uk", "great britain",
    "england", "scotland", "wales", "northern ireland", "vatican city",
}

_NORTH_AMERICAN = {
    "canada", "mexico", "guatemala", "belize", "honduras", "el salvador",
    "nicaragua", "costa rica", "panama", "cuba", "jamaica", "haiti",
    "dominican republic", "puerto rico", "trinidad and tobago", "barbados",
    "bahamas", "grenada", "saint lucia",
}

_WESTERN = _US_NAMES | _EUROPEAN | _NORTH_AMERICAN

def derive_region(country):
    if not country or not country.strip():
        return ""
    c = country.strip().lower()
    if c in _WESTERN:
        return "US"
    # partial match (e.g. "United Kingdom of …", "Republic of Ireland")
    for name in _WESTERN:
        if name in c or c in name:
            return "US"
    return "International"


# ── Calendar / ICS helpers ────────────────────────────────────────────────────

# Windows timezone name → IANA name (Outlook/Exchange ICS exports use Windows names)
_WIN_TZ_MAP = {
    "Eastern Standard Time":          "America/New_York",
    "Central Standard Time":          "America/Chicago",
    "Mountain Standard Time":         "America/Denver",
    "US Mountain Standard Time":      "America/Phoenix",
    "Pacific Standard Time":          "America/Los_Angeles",
    "Alaskan Standard Time":          "America/Anchorage",
    "Hawaiian Standard Time":         "Pacific/Honolulu",
    "Atlantic Standard Time":         "America/Halifax",
    "Canada Central Standard Time":   "America/Regina",
    "SA Pacific Standard Time":       "America/Bogota",
    "GMT Standard Time":              "Europe/London",
    "Romance Standard Time":          "Europe/Paris",
    "W. Europe Standard Time":        "Europe/Berlin",
    "Central European Standard Time": "Europe/Warsaw",
    "FLE Standard Time":              "Europe/Helsinki",
    "GTB Standard Time":              "Europe/Athens",
    "Russian Standard Time":          "Europe/Moscow",
    "India Standard Time":            "Asia/Kolkata",
    "China Standard Time":            "Asia/Shanghai",
    "Tokyo Standard Time":            "Asia/Tokyo",
    "Korea Standard Time":            "Asia/Seoul",
    "AUS Eastern Standard Time":      "Australia/Sydney",
    "E. Australia Standard Time":     "Australia/Brisbane",
    "New Zealand Standard Time":      "Pacific/Auckland",
    "Arab Standard Time":             "Asia/Riyadh",
    "Arabian Standard Time":          "Asia/Dubai",
    "Israel Standard Time":           "Asia/Jerusalem",
    "South Africa Standard Time":     "Africa/Johannesburg",
    "Singapore Standard Time":        "Asia/Singapore",
    "SE Asia Standard Time":          "Asia/Bangkok",
}


def _ics_tzid_to_iana(tzid):
    return _WIN_TZ_MAP.get(tzid, tzid)


def _parse_ics_dt(raw, tzid=None):
    """Parse an ICS DTSTART/DTEND value into a timezone-aware UTC datetime.

    tzid: optional TZID parameter value from the property line.
    Non-UTC local times with a TZID are converted to UTC; without TZID they
    are assumed UTC (ICS spec ambiguity, but safest default).
    """
    raw = raw.strip()
    try:
        if len(raw) == 8:                       # DATE only: YYYYMMDD
            d = datetime.strptime(raw, "%Y%m%d")
            return d.replace(tzinfo=_tz.utc)
        if raw.endswith("Z"):
            return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=_tz.utc)
        dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
        if tzid:
            tz = _make_tz(_ics_tzid_to_iana(tzid))
            return dt.replace(tzinfo=tz).astimezone(_tz.utc)
        return dt.replace(tzinfo=_tz.utc)
    except Exception:
        return None


def fetch_calendar_events(ics_url):
    """
    Fetch an ICS URL and return a list of event dicts:
      {summary, start (datetime UTC), end (datetime UTC)}
    Raises ValueError on network / parse errors.
    """
    raw = None

    # ── Attempt 1: direct HTTP fetch ─────────────────────────────────────────
    try:
        resp = _requests.get(
            ics_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "text/calendar, text/plain, */*",
            },
            timeout=15,
            allow_redirects=True,
        )
        if resp.ok and "BEGIN:VCALENDAR" in resp.text:
            raw = resp.text
    except Exception:
        pass

    if not raw:
        raise ValueError(f"Could not fetch calendar: URL returned no ICS data")

    # Unfold continuation lines (ICS spec: CRLF + SPACE/TAB = continuation)
    raw = re.sub(r"\r?\n[ \t]", "", raw)

    events = []
    for m in re.finditer(r"BEGIN:VEVENT(.*?)END:VEVENT", raw, re.DOTALL):
        block = m.group(1)

        def prop(name, blk=block):
            hit = re.search(rf"^{name}[^:\n]*:(.+)$", blk, re.MULTILINE)
            return hit.group(1).strip() if hit else ""

        def prop_with_tzid(name, blk=block):
            """Return (value, tzid_or_None) for DTSTART/DTEND lines."""
            hit = re.search(rf"^{name}((?:;[^:\n]*)?):(.+)$", blk, re.MULTILINE)
            if not hit:
                return "", None
            params_str = hit.group(1) or ""
            value      = hit.group(2).strip()
            tzid_match = re.search(r"TZID=([^;:]+)", params_str)
            tzid       = tzid_match.group(1).strip() if tzid_match else None
            return value, tzid

        dtstart_val, dtstart_tzid = prop_with_tzid("DTSTART")
        dtend_val,   dtend_tzid   = prop_with_tzid("DTEND")
        dtstart = _parse_ics_dt(dtstart_val, tzid=dtstart_tzid)
        dtend   = _parse_ics_dt(dtend_val,   tzid=dtend_tzid)
        if dtstart is None:
            continue
        events.append({
            "summary": prop("SUMMARY") or "(busy)",
            "start":   dtstart,
            "end":     dtend or dtstart,
        })

    return events


# ── Meeting-slot helpers ──────────────────────────────────────────────────────

_DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _parse_hm(s):
    try:
        h, m = (s or "09:00").split(":")
        return int(h), int(m)
    except Exception:
        return 9, 0


def _round_up_30(dt):
    """Advance dt to the next 30-minute boundary (or stay if already on one)."""
    excess = dt.minute % 30
    if excess == 0 and dt.second == 0:
        return dt.replace(microsecond=0)
    return (dt + timedelta(minutes=30 - excess)).replace(second=0, microsecond=0)


# Full sorted country list for dropdown
COUNTRY_LIST = [
    "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda",
    "Argentina", "Armenia", "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain",
    "Bangladesh", "Barbados", "Belarus", "Belgium", "Belize", "Benin", "Bhutan",
    "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria",
    "Burkina Faso", "Burundi", "Cabo Verde", "Cambodia", "Cameroon", "Canada",
    "Central African Republic", "Chad", "Chile", "China", "Colombia", "Comoros",
    "Congo (DRC)", "Congo (Republic)", "Costa Rica", "Croatia", "Cuba", "Cyprus",
    "Czech Republic", "Denmark", "Djibouti", "Dominica", "Dominican Republic",
    "Ecuador", "Egypt", "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia",
    "Eswatini", "Ethiopia", "Fiji", "Finland", "France", "Gabon", "Gambia", "Georgia",
    "Germany", "Ghana", "Greece", "Grenada", "Guatemala", "Guinea", "Guinea-Bissau",
    "Guyana", "Haiti", "Honduras", "Hungary", "Iceland", "India", "Indonesia", "Iran",
    "Iraq", "Ireland", "Israel", "Italy", "Jamaica", "Japan", "Jordan", "Kazakhstan",
    "Kenya", "Kiribati", "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon",
    "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania", "Luxembourg",
    "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands",
    "Mauritania", "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia",
    "Montenegro", "Morocco", "Mozambique", "Myanmar", "Namibia", "Nauru", "Nepal",
    "Netherlands", "New Zealand", "Nicaragua", "Niger", "Nigeria", "North Korea",
    "North Macedonia", "Norway", "Oman", "Pakistan", "Palau", "Panama",
    "Papua New Guinea", "Paraguay", "Peru", "Philippines", "Poland", "Portugal",
    "Qatar", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis", "Saint Lucia",
    "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Saudi Arabia",
    "Senegal", "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia",
    "Slovenia", "Solomon Islands", "Somalia", "South Africa", "South Korea",
    "South Sudan", "Spain", "Sri Lanka", "Sudan", "Suriname", "Sweden", "Switzerland",
    "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste", "Togo",
    "Tonga", "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan", "Tuvalu",
    "Uganda", "Ukraine", "United Arab Emirates", "United Kingdom", "United States",
    "Uruguay", "Uzbekistan", "Vanuatu", "Venezuela", "Vietnam", "Yemen", "Zambia",
    "Zimbabwe",
]

# Country name → primary IANA timezone
_COUNTRY_TZ = {
    # Americas
    "united states": "America/New_York", "usa": "America/New_York",
    "us": "America/New_York", "u.s.": "America/New_York",
    "canada": "America/Toronto", "mexico": "America/Mexico_City",
    "brazil": "America/Sao_Paulo", "argentina": "America/Argentina/Buenos_Aires",
    "colombia": "America/Bogota", "chile": "America/Santiago",
    "peru": "America/Lima", "venezuela": "America/Caracas",
    "ecuador": "America/Guayaquil", "bolivia": "America/La_Paz",
    "uruguay": "America/Montevideo", "paraguay": "America/Asuncion",
    # Europe
    "united kingdom": "Europe/London", "uk": "Europe/London",
    "great britain": "Europe/London", "england": "Europe/London",
    "ireland": "Europe/Dublin", "germany": "Europe/Berlin",
    "france": "Europe/Paris", "spain": "Europe/Madrid",
    "italy": "Europe/Rome", "netherlands": "Europe/Amsterdam",
    "belgium": "Europe/Brussels", "switzerland": "Europe/Zurich",
    "austria": "Europe/Vienna", "sweden": "Europe/Stockholm",
    "norway": "Europe/Oslo", "denmark": "Europe/Copenhagen",
    "finland": "Europe/Helsinki", "poland": "Europe/Warsaw",
    "portugal": "Europe/Lisbon", "czech republic": "Europe/Prague",
    "czechia": "Europe/Prague", "hungary": "Europe/Budapest",
    "romania": "Europe/Bucharest", "ukraine": "Europe/Kiev",
    "russia": "Europe/Moscow", "turkey": "Europe/Istanbul",
    "greece": "Europe/Athens", "croatia": "Europe/Zagreb",
    # Middle East / Africa
    "united arab emirates": "Asia/Dubai", "uae": "Asia/Dubai",
    "saudi arabia": "Asia/Riyadh", "israel": "Asia/Jerusalem",
    "qatar": "Asia/Qatar", "kuwait": "Asia/Kuwait",
    "bahrain": "Asia/Bahrain", "oman": "Asia/Muscat",
    "jordan": "Asia/Amman", "lebanon": "Asia/Beirut",
    "egypt": "Africa/Cairo", "south africa": "Africa/Johannesburg",
    "nigeria": "Africa/Lagos", "kenya": "Africa/Nairobi",
    "ghana": "Africa/Accra", "ethiopia": "Africa/Addis_Ababa",
    "morocco": "Africa/Casablanca", "tunisia": "Africa/Tunis",
    "algeria": "Africa/Algiers", "libya": "Africa/Tripoli",
    "senegal": "Africa/Dakar", "tanzania": "Africa/Dar_es_Salaam",
    "uganda": "Africa/Kampala", "rwanda": "Africa/Kigali",
    "cameroon": "Africa/Douala", "ivory coast": "Africa/Abidjan",
    "côte d'ivoire": "Africa/Abidjan", "mozambique": "Africa/Maputo",
    "zambia": "Africa/Lusaka", "zimbabwe": "Africa/Harare",
    # Asia / Pacific
    "india": "Asia/Kolkata", "pakistan": "Asia/Karachi",
    "bangladesh": "Asia/Dhaka", "sri lanka": "Asia/Colombo",
    "nepal": "Asia/Kathmandu", "china": "Asia/Shanghai",
    "hong kong": "Asia/Hong_Kong", "taiwan": "Asia/Taipei",
    "japan": "Asia/Tokyo", "south korea": "Asia/Seoul",
    "korea": "Asia/Seoul", "singapore": "Asia/Singapore",
    "malaysia": "Asia/Kuala_Lumpur", "thailand": "Asia/Bangkok",
    "vietnam": "Asia/Ho_Chi_Minh", "indonesia": "Asia/Jakarta",
    "philippines": "Asia/Manila", "australia": "Australia/Sydney",
    "new zealand": "Pacific/Auckland",
}


def _country_to_tz(country_name):
    if not country_name:
        return None
    tz_name = _COUNTRY_TZ.get(country_name.strip().lower())
    return _make_tz(tz_name) if tz_name else None


def _slot_is_busy(slot_s, slot_e, events):
    for ev in events:
        es, ee = ev["start"], ev["end"]
        if not (slot_e <= es or slot_s >= ee):
            return True
    return False


def _fmt_slot(s, e, lead_tz=None, am_tz=None):
    """Format a slot in the lead's local timezone when known, otherwise the
    AM's timezone. Only one timezone is shown \u2014 no dual display."""
    def _t(dt):
        h = str(int(dt.strftime("%I")))   # no leading zero
        return f"{h}:{dt.strftime('%M %p')}"
    display_tz = lead_tz or am_tz or s.tzinfo
    ds = s.astimezone(display_tz)
    de = e.astimezone(display_tz)
    tz_abbr = ds.strftime("%Z") or "UTC"
    day     = ds.strftime("%A, %B ") + str(ds.day)
    return f"{day} \u2192 {_t(ds)} \u2013 {_t(de)} ({tz_abbr})"


def find_meeting_slots(user_row, events, count=3, min_advance_h=2, lead_tz=None):
    """Return up to `count` formatted 30-min slots, one per day.

    When lead_tz differs from AM timezone, all free slots in each day are
    collected and the one closest to 9am–5pm in the lead's local time is chosen,
    so suggested times are as convenient as possible for the lead.
    """
    tz         = _make_tz(user_row.get("timezone") or "America/New_York")
    ws_h, ws_m = _parse_hm(user_row.get("work_start") or "09:00")
    we_h, we_m = _parse_hm(user_row.get("work_end")   or "17:00")
    work_days  = set((user_row.get("work_days") or "Mon,Tue,Wed,Thu,Fri").split(","))

    now_utc   = datetime.now(_tz.utc)
    now_local = now_utc.astimezone(tz)
    earliest  = _round_up_30(now_local + timedelta(hours=min_advance_h))

    ws_mins = ws_h * 60 + ws_m
    we_mins = we_h * 60 + we_m

    # Detect whether AM and lead are in genuinely different timezones.
    tz_differ = (
        lead_tz is not None
        and lead_tz.utcoffset(now_utc) != tz.utcoffset(now_utc)
    )

    # --- Helpers -----------------------------------------------------------
    def _all_free_in_day(d):
        """All free 30-min slots within the AM's work window on day d."""
        sh, sm = divmod(ws_mins, 60)
        eh, em = divmod(we_mins, 60)
        win_s = datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz)
        win_e = datetime(d.year, d.month, d.day, eh, em, tzinfo=tz)
        cand  = _round_up_30(max(win_s, earliest)) if d == earliest.date() else win_s
        result = []
        while cand + timedelta(minutes=30) <= win_e:
            cand_e = cand + timedelta(minutes=30)
            if not _slot_is_busy(cand.astimezone(_tz.utc), cand_e.astimezone(_tz.utc), events):
                result.append((cand, cand_e))
            cand += timedelta(minutes=30)
        return result

    def _lead_mins(slot_start):
        local = slot_start.astimezone(lead_tz)
        return local.hour * 60 + local.minute

    # Lead-time bands for rotation: 9 AM – 7 PM spread across 3 bands
    _LEAD_BANDS = [(9 * 60, 13 * 60), (13 * 60, 16 * 60), (16 * 60, 19 * 60)]
    _LEAD_OPEN  = 9 * 60
    _LEAD_CLOSE = 19 * 60   # 7 PM

    def _best_in_lead_band(candidates, bstart, bend):
        """Best free slot whose lead-local time falls in [bstart, bend)."""
        in_band = [p for p in candidates if bstart <= _lead_mins(p[0]) < bend]
        if not in_band:
            return None
        mid = (bstart + bend) // 2
        in_band.sort(key=lambda p: abs(_lead_mins(p[0]) - mid))
        return in_band[0]

    def _closest_to_lead_hours(candidates):
        """Fallback: prefer the earliest after-hours slot (post 7 PM lead time).
        Pre-9 AM slots are last resort — an evening slot is more courteous than
        an early-morning one from the client's perspective."""
        def _score(p):
            m = _lead_mins(p[0])
            if _LEAD_OPEN <= m < _LEAD_CLOSE:
                return (0, abs(m - 13 * 60))      # in window — prefer midday
            if m >= _LEAD_CLOSE:
                return (1, m - _LEAD_CLOSE)        # after 7 PM — prefer earliest
            return (2, _LEAD_OPEN - m)             # before 9 AM — last resort
        return min(candidates, key=_score)

    # Band-based helper (used when timezones match)
    total       = we_mins - ws_mins
    band_starts = [ws_mins + total * i // count for i in range(count)]
    band_ends   = band_starts[1:] + [we_mins]

    def _slot_in_window(d, win_start_m, win_end_m):
        sh, sm = divmod(win_start_m, 60)
        eh, em = divmod(win_end_m,   60)
        win_s  = datetime(d.year, d.month, d.day, sh, sm, tzinfo=tz)
        win_e  = datetime(d.year, d.month, d.day, eh, em, tzinfo=tz)
        cand   = _round_up_30(max(win_s, earliest)) if d == earliest.date() else win_s
        while cand + timedelta(minutes=30) <= win_e:
            cand_e = cand + timedelta(minutes=30)
            if not _slot_is_busy(cand.astimezone(_tz.utc), cand_e.astimezone(_tz.utc), events):
                return (cand, cand_e)
            cand += timedelta(minutes=30)
        return None

    # --- Main loop ---------------------------------------------------------
    raw_slots = []
    used_days = set()
    band_idx  = 0

    for offset in range(60):
        if len(raw_slots) >= count:
            break
        d = earliest.date() + timedelta(days=offset)
        if d in used_days or _DAY_ABBR[d.weekday()] not in work_days:
            continue

        if tz_differ:
            # Collect all free AM-work-hours slots for the day, then pick
            # from rotating lead-timezone bands to ensure varied times.
            candidates = _all_free_in_day(d)
            if not candidates:
                continue
            result = None
            # Try the preferred lead-time band first, then the others.
            for bi in range(len(_LEAD_BANDS)):
                b = (band_idx + bi) % len(_LEAD_BANDS)
                result = _best_in_lead_band(candidates, _LEAD_BANDS[b][0], _LEAD_BANDS[b][1])
                if result:
                    band_idx = (b + 1) % len(_LEAD_BANDS)
                    break
            # If no slot falls in any lead-hour band, take the nearest one.
            if result is None:
                result = _closest_to_lead_hours(candidates)
                band_idx = (band_idx + 1) % len(_LEAD_BANDS)
            raw_slots.append(result)
            used_days.add(d)
        else:
            # Same timezone (or no lead tz): original band-rotation behaviour.
            result = None
            for bi in range(count):
                b = (band_idx + bi) % count
                result = _slot_in_window(d, band_starts[b], band_ends[b])
                if result:
                    band_idx = (b + 1) % count
                    break
            if result is None:
                result = _slot_in_window(d, ws_mins, we_mins)
                if result:
                    band_idx = (band_idx + 1) % count
            if result:
                raw_slots.append(result)
                used_days.add(d)

    return [_fmt_slot(s, e, lead_tz=lead_tz, am_tz=tz) for s, e in raw_slots]


# ── Account manager mapping ───────────────────────────────────────────────────

_AM_MAP = {
    "hakumar@controlcase.com":   "Harish Kumar",
    "asedwards@controlcase.com": "Austin",
}

def get_account_manager(email):
    return _AM_MAP.get((email or "").lower().strip(), "{{Account Manager}}")


def _load_schedule(lead_id, conn=None):
    """Return {email_number: {sent_on, due_on}} for a lead."""
    close = conn is None
    if close:
        conn = get_db()
    rows = conn.execute(
        "SELECT email_number, sent_on, due_on FROM lead_email_schedule WHERE lead_id=?",
        (lead_id,)
    ).fetchall()
    if close:
        conn.close()
    return {r["email_number"]: {"sent_on": r["sent_on"], "due_on": r["due_on"]} for r in rows}


# ── Auth routes ───────────────────────────────────────────────────────────────

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("leads"))

    error = None
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        conn = get_db()
        row  = conn.execute(
            "SELECT * FROM users WHERE LOWER(email) = ?", (email,)
        ).fetchone()
        conn.close()

        if row and check_password_hash(row["password_hash"], password):
            login_user(User(row["id"], row["email"], row["name"], row["password_hash"],
                            row["role"] or "Account Manager"))
            return redirect(request.args.get("next") or url_for("leads"))

        error = "Invalid email or password."

    return render_template("login.html", error=error)


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    error = success = None
    if request.method == "POST":
        current_pwd = request.form.get("current_password", "")
        new_pwd     = request.form.get("new_password", "")
        confirm_pwd = request.form.get("confirm_password", "")

        conn = get_db()
        row  = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", (current_user.id,)
        ).fetchone()
        conn.close()

        if not check_password_hash(row["password_hash"], current_pwd):
            error = "Current password is incorrect."
        elif len(new_pwd) < 8:
            error = "New password must be at least 8 characters."
        elif new_pwd != confirm_pwd:
            error = "New passwords do not match."
        else:
            conn = get_db()
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (generate_password_hash(new_pwd), current_user.id),
            )
            conn.commit()
            conn.close()
            success = "Password updated successfully."

    return render_template("change_password.html", error=error, success=success)


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    error   = request.args.get("error")
    success = request.args.get("success")
    if request.method == "POST":
        error = success = None
        name       = request.form.get("name", "").strip() or current_user.name
        work_start = request.form.get("work_start", "09:00")
        work_end   = request.form.get("work_end",   "17:00")
        work_days  = ",".join(request.form.getlist("work_days"))
        timezone   = request.form.get("timezone", "America/New_York")
        calendar_ics_url  = request.form.get("calendar_ics_url",  "").strip()
        calendar_link_text = request.form.get("calendar_link_text", "").strip()
        calendar_link_url  = request.form.get("calendar_link_url",  "").strip()
        salesforce_id      = request.form.get("salesforce_id",      "").strip()
        work_email         = request.form.get("work_email",          "").strip()
        smtp_host          = request.form.get("smtp_host",     "").strip() or "smtp.office365.com"
        smtp_port          = request.form.get("smtp_port",     "").strip() or "587"
        smtp_password_new  = request.form.get("smtp_password", "").strip()
        ms_client_id       = request.form.get("ms_client_id",     "").strip()
        ms_tenant_id       = request.form.get("ms_tenant_id",     "").strip()
        ms_client_secret_new = request.form.get("ms_client_secret", "").strip()
        download_folder    = request.form.get("download_folder",  "").strip()
        conn = get_db()
        existing = conn.execute(
            "SELECT smtp_password, ms_client_secret FROM users WHERE id=?", (current_user.id,)
        ).fetchone()
        smtp_password = smtp_password_new if smtp_password_new else (
            existing["smtp_password"] if existing else None
        )
        ms_client_secret = ms_client_secret_new if ms_client_secret_new else (
            existing["ms_client_secret"] if existing else None
        )
        conn.execute(
            "UPDATE users SET name=?, work_start=?, work_end=?, work_days=?, timezone=?,"
            " calendar_ics_url=?, calendar_link_text=?, calendar_link_url=?,"
            " salesforce_id=?, work_email=?,"
            " smtp_host=?, smtp_port=?, smtp_password=?,"
            " ms_client_id=?, ms_tenant_id=?, ms_client_secret=?,"
            " download_folder=?"
            " WHERE id=?",
            (name, work_start, work_end, work_days, timezone, calendar_ics_url or None,
             calendar_link_text or None, calendar_link_url or None,
             salesforce_id or None, work_email or None,
             smtp_host, smtp_port, smtp_password,
             ms_client_id or None, ms_tenant_id or None, ms_client_secret or None,
             download_folder or None,
             current_user.id),
        )
        conn.commit()
        conn.close()
        # Refresh session so current_user.name reflects the change immediately
        updated = get_db().execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
        login_user(User(updated["id"], updated["email"], updated["name"], updated["password_hash"],
                        updated["role"] or "Account Manager"))
        success = "Profile saved."

    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id = ?", (current_user.id,)).fetchone()
    conn.close()
    user_data      = dict(row)
    work_days_list = (user_data.get("work_days") or "Mon,Tue,Wed,Thu,Fri").split(",")
    return render_template("profile.html", user_data=user_data,
                           work_days_list=work_days_list,
                           error=error, success=success)


@app.route("/profile/test-calendar", methods=["POST"])
@login_required
def test_calendar():
    conn = get_db()
    row  = conn.execute(
        "SELECT calendar_ics_url FROM users WHERE id=?", (current_user.id,)
    ).fetchone()
    conn.close()
    url = (row["calendar_ics_url"] or "").strip() if row else ""
    if not url:
        return jsonify({"ok": False, "message": "No calendar URL saved. Save your profile first."})
    try:
        events = fetch_calendar_events(url)
        return jsonify({
            "ok":      True,
            "message": f"Connected! Found {len(events)} event(s) in the feed.",
            "count":   len(events),
        })
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)})


_MS_SCOPES = "https://graph.microsoft.com/Mail.Send offline_access"


def _ms_token_request(tenant_id, data):
    """Exchange/refresh a Microsoft OAuth2 token. Returns (result_dict, error_dict)."""
    url  = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    body = urllib.parse.urlencode(data).encode()
    req  = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read()), None
    except urllib.error.HTTPError as e:
        try:   err = json.loads(e.read())
        except Exception: err = {"error_description": str(e)}
        return None, err
    except Exception as e:
        return None, {"error_description": str(e)}


@app.route("/auth/microsoft")
@login_required
def auth_microsoft():
    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
    conn.close()
    client_id = (row["ms_client_id"] or "").strip()
    tenant_id = (row["ms_tenant_id"] or "").strip()
    if not client_id or not tenant_id:
        return redirect(url_for("profile") + "?error=Set+Application+ID+and+Tenant+ID+in+Profile+first")
    state = _secrets.token_urlsafe(16)
    session["ms_oauth_state"] = state
    redirect_uri = url_for("auth_microsoft_callback", _external=True)
    params = urllib.parse.urlencode({
        "client_id":     client_id,
        "response_type": "code",
        "redirect_uri":  redirect_uri,
        "response_mode": "query",
        "scope":         _MS_SCOPES,
        "state":         state,
    })
    return redirect(f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize?{params}")


@app.route("/auth/microsoft/callback")
@login_required
def auth_microsoft_callback():
    state = request.args.get("state", "")
    if state != session.pop("ms_oauth_state", None):
        return redirect(url_for("profile") + "?error=Invalid+OAuth+state.+Please+try+again.")
    err = request.args.get("error_description") or request.args.get("error")
    if err:
        return redirect(url_for("profile") + "?error=" + urllib.parse.quote(err))
    code = request.args.get("code", "")
    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
    client_id     = (row["ms_client_id"]     or "").strip()
    tenant_id     = (row["ms_tenant_id"]     or "").strip()
    client_secret = (row["ms_client_secret"] or "").strip()
    redirect_uri  = url_for("auth_microsoft_callback", _external=True)
    result, token_err = _ms_token_request(tenant_id, {
        "client_id":     client_id,
        "client_secret": client_secret,
        "code":          code,
        "redirect_uri":  redirect_uri,
        "grant_type":    "authorization_code",
        "scope":         _MS_SCOPES,
    })
    if token_err or not result or "refresh_token" not in result:
        msg = (token_err or {}).get("error_description", "Token exchange failed")
        conn.close()
        return redirect(url_for("profile") + "?error=" + urllib.parse.quote(msg))
    conn.execute("UPDATE users SET ms_refresh_token=? WHERE id=?", (result["refresh_token"], current_user.id))
    conn.commit()
    conn.close()
    return redirect(url_for("profile") + "?success=Microsoft+365+connected+successfully")


@app.route("/auth/microsoft/disconnect", methods=["POST"])
@login_required
def auth_microsoft_disconnect():
    conn = get_db()
    conn.execute("UPDATE users SET ms_refresh_token=NULL WHERE id=?", (current_user.id,))
    conn.commit()
    conn.close()
    return redirect(url_for("profile") + "?success=Microsoft+365+disconnected")


@app.route("/profile/test-smtp", methods=["POST"])
@login_required
def test_smtp():
    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
    conn.close()
    smtp_host = (row["smtp_host"]     or "smtp.office365.com").strip()
    smtp_port = int(row["smtp_port"]  or 587)
    smtp_pwd  = (row["smtp_password"] or "").strip()
    from_addr = (row["work_email"]    or "").strip()
    if not from_addr:
        return jsonify({"ok": False, "message": "Work email not set. Save your profile first."})
    if not smtp_pwd:
        return jsonify({"ok": False, "message": "SMTP password not saved. Enter it and save first."})
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(from_addr, smtp_pwd)
        return jsonify({"ok": True, "message": f"Connected to {smtp_host}:{smtp_port} and authenticated as {from_addr}."})
    except smtplib.SMTPAuthenticationError as exc:
        code   = exc.smtp_code
        detail = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return jsonify({"ok": False, "message": f"Auth failed ({code}): {detail}"})
    except Exception as exc:
        return jsonify({"ok": False, "message": f"Connection error: {exc}"})


def _default_download_folder():
    return os.path.join(os.path.expanduser("~"), "Downloads")


def _proposal_is_local(proposal_filename, download_folder):
    """Return True if the proposal file already exists on disk."""
    if not proposal_filename:
        return False
    dl_dir = (download_folder or _default_download_folder()).strip()
    parsed_path = urllib.parse.urlparse(proposal_filename).path if "://" in proposal_filename else proposal_filename
    raw_fname = os.path.basename(parsed_path.split("?")[0].rstrip("/"))
    if not raw_fname:
        return False
    fname = re.sub(r'[<>:"/\\|?*]', '_', raw_fname)
    dest  = os.path.join(dl_dir, fname)
    return os.path.isfile(dest) and os.path.getsize(dest) > 0


def _ensure_proposal_in_folder(proposal_filename, download_folder):
    """Ensure proposal exists in download_folder via HTTP download."""
    if not proposal_filename:
        return None
    dl_dir = (download_folder or _default_download_folder()).strip()
    os.makedirs(dl_dir, exist_ok=True)

    parsed_path = urllib.parse.urlparse(proposal_filename).path if "://" in proposal_filename else proposal_filename
    raw_fname = os.path.basename(parsed_path.split("?")[0].rstrip("/"))
    if not raw_fname:
        return None
    # Sanitize for Windows (colons and other forbidden chars → underscores)
    fname = re.sub(r'[<>:"/\\|?*]', '_', raw_fname)
    dest  = os.path.join(dl_dir, fname)

    if os.path.isfile(dest):
        return dest

    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(
            proposal_filename,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        resp = None
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            with open(dest, "wb") as fh:
                fh.write(resp.read())
            if os.path.getsize(dest) > 0:
                return dest
            os.remove(dest)
        except Exception as e:
            print(f"[proposal] HTTP download failed (attempt {attempt}/{max_attempts}): {e}", flush=True)
            if os.path.exists(dest):
                os.remove(dest)
            if attempt < max_attempts:
                time.sleep(1.5 * attempt)
                continue
        finally:
            if resp is not None:
                resp.close()

    return None


def _slide_full_text(slide):
    """Flatten all text on a slide, recursing into groups and tables."""
    def _walk(shapes):
        parts = []
        for shape in shapes:
            if hasattr(shape, "shapes"):
                parts.extend(_walk(shape.shapes))
            elif hasattr(shape, "table"):
                for row in shape.table.rows:
                    for cell in row.cells:
                        parts.append(cell.text_frame.text)
            elif shape.has_text_frame:
                parts.append(shape.text_frame.text)
        return parts
    return " ".join(_walk(slide.shapes)).lower()


def _slide_title_text(slide):
    """Return the slide's title text, falling back to any shape whose name
    suggests it's a title (covers decks where the title isn't a real
    placeholder, just a styled textbox)."""
    title_shape = slide.shapes.title
    if title_shape and title_shape.has_text_frame and title_shape.text_frame.text.strip():
        return title_shape.text_frame.text
    for shape in slide.shapes:
        if (shape.has_text_frame and "title" in (shape.name or "").lower()
                and shape.text_frame.text.strip()):
            return shape.text_frame.text
    return ""


def _slide_any_shape_matches(slide, phrase, max_len=60):
    """Return True if any shape on the slide has short heading-like text
    containing phrase (avoids matching long body paragraphs)."""
    for shape in slide.shapes:
        if shape.has_text_frame:
            t = re.sub(r"[\xa0\s]+", " ", shape.text_frame.text).strip().lower()
            if phrase in t and len(t) <= max_len:
                return True
    return False


def _strip_terms_and_conditions_slides(pptx_path):
    """Remove the slides between the 'Acceptance' slide and whichever comes
    first afterwards: a slide titled 'Appendix' or 'Thank You'.
    No-op if the proposal doesn't match this shape."""
    from pptx import Presentation
    from pptx.oxml.ns import qn

    prs = Presentation(pptx_path)
    slides = prs.slides

    acceptance_idx = None
    thankyou_idx   = None
    appendix_idx   = None
    for idx, slide in enumerate(slides):
        # Use both title-placeholder and full shape scan for all markers
        if acceptance_idx is None and _slide_any_shape_matches(slide, "acceptance"):
            acceptance_idx = idx
        if thankyou_idx is None and _slide_any_shape_matches(slide, "thank you"):
            thankyou_idx = idx
        if appendix_idx is None and _slide_any_shape_matches(slide, "appendix"):
            appendix_idx = idx

    print(f"[trim] total={len(slides)} acceptance={acceptance_idx} thankyou={thankyou_idx} appendix={appendix_idx}", flush=True)

    if acceptance_idx is None:
        print(f"[trim] no Acceptance slide found — skipping", flush=True)
        return False

    start_idx = acceptance_idx + 1
    end_idx = min(i for i in (thankyou_idx, appendix_idx) if i is not None) \
              if (thankyou_idx is not None or appendix_idx is not None) else None
    if end_idx is None or end_idx <= start_idx:
        print(f"[trim] no valid end boundary found (start={start_idx} end={end_idx}) — skipping", flush=True)
        return False

    print(f"[trim] deleting slides {start_idx}..{end_idx - 1} ({end_idx - start_idx} slides)", flush=True)
    xml_slides   = slides._sldIdLst
    sld_id_list  = list(xml_slides)
    for idx in range(end_idx - 1, start_idx - 1, -1):
        rId = sld_id_list[idx].get(qn("r:id"))
        prs.part.drop_rel(rId)
        xml_slides.remove(sld_id_list[idx])

    prs.save(pptx_path)
    print(f"[trim] saved -> {pptx_path}", flush=True)
    return True


@app.route("/leads/<int:lead_id>/download-proposal", methods=["POST"])
@login_required
def download_lead_proposal(lead_id):
    conn = get_db()
    lead = conn.execute("SELECT proposal_filename FROM leads WHERE id=?", (lead_id,)).fetchone()
    user = conn.execute("SELECT download_folder FROM users WHERE id=?", (current_user.id,)).fetchone()
    conn.close()
    if not lead or not lead["proposal_filename"]:
        return jsonify({"ok": False, "error": "No proposal attached to this lead."})
    proposal_filename = lead["proposal_filename"]
    dl_dir = (user["download_folder"] if user else None) or _default_download_folder()
    print(f"[proposal] download request  proposal_filename={proposal_filename!r}  dl_dir={dl_dir!r}", flush=True)
    path = _ensure_proposal_in_folder(proposal_filename, dl_dir)
    if path and os.path.splitext(path)[1].lower() == ".pptx":
        try:
            _strip_terms_and_conditions_slides(path)
        except Exception as e:
            import traceback
            print(f"[proposal] slide trim failed: {e}", flush=True)
            traceback.print_exc()
    if path:
        return jsonify({"ok": True, "folder": dl_dir, "file": os.path.basename(path)})
    return jsonify({"ok": False,
                    "error": f"Could not download proposal from: {proposal_filename}"})


@app.route("/open-outlook-classic", methods=["POST"])
@login_required
def open_outlook_classic():
    """Use PowerShell + Outlook COM to open a compose window in Outlook Desktop
    with HTML body and optional file attachment."""
    data      = request.get_json(force=True, silent=True) or {}
    to_addr   = (data.get("to")           or "").strip()
    cc_addr   = (data.get("cc")           or "").strip()
    bcc_addr  = (data.get("bcc")          or "").strip()
    subject   = (data.get("subject")      or "").strip()
    body_html = (data.get("body_html")    or "")
    prop_url  = (data.get("proposal_url") or "").strip()

    att_path = None
    if prop_url:
        conn = get_db()
        row  = conn.execute("SELECT download_folder FROM users WHERE id=?",
                            (current_user.id,)).fetchone()
        conn.close()
        dl_dir   = ((row["download_folder"] if row else None)
                    or _default_download_folder()).strip()
        att_path = _ensure_proposal_in_folder(prop_url, dl_dir)

    full_html = f"""<html>
<head>
<style>
body, p, div, span, li, td, th {{
  font-family: Aptos, Calibri, sans-serif;
  font-size: 11pt;
}}
p {{
  margin-top: 0; margin-bottom: 0;
  padding-top: 0; padding-bottom: 0;
  mso-para-margin-top: 0; mso-para-margin-bottom: 0;
}}
</style>
</head>
<body>
{body_html}
</body>
</html>"""

    html_tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".html", delete=False, encoding="utf-8"
    )
    html_tmp.write(full_html)
    html_tmp.close()

    ps = [
        "$ErrorActionPreference = 'Stop'",
        "$ol   = New-Object -ComObject Outlook.Application",
        "$mail = $ol.CreateItem(0)",
        f"$mail.To      = {json.dumps(to_addr)}",
        f"$mail.CC      = {json.dumps(cc_addr)}",
        f"$mail.BCC     = {json.dumps(bcc_addr)}",
        f"$mail.Subject = {json.dumps(subject)}",
        f"$mail.HTMLBody = [System.IO.File]::ReadAllText("
        f"  {json.dumps(html_tmp.name)},"
        f"  [System.Text.Encoding]::UTF8"
        f")",
    ]
    if att_path and os.path.isfile(att_path):
        ps.append(
            f"$null = $mail.Attachments.Add({json.dumps(os.path.abspath(att_path))})"
        )
    ps += [
        "$mail.Display()",
        f"Start-Sleep -Seconds 5",
        f"Remove-Item -LiteralPath {json.dumps(html_tmp.name)} -ErrorAction SilentlyContinue",
    ]

    ps_tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".ps1", delete=False, encoding="utf-8"
    )
    ps_tmp.write("\n".join(ps))
    ps_tmp.close()

    def _cleanup_ps():
        import time
        time.sleep(20)
        try:
            os.remove(ps_tmp.name)
        except Exception:
            pass

    try:
        subprocess.Popen(
            ["powershell", "-ExecutionPolicy", "Bypass",
             "-NonInteractive", "-WindowStyle", "Hidden",
             "-File", ps_tmp.name],
        )
        threading.Thread(target=_cleanup_ps, daemon=True).start()
        return jsonify({"ok": True})
    except Exception as exc:
        for f in (html_tmp.name, ps_tmp.name):
            try:
                os.remove(f)
            except Exception:
                pass
        return jsonify({"ok": False, "error": str(exc)}), 500


def _resolve_template_var(source, field, lead, user):
    """Resolve a single template variable to its live string value."""
    if source == "lead":
        m = {
            "company":              (lead.get("company_name")          or ""),
            "lead_name":            f"{lead.get('first_name') or ''} {lead.get('last_name') or ''}".strip(),
            "first_name":           (lead.get("first_name")            or ""),
            "lead_email":           (lead.get("email")                 or ""),
            "proposal_url":         (lead.get("proposal_filename")     or ""),
            "target_date":          (lead.get("estimated_target_date") or ""),
            "revised_target_date":  (lead.get("estimated_target_date") or ""),
        }
        return m.get(field, "")
    if source == "user":
        m = {
            "name":                 (user.get("name")               or ""),
            "email":                (user.get("work_email")          or ""),
            "calendar_link_url":    (user.get("calendar_link_url")   or ""),
            "calendar_link_text":   (user.get("calendar_link_text")  or "Schedule a Meeting"),
        }
        return m.get(field, "")
    return ""


@app.route("/save-draft", methods=["POST"])
@login_required
def save_draft_route():
    data      = request.get_json(force=True, silent=True) or {}
    to_addr   = (data.get("to")           or "").strip()
    cc_addr   = (data.get("cc")           or "").strip()
    bcc_addr  = (data.get("bcc")          or "").strip()
    subject   = (data.get("subject")      or "").strip()
    body_html = (data.get("body_html")    or "")
    prop_url  = (data.get("proposal_url") or "").strip()

    # Resolve proposal to a guaranteed-local temp file
    att_name = None
    tmp_path = None
    print(f"[save_draft] to={to_addr!r}  prop_url={prop_url!r}", flush=True)
    if prop_url:
        if prop_url.startswith("http"):
            # External URL — download to temp folder
            try:
                raw_fname  = os.path.basename(urllib.parse.urlparse(prop_url).path)
                safe_fname = re.sub(r'[<>:"/\\|?*]', '_', raw_fname)
                tmp_path   = os.path.join(tempfile.gettempdir(), safe_fname)
                print(f"[save_draft] downloading {prop_url} -> {tmp_path}", flush=True)
                urllib.request.urlretrieve(prop_url, tmp_path)
                att_name = safe_fname
                print(f"[save_draft] download OK  size={os.path.getsize(tmp_path):,} bytes", flush=True)
            except Exception as e:
                tmp_path = None
                print(f"[save_draft] download FAILED: {e}", flush=True)
                app.logger.warning(f"save_draft: download failed for {prop_url}: {e}")
        else:
            # Local file in PROPOSALS_DIR
            fname = os.path.basename(prop_url.lstrip("/").replace("proposals/", "", 1))
            src   = os.path.abspath(os.path.join(PROPOSALS_DIR, fname))
            print(f"[save_draft] local file  src={src}", flush=True)
            if os.path.isfile(src):
                tmp_path = os.path.join(tempfile.gettempdir(), fname)
                shutil.copy2(src, tmp_path)
                att_name = fname
                print(f"[save_draft] copy OK  size={os.path.getsize(tmp_path):,} bytes", flush=True)
            else:
                print(f"[save_draft] local file NOT FOUND: {src}", flush=True)
    else:
        print(f"[save_draft] no proposal_url — skipping attachment", flush=True)

    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            # Reuse running Outlook instance; fall back to launching a new one.
            try:
                outlook = win32com.client.GetActiveObject("Outlook.Application")
            except Exception:
                outlook = win32com.client.Dispatch("Outlook.Application")

            mail = outlook.CreateItem(0)  # 0 = olMailItem

            # Set Subject, body, recipients
            mail.Subject = subject
            mail.HTMLBody = (
                "<html><head><style>"
                "body,p,div,span,li,td,a{"
                "font-family:Aptos,'Aptos Body',Calibri,sans-serif;"
                "font-size:11pt;}"
                "p{margin:0;padding:0;line-height:1.5;}"
                "ul,ol{margin:0;padding-left:20px;}"
                "table{border-collapse:collapse;}"
                "</style></head>"
                "<body style='font-family:Aptos,\"Aptos Body\",Calibri,sans-serif;font-size:11pt;'>"
                + body_html
                + "</body></html>"
            )
            mail.To  = to_addr
            mail.CC  = cc_addr
            mail.BCC = bcc_addr

            # Attach file
            if tmp_path and att_name:
                abs_path = os.path.abspath(tmp_path)
                print(f"[save_draft] attaching {abs_path!r}  exists={os.path.isfile(abs_path)}", flush=True)
                mail.Attachments.Add(
                    Source=abs_path,
                    Type=1,           # olByValue — embed a copy of the file
                    DisplayName=att_name,
                )
                print(f"[save_draft] attachment count after Add: {mail.Attachments.Count}", flush=True)

            # Save first — commits everything (body + attachments) to Drafts
            # atomically before Display is called.  Display(False) on a saved item
            # never reinitialises the body or clears attachments, unlike a new
            # unsaved item where Outlook re-applies the default signature on open.
            mail.Save()
            print(f"[save_draft] Save() done, opening compose window", flush=True)
            mail.Display(False)
        finally:
            pythoncom.CoUninitialize()
        return jsonify({"ok": True, "attached": bool(att_name),
                        "att_name": att_name, "prop_url": prop_url})
    except ImportError:
        return jsonify({"error": "pywin32 is not installed. Run: pip install pywin32"}), 500
    except Exception as exc:
        app.logger.exception("Outlook COM draft failed")
        return jsonify({"error": f"Could not save to Outlook: {exc}"}), 500


@app.route("/send-email", methods=["POST"])
@login_required
def send_email_route():
    data      = request.get_json(force=True, silent=True) or {}
    to_addr   = (data.get("to")           or "").strip()
    cc_addr   = (data.get("cc")           or "").strip()
    bcc_addr  = (data.get("bcc")          or "").strip()
    subject   = (data.get("subject")      or "").strip()
    body_html = (data.get("body_html")    or "")
    prop_url  = (data.get("proposal_url") or "").strip()

    if not to_addr:
        return jsonify({"error": "Recipient (To) is required"}), 400

    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
    conn.close()

    from_addr     = (row["work_email"]       or "").strip()
    refresh_token = (row["ms_refresh_token"] or "").strip()

    if not from_addr:
        return jsonify({"error": "Work email not configured. Set it in your Profile."}), 400

    def split_addrs(s):
        return [a.strip() for a in re.split(r"[;,]", s) if a.strip()]

    def proposal_attachment_bytes():
        """Return (filename, bytes) for the proposal or (None, None)."""
        if not prop_url or prop_url.startswith("http"):
            return None, None
        fname = prop_url.lstrip("/")
        if fname.startswith("proposals/"):
            fname = fname[len("proposals/"):]
        fname = os.path.basename(fname)
        fpath = os.path.join(PROPOSALS_DIR, fname)
        if not os.path.isfile(fpath):
            return None, None
        with open(fpath, "rb") as f:
            return fname, f.read()

    # ── Microsoft Graph API path (preferred) ──────────────────────────────────
    if refresh_token:
        client_id     = (row["ms_client_id"]     or "").strip()
        tenant_id     = (row["ms_tenant_id"]     or "").strip()
        client_secret = (row["ms_client_secret"] or "").strip()

        token_result, token_err = _ms_token_request(tenant_id, {
            "client_id":     client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type":    "refresh_token",
            "scope":         _MS_SCOPES,
        })
        if token_err or not token_result or "access_token" not in token_result:
            msg = (token_err or {}).get("error_description",
                   "Could not refresh Microsoft token — reconnect in Profile.")
            return jsonify({"error": msg}), 400

        access_token = token_result["access_token"]
        if "refresh_token" in token_result:
            c2 = get_db()
            c2.execute("UPDATE users SET ms_refresh_token=? WHERE id=?",
                       (token_result["refresh_token"], current_user.id))
            c2.commit(); c2.close()

        mail_msg = {
            "subject": subject,
            "body":    {"contentType": "HTML", "content": body_html},
            "toRecipients":  [{"emailAddress": {"address": a}} for a in split_addrs(to_addr)],
            "ccRecipients":  [{"emailAddress": {"address": a}} for a in split_addrs(cc_addr)],
            "bccRecipients": [{"emailAddress": {"address": a}} for a in split_addrs(bcc_addr)],
        }
        att_name, att_bytes = proposal_attachment_bytes()
        if att_bytes:
            mail_msg["attachments"] = [{
                "@odata.type":  "#microsoft.graph.fileAttachment",
                "name":         att_name,
                "contentType":  "application/octet-stream",
                "contentBytes": base64.b64encode(att_bytes).decode(),
            }]

        graph_body = json.dumps({"message": mail_msg, "saveToSentItems": True}).encode()
        req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me/sendMail",
            data=graph_body, method="POST",
        )
        req.add_header("Authorization", f"Bearer {access_token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30):
                pass
            return jsonify({"ok": True})
        except urllib.error.HTTPError as e:
            try:   err_body = json.loads(e.read())
            except Exception: err_body = {}
            msg = err_body.get("error", {}).get("message", str(e))
            return jsonify({"error": f"Microsoft Graph error: {msg}"}), 500
        except Exception as exc:
            app.logger.exception("send_email_route graph error")
            return jsonify({"error": f"Unexpected error: {exc}"}), 500

    # ── SMTP fallback ─────────────────────────────────────────────────────────
    smtp_host = (row["smtp_host"]     or "smtp.office365.com").strip()
    smtp_port = int(row["smtp_port"]  or 587)
    smtp_pwd  = (row["smtp_password"] or "").strip()
    if not smtp_pwd:
        return jsonify({"error": "Not connected to Microsoft 365. Connect your account in Profile."}), 400

    outer = MIMEMultipart("mixed")
    outer["From"]    = from_addr
    outer["To"]      = to_addr
    outer["Subject"] = subject
    if cc_addr: outer["Cc"] = cc_addr
    outer.attach(MIMEText(body_html, "html", "utf-8"))
    att_name, att_bytes = proposal_attachment_bytes()
    if att_bytes:
        att = MIMEApplication(att_bytes, Name=att_name)
        att["Content-Disposition"] = f'attachment; filename="{att_name}"'
        outer.attach(att)

    all_rcpt = split_addrs(to_addr) + split_addrs(cc_addr) + split_addrs(bcc_addr)
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
            server.ehlo(); server.starttls(); server.ehlo()
            server.login(from_addr, smtp_pwd)
            server.sendmail(from_addr, all_rcpt, outer.as_string())
        return jsonify({"ok": True})
    except smtplib.SMTPAuthenticationError as exc:
        code   = exc.smtp_code
        detail = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        return jsonify({"error": f"SMTP auth failed ({code}): {detail}"}), 400
    except smtplib.SMTPException as exc:
        return jsonify({"error": f"SMTP error: {exc}"}), 500
    except Exception as exc:
        app.logger.exception("send_email_route smtp error")
        return jsonify({"error": f"Unexpected error: {exc}"}), 500


@app.route("/api/availability/<int:user_id>")
@login_required
def get_availability(user_id):
    """
    Returns busy slots for a given user on a given date.
    Query params:
      date  – YYYY-MM-DD (default: today)
    Response: { work_start, work_end, work_days, timezone, busy: [{summary, start, end}] }
    """
    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "User not found"}), 404

    target_str = request.args.get("date") or datetime.utcnow().strftime("%Y-%m-%d")
    try:
        target = datetime.strptime(target_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "Invalid date format, use YYYY-MM-DD"}), 400

    ics_url = (row["calendar_ics_url"] or "").strip()
    busy    = []
    error   = None

    if ics_url:
        try:
            events = fetch_calendar_events(ics_url)
            for ev in events:
                ev_start = ev["start"].date()
                ev_end   = ev["end"].date() if ev["end"] else ev_start
                if ev_start <= target <= ev_end:
                    busy.append({
                        "summary": ev["summary"],
                        "start":   ev["start"].strftime("%H:%M"),
                        "end":     ev["end"].strftime("%H:%M") if ev["end"] else "",
                    })
        except ValueError as exc:
            error = str(exc)

    return jsonify({
        "user_id":    user_id,
        "name":       row["name"],
        "date":       target_str,
        "work_start": row["work_start"] or "09:00",
        "work_end":   row["work_end"]   or "17:00",
        "work_days":  (row["work_days"] or "Mon,Tue,Wed,Thu,Fri").split(","),
        "timezone":   row["timezone"]   or "America/New_York",
        "busy":       busy,
        "error":      error,
    })


@app.route("/api/calendar-debug")
@login_required
def api_calendar_debug():
    """Temporary debug: show all parsed events from the ICS for the next 14 days."""
    conn = get_db()
    row  = conn.execute("SELECT calendar_ics_url, timezone FROM users WHERE id=?",
                        (current_user.id,)).fetchone()
    conn.close()
    if not row or not (row["calendar_ics_url"] or "").strip():
        return jsonify({"error": "No ICS URL configured in profile"})
    try:
        events = fetch_calendar_events(row["calendar_ics_url"].strip())
    except ValueError as exc:
        return jsonify({"error": str(exc)})
    tz        = _make_tz(row["timezone"] or "UTC")
    now_utc   = datetime.now(_tz.utc)
    cutoff    = now_utc + timedelta(days=14)
    out = []
    for ev in sorted(events, key=lambda e: e["start"]):
        if ev["start"] > cutoff:
            continue
        out.append({
            "summary":    ev["summary"],
            "start_utc":  ev["start"].strftime("%Y-%m-%d %H:%M UTC"),
            "end_utc":    ev["end"].strftime("%Y-%m-%d %H:%M UTC"),
            "start_local": ev["start"].astimezone(tz).strftime("%Y-%m-%d %H:%M %Z"),
            "end_local":   ev["end"].astimezone(tz).strftime("%Y-%m-%d %H:%M %Z"),
        })
    return jsonify({"user_tz": str(tz), "event_count": len(out), "events": out})


@app.route("/api/meeting-slots")
@login_required
def api_meeting_slots():
    conn = get_db()
    row  = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()

    lead_tz      = None
    lead_country = None
    lead_id_arg  = request.args.get("lead_id", "")
    if lead_id_arg:
        try:
            lead_row = conn.execute(
                "SELECT country FROM leads WHERE id=?", (int(lead_id_arg),)
            ).fetchone()
            if lead_row and lead_row["country"]:
                lead_country = lead_row["country"].strip()
                lead_tz = _country_to_tz(lead_country)
        except (ValueError, TypeError):
            pass
    conn.close()

    if not row:
        return jsonify({"linked": False, "profile_url": url_for("profile")})

    ics_url = (row["calendar_ics_url"] or "").strip()
    if not ics_url:
        return jsonify({"linked": False, "profile_url": url_for("profile")})

    try:
        events = fetch_calendar_events(ics_url)
    except ValueError:
        events = []

    slots = find_meeting_slots(dict(row), events, lead_tz=lead_tz)
    return jsonify({
        "linked":        True,
        "slots":         slots,
        "slots_text":    "\n".join(slots),
        "lead_country":  lead_country,
        "lead_tz_found": lead_tz is not None,
    })


# ── Leads routes ──────────────────────────────────────────────────────────────

def _leads_page_data():
    """Shared query + map builder for /leads."""
    conn    = get_db()
    sent_on = request.args.get("sent_on", "").strip()
    due_on  = request.args.get("due_on",  "").strip()
    view    = request.args.get("view", "active").strip()   # active|all|my|archived|converted
    my_leads      = (view == "my")
    show_archived = (view == "archived")
    show_converted = (view == "converted")
    show_all       = (view == "all")

    # Build WHERE clauses for direct queries (no join)
    if show_all:
        where_ = "1=1"
        where_l = "1=1"
    elif show_converted:
        where_ = "LOWER(TRIM(COALESCE(lead_status,''))) = 'converted' AND (archived IS NULL OR archived = 0)"
        where_l = "LOWER(TRIM(COALESCE(l.lead_status,''))) = 'converted' AND (l.archived IS NULL OR l.archived = 0)"
    elif show_archived:
        where_ = "archived = 1"
        where_l = "l.archived = 1"
    else:  # active (default) or my
        where_ = "(archived IS NULL OR archived = 0) AND (lead_status IS NULL OR lead_status != 'Converted')"
        where_l = "(l.archived IS NULL OR l.archived = 0) AND (l.lead_status IS NULL OR l.lead_status != 'Converted')"

    if sent_on:
        base_where = f"s.sent_on = ? AND {where_l}"
        params = [sent_on]
        if my_leads:
            base_where += " AND l.created_by = ?"
            params.append(current_user.id)
        rows = conn.execute(f"""
            SELECT DISTINCT l.* FROM leads l
            JOIN lead_email_schedule s ON s.lead_id = l.id
            WHERE {base_where} ORDER BY l.created_at DESC
        """, params).fetchall()
    elif due_on:
        base_where = f"s.due_on = ? AND s.sent_on IS NULL AND {where_l}"
        params = [due_on]
        if my_leads:
            base_where += " AND l.created_by = ?"
            params.append(current_user.id)
        rows = conn.execute(f"""
            SELECT DISTINCT l.* FROM leads l
            JOIN lead_email_schedule s ON s.lead_id = l.id
            WHERE {base_where} ORDER BY l.created_at DESC
        """, params).fetchall()
    elif my_leads:
        rows = conn.execute(
            f"SELECT * FROM leads WHERE created_by = ? AND {where_} ORDER BY created_at DESC",
            (current_user.id,)
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT * FROM leads WHERE {where_} ORDER BY created_at DESC"
        ).fetchall()

    bdrs      = conn.execute("SELECT name, email FROM bdrs ORDER BY name").fetchall()
    sched_rows = conn.execute(
        "SELECT lead_id, email_number, sent_on, due_on FROM lead_email_schedule"
    ).fetchall()
    last_sent_map = {}
    next_due_map  = {}
    for sr in sched_rows:
        lid = sr["lead_id"]
        if sr["sent_on"]:
            prev = last_sent_map.get(lid)
            if prev is None or sr["email_number"] > prev["email_number"]:
                last_sent_map[lid] = {"email_number": sr["email_number"], "sent_on": sr["sent_on"]}
        if sr["due_on"] and not sr["sent_on"]:
            prev_due = next_due_map.get(lid)
            if prev_due is None or sr["due_on"] < prev_due:
                next_due_map[lid] = sr["due_on"]

    comment_rows = conn.execute("""
        SELECT lead_id, user_name, comment, created_at FROM lead_comments
        WHERE id IN (SELECT MAX(id) FROM lead_comments GROUP BY lead_id)
    """).fetchall()
    latest_comment_map = {r["lead_id"]: dict(r) for r in comment_rows}
    conn.close()

    return dict(leads=rows, bdrs=bdrs,
                filter_sent_on=sent_on, filter_due_on=due_on,
                view=view,
                my_leads=my_leads, show_archived=show_archived,
                show_converted=show_converted, show_all=show_all,
                last_sent_map=last_sent_map,
                next_due_map=next_due_map,
                latest_comment_map=latest_comment_map)


@app.route("/leads")
@login_required
def leads():
    data = _leads_page_data()
    return render_template("leads.html", **data)


@app.route("/opportunities")
@login_required
def opportunities():
    return redirect(url_for("leads", view="converted"))


# ── Bulk upload ──────────────────────────────────────────────────────────────

_BULK_LEAD_FIELDS = [
    ("first_name",            "First Name"),
    ("last_name",             "Last Name"),
    ("company_name",          "Company Name"),
    ("email",                 "Email"),
    ("lead_bdr",              "BDR"),
    ("company_size",          "Company Size"),
    ("lead_type",             "Lead Type"),
    ("readiness",             "Readiness"),
    ("estimated_target_date", "Target Date"),
    ("country",               "Country"),
    ("compliance_standard",   "Compliance Standard"),
    ("region",                "Region"),
    ("received_date",         "Received Date"),
    ("lead_comments",         "Lead Comments"),
    ("lead_form_request",     "Form Request"),
    ("proposal_filename",     "Proposal URL"),
    ("salesforce_url",        "Salesforce Link"),
    ("lead_status",           "Lead Status"),
]


@app.route("/leads/bulk-upload")
@login_required
def bulk_upload_page():
    conn = get_db()
    bdrs = [{"name": r["name"]} for r in
            conn.execute("SELECT name FROM bdrs ORDER BY name").fetchall()]
    conn.close()
    return render_template("bulk_upload.html", lead_fields=_BULK_LEAD_FIELDS, bdrs=bdrs)


@app.route("/leads/bulk-upload/parse", methods=["POST"])
@login_required
def bulk_upload_parse():
    try:
        import openpyxl
    except ImportError:
        return jsonify({"error": "openpyxl not installed on server"}), 500

    f = request.files.get("file")
    if not f:
        return jsonify({"error": "No file uploaded"}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(f.read()), data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return jsonify({"error": "Excel file is empty"}), 400
        headers = [str(c).strip() if c is not None else f"Col{i+1}"
                   for i, c in enumerate(rows[0])]
        def _cell(c):
            if c is None:
                return ""
            if isinstance(c, (_date,)):
                return c.strftime('%Y-%m-%d')
            s = str(c).strip()
            m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{2,4})$', s)
            if m:
                mo, dy, yr = m.group(1), m.group(2), m.group(3)
                if len(yr) == 2:
                    yr = '20' + yr
                try:
                    return datetime(int(yr), int(mo), int(dy)).strftime('%Y-%m-%d')
                except Exception:
                    pass
            return s

        data_rows = []
        for row in rows[1:]:
            if all(c is None for c in row):
                continue
            data_rows.append([_cell(c) for c in row])
        return jsonify({"columns": headers, "rows": data_rows, "total": len(data_rows)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/leads/bulk-upload/templates", methods=["GET"])
@login_required
def bulk_upload_templates_list():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, mapping FROM bulk_upload_templates ORDER BY name"
    ).fetchall()
    conn.close()
    return jsonify([{"id": r["id"], "name": r["name"],
                     "mapping": json.loads(r["mapping"])} for r in rows])


@app.route("/leads/bulk-upload/templates", methods=["POST"])
@login_required
def bulk_upload_templates_save():
    data    = request.get_json(force=True, silent=True) or {}
    name    = (data.get("name") or "").strip()
    mapping = data.get("mapping") or {}
    if not name:
        return jsonify({"error": "Template name required"}), 400
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO bulk_upload_templates (name, mapping, created_by) VALUES (?,?,?)",
        (name, json.dumps(mapping), current_user.id)
    )
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return jsonify({"id": tid, "name": name, "mapping": mapping})


@app.route("/leads/bulk-upload/check", methods=["POST"])
@login_required
def bulk_upload_check():
    data   = request.get_json(force=True, silent=True) or {}
    emails = [e.strip().lower() for e in (data.get("emails") or []) if e and str(e).strip()]
    if not emails:
        return jsonify({"existing": []})
    conn = get_db()
    placeholders = ",".join("?" * len(emails))
    rows = conn.execute(
        f"SELECT email, first_name, last_name FROM leads WHERE LOWER(email) IN ({placeholders})",
        emails
    ).fetchall()
    conn.close()
    existing = {r["email"].lower(): f"{r['first_name']} {r['last_name']}".strip()
                for r in rows}
    return jsonify({"existing": existing})


@app.route("/leads/bulk-upload/import-one", methods=["POST"])
@login_required
def bulk_upload_import_one():
    data            = request.get_json(force=True, silent=True) or {}
    country_val     = (data.get("country") or "").strip()
    comments        = (data.get("lead_comments") or "")
    form_req        = (data.get("lead_form_request") or "")
    update_existing = bool(data.get("update_existing"))
    email_val       = (data.get("email") or "").strip()

    first_name          = (data.get("first_name") or "").strip()
    last_name           = (data.get("last_name")  or "").strip()
    company_name        = (data.get("company_name") or "").strip()
    proposal_filename   = (data.get("proposal_filename") or "").strip() or None
    salesforce_url      = (data.get("salesforce_url") or "").strip() or None
    lead_bdr            = (data.get("lead_bdr") or "")
    company_size        = data.get("company_size") or derive_company_size(comments)
    lead_type           = data.get("lead_type")   or derive_lead_type(form_req)
    readiness           = data.get("readiness")   or derive_readiness(comments)
    target_date         = (data.get("estimated_target_date") or "")
    compliance_standard = data.get("compliance_standard") or derive_compliance_standard(comments)
    region              = data.get("region") or derive_region(country_val)
    received_date       = (data.get("received_date") or "")
    lead_status         = (data.get("lead_status") or "")

    conn = get_db()
    try:
        if update_existing and email_val:
            existing = conn.execute(
                "SELECT id FROM leads WHERE LOWER(email) = ?", (email_val.lower(),)
            ).fetchone()
            if existing:
                conn.execute("""
                    UPDATE leads SET
                      first_name=?, last_name=?, company_name=?,
                      lead_comments=?, lead_form_request=?, proposal_filename=?,
                      lead_bdr=?, company_size=?, lead_type=?, readiness=?,
                      estimated_target_date=?, country=?, compliance_standard=?,
                      region=?, received_date=?, lead_status=?, salesforce_url=?
                    WHERE id=?
                """, (
                    first_name, last_name, company_name,
                    comments, form_req, proposal_filename,
                    lead_bdr, company_size, lead_type, readiness,
                    target_date, country_val, compliance_standard,
                    region, received_date, lead_status, salesforce_url, existing["id"]
                ))
                conn.commit()
                conn.close()
                return jsonify({"ok": True, "action": "updated"})

        conn.execute("""
            INSERT INTO leads
              (first_name, last_name, company_name, email, lead_comments,
               lead_form_request, proposal_filename, lead_bdr,
               company_size, lead_type, readiness, estimated_target_date,
               country, compliance_standard, region, created_by, received_date,
               lead_status, salesforce_url)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            first_name, last_name, company_name, email_val,
            comments, form_req, proposal_filename, lead_bdr,
            company_size, lead_type, readiness, target_date,
            country_val, compliance_standard, region,
            current_user.id, received_date, lead_status, salesforce_url,
        ))
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "action": "inserted"})
    except Exception as e:
        conn.rollback()
        conn.close()
        return jsonify({"error": str(e)}), 500


@app.route("/calendar")
@login_required
def calendar_page():
    return render_template("calendar.html")


@app.route("/api/calendar-data")
@login_required
def api_calendar_data():
    month = request.args.get("month", _date.today().strftime("%Y-%m"))
    conn  = get_db()
    sent_rows = conn.execute(
        "SELECT s.sent_on, COUNT(*) as cnt FROM lead_email_schedule s"
        " JOIN leads l ON l.id = s.lead_id"
        " WHERE s.sent_on LIKE ? AND s.sent_on IS NOT NULL"
        " AND (l.archived IS NULL OR l.archived = 0)"
        " AND (l.is_hot IS NULL OR l.is_hot = 0)"
        " GROUP BY s.sent_on",
        (month + "-%",)
    ).fetchall()
    due_rows = conn.execute(
        "SELECT s.due_on, COUNT(*) as cnt FROM lead_email_schedule s"
        " JOIN leads l ON l.id = s.lead_id"
        " WHERE s.due_on LIKE ? AND s.due_on IS NOT NULL AND s.sent_on IS NULL"
        " AND (l.archived IS NULL OR l.archived = 0)"
        " AND (l.is_hot IS NULL OR l.is_hot = 0)"
        " GROUP BY s.due_on",
        (month + "-%",)
    ).fetchall()
    conn.close()
    return jsonify({
        "sent": {r["sent_on"]: r["cnt"] for r in sent_rows},
        "due":  {r["due_on"]:  r["cnt"] for r in due_rows},
    })


@app.route("/api/preferences", methods=["GET", "POST"])
@login_required
def user_preferences():
    conn = get_db()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        conn.execute("UPDATE users SET preferences=? WHERE id=?",
                     (json.dumps(data), current_user.id))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})
    row = conn.execute("SELECT preferences FROM users WHERE id=?",
                       (current_user.id,)).fetchone()
    conn.close()
    prefs = {}
    if row and row["preferences"]:
        try:
            prefs = json.loads(row["preferences"])
        except Exception:
            pass
    return jsonify(prefs)


@app.route("/leads/create", methods=["POST"])
@login_required
def create_lead():
    try:
        proposal_filename = request.form.get("proposal_url", "").strip() or None
        comments = request.form.get("lead_comments", "")
        form_req = request.form.get("lead_form_request", "")

        country_val = request.form.get("country", "").strip()
        conn = get_db()
        conn.execute("""
            INSERT INTO leads
              (first_name, last_name, company_name, email, lead_comments,
               lead_form_request, proposal_filename, lead_bdr,
               company_size, lead_type, readiness, estimated_target_date,
               country, compliance_standard, region, created_by, received_date,
               lead_status, cc_emails, salesforce_url)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            request.form.get("first_name", "").strip(),
            request.form.get("last_name", "").strip(),
            request.form.get("company_name", "").strip(),
            request.form.get("email", "").strip(),
            comments,
            form_req,
            proposal_filename,
            request.form.get("lead_bdr", ""),
            derive_company_size(comments),
            derive_lead_type(form_req),
            derive_readiness(comments),
            request.form.get("estimated_target_date", ""),
            country_val,
            derive_compliance_standard(comments),
            derive_region(country_val),
            current_user.id,
            request.form.get("received_date", ""),
            request.form.get("lead_status", ""),
            request.form.get("cc_emails", "").strip() or None,
            request.form.get("salesforce_url", "").strip() or None,
        ))
        conn.commit()
        conn.close()
        return redirect(url_for("leads"))
    except Exception as e:
        app.logger.exception("create_lead failed")
        return f"<h2>Error saving lead</h2><pre>{e}</pre><a href='/leads'>Back</a>", 500


@app.route("/leads/<int:lead_id>")
@login_required
def get_lead(lead_id):
    conn = get_db()
    row  = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "Not found"}), 404
    return jsonify(dict(row))


@app.route("/leads/<int:lead_id>/edit", methods=["POST"])
@login_required
def edit_lead(lead_id):
    try:
        conn = get_db()
        old  = conn.execute(
            "SELECT proposal_filename FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        conn.close()

        new_url = request.form.get("proposal_url", "").strip()
        proposal_filename = new_url if new_url else (old["proposal_filename"] if old else None)

        comments = request.form.get("lead_comments", "")
        form_req = request.form.get("lead_form_request", "")

        country_val = request.form.get("country", "").strip()
        conn = get_db()
        conn.execute("""
            UPDATE leads SET
              first_name=?, last_name=?, company_name=?, email=?,
              lead_comments=?, lead_form_request=?, proposal_filename=?,
              lead_bdr=?, company_size=?, lead_type=?, readiness=?,
              estimated_target_date=?, country=?, compliance_standard=?, region=?,
              received_date=?, lead_status=?, cc_emails=?, salesforce_url=?
            WHERE id=?
        """, (
            request.form.get("first_name", "").strip(),
            request.form.get("last_name", "").strip(),
            request.form.get("company_name", "").strip(),
            request.form.get("email", "").strip(),
            comments,
            form_req,
            proposal_filename,
            request.form.get("lead_bdr", ""),
            derive_company_size(comments),
            derive_lead_type(form_req),
            derive_readiness(comments),
            request.form.get("estimated_target_date", ""),
            country_val,
            derive_compliance_standard(comments),
            derive_region(country_val),
            request.form.get("received_date", ""),
            request.form.get("lead_status", ""),
            request.form.get("cc_emails", "").strip() or None,
            request.form.get("salesforce_url", "").strip() or None,
            lead_id,
        ))
        conn.commit()
        conn.close()
        return redirect(url_for("leads"))
    except Exception as e:
        app.logger.exception("edit_lead failed")
        return f"<h2>Error updating lead</h2><pre>{e}</pre><a href='/leads'>Back</a>", 500


@app.route("/leads/<int:lead_id>/delete", methods=["POST"])
@login_required
def delete_lead(lead_id):
    conn = get_db()
    row  = conn.execute(
        "SELECT proposal_filename FROM leads WHERE id = ?", (lead_id,)
    ).fetchone()
    if row and row["proposal_filename"]:
        _delete_proposal(row["proposal_filename"])
    conn.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("leads"))


@app.route("/leads/<int:lead_id>/archive", methods=["POST"])
@login_required
def archive_lead(lead_id):
    conn = get_db()
    row  = conn.execute("SELECT archived FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    new_val = 0 if row["archived"] else 1
    conn.execute("UPDATE leads SET archived=? WHERE id=?", (new_val, lead_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "archived": new_val})


@app.route("/leads/<int:lead_id>/hot", methods=["POST"])
@login_required
def toggle_hot(lead_id):
    conn = get_db()
    row  = conn.execute("SELECT is_hot FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    new_val = 0 if row["is_hot"] else 1
    conn.execute("UPDATE leads SET is_hot=? WHERE id=?", (new_val, lead_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "is_hot": new_val})


@app.route("/leads/<int:lead_id>/fetch-target-date", methods=["POST"])
@login_required
def fetch_target_date(lead_id):
    conn = get_db()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        conn.close()
        return jsonify({"error": "Lead not found"}), 404
    prop_url = (lead["proposal_filename"] or "").strip()
    conn.close()
    print(f"[fetch_target_date] lead_id={lead_id}  proposal_filename={prop_url!r}", flush=True)
    if not prop_url:
        return jsonify({"error": "No proposal attached to this lead"}), 400

    # Resolve proposal to a local PPTX path
    tmp_path = None
    try:
        if prop_url.startswith("http"):
            raw_fname  = os.path.basename(urllib.parse.urlparse(prop_url).path)
            safe_fname = re.sub(r'[<>:"/\\|?*]', '_', raw_fname)
            tmp_path   = os.path.join(tempfile.gettempdir(), safe_fname)
            print(f"[fetch_target_date] downloading remote URL -> {tmp_path}", flush=True)
            urllib.request.urlretrieve(prop_url, tmp_path)
            file_size = os.path.getsize(tmp_path)
            print(f"[fetch_target_date] download complete  size={file_size:,} bytes", flush=True)
        else:
            fname    = os.path.basename(prop_url.lstrip("/").replace("proposals/", "", 1))
            src      = os.path.abspath(os.path.join(PROPOSALS_DIR, fname))
            tmp_path = os.path.join(tempfile.gettempdir(), fname)
            print(f"[fetch_target_date] copying local file  src={src}  dst={tmp_path}", flush=True)
            shutil.copy2(src, tmp_path)
            file_size = os.path.getsize(tmp_path)
            print(f"[fetch_target_date] copy complete  size={file_size:,} bytes", flush=True)
    except Exception as exc:
        print(f"[fetch_target_date] ERROR during file resolution: {exc}", flush=True)
        return jsonify({"error": f"Could not download proposal: {exc}"}), 500

    # Parse the PPTX for the target date
    try:
        from pptx import Presentation
        from pptx.util import Pt
        print(f"[fetch_target_date] opening PPTX: {tmp_path}", flush=True)
        prs      = Presentation(tmp_path)
        print(f"[fetch_target_date] PPTX opened  total slides={len(prs.slides)}", flush=True)
        date_iso = None
        target_slide = None

        for idx, slide in enumerate(prs.slides):
            title_shape = slide.shapes.title
            title_text  = title_shape.text if title_shape else "(no title)"
            print(f"[fetch_target_date]   slide {idx+1}: title={title_text!r}", flush=True)
            if title_shape and "preparedness review" in title_shape.text.lower():
                target_slide = slide
                print(f"[fetch_target_date] -> matched preparedness review slide at index {idx+1}", flush=True)
                break

        if target_slide is None:
            print(f"[fetch_target_date] ERROR: no 'preparedness review' slide found in {len(prs.slides)} slides", flush=True)
            return jsonify({"error": "Slide 'Your Preparedness Review' not found in proposal"}), 404

        # Collect all text from that slide — recurse into groups and tables
        def _extract_texts(shapes):
            parts = []
            for shape in shapes:
                # Group shapes contain nested shapes
                if hasattr(shape, 'shapes'):
                    parts.extend(_extract_texts(shape.shapes))
                # Tables have cells
                elif hasattr(shape, 'table'):
                    for row in shape.table.rows:
                        for cell in row.cells:
                            parts.append(cell.text_frame.text)
                elif shape.has_text_frame:
                    parts.append(shape.text_frame.text)
            return parts

        texts = _extract_texts(target_slide.shapes)
        full_text = " ".join(texts)
        print(f"[fetch_target_date] slide full text ({len(full_text)} chars, {len(texts)} text blocks): {full_text[:800]!r}", flush=True)

        # Normalise: collapse newlines, non-breaking spaces, runs of whitespace -> single space
        # python-pptx joins paragraphs with \n; PPTX also uses \xa0; regex `.` won't cross \n
        normalised = re.sub(r'[\xa0\s]+', ' ', full_text).strip()
        print(f"[fetch_target_date] normalised text: {normalised[:500]!r}", flush=True)

        # Match "You can become X compliant by <Month Day, Year>" (various formats)
        m = re.search(
            r'[Yy]ou can become .+? by\s+([A-Za-z]+ \d{1,2},?\s*\d{4})',
            normalised
        )
        if not m:
            # Fallback: any "by Month Day, Year" pattern on the slide
            m = re.search(r'by\s+([A-Za-z]+ \d{1,2},?\s*\d{4})', normalised)
        if not m:
            print(f"[fetch_target_date] ERROR: regex found no date in normalised text: {normalised[:400]!r}", flush=True)
            return jsonify({"error": "Could not find target date in the slide text", "slide_text": normalised[:400]}), 404

        raw_date = m.group(1).strip().rstrip(",")
        print(f"[fetch_target_date] regex matched raw date: {raw_date!r}", flush=True)

        # Parse with strptime trying common formats
        parsed = None
        for fmt in ("%b %d %Y", "%b %d, %Y", "%B %d %Y", "%B %d, %Y"):
            try:
                parsed = datetime.strptime(raw_date.replace(",", ""), fmt.replace(",", ""))
                print(f"[fetch_target_date] parsed with fmt={fmt!r} -> {parsed.date()}", flush=True)
                break
            except ValueError:
                pass
        if parsed is None:
            print(f"[fetch_target_date] ERROR: could not parse date string {raw_date!r}", flush=True)
            return jsonify({"error": f"Could not parse date: {raw_date}"}), 500

        date_iso = parsed.strftime("%Y-%m-%d")
        date_display = parsed.strftime("%m/%d/%Y")

        # Persist to DB
        conn2 = get_db()
        conn2.execute(
            "UPDATE leads SET estimated_target_date=? WHERE id=?",
            (date_iso, lead_id)
        )
        conn2.commit()
        conn2.close()
        print(f"[fetch_target_date] DB updated  lead_id={lead_id}  estimated_target_date={date_iso}", flush=True)

        return jsonify({"ok": True, "date_iso": date_iso, "date_display": date_display})

    except Exception as exc:
        app.logger.exception("fetch_target_date error")
        print(f"[fetch_target_date] UNHANDLED EXCEPTION: {exc}", flush=True)
        return jsonify({"error": str(exc)}), 500


@app.route("/leads/<int:lead_id>/comments", methods=["GET"])
@login_required
def get_lead_comments(lead_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT id, user_name, comment, created_at FROM lead_comments"
        " WHERE lead_id=? ORDER BY created_at ASC",
        (lead_id,)
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/leads/<int:lead_id>/comments", methods=["POST"])
@login_required
def add_lead_comment(lead_id):
    data    = request.get_json(force=True, silent=True) or {}
    comment = (data.get("comment") or "").strip()
    if not comment:
        return jsonify({"error": "Empty comment"}), 400
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO lead_comments (lead_id, user_id, user_name, comment) VALUES (?,?,?,?)",
        (lead_id, current_user.id, current_user.name, comment)
    )
    row_id = cur.lastrowid
    row = conn.execute(
        "SELECT id, user_name, comment, created_at FROM lead_comments WHERE id=?",
        (row_id,)
    ).fetchone()
    conn.commit()
    conn.close()
    return jsonify(dict(row))


@app.route("/leads/<int:lead_id>/schedule/<int:email_num>/due", methods=["POST"])
@login_required
def update_due_date(lead_id, email_num):
    data   = request.get_json(force=True, silent=True) or {}
    due_on = (data.get("due_on") or "").strip()
    conn   = get_db()

    # Fetch current due date to compute delta for subsequent emails
    existing = conn.execute(
        "SELECT due_on FROM lead_email_schedule WHERE lead_id=? AND email_number=?",
        (lead_id, email_num)
    ).fetchone()
    old_due = existing["due_on"] if existing else None

    if due_on:
        conn.execute(
            "INSERT INTO lead_email_schedule (lead_id, email_number, due_on)"
            " VALUES (?,?,?)"
            " ON CONFLICT(lead_id, email_number) DO UPDATE SET due_on=excluded.due_on",
            (lead_id, email_num, due_on)
        )
        # Shift subsequent emails by the same delta if the old date existed
        if old_due and old_due != due_on:
            try:
                delta = _date.fromisoformat(due_on) - _date.fromisoformat(old_due)
                later = conn.execute(
                    "SELECT email_number, due_on FROM lead_email_schedule"
                    " WHERE lead_id=? AND email_number>? AND due_on IS NOT NULL",
                    (lead_id, email_num)
                ).fetchall()
                for row in later:
                    shifted = (_date.fromisoformat(row["due_on"]) + delta).isoformat()
                    conn.execute(
                        "UPDATE lead_email_schedule SET due_on=? WHERE lead_id=? AND email_number=?",
                        (shifted, lead_id, row["email_number"])
                    )
            except (ValueError, TypeError):
                pass
    else:
        conn.execute(
            "UPDATE lead_email_schedule SET due_on=NULL WHERE lead_id=? AND email_number=?",
            (lead_id, email_num)
        )

    conn.commit()
    schedule = _load_schedule(lead_id, conn)
    conn.close()
    return jsonify({"schedule": schedule})


@app.route("/leads/<int:lead_id>/emails")
@login_required
def lead_emails(lead_id):
    conn = get_db()
    row  = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    conn.close()
    if not row:
        return redirect(url_for("leads"))

    lead = dict(row)

    # Map lead fields → email curator filter params
    # Only filter by lead_category if that value exists in the emails table
    conn2 = get_db()
    _lt = lead["lead_type"] or ""
    _exists = conn2.execute(
        "SELECT 1 FROM emails WHERE lead_category=? LIMIT 1", (_lt,)
    ).fetchone()
    conn2.close()
    lead_category = _lt if _exists else ""

    proposal_url = lead["proposal_filename"] or ""

    return redirect(url_for(
        "index",
        lead_id             = lead_id,
        lead_category       = lead_category,
        company_size        = lead["company_size"]         or "",
        readiness           = lead["readiness"]            or "",
        compliance_standard = lead["compliance_standard"]  or "",
        region              = lead["region"]               or "",
        lead_name           = f"{lead['first_name'] or ''} {lead['last_name'] or ''}".strip(),
        company             = lead["company_name"]         or "",
        lead_email          = lead["email"]                or "",
        lead_summary        = lead["lead_comments"]        or "",
        proposal_url        = proposal_url,
        salesforce_url      = lead["salesforce_url"]        or "",
        target_date         = lead["estimated_target_date"] or "",
    ))


@app.route("/leads/<int:lead_id>/emails/<int:email_id>/toggle", methods=["POST"])
@login_required
def toggle_email_sent(lead_id, email_id):
    import traceback as _tb
    am   = get_account_manager(current_user.email)
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        # Resolve email_number for this email_id
        email_row = conn.execute(
            "SELECT email_number FROM emails WHERE id=?", (email_id,)
        ).fetchone()
        email_number = email_row["email_number"] if email_row else None

        existing = conn.execute(
            "SELECT 1 FROM email_sends WHERE lead_id = ? AND email_id = ?",
            (lead_id, email_id)
        ).fetchone()
        if existing:
            conn.execute(
                "DELETE FROM email_sends WHERE lead_id = ? AND email_id = ?",
                (lead_id, email_id)
            )
            # Clear sent_on for this email_number
            if email_number is not None:
                conn.execute(
                    "UPDATE lead_email_schedule SET sent_on = NULL"
                    " WHERE lead_id = ? AND email_number = ?",
                    (lead_id, email_number)
                )
                # If email 1 unset → clear all due dates for this lead
                if email_number == 1:
                    conn.execute(
                        "UPDATE lead_email_schedule SET due_on = NULL WHERE lead_id = ?",
                        (lead_id,)
                    )
            conn.commit()
            conn.close()
            return jsonify({"sent": False, "account_manager": "", "meeting_slots": None,
                            "schedule": _load_schedule(lead_id)})

        # Compute and freeze meeting slots at moment of sending
        user_row_raw = conn.execute(
            "SELECT * FROM users WHERE id=?", (current_user.id,)
        ).fetchone()
        user_row  = dict(user_row_raw) if user_row_raw else {}
        ics_url   = user_row.get("calendar_ics_url") or ""
        try:
            events = fetch_calendar_events(ics_url) if ics_url.strip() else []
        except Exception:
            events = []
        lead_tz_row = conn.execute("SELECT country FROM leads WHERE id=?", (lead_id,)).fetchone()
        lead_tz = _country_to_tz(lead_tz_row["country"] if lead_tz_row else None)
        slots      = find_meeting_slots(user_row, events, lead_tz=lead_tz) if user_row else []
        slots_json = json.dumps(slots)
        bk_text    = user_row.get("calendar_link_text") or ""
        bk_url     = user_row.get("calendar_link_url")  or ""
        frozen_vars = json.dumps(data.get("frozen_vars") or {})

        conn.execute(
            "INSERT INTO email_sends (lead_id, email_id, sent_by, account_manager,"
            " meeting_slots, booking_link_text, booking_link_url, frozen_vars)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (lead_id, email_id, current_user.id, am, slots_json,
             bk_text or None, bk_url or None, frozen_vars)
        )

        # Record sent_on and recalculate subsequent due dates from actual send date.
        # Cadence gaps: emails 1-2-3 are 1 working day apart,
        #               emails 3-4-5-6 are 2 working days apart.
        _CADENCE_GAPS = {1: 1, 2: 1, 3: 2, 4: 2, 5: 2}  # gap[N] = WDs from email N to N+1
        today = _date.today()
        if email_number is not None:
            conn.execute(
                "INSERT INTO lead_email_schedule (lead_id, email_number, sent_on)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(lead_id, email_number) DO UPDATE SET sent_on=excluded.sent_on",
                (lead_id, email_number, today.isoformat())
            )
            if email_number < 6:
                current_date = today
                for next_num in range(email_number + 1, 7):
                    gap = _CADENCE_GAPS.get(next_num - 1, 2)
                    current_date = _add_working_days(current_date, gap)
                    conn.execute(
                        "INSERT INTO lead_email_schedule (lead_id, email_number, due_on)"
                        " VALUES (?, ?, ?)"
                        " ON CONFLICT(lead_id, email_number)"
                        " DO UPDATE SET due_on=excluded.due_on",
                        (lead_id, next_num, current_date.isoformat())
                    )

        conn.commit()
        schedule = _load_schedule(lead_id, conn)
        conn.close()
        return jsonify({
            "sent":              True,
            "account_manager":   am,
            "meeting_slots":     "\n".join(slots),
            "booking_link_text": bk_text,
            "booking_link_url":  bk_url,
            "frozen_vars":       data.get("frozen_vars") or {},
            "schedule":          schedule,
        })
    except Exception as exc:
        app.logger.error("toggle_email_sent error: %s", _tb.format_exc())
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass
        return jsonify({"error": str(exc), "sent": False}), 500


@app.route("/email-templates")
@login_required
def email_templates():
    conn = get_db()
    edit_id = request.args.get("edit", "")
    filters = {
        "compliance_standard": request.args.get("compliance_standard", ""),
        "region":              request.args.get("region", ""),
        "company_size":        request.args.get("company_size", ""),
        "readiness":           request.args.get("readiness", ""),
        "email_number":        request.args.get("email_number", ""),
    }
    where, params = [], []
    for col in ["compliance_standard", "region", "company_size", "readiness"]:
        if filters[col]:
            where.append(f"{col} = ?")
            params.append(filters[col])
    if filters["email_number"]:
        where.append("email_number = ?")
        params.append(int(filters["email_number"]))
    sql = "SELECT * FROM emails"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY compliance_standard, region, company_size, readiness, email_number"
    emails = conn.execute(sql, params).fetchall()
    distinct = {
        "compliance_standards": [r[0] for r in conn.execute("SELECT DISTINCT compliance_standard FROM emails ORDER BY compliance_standard").fetchall()],
        "regions":              [r[0] for r in conn.execute("SELECT DISTINCT region FROM emails ORDER BY region").fetchall()],
        "company_sizes":        [r[0] for r in conn.execute("SELECT DISTINCT company_size FROM emails ORDER BY company_size").fetchall()],
        "readiness_vals":       [r[0] for r in conn.execute("SELECT DISTINCT readiness FROM emails ORDER BY readiness").fetchall()],
        "email_numbers":        [r[0] for r in conn.execute("SELECT DISTINCT email_number FROM emails ORDER BY email_number").fetchall()],
    }
    conn.close()
    return render_template("email_templates.html", emails=emails, filters=filters, distinct=distinct, edit_id=edit_id)


@app.route("/emails/<int:email_id>/template", methods=["GET"])
@login_required
def get_email_template(email_id):
    conn = get_db()
    row = conn.execute(
        "SELECT id, email_number, subject, body, compliance_standard, region, company_size, readiness, attach_proposal "
        "FROM emails WHERE id=?", (email_id,)
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "Not found"}), 404
    return jsonify({"ok": True, "template": dict(row)})


@app.route("/emails/<int:email_id>/template", methods=["POST"])
@login_required
def update_email_template(email_id):
    data           = request.get_json(silent=True) or {}
    subject        = data.get("subject", "").strip()
    body           = data.get("body", "").strip()
    attach_proposal = 1 if data.get("attach_proposal", True) else 0
    if not body:
        return jsonify({"ok": False, "error": "Body cannot be empty"})
    conn = get_db()
    conn.execute(
        "UPDATE emails SET body=?, subject=?, attach_proposal=? WHERE id=?",
        (body, subject, attach_proposal, email_id),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/proposals/<path:filename>")
@login_required
def download_proposal(filename):
    return send_from_directory(PROPOSALS_DIR, filename, as_attachment=True)


# ── Email curator ─────────────────────────────────────────────────────────────

@app.route("/")
@login_required
def index():
    conn = get_db()
    filters = {
        "lead_categories":    query_distinct("lead_category"),
        "compliance_standards": query_distinct("compliance_standard"),
        "regions":            query_distinct("region"),
        "company_sizes":      query_distinct("company_size"),
        "readiness_values":   query_distinct("readiness"),
        "connection_statuses": query_distinct("connection_status"),
        "email_numbers":      query_distinct("email_number"),
    }
    selected = {k: request.args.get(k, "") for k in [
        "lead_id", "lead_category", "compliance_standard", "region", "company_size",
        "readiness", "connection_status", "email_number", "search",
        "lead_summary", "lead_name", "company", "lead_email", "proposal_url",
        "salesforce_url", "target_date",
    ]}

    # {email_id: ...} dicts for sent emails
    sent_emails     = {}
    sent_slots      = {}
    sent_booking    = {}
    sent_frozen_vars = {}
    email_schedule   = {}  # {email_number: {sent_on, due_on}}
    if selected["lead_id"]:
        try:
            lid  = int(selected["lead_id"])
            rows = conn.execute(
                "SELECT email_id, account_manager, meeting_slots,"
                " booking_link_text, booking_link_url, frozen_vars"
                " FROM email_sends WHERE lead_id = ?", (lid,)
            ).fetchall()
            for r in rows:
                sent_emails[r[0]] = r[1] or ""
                if r[2]:
                    try:
                        sent_slots[r[0]] = "\n".join(json.loads(r[2]))
                    except Exception:
                        pass
                if r[3] or r[4]:
                    sent_booking[r[0]] = {"text": r[3] or "", "url": r[4] or ""}
                if r[5]:
                    try:
                        sent_frozen_vars[r[0]] = json.loads(r[5])
                    except Exception:
                        pass
            email_schedule = _load_schedule(lid, conn)
        except (ValueError, TypeError):
            pass

    current_am   = get_account_manager(current_user.email)
    cur_user_row = conn.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()

    # BDR email and lead CC emails for CC field
    bdr_email     = ""
    lead_cc_emails = ""
    if selected.get("lead_id"):
        try:
            lead_row = conn.execute("SELECT lead_bdr, cc_emails FROM leads WHERE id=?",
                                    (int(selected["lead_id"]),)).fetchone()
            if lead_row:
                if lead_row["lead_bdr"]:
                    bdr_row = conn.execute("SELECT email FROM bdrs WHERE name=?",
                                           (lead_row["lead_bdr"],)).fetchone()
                    bdr_email = (bdr_row["email"] or "") if bdr_row else ""
                lead_cc_emails = (lead_row["cc_emails"] or "").strip()
        except (ValueError, TypeError):
            pass
    current_booking_text  = (cur_user_row["calendar_link_text"] or "") if cur_user_row else ""
    current_booking_url   = (cur_user_row["calendar_link_url"]  or "") if cur_user_row else ""
    current_salesforce_id = (cur_user_row["salesforce_id"]      or "") if cur_user_row else ""
    current_work_email    = (cur_user_row["work_email"]         or "") if cur_user_row else ""
    dl_dir_for_check      = (cur_user_row["download_folder"] if cur_user_row else None) or _default_download_folder()
    proposal_local        = _proposal_is_local(selected.get("proposal_url", ""), dl_dir_for_check)

    where_clauses, params = [], []
    for col in ["lead_category", "compliance_standard", "region",
                "company_size", "readiness", "connection_status"]:
        if selected[col]:
            where_clauses.append(f"{col} = ?")
            params.append(selected[col])
    if selected["email_number"]:
        where_clauses.append("email_number = ?")
        params.append(int(selected["email_number"]))
    if selected["search"]:
        where_clauses.append("(subject LIKE ? OR body LIKE ?)")
        term = f"%{selected['search']}%"
        params.extend([term, term])

    sql = "SELECT * FROM emails"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    sql += " ORDER BY compliance_standard, region, company_size, readiness, email_number"

    emails = conn.execute(sql, params).fetchall()
    total  = conn.execute(
        "SELECT COUNT(*) FROM emails" +
        (" WHERE " + " AND ".join(where_clauses) if where_clauses else ""),
        params,
    ).fetchone()[0]
    variables = conn.execute(
        "SELECT name, source, field FROM variables ORDER BY name"
    ).fetchall()
    conn.close()

    return render_template("index.html", emails=emails, filters=filters,
                           selected=selected, total=total,
                           sent_emails=sent_emails, sent_slots=sent_slots,
                           sent_booking=sent_booking,
                           current_am=current_am,
                           current_booking_text=current_booking_text,
                           current_booking_url=current_booking_url,
                           current_salesforce_id=current_salesforce_id,
                           bdr_email=bdr_email,
                           lead_cc_emails=lead_cc_emails,
                           current_work_email=current_work_email,
                           variables=[dict(v) for v in variables],
                           sent_frozen_vars=sent_frozen_vars,
                           email_schedule=email_schedule,
                           proposal_local=proposal_local)


@app.route("/variables", methods=["GET", "POST"])
@login_required
def variables_page():
    conn = get_db()
    error = None
    if request.method == "POST":
        name   = request.form.get("name", "").strip()
        source = request.form.get("source", "").strip()
        field  = request.form.get("field", "").strip()
        if name and source and field:
            try:
                conn.execute(
                    "INSERT INTO variables(name, source, field) VALUES(?,?,?)"
                    " ON CONFLICT(name) DO UPDATE SET source=excluded.source, field=excluded.field",
                    (name, source, field)
                )
                conn.commit()
            except Exception as ex:
                error = str(ex)
        conn.close()
        return redirect(url_for("variables_page"))
    vars_list = conn.execute("SELECT * FROM variables ORDER BY name").fetchall()
    conn.close()
    field_labels = {
        "company": "Company Name", "lead_name": "Lead Full Name",
        "first_name": "Lead First Name", "lead_email": "Lead Email",
        "proposal_url": "Proposal URL", "target_date": "Estimated Target Date",
        "revised_target_date": "Revised Target Date (Est. Target + 15 days)",
        "name": "AM Full Name",
        "email": "AM Email", "calendar_link_text": "MS Booking Link Text",
        "calendar_link_url": "MS Booking Link URL",
    }
    return render_template("variables.html", variables=vars_list, error=error,
                           FIELD_LABELS=field_labels)


@app.route("/variables/<int:var_id>/delete", methods=["POST"])
@login_required
def delete_variable(var_id):
    conn = get_db()
    conn.execute("DELETE FROM variables WHERE id=?", (var_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("variables_page"))


@app.route("/email/<int:email_id>")
@login_required
def get_email(email_id):
    conn  = get_db()
    email = conn.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()
    conn.close()
    if not email:
        return jsonify({"error": "Not found"}), 404
    return jsonify(dict(email))


# ── File helpers ──────────────────────────────────────────────────────────────

def _save_proposal(file_obj):
    if not file_obj or not file_obj.filename:
        return None
    ext = os.path.splitext(file_obj.filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None
    unique_name = f"{int(time.time())}_{secure_filename(file_obj.filename)}"
    file_obj.save(os.path.join(PROPOSALS_DIR, unique_name))
    return unique_name


def _delete_proposal(filename):
    try:
        os.remove(os.path.join(PROPOSALS_DIR, filename))
    except OSError:
        pass


if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        print("Database not found. Run init_db.py first.")
    else:
        app.run(debug=True, port=5000)
