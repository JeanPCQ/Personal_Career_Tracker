"""
Job Tracker
Track job applications on your own computer: a table with a status
dropdown, a pop-up with job info, job description, contacts, a dated log
and PDF attachments, and charts.

On first run, choose a folder outside this project for the database and
PDFs. The folder location is remembered in your home directory.

The interface lives in templates/index.html and static/.

Run:   python app.py      (or double-click run.bat)
Open:  http://127.0.0.1:5001   (opens automatically)
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from flask import Flask, g, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from job_sources import (
    JobSourceError,
    JobSourceRateLimitError,
    PROVIDER_LABELS,
    RATE_LIMIT_FALLBACK_SECONDS,
    fetch_jobs,
    filters_by_location,
    parse_board_url,
)

# ==============================================================================
# SETTINGS
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path.home() / ".job-tracker"
CONFIG_PATH = CONFIG_DIR / "config.json"
DEFAULT_DATA_DIR = Path.home() / "JobTrackerData"


def path_is_inside_project(path: Path) -> bool:
    return path == BASE_DIR or BASE_DIR in path.parents


def load_storage_config():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, json.JSONDecodeError):
        return None, "Could not read the saved data-folder setting. Choose a folder again."

    if not isinstance(config, dict) or not isinstance(config.get("data_dir"), str) or not config["data_dir"].strip():
        return None, "The saved data-folder setting is invalid. Choose a folder again."

    try:
        data_dir = Path(config["data_dir"]).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None, "The saved data-folder setting is invalid. Choose a folder again."
    if path_is_inside_project(data_dir):
        return None, "The saved data folder is inside the project. Choose a folder outside it."
    return data_dir, None


CONFIGURED_DATA_DIR, CONFIG_ERROR = load_storage_config()
STORAGE_CONFIGURED = CONFIGURED_DATA_DIR is not None
DATA_DIR = CONFIGURED_DATA_DIR or DEFAULT_DATA_DIR
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "jobs.db"
STORAGE_ERROR = CONFIG_ERROR
STORAGE_INITIALIZED = False

HOST, PORT = "127.0.0.1", 5001      # 5001 so it can run next to SQL Explorer (5000)
MAX_PDF_MB = 25

STATUSES = ["Applied", "Interviewing", "Negotiating", "Offer",
            "Accepted", "Rejected", "Ghosted", "Withdrawn"]
CLOSED_STATUSES = ["Accepted", "Rejected", "Ghosted", "Withdrawn"]   # no follow-up reminders
ATTACHMENT_KINDS = {"resume": "Resume", "cover_letter": "Cover letter"}

DEFAULT_JOB_HUNT_TITLE_TERMS = (
    "Analyst", "SQL", "Database", "Power BI", "Engineer",
    "Supply Chain", "Buyer", "Planner", "Purchasing",
)
DEFAULT_JOB_HUNT_LOCATIONS = ("New Jersey", "Remote")
JOB_HUNT_TITLE_ALIASES = {
    "analyst": re.compile(r"\banalysts?\b", re.I),
    "sql": re.compile(r"\bsql\b", re.I),
    "database": re.compile(r"\bdatabases?\b", re.I),
    "power bi": re.compile(r"\bpower[\s-]*bi\b", re.I),
    "engineer": re.compile(r"\bengineer(?:s|ing)?\b", re.I),
    "supply chain": re.compile(r"\bsupply[\s-]+chain\b", re.I),
    "buyer": re.compile(r"\bbuyers?\b", re.I),
    "planner": re.compile(r"\bplanners?\b", re.I),
    "purchasing": re.compile(r"\bpurchas(?:e|ing|er|ers)\b", re.I),
}
JOB_HUNT_LOCATION_ALIASES = {
    "new jersey": re.compile(
        r"\bnew[\s-]+jersey\b|(?<![a-z])n\.?\s*j\.?(?![a-z])", re.I
    ),
}

APP_FIELDS = {
    "company": "Company", "title": "Job title", "status": "Status",
    "location": "Location", "salary": "Salary", "job_url": "Job link",
    "post_date": "Post date", "applied_date": "Applied date", "follow_up_date": "Follow-up date",
    "description": "Job description",
}
DATE_FIELDS = {"post_date", "applied_date", "follow_up_date"}
CONTACT_FIELDS = ["name", "role", "email", "phone", "linkedin", "notes"]


def job_hunt_criteria_data(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """SELECT title_terms, locations
           FROM job_hunt_criteria WHERE id = 1"""
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("Job Hunting criteria have not been initialized.")
    return {
        "title_terms": json.loads(row[0]),
        "locations": json.loads(row[1]),
    }


def _criterion_matches(value: str, term: str, aliases: dict) -> bool:
    value = value or ""
    alias = aliases.get(term.casefold())
    if alias:
        return alias.search(value) is not None
    parts = term.split()
    if not parts:
        return False
    pattern = r"(?<!\w)" + r"\s+".join(re.escape(part) for part in parts) + r"(?!\w)"
    return re.search(pattern, value, re.I) is not None


def job_hunt_matches_criteria(
    title: str,
    location: str,
    criteria: Optional[dict] = None,
    check_location: bool = True,
) -> bool:
    """check_location is False when the board's own URL filters already picked
    the places; Workday then often reports only "2 Locations", which no
    location term can match."""
    if criteria is None:
        criteria = {
            "title_terms": DEFAULT_JOB_HUNT_TITLE_TERMS,
            "locations": DEFAULT_JOB_HUNT_LOCATIONS,
        }
    return (
        any(_criterion_matches(title, term, JOB_HUNT_TITLE_ALIASES)
            for term in criteria["title_terms"])
        and (not check_location
             or any(_criterion_matches(location, term, JOB_HUNT_LOCATION_ALIASES)
                    for term in criteria["locations"]))
    )


def _source_checks_location(config_json: Optional[str]) -> bool:
    try:
        config = json.loads(config_json or "{}")
    except (TypeError, ValueError):
        return True
    return not filters_by_location(config if isinstance(config, dict) else {})


def delete_nonmatching_job_hunt_jobs(
    conn: sqlite3.Connection,
    source_id: Optional[int] = None,
    criteria: Optional[dict] = None,
) -> int:
    if criteria is None:
        criteria = job_hunt_criteria_data(conn)
    query = """SELECT j.id, j.title, j.location, s.config_json
               FROM job_hunt_jobs j LEFT JOIN job_hunt_sources s ON s.id = j.source_id"""
    if source_id is None:
        rows = conn.execute(query).fetchall()
    else:
        rows = conn.execute(query + " WHERE j.source_id = ?", (source_id,)).fetchall()
    ids = [
        (row[0],) for row in rows
        if not job_hunt_matches_criteria(
            row[1], row[2], criteria, check_location=_source_checks_location(row[3])
        )
    ]
    if ids:
        conn.executemany("DELETE FROM job_hunt_jobs WHERE id = ?", ids)
    return len(ids)


SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,   -- never reused, so #14 always means the same job
    company         TEXT NOT NULL,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'Applied',
    location        TEXT NOT NULL DEFAULT '',
    salary          TEXT NOT NULL DEFAULT '',
    job_url         TEXT NOT NULL DEFAULT '',
    post_date       TEXT,
    applied_date    TEXT,
    follow_up_date  TEXT,
    description     TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',             -- migrated to logs on database initialization
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_hunt_criteria (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    title_terms     TEXT NOT NULL,
    locations       TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_hunt_sources (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    provider        TEXT NOT NULL CHECK (provider IN ('greenhouse', 'lever', 'ashby', 'workday', 'phenom')),
    board_key       TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    config_json     TEXT NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1,
    last_checked_at TEXT,
    last_error      TEXT NOT NULL DEFAULT '',
    rate_limited_until REAL,
    server_search   TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE (provider, board_key)
);

CREATE TABLE IF NOT EXISTS job_hunt_jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id           INTEGER REFERENCES job_hunt_sources(id) ON DELETE SET NULL,
    external_id         TEXT NOT NULL,
    provider            TEXT NOT NULL,
    company             TEXT NOT NULL,
    title               TEXT NOT NULL,
    location            TEXT NOT NULL DEFAULT '',
    post_date           TEXT,
    job_url             TEXT NOT NULL DEFAULT '',
    first_seen_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    is_open             INTEGER NOT NULL DEFAULT 1,
    application_id      INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    UNIQUE (source_id, external_id)
);

CREATE TABLE IF NOT EXISTS contacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    name            TEXT NOT NULL DEFAULT '',
    role            TEXT NOT NULL DEFAULT '',
    email           TEXT NOT NULL DEFAULT '',
    phone           TEXT NOT NULL DEFAULT '',
    linkedin        TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    log_date        TEXT NOT NULL,
    status          TEXT NOT NULL,
    notes           TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL,                       -- 'resume' or 'cover_letter'
    filename        TEXT NOT NULL,                       -- the name you uploaded it as
    stored_name     TEXT NOT NULL,                       -- the name in data/files
    size            INTEGER NOT NULL,
    uploaded_at     TEXT NOT NULL,
    UNIQUE (application_id, kind)                        -- one resume and one cover letter per application
);

CREATE INDEX IF NOT EXISTS idx_contacts_application ON contacts(application_id);
CREATE INDEX IF NOT EXISTS idx_logs_application ON logs(application_id, log_date, id);
CREATE INDEX IF NOT EXISTS idx_job_hunt_openings ON job_hunt_jobs(is_open, post_date);
"""

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_PDF_MB * 1024 * 1024


# ==============================================================================
# ERRORS
# ==============================================================================

class ApiError(Exception):
    """An error the browser should show to the user."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@app.errorhandler(ApiError)
def handle_api_error(err: ApiError):
    return jsonify({"error": err.message}), err.status


@app.errorhandler(RequestEntityTooLarge)
def handle_too_large(_err):
    return jsonify({"error": f"That file is too big. PDFs can be up to {MAX_PDF_MB} MB."}), 413


@app.errorhandler(Exception)
def handle_unexpected(err: Exception):
    if isinstance(err, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"error": err.description}), err.code
        return err
    app.logger.exception(err)
    return jsonify({"error": f"Something went wrong on the server: {err}"}), 500


@app.before_request
def require_storage_for_api():
    if request.path.startswith("/api/") and not storage_ready():
        raise ApiError("Choose or create a data folder before using Job Tracker.", 503)


# ==============================================================================
# DATABASE
# ==============================================================================

def migrate_job_hunt_source_provider_check(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'job_hunt_sources'"
    ).fetchone()
    if row is None or "'phenom'" in row[0].lower():
        return

    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("""
        CREATE TABLE job_hunt_sources_new (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT NOT NULL,
            provider        TEXT NOT NULL CHECK (provider IN ('greenhouse', 'lever', 'ashby', 'workday', 'phenom')),
            board_key       TEXT NOT NULL,
            source_url      TEXT NOT NULL,
            config_json     TEXT NOT NULL DEFAULT '{}',
            active          INTEGER NOT NULL DEFAULT 1,
            last_checked_at TEXT,
            last_error      TEXT NOT NULL DEFAULT '',
            rate_limited_until REAL,
            server_search   TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL,
            UNIQUE (provider, board_key)
        )
    """)
    conn.execute("""
        INSERT INTO job_hunt_sources_new
        SELECT id, name, provider, board_key, source_url, config_json, active,
               last_checked_at, last_error, rate_limited_until, server_search, created_at
        FROM job_hunt_sources
    """)
    conn.execute("DROP TABLE job_hunt_sources")
    conn.execute("ALTER TABLE job_hunt_sources_new RENAME TO job_hunt_sources")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


def init_db(data_dir: Optional[Path] = None) -> None:
    data_dir = data_dir or DATA_DIR
    (data_dir / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
    with sqlite3.connect(data_dir / "jobs.db") as conn:
        conn.executescript(SCHEMA)
        source_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(job_hunt_sources)")
        }
        if "rate_limited_until" not in source_columns:
            conn.execute("ALTER TABLE job_hunt_sources ADD COLUMN rate_limited_until REAL")
        if "server_search" not in source_columns:
            criteria_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(job_hunt_criteria)")
            }
            legacy_workday_search = ""
            if "workday_search_text" in criteria_columns:
                criteria_row = conn.execute(
                    "SELECT workday_search_text FROM job_hunt_criteria WHERE id = 1"
                ).fetchone()
                if criteria_row:
                    legacy_workday_search = criteria_row[0] or ""
            conn.execute(
                """ALTER TABLE job_hunt_sources
                   ADD COLUMN server_search TEXT NOT NULL DEFAULT ''"""
            )
            for source_row in conn.execute(
                "SELECT id, provider, config_json FROM job_hunt_sources"
            ).fetchall():
                source_search = ""
                if source_row[1] == "workday":
                    source_search = legacy_workday_search
                elif source_row[1] == "phenom":
                    source_search = json.loads(source_row[2] or "{}").get(
                        "search_text", ""
                    )
                if source_search:
                    conn.execute(
                        "UPDATE job_hunt_sources SET server_search = ? WHERE id = ?",
                        (source_search, source_row[0]),
                    )
        migrate_job_hunt_source_provider_check(conn)
        conn.execute(
            """INSERT OR IGNORE INTO job_hunt_criteria
               (id, title_terms, locations, updated_at) VALUES (1, ?, ?, ?)""",
            (json.dumps(DEFAULT_JOB_HUNT_TITLE_TERMS),
             json.dumps(DEFAULT_JOB_HUNT_LOCATIONS), now()),
        )
        legacy_notes = conn.execute(
            "SELECT id, status, notes FROM applications WHERE trim(notes) <> ''"
        ).fetchall()
        if legacy_notes:
            stamp = now()
            log_date = dt.date.today().isoformat()
            conn.executemany(
                """INSERT INTO logs
                   (application_id, log_date, status, notes, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(app_id, log_date, status, notes, stamp, stamp)
                 for app_id, status, notes in legacy_notes],
            )
            conn.executemany(
                "UPDATE applications SET notes = '' WHERE id = ?",
                [(app_id,) for app_id, _, _ in legacy_notes],
            )
        criteria = job_hunt_criteria_data(conn)
        discarded = delete_nonmatching_job_hunt_jobs(conn, criteria=criteria)
        if discarded:
            conn.commit()
            conn.execute("VACUUM")
            app.logger.info(
                "Discarded %d Job Hunting postings outside the title/location criteria",
                discarded,
            )


def save_storage_config(data_dir: Path) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary_path = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.tmp")
    temporary_path.write_text(
        json.dumps({"data_dir": str(data_dir)}, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(CONFIG_PATH)


def storage_ready() -> bool:
    global STORAGE_ERROR, STORAGE_INITIALIZED
    if not STORAGE_CONFIGURED:
        return False
    if not DATA_DIR.is_dir():
        STORAGE_INITIALIZED = False
        STORAGE_ERROR = f"The saved data folder was not found: {DATA_DIR}"
        return False
    if STORAGE_INITIALIZED and DB_PATH.is_file() and FILES_DIR.is_dir():
        return True
    try:
        init_db()
    except (OSError, sqlite3.Error) as err:
        app.logger.exception("Could not initialize the data folder %s", DATA_DIR)
        STORAGE_INITIALIZED = False
        STORAGE_ERROR = f"Could not use the saved data folder: {err}"
        return False
    STORAGE_ERROR = None
    STORAGE_INITIALIZED = True
    return True


def db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def touch(app_id: int) -> None:
    db().execute("UPDATE applications SET updated_at = ? WHERE id = ?", (now(), app_id))


def get_application_row(app_id: int) -> sqlite3.Row:
    row = db().execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None:
        raise ApiError(f"Application #{app_id} doesn't exist.", 404)
    return row


# ==============================================================================
# CLEANING INPUT
# ==============================================================================

def clean_application(body: dict, partial: bool) -> dict:
    out = {}
    for field, label in APP_FIELDS.items():
        if field not in body:
            continue
        value = body[field]
        value = "" if value is None else str(value).strip()

        if field in DATE_FIELDS:
            if value:
                try:
                    dt.date.fromisoformat(value)
                except ValueError:
                    raise ApiError(f"{label} must be a date.")
            value = value or None
        elif field == "status":
            if value not in STATUSES:
                raise ApiError(f"Status must be one of: {', '.join(STATUSES)}.")
        elif field in ("company", "title"):
            if not value:
                raise ApiError(f"{label} can't be empty.")
        elif field == "job_url" and value and not re.match(r"^https?://", value, re.I):
            value = "https://" + value
        out[field] = value

    if not partial:
        if not out.get("company") or not out.get("title"):
            raise ApiError("Company and job title are both needed.")
        out.setdefault("status", "Applied")
    return out


def clean_contact(body: dict) -> dict:
    out = {f: str(body.get(f) or "").strip() for f in CONTACT_FIELDS if f in body}
    if "linkedin" in out and out["linkedin"] and not re.match(r"^https?://", out["linkedin"], re.I):
        out["linkedin"] = "https://" + out["linkedin"]
    return out


def clean_log(body: dict, partial: bool) -> dict:
    if not isinstance(body, dict):
        raise ApiError("A log must be an object.")
    out = {}
    for field in ("log_date", "status", "notes"):
        if field not in body:
            continue
        value = str(body[field] or "").strip()
        if field == "log_date":
            if not value:
                raise ApiError("Log date can't be empty.")
            try:
                dt.date.fromisoformat(value)
            except ValueError:
                raise ApiError("Log date must be a date.")
        elif field == "status" and value not in STATUSES:
            raise ApiError(f"Status must be one of: {', '.join(STATUSES)}.")
        elif field == "notes" and not value:
            raise ApiError("Log notes can't be empty.")
        out[field] = value

    if not partial and any(field not in out for field in ("log_date", "status", "notes")):
        raise ApiError("A log needs a date, status, and notes.")
    return out


# ==============================================================================
# SHAPING RESPONSES
# ==============================================================================

def attachment_json(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "kind": row["kind"], "label": ATTACHMENT_KINDS.get(row["kind"], row["kind"]),
        "filename": row["filename"], "size": row["size"], "uploaded_at": row["uploaded_at"],
        "url": f"/api/attachments/{row['id']}",
    }


def application_detail(app_id: int) -> dict:
    data = dict(get_application_row(app_id))
    data["contacts"] = [dict(r) for r in db().execute(
        "SELECT * FROM contacts WHERE application_id = ? ORDER BY id", (app_id,))]
    data["logs"] = [dict(r) for r in db().execute(
        "SELECT * FROM logs WHERE application_id = ? ORDER BY log_date DESC, id DESC", (app_id,))]
    data["log_text"] = "\n".join(
        f"{row['log_date']} [{row['status']}] {row['notes']}" for row in data["logs"])
    data["attachments"] = [attachment_json(r) for r in db().execute(
        "SELECT * FROM attachments WHERE application_id = ? ORDER BY kind DESC", (app_id,))]
    return data


# ==============================================================================
# ROUTES: page and settings
# ==============================================================================

@app.get("/")
def index():
    if not storage_ready():
        missing_dir = str(DATA_DIR) if STORAGE_CONFIGURED and not DATA_DIR.is_dir() else None
        form_dir = DEFAULT_DATA_DIR if missing_dir else DATA_DIR
        return render_template(
            "setup.html",
            data_dir=str(form_dir),
            error=STORAGE_ERROR,
            missing_dir=missing_dir,
            recommended_dir=str(DEFAULT_DATA_DIR),
        )
    return render_template("index.html")


@app.post("/setup/storage")
def setup_storage():
    global DATA_DIR, FILES_DIR, DB_PATH, STORAGE_CONFIGURED, STORAGE_ERROR, STORAGE_INITIALIZED

    if storage_ready():
        return redirect(url_for("index"))

    raw_dir = request.form.get("data_dir", "").strip()
    if not raw_dir:
        return render_template(
            "setup.html", data_dir="", error="Enter a folder path.",
            missing_dir=None, recommended_dir=str(DEFAULT_DATA_DIR),
        ), 400

    try:
        requested_dir = Path(raw_dir).expanduser()
        if not requested_dir.is_absolute():
            requested_dir = Path.home() / requested_dir
        data_dir = requested_dir.resolve()
    except (OSError, RuntimeError, ValueError) as err:
        return render_template(
            "setup.html", data_dir=raw_dir, error=f"That folder path is not valid: {err}",
            missing_dir=None, recommended_dir=str(DEFAULT_DATA_DIR),
        ), 400

    if path_is_inside_project(data_dir):
        return render_template(
            "setup.html",
            data_dir=raw_dir,
            error="Choose a folder outside the Job Tracker project so personal data cannot be added to GitHub.",
            missing_dir=None,
            recommended_dir=str(DEFAULT_DATA_DIR),
        ), 400

    try:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        init_db(data_dir)
        save_storage_config(data_dir)
    except (OSError, sqlite3.Error) as err:
        app.logger.exception("Could not set up the data folder %s", data_dir)
        STORAGE_ERROR = f"Could not set up that folder: {err}"
        return render_template(
            "setup.html",
            data_dir=raw_dir,
            error=STORAGE_ERROR,
            missing_dir=None,
            recommended_dir=str(DEFAULT_DATA_DIR),
        ), 400

    DATA_DIR = data_dir
    FILES_DIR = data_dir / "files"
    DB_PATH = data_dir / "jobs.db"
    STORAGE_CONFIGURED = True
    STORAGE_ERROR = None
    STORAGE_INITIALIZED = True
    return redirect(url_for("index"))


@app.get("/api/meta")
def api_meta():
    return jsonify({
        "statuses": STATUSES,
        "closed_statuses": CLOSED_STATUSES,
        "attachment_kinds": ATTACHMENT_KINDS,
        "max_pdf_mb": MAX_PDF_MB,
    })


# ==============================================================================
# ROUTES: job hunting
# ==============================================================================

def parse_job_hunt_criteria_field(value, label: str) -> list[str]:
    if not isinstance(value, str):
        raise ApiError(f"Enter {label} as comma- or line-separated values.")
    if len(value) > 10000:
        raise ApiError(f"{label.capitalize()} must be 10,000 characters or fewer.")
    values = []
    seen = set()
    for item in re.split(r"[,;\n]+", value):
        term = item.strip()
        if not term:
            continue
        if len(term) > 80:
            raise ApiError(f"Each {label} entry must be 80 characters or fewer.")
        key = term.casefold()
        if key not in seen:
            values.append(term)
            seen.add(key)
    if not values:
        raise ApiError(f"Enter at least one {label} entry.")
    if len(values) > 100:
        raise ApiError(f"Enter no more than 100 {label} entries.")
    return values


def parse_server_search(value) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ApiError("Server search must be text.")
    value = value.strip()
    if len(value) > 120:
        raise ApiError("Server search must be 120 characters or fewer.")
    terms = []
    seen = set()
    for raw_term in re.split(r"[\n,]+", value):
        term = raw_term.strip()
        if term and term.casefold() not in seen:
            terms.append(term)
            seen.add(term.casefold())
    if len(terms) > 10:
        raise ApiError("Use no more than 10 alternative server-search terms per company.")
    return value


@app.get("/api/job-hunting/criteria")
def get_job_hunt_criteria():
    return jsonify(job_hunt_criteria_data(db()))


@app.put("/api/job-hunting/criteria")
def update_job_hunt_criteria():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ApiError("Criteria must be sent as an object.")
    criteria = {
        "title_terms": parse_job_hunt_criteria_field(body.get("title_terms"), "title terms"),
        "locations": parse_job_hunt_criteria_field(body.get("locations"), "locations"),
    }
    conn = db()
    conn.execute(
        """UPDATE job_hunt_criteria
           SET title_terms = ?, locations = ?, updated_at = ?
           WHERE id = 1""",
        (json.dumps(criteria["title_terms"]), json.dumps(criteria["locations"]),
         now()),
    )
    discarded = delete_nonmatching_job_hunt_jobs(conn, criteria=criteria)
    conn.commit()
    return jsonify({**criteria, "discarded": discarded})


def job_hunt_source_data(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "provider": row["provider"],
        "provider_label": PROVIDER_LABELS[row["provider"]],
        "source_url": row["source_url"],
        "server_search": row["server_search"],
        "last_checked_at": row["last_checked_at"],
        "last_error": row["last_error"],
    }


def job_hunt_job_data(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["source"] = PROVIDER_LABELS.get(data["provider"], "Manual")
    data["status"] = data.get("application_status") or ("Open" if data["is_open"] else "Closed")
    return data


@app.get("/api/job-hunting/sources")
def list_job_hunt_sources():
    rows = db().execute(
        "SELECT * FROM job_hunt_sources WHERE active = 1 ORDER BY name COLLATE NOCASE"
    ).fetchall()
    return jsonify([job_hunt_source_data(row) for row in rows])


@app.post("/api/job-hunting/sources")
def add_job_hunt_source():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        raise ApiError("A company source must be an object.")
    name = str(body.get("name") or "").strip()
    if not name:
        raise ApiError("Enter the company name.")
    if len(name) > 160:
        raise ApiError("Company names must be 160 characters or fewer.")
    try:
        board = parse_board_url(str(body.get("source_url") or ""))
    except JobSourceError as err:
        raise ApiError(str(err)) from err
    requested_search = (
        parse_server_search(body["server_search"])
        if "server_search" in body
        else parse_server_search(board["config"].get("search_text", ""))
    )

    conn = db()
    existing = conn.execute(
        "SELECT id, server_search FROM job_hunt_sources WHERE provider = ? AND board_key = ?",
        (board["provider"], board["board_key"]),
    ).fetchone()
    stamp = now()
    if existing:
        server_search = (
            requested_search
            if "server_search" in body or not existing["server_search"]
            else existing["server_search"]
        )
        conn.execute(
            """UPDATE job_hunt_sources
               SET name = ?, source_url = ?, config_json = ?, server_search = ?,
                   active = 1, last_error = ''
               WHERE id = ?""",
            (name, board["source_url"], json.dumps(board["config"]),
             server_search, existing["id"]),
        )
        source_id = existing["id"]
    else:
        cur = conn.execute(
            """INSERT INTO job_hunt_sources
               (name, provider, board_key, source_url, config_json, server_search, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (name, board["provider"], board["board_key"], board["source_url"],
             json.dumps(board["config"]), requested_search, stamp),
        )
        source_id = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM job_hunt_sources WHERE id = ?", (source_id,)).fetchone()
    return jsonify(job_hunt_source_data(row)), 201


@app.patch("/api/job-hunting/sources/<int:source_id>")
def update_job_hunt_source(source_id: int):
    body = request.get_json(silent=True)
    editable = ("name", "source_url", "server_search")
    if not isinstance(body, dict) or not any(key in body for key in editable):
        raise ApiError("Send a name, source_url or server_search to update this company board.")
    conn = db()
    row = conn.execute(
        "SELECT * FROM job_hunt_sources WHERE id = ? AND active = 1", (source_id,)
    ).fetchone()
    if row is None:
        raise ApiError("That job source doesn't exist.", 404)

    updates: dict = {}
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            raise ApiError("Enter the company name.")
        if len(name) > 160:
            raise ApiError("Company names must be 160 characters or fewer.")
        updates["name"] = name
    board_changed = False
    if "source_url" in body:
        try:
            board = parse_board_url(str(body.get("source_url") or ""))
        except JobSourceError as err:
            raise ApiError(str(err)) from err
        board_changed = (board["provider"], board["board_key"]) != (row["provider"], row["board_key"])
        if board_changed:
            clash = conn.execute(
                "SELECT id, active FROM job_hunt_sources WHERE provider = ? AND board_key = ? AND id != ?",
                (board["provider"], board["board_key"], source_id),
            ).fetchone()
            if clash and clash["active"]:
                raise ApiError("Another tracked company already uses that careers board.", 409)
            if clash:
                # A stopped source holds the board key; its open listings were already closed.
                conn.execute("DELETE FROM job_hunt_sources WHERE id = ?", (clash["id"],))
            updates.update(provider=board["provider"], board_key=board["board_key"],
                           last_checked_at=None, last_error="", rate_limited_until=None)
        updates.update(source_url=board["source_url"], config_json=json.dumps(board["config"]))
    if "server_search" in body:
        updates["server_search"] = parse_server_search(body["server_search"])

    if board_changed:
        # Listings from the old board no longer belong to this source.
        conn.execute(
            "UPDATE job_hunt_jobs SET is_open = 0 WHERE source_id = ? AND application_id IS NULL",
            (source_id,),
        )
    if updates:
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn.execute(
            f"UPDATE job_hunt_sources SET {assignments} WHERE id = ?",
            (*updates.values(), source_id),
        )
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM job_hunt_sources WHERE id = ?", (source_id,)
    ).fetchone()
    return jsonify(job_hunt_source_data(updated))


@app.delete("/api/job-hunting/sources/<int:source_id>")
def remove_job_hunt_source(source_id: int):
    conn = db()
    row = conn.execute(
        "SELECT id FROM job_hunt_sources WHERE id = ? AND active = 1", (source_id,)
    ).fetchone()
    if row is None:
        raise ApiError("That job source doesn't exist.", 404)
    conn.execute(
        "UPDATE job_hunt_sources SET active = 0 WHERE id = ?", (source_id,)
    )
    conn.execute(
        "UPDATE job_hunt_jobs SET is_open = 0 WHERE source_id = ? AND application_id IS NULL",
        (source_id,),
    )
    conn.commit()
    return jsonify({"removed": source_id})


@app.post("/api/job-hunting/sources/<int:source_id>/refresh")
def refresh_job_hunt_source(source_id: int):
    conn = db()
    row = conn.execute(
        "SELECT * FROM job_hunt_sources WHERE id = ? AND active = 1", (source_id,)
    ).fetchone()
    if row is None:
        raise ApiError("That job source doesn't exist.", 404)
    if row["rate_limited_until"] is not None:
        remaining = row["rate_limited_until"] - time.time()
        if remaining > 0:
            minutes = max(1, int((remaining + 59) // 60))
            raise ApiError(
                f"This board is cooling down after rate limiting. Try again in about "
                f"{minutes} minute{'s' if minutes != 1 else ''}.",
                429,
            )
    source = dict(row)
    source["config"] = json.loads(source.pop("config_json") or "{}")
    # Read the filters from the saved URL each time, so boards tracked before
    # URL filters were supported (or saved with older rules) pick them up.
    try:
        board = parse_board_url(source["source_url"])
    except JobSourceError:
        board = None
    if board and (board["provider"], board["board_key"]) == (source["provider"], source["board_key"]):
        if board["config"] != source["config"]:
            source["config"] = board["config"]
            conn.execute(
                "UPDATE job_hunt_sources SET config_json = ? WHERE id = ?",
                (json.dumps(board["config"]), source_id),
            )
            conn.commit()
    check_location = not filters_by_location(source["config"])
    server_search = source.pop("server_search")
    criteria = job_hunt_criteria_data(conn)
    try:
        jobs, complete = fetch_jobs(
            source,
            server_search=server_search,
        )
    except JobSourceRateLimitError as err:
        retry_after = (
            err.retry_after_seconds
            if err.retry_after_seconds is not None
            else RATE_LIMIT_FALLBACK_SECONDS
        )
        conn.execute(
            """UPDATE job_hunt_sources
               SET last_checked_at = ?, last_error = ?, rate_limited_until = ?
               WHERE id = ?""",
            (now(), str(err), time.time() + retry_after, source_id),
        )
        conn.commit()
        minutes = max(1, int((retry_after + 59) // 60))
        raise ApiError(
            f"{err} Refreshes for this board are paused for about "
            f"{minutes} minute{'s' if minutes != 1 else ''}.",
            502,
        ) from err
    except JobSourceError as err:
        conn.execute(
            """UPDATE job_hunt_sources
               SET last_checked_at = ?, last_error = ?, rate_limited_until = NULL
               WHERE id = ?""",
            (now(), str(err), source_id),
        )
        conn.commit()
        raise ApiError(str(err), 502) from err

    stamp = now()
    added = 0
    matching_jobs = []
    discarded = 0
    for job in jobs:
        if job_hunt_matches_criteria(
            job["title"], job["location"], criteria, check_location=check_location
        ):
            matching_jobs.append(job)
        else:
            discarded += 1
            conn.execute(
                "DELETE FROM job_hunt_jobs WHERE source_id = ? AND external_id = ?",
                (source_id, job["external_id"]),
            )

    for job in matching_jobs:
        existing = conn.execute(
            "SELECT id, application_id FROM job_hunt_jobs WHERE source_id = ? AND external_id = ?",
            (source_id, job["external_id"]),
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE job_hunt_jobs
                   SET company = ?, title = ?, location = ?, post_date = ?, job_url = ?,
                       last_seen_at = ?, is_open = ?
                   WHERE id = ?""",
                (job["company"], job["title"], job["location"], job["post_date"],
                 job["job_url"], stamp, int(existing["application_id"] is None), existing["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO job_hunt_jobs
                   (source_id, external_id, provider, company, title, location, post_date,
                    job_url, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (source_id, job["external_id"], job["provider"], job["company"], job["title"],
                 job["location"], job["post_date"], job["job_url"], stamp, stamp),
            )
            added += 1
    discarded += delete_nonmatching_job_hunt_jobs(conn, source_id, criteria)
    if complete:
        conn.execute(
            """UPDATE job_hunt_jobs SET is_open = 0
               WHERE source_id = ? AND last_seen_at < ? AND application_id IS NULL""",
            (source_id, stamp),
        )
    conn.execute(
        """UPDATE job_hunt_sources
           SET last_checked_at = ?, last_error = '', rate_limited_until = NULL
           WHERE id = ?""",
        (stamp, source_id),
    )
    conn.commit()
    return jsonify({
        "source_id": source_id,
        "found": len(matching_jobs),
        "new": added,
        "discarded": discarded,
        "complete": complete,
    })


@app.get("/api/job-hunting/jobs")
def list_job_hunt_jobs():
    rows = db().execute("""
        SELECT j.*
             , a.status AS application_status
        FROM job_hunt_jobs j
        LEFT JOIN job_hunt_sources s ON s.id = j.source_id
        LEFT JOIN applications a ON a.id = j.application_id
        WHERE (j.is_open = 1 AND (j.source_id IS NULL OR s.active = 1))
           OR j.application_id IS NOT NULL
        ORDER BY j.post_date IS NULL, j.post_date DESC, j.first_seen_at DESC, j.id DESC
    """).fetchall()
    return jsonify([job_hunt_job_data(row) for row in rows])


@app.post("/api/job-hunting/jobs/<int:job_id>/apply")
def apply_to_job_hunt_job(job_id: int):
    conn = db()
    job = conn.execute("SELECT * FROM job_hunt_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ApiError("That opening is no longer available in Job Hunting.", 404)
    if job["application_id"] is not None:
        return jsonify({
            "application": application_detail(job["application_id"]),
            "created": False,
        })
    if not job["is_open"]:
        raise ApiError("That opening is no longer available in Job Hunting.", 409)

    today = dt.date.today().isoformat()
    stamp = now()
    source_name = PROVIDER_LABELS.get(job["provider"], "Manual entry")
    log_notes = f"Applied via Job Hunting ({source_name})."
    existing = None
    if job["job_url"]:
        existing = conn.execute(
            "SELECT * FROM applications WHERE lower(job_url) = lower(?) ORDER BY id LIMIT 1",
            (job["job_url"],),
        ).fetchone()
    if existing:
        application_id = existing["id"]
    else:
        cur = conn.execute(
            """INSERT INTO applications
               (company, title, status, location, job_url, post_date, applied_date,
                description, notes, created_at, updated_at)
               VALUES (?, ?, 'Applied', ?, ?, ?, ?, '', '', ?, ?)""",
            (job["company"], job["title"], job["location"], job["job_url"],
             job["post_date"], today, stamp, stamp),
        )
        application_id = cur.lastrowid
        conn.execute(
            """INSERT INTO logs
               (application_id, log_date, status, notes, created_at, updated_at)
               VALUES (?, ?, 'Applied', ?, ?, ?)""",
            (application_id, today, log_notes, stamp, stamp),
        )
    conn.execute(
        "UPDATE job_hunt_jobs SET is_open = 0, application_id = ? WHERE id = ?",
        (application_id, job_id),
    )
    conn.commit()
    return jsonify({
        "application": application_detail(application_id),
        "created": existing is None,
    })


@app.post("/api/job-hunting/jobs/<int:job_id>/link")
def link_job_hunt_job(job_id: int):
    body = request.get_json(silent=True) or {}
    application_id = body.get("application_id") if isinstance(body, dict) else None
    if isinstance(application_id, bool) or not isinstance(application_id, int):
        raise ApiError("Choose an existing application.")

    conn = db()
    job = conn.execute("SELECT * FROM job_hunt_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ApiError("That opening is no longer available in Job Hunting.", 404)
    if job["application_id"] is not None:
        if job["application_id"] == application_id:
            return jsonify({
                "application": application_detail(application_id),
                "linked": False,
            })
        raise ApiError("That opening is already linked to another application.", 409)
    if not job["is_open"]:
        raise ApiError("That opening is no longer available in Job Hunting.", 409)

    get_application_row(application_id)
    updated = conn.execute(
        """UPDATE job_hunt_jobs SET is_open = 0, application_id = ?
           WHERE id = ? AND application_id IS NULL AND is_open = 1""",
        (application_id, job_id),
    )
    if updated.rowcount != 1:
        raise ApiError("That opening was linked or closed by another action. Refresh Job Hunting.", 409)
    conn.commit()
    return jsonify({
        "application": application_detail(application_id),
        "linked": True,
    })


# ==============================================================================
# ROUTES: applications
# ==============================================================================

@app.get("/api/applications")
def list_applications():
    rows = db().execute("""
        SELECT a.*,
               (SELECT group_concat(c.name, ', ') FROM contacts c WHERE c.application_id = a.id) AS contact_names,
               (SELECT count(*) FROM contacts c WHERE c.application_id = a.id)                   AS contact_count,
               (SELECT group_concat(t.kind) FROM attachments t WHERE t.application_id = a.id)    AS attachment_kinds,
               (SELECT group_concat(l.log_date || ' [' || l.status || '] ' || l.notes, char(10))
                  FROM logs l WHERE l.application_id = a.id)                                     AS log_text
        FROM applications a
        ORDER BY a.id DESC
    """).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/applications")
def create_application():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    fields = clean_application(body, partial=False)
    initial_log = str(body.get("initial_log") or body.get("notes") or "").strip()
    stamp = now()
    fields.update(created_at=stamp, updated_at=stamp)
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cur = db().execute(f"INSERT INTO applications ({cols}) VALUES ({marks})", tuple(fields.values()))
    if initial_log:
        db().execute(
            """INSERT INTO logs
               (application_id, log_date, status, notes, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (cur.lastrowid, dt.date.today().isoformat(), fields["status"], initial_log, stamp, stamp),
        )
    db().commit()
    return jsonify(application_detail(cur.lastrowid)), 201


@app.get("/api/applications/<int:app_id>")
def get_application(app_id: int):
    return jsonify(application_detail(app_id))


@app.patch("/api/applications/<int:app_id>")
def update_application(app_id: int):
    get_application_row(app_id)
    fields = clean_application(request.get_json(silent=True) or {}, partial=True)
    if fields:
        fields["updated_at"] = now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        db().execute(f"UPDATE applications SET {sets} WHERE id = ?", (*fields.values(), app_id))
        db().commit()
    return jsonify(application_detail(app_id))


@app.delete("/api/applications/<int:app_id>")
def delete_application(app_id: int):
    get_application_row(app_id)
    stored = [r["stored_name"] for r in db().execute(
        "SELECT stored_name FROM attachments WHERE application_id = ?", (app_id,))]
    db().execute("DELETE FROM applications WHERE id = ?", (app_id,))   # contacts and attachments go with it
    db().commit()
    for name in stored:
        (FILES_DIR / name).unlink(missing_ok=True)
    return jsonify({"deleted": app_id})


# ==============================================================================
# ROUTES: application logs
# ==============================================================================

@app.post("/api/applications/<int:app_id>/logs")
def add_log(app_id: int):
    get_application_row(app_id)
    fields = clean_log(request.get_json(silent=True) or {}, partial=False)
    stamp = now()
    fields.update(application_id=app_id, created_at=stamp, updated_at=stamp)
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    db().execute(f"INSERT INTO logs ({cols}) VALUES ({marks})", tuple(fields.values()))
    touch(app_id)
    db().commit()
    return jsonify(application_detail(app_id)), 201


@app.patch("/api/logs/<int:log_id>")
def update_log(log_id: int):
    row = db().execute("SELECT application_id FROM logs WHERE id = ?", (log_id,)).fetchone()
    if row is None:
        raise ApiError("That log doesn't exist.", 404)
    fields = clean_log(request.get_json(silent=True) or {}, partial=True)
    if fields:
        fields["updated_at"] = now()
        sets = ", ".join(f"{key} = ?" for key in fields)
        db().execute(f"UPDATE logs SET {sets} WHERE id = ?", (*fields.values(), log_id))
        touch(row["application_id"])
        db().commit()
    return jsonify(application_detail(row["application_id"]))


@app.delete("/api/logs/<int:log_id>")
def delete_log(log_id: int):
    row = db().execute("SELECT application_id FROM logs WHERE id = ?", (log_id,)).fetchone()
    if row is None:
        raise ApiError("That log doesn't exist.", 404)
    db().execute("DELETE FROM logs WHERE id = ?", (log_id,))
    touch(row["application_id"])
    db().commit()
    return jsonify(application_detail(row["application_id"]))


# ==============================================================================
# ROUTES: contacts
# ==============================================================================

@app.post("/api/applications/<int:app_id>/contacts")
def add_contact(app_id: int):
    get_application_row(app_id)
    fields = clean_contact(request.get_json(silent=True) or {})
    if not fields.get("name"):
        raise ApiError("A contact needs at least a name.")
    fields.update(application_id=app_id, created_at=now())
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cur = db().execute(f"INSERT INTO contacts ({cols}) VALUES ({marks})", tuple(fields.values()))
    touch(app_id)
    db().commit()
    return jsonify(dict(db().execute("SELECT * FROM contacts WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


@app.patch("/api/contacts/<int:contact_id>")
def update_contact(contact_id: int):
    row = db().execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    if row is None:
        raise ApiError("That contact doesn't exist.", 404)
    fields = clean_contact(request.get_json(silent=True) or {})
    if "name" in fields and not fields["name"]:
        raise ApiError("A contact needs at least a name.")
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        db().execute(f"UPDATE contacts SET {sets} WHERE id = ?", (*fields.values(), contact_id))
        touch(row["application_id"])
        db().commit()
    return jsonify(dict(db().execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()))


@app.delete("/api/contacts/<int:contact_id>")
def delete_contact(contact_id: int):
    row = db().execute("SELECT application_id FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    if row is None:
        raise ApiError("That contact doesn't exist.", 404)
    db().execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
    touch(row["application_id"])
    db().commit()
    return jsonify({"deleted": contact_id})


# ==============================================================================
# ROUTES: PDF attachments
# ==============================================================================

@app.post("/api/applications/<int:app_id>/attachments/<kind>")
def upload_attachment(app_id: int, kind: str):
    if kind not in ATTACHMENT_KINDS:
        raise ApiError("Unknown attachment type.", 404)
    get_application_row(app_id)

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        raise ApiError("No file was sent.")
    head = upload.stream.read(5)
    upload.stream.seek(0)
    if not upload.filename.lower().endswith(".pdf") or head != b"%PDF-":
        raise ApiError("Only PDF files can be attached.")

    original = Path(upload.filename).name
    stored = f"{app_id}_{kind}_{uuid.uuid4().hex[:10]}.pdf"
    dest = FILES_DIR / stored
    upload.save(dest)

    old = db().execute("SELECT stored_name FROM attachments WHERE application_id = ? AND kind = ?",
                       (app_id, kind)).fetchone()
    db().execute("""
        INSERT INTO attachments (application_id, kind, filename, stored_name, size, uploaded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (application_id, kind) DO UPDATE SET
            filename = excluded.filename, stored_name = excluded.stored_name,
            size = excluded.size, uploaded_at = excluded.uploaded_at
    """, (app_id, kind, original, stored, dest.stat().st_size, now()))
    touch(app_id)
    db().commit()
    if old:                                   # remove the replaced PDF from the selected storage folder
        (FILES_DIR / old["stored_name"]).unlink(missing_ok=True)

    row = db().execute("SELECT * FROM attachments WHERE application_id = ? AND kind = ?",
                       (app_id, kind)).fetchone()
    return jsonify(attachment_json(row)), 201


@app.get("/api/attachments/<int:att_id>")
def open_attachment(att_id: int):
    row = db().execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if row is None:
        raise ApiError("That file doesn't exist.", 404)
    path = FILES_DIR / row["stored_name"]
    if not path.is_file():
        raise ApiError(f"The file {row['filename']} is missing from the data folder's files directory.", 404)
    return send_file(path, mimetype="application/pdf", download_name=row["filename"],
                     as_attachment=request.args.get("download") == "1")


@app.delete("/api/attachments/<int:att_id>")
def delete_attachment(att_id: int):
    row = db().execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if row is None:
        raise ApiError("That file doesn't exist.", 404)
    db().execute("DELETE FROM attachments WHERE id = ?", (att_id,))
    touch(row["application_id"])
    db().commit()
    (FILES_DIR / row["stored_name"]).unlink(missing_ok=True)
    return jsonify({"deleted": att_id})


# ==============================================================================

def check_layout() -> bool:
    """The page only looks right if the files sit in the expected folders."""
    needed = ["templates/index.html", "templates/setup.html", "static/style.css", "static/app.js",
              "static/tracker.css", "static/charts.js", "static/charts.css", "static/layout.js", "static/chart.umd.min.js"]
    missing = [n for n in needed if not (BASE_DIR / n).is_file()]
    if missing:
        print("\nJob Tracker can't find some of its files:")
        for n in missing:
            print(f"  missing: {BASE_DIR / n}")
        print("\nUnzip job_tracker.zip as a whole rather than copying files one by one.\n")
        return False
    return True


if __name__ == "__main__":
    if not check_layout():
        raise SystemExit(1)
    url = f"http://{HOST}:{PORT}"
    print(f"Job Tracker is running at {url}  (Ctrl+C to stop)")
    if STORAGE_CONFIGURED:
        print(f"Your data folder is {DATA_DIR}")
    else:
        print(f"Choose a data folder when the browser opens (recommended: {DEFAULT_DATA_DIR})")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False)
