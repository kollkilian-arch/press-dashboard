import os
import csv
import io
import json
import secrets
import re
import threading
import time
import uuid
from datetime import datetime
from functools import wraps
from urllib.parse import quote, quote_plus, urlparse
from flask import Flask, render_template, request, redirect, url_for, flash, Response, jsonify, session, g, has_request_context
from psycopg2 import Error as DatabaseError
from apscheduler.schedulers.background import BackgroundScheduler
from markupsafe import Markup, escape
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from bs4 import BeautifulSoup
import database as db
import categorizer
import exporter
import ai
import assistant_index
import text_fetcher
from fetchers import rss as rss_fetcher, scraper as scraper_fetcher

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)

_NO_FULLTEXT = db.NO_FULLTEXT   # shared sentinel – defined once in database.py

CATEGORIES = {
    "alle":            "Alle",
    "eigene_produkte": "Eigene Produkte",
    "markt":           "Markt",
    "wettbewerber":    "Wettbewerber",
    "sonstige":        "Sonstige",
}

WORKSPACES = {
    "core": {"label": "Standard", "icon": "newspaper"},
    "travel_health": {"label": "Reise & Gesundheit", "icon": "airplane-engines"},
}
TRAVEL_ACCESS_LEVELS = {"none", "viewer", "editor"}

KNOWN_COMPETITORS = [
    "Allianz",
    "AXA",
    "Generali",
    "Zurich",
    "Munich Re",
    "Hannover Rück",
    "Talanx",
    "HDI",
    "ERGO",
    "Signal Iduna",
    "Debeka",
    "R+V",
]

WRITE_ROLES = {"admin", "editor"}
AUTH_EXEMPT_ENDPOINTS = {"login", "logout", "static", "health"}
# Viewer-safe interactive endpoint: lets read-only users ask questions about pinned articles.
# Other AI workflows remain blocked for viewers by the write-role POST guard below.
READ_ONLY_POST_ENDPOINTS = {"api_assistant_ask", "change_password"}
PASSWORD_CHANGE_ALLOWED_ENDPOINTS = {"change_password", "logout", "static"}
ARTICLE_WORKSPACE_ENDPOINTS = {
    "artikel", "analyse_artikel", "pin_artikel", "delete_artikel",
    "mark_artikel_read", "ignore_artikel", "unignore_artikel", "update_artikel_fields",
}

START_PASSWORD_WORDS = [
    "abend", "acker", "adler", "ampel", "anker", "apfel", "arena", "atlas",
    "bach", "balkon", "bank", "baum", "becher", "berg", "besen", "birke",
    "blume", "boden", "bogen", "bohne", "brille", "brunnen", "buch", "burg",
    "dach", "damm", "decke", "dorf", "dose", "draht", "ecke", "eimer",
    "eis", "engel", "ernte", "faden", "fahne", "falter", "feld", "fenster",
    "feuer", "fichte", "flamme", "flasche", "fluss", "flur", "fuchs", "garten",
    "gasse", "geige", "glas", "glocke", "gold", "gras", "gurt", "hafen",
    "halle", "hammer", "hand", "hase", "haus", "heft", "herz", "himmel",
    "holz", "honig", "insel", "jacke", "kaffee", "kanal", "karte", "kasse",
    "kater", "keller", "kerze", "kiefer", "kirche", "kiste", "klee", "klotz",
    "knopf", "koffer", "korn", "kranz", "kreis", "krug", "kuchen", "kueste",
    "lampe", "land", "laube", "lehm", "leiter", "licht", "lilie", "linde",
    "loeffel", "luft", "mauer", "meile", "milch", "mond", "moos", "muehle",
    "muster", "nadel", "nebel", "nest", "nuss", "ofen", "orange", "palast",
    "papier", "park", "pfeil", "pfote", "pinsel", "platz", "quelle", "rad",
    "rahmen", "regen", "reif", "reis", "ring", "rose", "ruder", "saal",
    "salz", "sand", "schale", "schatz", "scheune", "schiff", "schild", "schirm",
    "schloss", "schnee", "see", "segel", "seife", "seite", "sessel", "sonne",
    "spiegel", "stern", "stiefel", "stift", "stein", "strand", "strasse", "stuhl",
    "tal", "tanne", "tasse", "teich", "teller", "tor", "turm", "ufer",
    "uhr", "urne", "vase", "wald", "welle", "wiese", "winkel", "wolke",
    "wurzel", "zahl", "zaun", "zelt", "ziegel", "zitrone", "zucker", "zweig",
]


# --- Lightweight auth ---

def _normalise_role(role):
    role = (role or "viewer").strip().lower()
    if role in ("admin", "editor", "viewer"):
        return role
    if role in ("edit", "writer"):
        return "editor"
    return "viewer"


def _load_env_users():
    """Load bootstrap users from PRESS_DASHBOARD_USERS.

    Preferred JSON format:
      {"alice": {"password_hash": "...", "role": "editor"}}

    For quick prototypes, "password" is also accepted in the JSON config.

    Lightweight fallback:
      alice|password_hash|editor;bob|password_hash|viewer
    """
    raw = os.environ.get("PRESS_DASHBOARD_USERS", "").strip()
    users = {}
    if not raw:
        return users

    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for username, config in data.items():
                if isinstance(config, str):
                    password_hash = config
                    password = ""
                    role = "viewer"
                else:
                    password_hash = (config or {}).get("password_hash", "")
                    password = (config or {}).get("password", "")
                    role = (config or {}).get("role", "viewer")
                if username and (password_hash or password):
                    users[username] = {
                        "password_hash": password_hash,
                        "password": password,
                        "role": _normalise_role(role),
                        "must_change_password": False,
                    }
            return users
    except json.JSONDecodeError:
        pass

    for part in raw.split(";"):
        if not part.strip():
            continue
        pieces = [p.strip() for p in part.split("|", 2)]
        if len(pieces) != 3:
            continue
        username, password_hash, role = pieces
        if username and password_hash:
            users[username] = {
                "password_hash": password_hash,
                "password": "",
                "role": _normalise_role(role),
                "must_change_password": False,
            }
    return users


def _load_users():
    # Template permission helpers repeatedly inspect the same user. Reuse only
    # within this request so revoked permissions take effect on the next one.
    if has_request_context() and hasattr(g, "auth_users"):
        return g.auth_users
    try:
        user_count, users = db.get_auth_user_state()
    except DatabaseError:
        # A DB outage must not reactivate old bootstrap accounts from the env.
        raise
    if not user_count and not users:
        users = _load_env_users()
    if has_request_context():
        g.auth_users = users
    return users


def _bootstrap_users_from_env():
    try:
        if db.app_user_count() > 0:
            return
    except Exception:
        return

    imported = 0
    for username, config in _load_env_users().items():
        password_hash = config.get("password_hash", "")
        password = config.get("password", "")
        if not password_hash and password:
            password_hash = generate_password_hash(password)
        if not username or not password_hash:
            continue
        try:
            db.add_app_user(username, password_hash, _normalise_role(config.get("role")))
            imported += 1
        except Exception:
            continue
    if imported:
        print(f"[Auth] {imported} Nutzer aus PRESS_DASHBOARD_USERS in die Datenbank übernommen.")


def _is_valid_username(username):
    if not username or len(username) > 80:
        return False
    return not any(ch.isspace() for ch in username)


def _generate_start_password():
    words = [secrets.choice(START_PASSWORD_WORDS) for _ in range(3)]
    return "-".join(words + [f"{secrets.randbelow(90) + 10}"])


def _would_remove_last_admin(username, new_role=None, is_active=None, deleting=False):
    user = db.get_app_user(username)
    if not user:
        return False
    if user["role"] != "admin" or int(user["is_active"]) != 1:
        return False
    if deleting:
        return db.active_admin_count(exclude_username=username) == 0
    next_role = _normalise_role(new_role if new_role is not None else user["role"])
    next_active = bool(is_active) if is_active is not None else bool(user["is_active"])
    if next_role == "admin" and next_active:
        return False
    return db.active_admin_count(exclude_username=username) == 0


def current_user():
    username = session.get("username")
    if not username:
        return None
    user_config = _load_users().get(username)
    if not user_config:
        return None
    return {
        "username": username,
        "role": user_config["role"],
        "travel_health_access": user_config.get("travel_health_access", "none"),
        "must_change_password": bool(user_config.get("must_change_password")),
    }


def can_edit():
    user = current_user()
    return bool(user and user["role"] in WRITE_ROLES)


def can_admin():
    user = current_user()
    return bool(user and user["role"] == "admin")


def can_access_workspace(workspace):
    """Core is available to everyone; the add-on is an explicit entitlement."""
    if workspace == "core":
        return True
    user = current_user()
    return bool(user and (user["role"] == "admin" or user.get("travel_health_access") in {"viewer", "editor"}))


def can_edit_workspace(workspace):
    if workspace == "core":
        return can_edit()
    user = current_user()
    return bool(user and (user["role"] == "admin" or user.get("travel_health_access") == "editor"))


def available_workspaces():
    return [key for key in WORKSPACES if can_access_workspace(key)]


def active_workspace():
    requested = request.args.get("workspace", "core").strip()
    if requested in WORKSPACES and can_access_workspace(requested):
        return requested
    return "core"


def _normalise_travel_access(value):
    value = (value or "none").strip().lower()
    return value if value in TRAVEL_ACCESS_LEVELS else "none"


def _is_api_request():
    endpoint = request.endpoint or ""
    return endpoint.startswith("api_") or request.path.startswith("/api/")


def _json_error(message, status_code):
    return jsonify({"ok": False, "error": message}), status_code


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    if _is_api_request():
        return _json_error(error.description or error.name, error.code or 500)
    return error


@app.errorhandler(Exception)
def handle_unexpected_exception(error):
    if _is_api_request():
        app.logger.exception("Unhandled API error")
        return _json_error(str(error) or "Unerwarteter Serverfehler.", 500)
    raise error


@app.errorhandler(DatabaseError)
def handle_database_error(error):
    app.logger.exception("Database operation failed during %s", request.path)
    g.database_error = True
    message = "Die Datenbank ist vorübergehend nicht erreichbar oder überlastet. Bitte versuche es in Kürze erneut."
    if _is_api_request():
        response = jsonify({"ok": False, "error": message})
    else:
        response = app.make_response(render_template("service_unavailable.html", message=message))
    response.status_code = 503
    response.headers["Retry-After"] = "10"
    return response


def _is_safe_next_url(next_url):
    if not next_url:
        return False
    parsed = urlparse(next_url)
    return not parsed.netloc and parsed.scheme == ""


def _clean_topic_html(raw_html):
    allowed_tags = {
        "a", "blockquote", "br", "div", "em", "h5", "h6", "i", "li",
        "ol", "p", "strong", "ul", "b",
        "table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td",
    }
    raw_html = raw_html or ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(["script", "style", "iframe", "object", "embed"]):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.name not in allowed_tags:
            tag.unwrap()
            continue
        attrs = {}
        if tag.name == "a":
            href = (tag.get("href") or "").strip()
            parsed = urlparse(href)
            if href and (parsed.scheme in ("http", "https", "mailto") or not parsed.scheme):
                attrs["href"] = href
                attrs["target"] = "_blank"
                attrs["rel"] = "noopener"
        if tag.name in ("th", "td"):
            for name in ("colspan", "rowspan"):
                value = str(tag.get(name, ""))
                if len(value) <= 3 and value.isascii() and value.isdigit() and 1 <= int(value) <= 100:
                    attrs[name] = str(int(value))
            if tag.name == "th" and tag.get("scope") in ("row", "col", "rowgroup", "colgroup"):
                attrs["scope"] = tag["scope"]
        tag.attrs = attrs
    return str(soup).strip()


def _plain_text_from_html(value):
    soup = BeautifulSoup(value or "", "html.parser")
    return " ".join(soup.get_text(" ", strip=True).split())


def _normalize_reference_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("~/"):
        url = os.path.expanduser(url)
    if url.startswith("/"):
        return "file://" + quote(url)
    parsed = urlparse(url)
    if not parsed.scheme:
        return f"https://{url}"
    return url


def _save_topic_section_draft_from_form(section_id, section):
    if section.get("section_type") == "product_update" and "competitor" in request.form:
        try:
            payload = _product_update_payload_from_form()
        except ValueError:
            return
        db.update_topic_product_update(section_id, **payload)
        return
    if "content_html" not in request.form and "title" not in request.form:
        return
    title = request.form.get("title", "").strip() or section["title"] or "Unbenannte Sektion"
    content_html = _clean_topic_html(request.form.get("content_html", section["content_html"] or ""))
    if any(field in request.form for field in ("is_competitor_update", "competitor_name", "observation_date")):
        is_competitor_update, competitor_name, observation_date = _competitor_update_fields_from_form()
    else:
        is_competitor_update = bool(section.get("is_competitor_update"))
        competitor_name = section.get("competitor_name") or ""
        observation_date = section.get("observation_date") or ""
    db.update_topic_section(
        section_id,
        title,
        content_html,
        is_competitor_update=is_competitor_update,
        competitor_name=competitor_name,
        observation_date=observation_date,
    )


def _password_matches(user_config, password):
    password_hash = user_config.get("password_hash", "")
    if password_hash:
        try:
            return check_password_hash(password_hash, password)
        except ValueError:
            return False
    return password == user_config.get("password", "")


def _password_is_valid_new_password(password):
    return len(password or "") >= 10


def editor_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if _is_api_request():
                return _json_error("Bitte neu anmelden und erneut versuchen.", 401)
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        if not can_edit():
            if _is_api_request():
                return _json_error("Dein Zugang ist auf Lesen beschränkt.", 403)
            flash("Dein Zugang ist auf Lesen beschränkt.", "warning")
            return redirect(request.referrer or url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if _is_api_request():
                return _json_error("Bitte neu anmelden und erneut versuchen.", 401)
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        if not can_admin():
            if _is_api_request():
                return _json_error("Dieser Bereich ist nur für Admins freigegeben.", 403)
            flash("Dieser Bereich ist nur für Admins freigegeben.", "warning")
            return redirect(request.referrer or url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


@app.before_request
def require_login():
    endpoint = request.endpoint or ""
    if endpoint in AUTH_EXEMPT_ENDPOINTS:
        return None
    user = current_user()
    if not user:
        if _is_api_request():
            return _json_error("Bitte neu anmelden und erneut versuchen.", 401)
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
    if (session.get("must_change_password") or user.get("must_change_password")) and endpoint not in PASSWORD_CHANGE_ALLOWED_ENDPOINTS:
        if _is_api_request():
            return _json_error("Bitte zuerst das Passwort ändern.", 403)
        return redirect(url_for("change_password", next=request.full_path if request.query_string else request.path))
    workspace_write_allowed = False
    if endpoint in ARTICLE_WORKSPACE_ENDPOINTS:
        article_id = (request.view_args or {}).get("article_id")
        article = db.get_article(article_id) if article_id else None
        article_workspace = (article.get("workspace") or "core") if article else "core"
        if article and (
            not can_access_workspace(article_workspace)
            or (request.method not in ("GET", "HEAD", "OPTIONS") and not can_edit_workspace(article_workspace))
        ):
            flash("Für diesen Arbeitsbereich hast du keinen Zugriff.", "warning")
            return redirect(url_for("dashboard"))
        workspace_write_allowed = request.method in ("GET", "HEAD", "OPTIONS") or can_edit_workspace(article_workspace)
    elif endpoint == "add_quelle":
        workspace_write_allowed = can_edit_workspace(request.form.get("workspace", "core").strip())
    elif endpoint in {"delete_quelle", "toggle_quelle", "api_fetch_one"}:
        source_id = (request.view_args or {}).get("source_id")
        source = db.get_source(source_id) if source_id else None
        workspace_write_allowed = bool(source and can_edit_workspace(source.get("workspace") or "core"))
    elif endpoint == "bulk_artikel_action":
        workspace_write_allowed = can_edit_workspace(active_workspace())
    if (request.method not in ("GET", "HEAD", "OPTIONS")
            and endpoint not in READ_ONLY_POST_ENDPOINTS
            and not can_edit()
            and not workspace_write_allowed):
        if _is_api_request():
            return _json_error("Dein Zugang ist auf Lesen beschränkt.", 403)
        flash("Dein Zugang ist auf Lesen beschränkt.", "warning")
        return redirect(request.referrer or url_for("dashboard"))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.args.get("next") or request.form.get("next") or url_for("dashboard")
    if not _is_safe_next_url(next_url):
        next_url = url_for("dashboard")

    if current_user():
        if session.get("must_change_password"):
            return redirect(url_for("change_password", next=next_url))
        return redirect(next_url)

    if request.method == "POST":
        users = _load_users()
        if not users:
            return render_template("login.html", users_configured=False, next_url=next_url)
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user_config = users.get(username)
        if user_config and _password_matches(user_config, password):
            session.clear()
            session["username"] = username
            session["role"] = user_config["role"]
            if user_config.get("must_change_password"):
                session["must_change_password"] = True
                session["password_change_next"] = next_url
                flash("Bitte lege zuerst ein eigenes Passwort fest.", "warning")
                return redirect(url_for("change_password", next=next_url))
            flash("Willkommen zurück.", "success")
            return redirect(next_url)
        flash("Login fehlgeschlagen.", "danger")

    # Show the form before connecting to PostgreSQL. Only submitting credentials
    # needs the user table; an anonymous page load must stay available on outages.
    return render_template("login.html", users_configured=None, next_url=next_url)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("Du bist abgemeldet.", "info")
    return redirect(url_for("login"))


@app.route("/passwort-aendern", methods=["GET", "POST"])
def change_password():
    user = current_user()
    if not user:
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))

    next_url = request.args.get("next") or request.form.get("next") or session.get("password_change_next") or url_for("dashboard")
    if not _is_safe_next_url(next_url) or next_url == url_for("change_password"):
        next_url = url_for("dashboard")

    must_change = bool(session.get("must_change_password") or user.get("must_change_password"))
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        user_config = _load_users().get(user["username"])
        if not user_config:
            session.clear()
            flash("Dein Zugang wurde nicht gefunden. Bitte melde dich neu an.", "warning")
            return redirect(url_for("login"))
        if not _password_matches(user_config, current_password):
            flash("Das aktuelle Passwort stimmt nicht.", "danger")
        elif new_password != confirm_password:
            flash("Die neuen Passwörter stimmen nicht überein.", "warning")
        elif not _password_is_valid_new_password(new_password):
            flash("Bitte verwende mindestens 10 Zeichen.", "warning")
        elif _password_matches(user_config, new_password):
            flash("Das neue Passwort darf nicht dem aktuellen Passwort entsprechen.", "warning")
        else:
            db.update_app_user_password(user["username"], generate_password_hash(new_password), must_change_password=False)
            session.pop("must_change_password", None)
            session.pop("password_change_next", None)
            flash("Passwort geändert.", "success")
            return redirect(next_url)

    return render_template(
        "change_password.html",
        must_change_password=must_change,
        next_url=next_url,
    )


@app.route("/api/start-password")
@admin_required
def api_start_password():
    return jsonify({"password": _generate_start_password()})


# --- Background scheduler ---

def _fetch_job():
    total = rss_fetcher.fetch_all() + scraper_fetcher.fetch_all()
    print(f"[Scheduler] {total} neue Artikel importiert.")


def _cleanup_job():
    deleted = db.delete_old_unpinned_articles(days=30)
    print(f"[Scheduler] {deleted} alte ungepinnte Artikel gelöscht.", flush=True)


scheduler = BackgroundScheduler(daemon=True)
scheduler.add_job(_fetch_job, "interval", hours=4, id="auto_fetch")
# Catch up on startup: restarting a worker must not postpone cleanup another day.
scheduler.add_job(_cleanup_job, "interval", hours=24, id="auto_cleanup",
                  next_run_time=datetime.now(scheduler.timezone),
                  max_instances=1, coalesce=True, misfire_grace_time=None)
scheduler.add_job(assistant_index.run_batch, "interval", seconds=10,
                  id="assistant_index", max_instances=1, coalesce=True)


# --- Routes ---

@app.route("/health")
def health():
    """Let Render detect a blocked worker or unavailable database via HTTP."""
    try:
        with db.get_db(connect_timeout=2, statement_timeout_ms=1000, lock_timeout_ms=1000) as conn:
            conn.execute("SELECT 1")
    except DatabaseError:
        app.logger.exception("Database health check failed")
        return jsonify({"status": "unavailable"}), 503
    return jsonify({"status": "ok"})


def _latest_radar_run_payload():
    recent_runs = db.get_recent_radar_runs(limit=1)
    run = recent_runs[0] if recent_runs else None
    return _radar_payload(run) if run else None


@app.route("/")
def dashboard():
    """Management overview for the implemented press-monitoring features."""
    workspace = active_workspace()
    tag_window = request.args.get("tags", "12")
    if tag_window not in ("4", "12", "26", "52", "all"):
        tag_window = "12"
    tag_rows = (
        sorted(db.get_all_tags(workspace=workspace), key=lambda row: row["count"], reverse=True)[:12]
        if tag_window == "all"
        else db.get_top_tags(int(tag_window), limit=12, workspace=workspace)
    )
    sources = db.get_sources(workspace=workspace)
    latest_articles = db.get_articles(limit=8, include_ignored=True, workspace=workspace)
    pinned_articles = db.get_pinned_articles(workspace=workspace)
    curated_articles = pinned_articles[:6]
    recent_reports = db.get_recent_reports(limit=3)
    show_corporate_intelligence = workspace != "travel_health"
    radar_run = _latest_radar_run_payload() if show_corporate_intelligence else None
    avrg_competitor_updates = db.get_avrg_competitor_updates(limit=12) if show_corporate_intelligence else []

    return render_template(
        "management_dashboard.html",
        sources=sources,
        active_sources=sum(1 for source in sources if source["is_active"]),
        latest_articles=latest_articles,
        curated_articles=curated_articles,
        has_pinned_articles=bool(pinned_articles),
        tag_window=tag_window,
        tag_labels=[row["tag"] for row in tag_rows],
        tag_counts=[row["count"] for row in tag_rows],
        total_tag_assignments=sum(row["count"] for row in tag_rows),
        recent_reports=recent_reports,
        radar_run=radar_run,
        avrg_competitor_updates=avrg_competitor_updates,
        categories=CATEGORIES,
        workspace=workspace,
    )


@app.route("/kuratierte-artikel")
def curated_articles():
    """Pinned-articles table — the curated article view."""
    search         = request.args.get("q", "").strip()
    tag            = request.args.get("tag", "").strip()
    von            = request.args.get("von", "")
    bis            = request.args.get("bis", "")
    source_id      = request.args.get("quelle", "").strip()
    geschaeftsfeld = request.args.get("gf", "").strip()
    workspace = active_workspace()
    show_internal_sector = can_edit_workspace(workspace) and request.args.get("internal_sector") == "1"

    articles = db.get_pinned_articles(
        search=search or None,
        tag=tag or None,
        von=von or None,
        bis=bis or None,
        source_id=int(source_id) if source_id.isdigit() else None,
        geschaeftsfeld=geschaeftsfeld or None,
        workspace=workspace,
    )
    sources = db.get_sources(workspace=workspace)
    is_filtered = bool(search or tag or von or bis or source_id or geschaeftsfeld)
    has_pinned_articles = bool(articles) if not is_filtered else bool(db.get_pinned_articles(workspace=workspace))
    dashboard_colspan = 7 + (1 if can_edit_workspace(workspace) else 0) + (1 if show_internal_sector else 0)
    return render_template(
        "dashboard.html",
        articles=articles,
        categories=CATEGORIES,
        sources=sources,
        radar_preset_sectors=ai.get_radar_preset_sectors(),
        search=search,
        active_tag=tag,
        von=von,
        bis=bis,
        active_source=source_id,
        active_gf=geschaeftsfeld,
        is_filtered=is_filtered,
        has_pinned_articles=has_pinned_articles,
        show_internal_sector=show_internal_sector,
        dashboard_colspan=dashboard_colspan,
        workspace=workspace,
    )


@app.route("/newsfeed")
def newsfeed():
    """Full RSS article feed for screening and pinning."""
    category     = request.args.get("kategorie", "alle")
    search       = request.args.get("q", "").strip()
    von          = request.args.get("von", "")
    bis          = request.args.get("bis", "")
    tag          = request.args.get("tag", "").strip()
    source_id    = request.args.get("quelle", "").strip()
    priority     = request.args.get("prio", "").strip()
    alerted_only = request.args.get("alerts") == "1"
    show_ignored = request.args.get("ignored") == "1"
    workspace = active_workspace()

    articles = db.get_articles(
        category=category if category != "alle" else None,
        search=search or None,
        von=von or None,
        bis=bis or None,
        tag=tag or None,
        source_id=int(source_id) if source_id.isdigit() else None,
        priority=priority or None,
        alerted_only=alerted_only,
        include_ignored=show_ignored,
        workspace=workspace,
    )
    unread = db.count_unread(workspace=workspace)
    all_tags = db.get_all_tags(workspace=workspace)
    sources = db.get_sources(active_only=True, workspace=workspace)
    alert_count = len(db.get_articles(alerted_only=True, limit=500, workspace=workspace))
    ignored_count = db.count_ignored(workspace=workspace)

    toggle_args = {}
    if category != "alle":
        toggle_args["kategorie"] = category
    for key, value in (
        ("q", search),
        ("von", von),
        ("bis", bis),
        ("tag", tag),
        ("quelle", source_id),
        ("prio", priority),
    ):
        if value:
            toggle_args[key] = value
    if alerted_only:
        toggle_args["alerts"] = "1"

    return render_template(
        "newsfeed.html",
        articles=articles,
        categories=CATEGORIES,
        active_category=category,
        unread=unread,
        search=search,
        von=von,
        bis=bis,
        active_tag=tag,
        active_source=source_id,
        all_tags=all_tags,
        sources=sources,
        active_prio=priority,
        alerted_only=alerted_only,
        alert_count=alert_count,
        show_ignored=show_ignored,
        ignored_count=ignored_count,
        show_ignored_url=url_for("newsfeed", **{**toggle_args, "ignored": "1"}),
        hide_ignored_url=url_for("newsfeed", **toggle_args),
        workspace=workspace,
    )


@app.route("/artikel/<int:article_id>")
def artikel(article_id):
    article = db.get_article(article_id)
    if article is None:
        flash("Artikel nicht gefunden.", "warning")
        return redirect(url_for("newsfeed"))
    if not can_access_workspace(article.get("workspace") or "core"):
        flash("Für diesen Arbeitsbereich hast du keinen Zugriff.", "warning")
        return redirect(url_for("newsfeed"))
    if can_edit_workspace(article.get("workspace") or "core"):
        db.mark_read(article_id)
    return render_template(
        "artikel.html",
        article=article,
        categories=CATEGORIES,
        radar_preset_sectors=ai.get_radar_preset_sectors(),
        edit_mode=request.args.get("edit") == "1" and can_edit_workspace(article.get("workspace") or "core"),
        embedded_overlay=request.args.get("overlay") == "1",
        workspace=article.get("workspace") or "core",
    )


@app.route("/artikel/add", methods=["POST"])
def add_artikel():
    mode = request.form.get("mode", "url")
    title = request.form.get("title", "").strip()
    url = request.form.get("url", "").strip()
    source_name = request.form.get("source_name", "").strip()
    content_snippet = request.form.get("content_snippet", "").strip()[:500]
    category = request.form.get("category", "sonstige")
    published_at = request.form.get("published_at", "").strip() or None

    raw_tags = request.form.get("tags", "")
    tags = [t.strip().lower() for t in raw_tags.split(",") if t.strip()]

    if url:
        duplicate = db.find_duplicate_article(title, url, source_name, published_at)
        if duplicate and duplicate["is_pinned"]:
            flash(
                f"Duplikat erkannt: „{duplicate['title']}“ ist bereits in den kuratierten Artikeln gepinnt.",
                "info",
            )
            return redirect(url_for("newsfeed"))

    fetched = {}
    fetch_warning = None
    if mode != "manual" and url and (not title or not source_name or not content_snippet or not published_at):
        fetched = text_fetcher.fetch_article_details(url, include_error=True)
        if fetched.get("fetch_error"):
            fetch_warning = f"URL konnte nicht eingelesen werden: {fetched['fetch_error']}"
        if ai.is_configured() and fetched.get("full_text"):
            try:
                cleaned = ai.extract_article_object(url, fetched)
                fetched.update({k: v for k, v in cleaned.items() if v})
            except Exception as e:
                fetch_warning = f"KI-Bereinigung der URL-Daten fehlgeschlagen: {e}"
        title = title or fetched.get("title", "").strip()
        source_name = source_name or fetched.get("source_name", "").strip()
        content_snippet = content_snippet or fetched.get("content_snippet", "").strip()[:500]
        published_at = published_at or fetched.get("published_at")
        if category == "sonstige" and fetched.get("category") in CATEGORIES:
            category = fetched["category"]
        if not tags and fetched.get("tags"):
            tags = fetched["tags"]

    source_name = source_name or "Manuell"

    if not title:
        flash(fetch_warning or "Titel ist erforderlich oder muss aus einer gültigen URL lesbar sein.", "danger")
        return redirect(url_for("newsfeed"))

    if not content_snippet and fetched.get("full_text"):
        content_snippet = fetched["full_text"][:500]

    article_id, created = db.add_article(
        title,
        url or None,
        source_name,
        content_snippet,
        category,
        published_at,
        tags=tags,
        origin_type="manual" if mode == "manual" else "url",
        return_status=True,
    )
    article = db.get_article(article_id) if article_id else None
    was_pinned = bool(article["is_pinned"]) if article else False

    if article and was_pinned and not created:
        flash(
            f"Duplikat erkannt: „{article['title']}“ ist bereits in den kuratierten Artikeln gepinnt.",
            "info",
        )
        if fetch_warning:
            flash(fetch_warning, "warning")
        return redirect(url_for("newsfeed"))

    if article_id:
        db.set_article_ignored(article_id, False)
        db.set_article_pinned(article_id, True)

    if mode == "manual":
        if article_id and content_snippet:
            db.update_article_ai(article_id, content_snippet, category, None, None, ai_generated=False)
            db.set_article_tags(article_id, tags)
            categorizer.invalidate()
        if created:
            flash("Artikel wurde manuell hinzugefügt und in den kuratierten Artikeln gepinnt.", "success")
        else:
            flash("Bestehender Artikel wurde erkannt und in den kuratierten Artikeln gepinnt.", "success")
    elif url and article_id and ai.is_configured():
        text_for_ai = fetched.get("full_text") or content_snippet or ""
        try:
            result = ai.analyse_article_for_pin(title, text_for_ai)
            db.update_article_ai(
                article_id,
                summary=result["zusammenfassung"],
                category=result["kategorie"],
                priority=None,
                model_used=result.get("model_used"),
                geschaeftsfeld=result["geschaeftsfeld"],
                implications=result["implikationen"],
                radar_sector=result.get("radar_sector"),
            )
            db.set_article_tags(article_id, result["tags"])
            db.delete_article_chunks(article_id)
            categorizer.invalidate()
            if created:
                flash("Artikel wurde per KI analysiert und in den kuratierten Artikeln gepinnt.", "success")
            else:
                flash("Bestehender Artikel wurde erkannt, per KI analysiert und gepinnt.", "success")
        except Exception as e:
            flash(f"Artikel wurde gepinnt, KI-Analyse fehlgeschlagen: {e}", "warning")
    else:
        if created:
            flash("Artikel wurde hinzugefügt und in den kuratierten Artikeln gepinnt.", "success")
        else:
            flash("Bestehender Artikel wurde erkannt und in den kuratierten Artikeln gepinnt.", "success")
    if fetch_warning:
        flash(fetch_warning, "warning")
    return redirect(url_for("newsfeed"))


@app.route("/artikel/<int:article_id>/analyse", methods=["POST"])
def analyse_artikel(article_id):
    article = db.get_article(article_id)
    if article is None:
        flash("Artikel nicht gefunden.", "warning")
        return redirect(url_for("newsfeed"))

    full_text = None
    if article["url"]:
        try:
            full_text = text_fetcher.fetch_full_text(article["url"])
        except Exception:
            pass

    # JS-rendered sites return only a tiny fragment (title + site name).
    # Fall back to the stored RSS snippet so the AI has something meaningful.
    if not full_text or len(full_text) < 300:
        snippet_fallback = (article.get("content_snippet") or "").strip()
        if len(snippet_fallback) > len(full_text or ""):
            full_text = snippet_fallback or None

    if not full_text:
        flash(
            "Volltext konnte nicht geladen werden – keine KI-Zusammenfassung möglich.",
            "warning",
        )
        return redirect(request.referrer or url_for("artikel", article_id=article_id))

    try:
        result = ai.analyse_article_for_pin(article["title"], full_text)
        db.update_article_ai(
            article_id,
            summary=result["zusammenfassung"],
            category=result["kategorie"],
            priority=article["priority"],
            model_used=result.get("model_used"),
            geschaeftsfeld=result["geschaeftsfeld"],
            implications=result["implikationen"],
            radar_sector=result.get("radar_sector"),
        )
        db.set_article_tags(article_id, result["tags"])
        db.delete_article_chunks(article_id)
        categorizer.invalidate()
        flash("KI-Analyse abgeschlossen (Volltext gelesen).", "success")
    except Exception as e:
        flash(f"KI-Analyse fehlgeschlagen: {e}", "danger")
    return redirect(request.referrer or url_for("artikel", article_id=article_id))


@app.route("/artikel/<int:article_id>/pin", methods=["POST"])
def pin_artikel(article_id):
    asynchronous = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    def respond(message=None, category="info", status=200, pinned=None):
        if asynchronous:
            return jsonify(message=message, category=category, pinned=pinned), status
        if message:
            flash(message, category)
        return redirect(request.referrer or url_for("newsfeed"))

    article = db.get_article(article_id)
    if article is None:
        return respond("Artikel nicht gefunden.", "warning", 404)

    currently_pinned = bool(article["is_pinned"])

    if currently_pinned and request.form.get("confirm_unpin") != "1":
        return respond("Bitte bestätige das Entpinnen des Artikels.", "warning", 400)

    # Pinning (not unpinning) → fetch fulltext, then run AI
    if not currently_pinned:
        duplicate = db.get_pinned_duplicate_article(article_id)
        if duplicate:
            return respond(
                f"Duplikat erkannt: „{duplicate['title']}“ ist bereits in den kuratierten Artikeln gepinnt.",
                "info", 409,
            )

        message = None
        category = "info"
        full_text = None
        if article["url"]:
            try:
                full_text = text_fetcher.fetch_full_text(article["url"])
            except Exception:
                pass

        # JS-rendered sites return only a tiny fragment (title + site name).
        # Fall back to the stored RSS snippet so the AI has something meaningful.
        if not full_text or len(full_text) < 300:
            snippet_fallback = (article.get("content_snippet") or "").strip()
            if len(snippet_fallback) > len(full_text or ""):
                full_text = snippet_fallback or None

        if full_text and ai.is_configured():
            try:
                result = ai.analyse_article_for_pin(article["title"], full_text)
                db.update_article_ai(
                    article_id,
                    summary=result["zusammenfassung"],
                    category=result["kategorie"],
                    priority=article["priority"],
                    model_used=result.get("model_used"),
                    geschaeftsfeld=result["geschaeftsfeld"],
                    implications=result["implikationen"],
                    radar_sector=result.get("radar_sector"),
                )
                db.set_article_tags(article_id, result["tags"])
                db.delete_article_chunks(article_id)
                categorizer.invalidate()
            except Exception as e:
                message = f"KI-Analyse beim Pinnen fehlgeschlagen: {e}"
                category = "warning"
        else:
            # Fulltext unavailable – store sentinel so the UI shows a clear message
            db.update_article_ai(
                article_id,
                summary=_NO_FULLTEXT,
                category=article["category"],
                priority=article["priority"],
                model_used=None,
                geschaeftsfeld=None,
                implications=None,
                ai_generated=False,
            )
            if ai.is_configured():
                message = (
                    "Volltext konnte nicht geladen werden – "
                    "keine KI-Zusammenfassung möglich. "
                    "Du kannst die Felder in den kuratierten Artikeln manuell ausfüllen."
                )

    db.toggle_pin(article_id)
    if currently_pinned:
        db.delete_article_chunks(article_id)
    return respond(message if not currently_pinned else None,
                   category if not currently_pinned else "info", pinned=not currently_pinned)


@app.route("/artikel/<int:article_id>/loeschen", methods=["POST"])
def delete_artikel(article_id):
    db.delete_article(article_id)
    flash("Artikel wurde gelöscht.", "success")
    return redirect(request.referrer or url_for("newsfeed"))


@app.route("/artikel/<int:article_id>/mark-read", methods=["POST"])
def mark_artikel_read(article_id):
    db.mark_read(article_id)
    return redirect(request.referrer or url_for("newsfeed"))


@app.route("/artikel/<int:article_id>/ignore", methods=["POST"])
def ignore_artikel(article_id):
    db.set_article_ignored(article_id, True)
    flash("Artikel wurde ausgeblendet.", "success")
    return redirect(request.referrer or url_for("newsfeed"))


@app.route("/artikel/<int:article_id>/unignore", methods=["POST"])
def unignore_artikel(article_id):
    db.set_article_ignored(article_id, False)
    flash("Artikel wird wieder im Newsfeed angezeigt.", "success")
    return redirect(request.referrer or url_for("newsfeed"))


@app.route("/artikel/bulk", methods=["POST"])
def bulk_artikel_action():
    article_ids = request.form.getlist("article_ids")
    action = request.form.get("bulk_action", "")

    if not article_ids:
        flash("Bitte mindestens einen Artikel auswählen.", "warning")
        return redirect(request.referrer or url_for("newsfeed"))
    if any(
        article and not can_edit_workspace(article.get("workspace") or "core")
        for article in (db.get_article(int(article_id)) for article_id in article_ids if article_id.isdigit())
    ):
        flash("Du hast keine Bearbeitungsberechtigung für mindestens einen Artikel.", "warning")
        return redirect(request.referrer or url_for("newsfeed"))

    if action == "mark_read":
        count = db.mark_articles_read(article_ids)
        flash(f"{count} Artikel als gelesen markiert.", "success")
    elif action == "ignore":
        count = db.set_articles_ignored(article_ids, True)
        flash(f"{count} Artikel ausgeblendet.", "success")
    elif action == "unignore":
        count = db.set_articles_ignored(article_ids, False)
        flash(f"{count} Artikel wieder eingeblendet.", "success")
    else:
        flash("Unbekannte Bulk-Aktion.", "warning")

    return redirect(request.referrer or url_for("newsfeed"))


@app.route("/artikel/<int:article_id>/update-fields", methods=["POST"])
def update_artikel_fields(article_id):
    """Save manually-edited dashboard fields for a pinned article."""
    title_submitted = "title" in request.form
    title = request.form.get("title", "").strip()
    content_snippet_submitted = "content_snippet" in request.form
    content_snippet = request.form.get("content_snippet", "").strip() if content_snippet_submitted else None
    ai_summary      = request.form.get("ai_summary", "").strip()
    ai_implications = request.form.get("ai_implications", "").strip()
    tags_raw        = request.form.get("tags", "").strip()
    geschaeftsfeld  = request.form.get("geschaeftsfeld", "").strip()
    category        = request.form.get("category", "").strip()
    published_raw   = request.form.get("published_at", "").strip()
    radar_sector_submitted = "radar_sector" in request.form
    radar_sector    = request.form.get("radar_sector", "").strip()

    if geschaeftsfeld not in ("Leben", "Kranken", "Sonstiges"):
        geschaeftsfeld = None
    if category not in CATEGORIES or category == "alle":
        category = None
    if title_submitted and not title:
        flash("Titel darf nicht leer sein.", "danger")
        return redirect(request.referrer or url_for("artikel", article_id=article_id))
    valid_radar_sectors = ai.get_radar_preset_sectors()
    if radar_sector and radar_sector not in valid_radar_sectors:
        radar_sector = None
    published_at = None
    if published_raw:
        try:
            published_at = datetime.strptime(published_raw, "%Y-%m-%d").strftime("%Y-%m-%d 00:00:00")
        except ValueError:
            flash("Ungültiges Veröffentlichungsdatum.", "danger")
            return redirect(request.referrer or url_for("curated_articles"))

    tags = [t.strip().lower() for t in tags_raw.split(",") if t.strip()]

    db.update_article_manual_fields(
        article_id,
        ai_summary=ai_summary or None,
        ai_implications=ai_implications or None,
        geschaeftsfeld=geschaeftsfeld,
        category=category,
        radar_sector=radar_sector or None,
        update_radar_sector=radar_sector_submitted,
        published_at=published_at,
        update_published_at="published_at" in request.form,
        title=title,
        update_title=title_submitted,
        content_snippet=content_snippet,
        update_content_snippet=content_snippet_submitted,
    )
    db.set_article_tags(article_id, tags)
    db.delete_article_chunks(article_id)
    redirect_to = request.form.get("redirect_to", "").strip()
    if redirect_to.startswith("/"):
        return redirect(redirect_to)
    return redirect(request.referrer or url_for("curated_articles"))


@app.route("/api/artikel/<int:article_id>/edit-fields")
def api_article_edit_fields(article_id):
    """Load exact saved values only when a curated row is opened for editing."""
    article = db.get_article(article_id)
    if not article:
        return _json_error("Artikel nicht gefunden.", 404)
    if not can_edit_workspace(article.get("workspace") or "core"):
        return _json_error("Für diesen Arbeitsbereich hast du keine Bearbeitungsrechte.", 403)
    fields = {name: article.get(name) or "" for name in (
        "title", "geschaeftsfeld", "category", "tags", "radar_sector",
        "ai_summary", "ai_implications",
    )}
    fields["published_at"] = (article.get("published_at") or article.get("fetched_at") or "")[:10]
    if fields["ai_summary"] == _NO_FULLTEXT:
        fields["ai_summary"] = ""
    response = jsonify({"ok": True, "fields": fields,
                        "save_url": url_for("update_artikel_fields", article_id=article_id)})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/assistant/ask", methods=["POST"])
def api_assistant_ask():
    payload = request.get_json(silent=True) or request.form
    question = (payload.get("question") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "Bitte eine Frage eingeben."}), 400
    if not ai.is_configured():
        return jsonify({
            "ok": False,
            "error": "Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.",
        }), 400
    try:
        result = ai.answer_pinned_question(question)
        return jsonify({"ok": True, **result})
    except Exception as e:
        app.logger.exception("Article assistant request failed")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assistant/reindex", methods=["POST"])
@editor_required
def api_assistant_reindex():
    try:
        result = assistant_index.request_refresh()
        return jsonify({"ok": True, **result}), 202
    except Exception as e:
        app.logger.exception("Could not request assistant indexing")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/assistant/reindex/status")
@editor_required
def api_assistant_reindex_status():
    return jsonify({"ok": True, **assistant_index.get_status()})


def _radar_filter_state(source):
    category = (source.get("kategorie") or "").strip()
    if category == "alle" or category not in CATEGORIES:
        category = ""

    geschaeftsfeld = (source.get("gf") or "").strip()
    if geschaeftsfeld not in ("Leben", "Kranken", "Sonstiges"):
        geschaeftsfeld = ""

    days_raw = (source.get("zeitraum") or "all").strip()
    days = int(days_raw) if days_raw in ("30", "90") else 0

    return {
        "category": category,
        "geschaeftsfeld": geschaeftsfeld,
        "days": days,
    }


def _radar_url_args(filters, **extra):
    args = {}
    if filters.get("category"):
        args["kategorie"] = filters["category"]
    if filters.get("geschaeftsfeld"):
        args["gf"] = filters["geschaeftsfeld"]
    if filters.get("days"):
        args["zeitraum"] = str(filters["days"])
    args.update({k: v for k, v in extra.items() if v not in (None, "")})
    return args


@app.route("/prompt-labor", methods=["GET", "POST"])
@admin_required
def prompt_labor():
    presets = ai.get_prompt_lab_presets()
    preset_keys = {preset["key"] for preset in presets}
    selected_key = request.values.get("preset", presets[0]["key"])
    if selected_key not in preset_keys:
        selected_key = presets[0]["key"]
    preset = ai.get_prompt_lab_preset(selected_key)

    model_settings = ai.get_model_settings()
    default_model = model_settings.get(preset["model_feature"], "")

    prompt_text = preset["prompt"]
    system_text = preset["system"]
    field_values = {field["name"]: field["value"] for field in preset["fields"]}
    selected_model = default_model
    max_tokens = preset["max_tokens"]
    temperature = preset["temperature"]
    json_mode = preset["json_mode"]
    result = None
    parsed_json = ""

    if request.method == "POST":
        prompt_text = request.form.get("prompt", prompt_text)
        system_text = request.form.get("system", system_text)
        selected_model = request.form.get("model", selected_model).strip() or default_model
        json_mode = request.form.get("json_mode") == "1"
        try:
            max_tokens = max(1, min(10000, int(request.form.get("max_tokens", max_tokens))))
        except (TypeError, ValueError):
            max_tokens = preset["max_tokens"]
        try:
            temperature = max(0, min(2, float(request.form.get("temperature", temperature))))
        except (TypeError, ValueError):
            temperature = preset["temperature"]
        field_values = {
            field["name"]: request.form.get(f"field_{field['name']}", field["value"])
            for field in preset["fields"]
        }

        if request.form.get("action") == "run":
            try:
                result = ai.run_prompt_lab(
                    prompt_text,
                    field_values,
                    system=system_text,
                    model=selected_model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    json_mode=json_mode,
                )
                if result.get("parsed") is not None:
                    parsed_json = json.dumps(result["parsed"], ensure_ascii=False, indent=2)
            except Exception as exc:
                flash(f"Prompt-Test fehlgeschlagen: {exc}", "danger")

    model_choices = ai.get_model_choices()
    if selected_model and selected_model not in {value for value, _label in model_choices}:
        model_choices.append((selected_model, f"Aktuell: {selected_model}"))

    return render_template(
        "prompt_labor.html",
        presets=presets,
        preset=preset,
        field_values=field_values,
        prompt_text=prompt_text,
        system_text=system_text,
        model_choices=model_choices,
        selected_model=selected_model,
        max_tokens=max_tokens,
        temperature=temperature,
        json_mode=json_mode,
        ai_configured=ai.is_configured(),
        result=result,
        parsed_json=parsed_json,
    )


def _radar_filters_from_run(run):
    try:
        raw_filters = json.loads(run["filters_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        raw_filters = {}
    return _normalize_radar_filters(raw_filters)


def _normalize_radar_filters(raw_filters):
    if not isinstance(raw_filters, dict):
        raw_filters = {}
    category = raw_filters.get("category") or ""
    if category not in CATEGORIES or category == "alle":
        category = ""
    geschaeftsfeld = raw_filters.get("geschaeftsfeld") or ""
    if geschaeftsfeld not in ("Leben", "Kranken", "Sonstiges"):
        geschaeftsfeld = ""
    try:
        days = int(raw_filters.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days not in (0, 30, 90):
        days = 0
    return {
        "category": category,
        "geschaeftsfeld": geschaeftsfeld,
        "days": days,
    }


def _radar_filters_from_job(job):
    try:
        raw_filters = json.loads(job["filters_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        raw_filters = {}
    return _normalize_radar_filters(raw_filters)


def _run_trendradar_job(job_id):
    try:
        job = db.get_radar_job(job_id)
        if not job:
            return
        radar_filters = _radar_filters_from_job(job)
        db.mark_radar_job_running(job_id, "KI analysiert gepinnte Artikel und clustert Trends.")
        articles = db.get_pinned_articles_for_radar(
            category=radar_filters["category"] or None,
            geschaeftsfeld=radar_filters["geschaeftsfeld"] or None,
            days=radar_filters["days"] or None,
        )
        if not articles:
            raise ValueError("Keine gepinnten Artikel für diese Radar-Filter gefunden.")
        if not ai.is_configured():
            raise ValueError("Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.")

        previous_run = db.get_latest_radar_run(
            category=radar_filters["category"] or None,
            geschaeftsfeld=radar_filters["geschaeftsfeld"] or None,
            days=radar_filters["days"] or None,
        )
        previous_radar = _radar_payload(previous_run) if previous_run else None
        result = ai.generate_trend_radar(articles, radar_filters, previous_radar=previous_radar)
        run_id = db.save_radar_run(
            result,
            radar_filters,
            article_count=len(articles),
            model_used=result.get("model_used"),
            previous_run_id=previous_run["id"] if previous_run else None,
        )
        db.mark_radar_job_succeeded(
            job_id,
            run_id,
            f"Trendradar erstellt: {len(result['topics'])} Themen aus {len(articles)} Artikeln.",
        )
    except Exception as exc:
        db.mark_radar_job_failed(job_id, exc)


def _start_trendradar_job(job_id):
    thread = threading.Thread(target=_run_trendradar_job, args=(job_id,), daemon=True)
    thread.start()


def _report_mode_date_from_job(job):
    mode = job["mode"] if job and job["mode"] in ("daily", "weekly") else "daily"
    return mode, job["target_date"]


def _report_key(mode, target_date):
    return target_date if mode == "daily" else f"{target_date}_weekly"


def _previous_weekly_report_context(target_date):
    try:
        row = db.get_previous_weekly_report(target_date)
    except ValueError:
        return None
    if not row:
        return None
    try:
        content = json.loads(row["content"])
    except (ValueError, TypeError):
        return None
    if not isinstance(content, dict) or not any(
        content.get(key) for key in ("zusammenfassung", "abschnitte", "top_themen")
    ):
        return None
    return {"date": row["date"][:-7], "report": content}


def _run_report_job(job_id):
    try:
        job = db.get_report_job(job_id)
        if not job:
            return
        mode, target_date = _report_mode_date_from_job(job)
        db.mark_report_job_running(job_id, "KI erstellt den Bericht aus den gepinnten Artikeln.")
        if mode == "daily":
            articles = db.get_articles_for_report(target_date)
        else:
            articles = db.get_articles_for_week_report(target_date)
        if not articles:
            raise ValueError("Keine Artikel für diesen Zeitraum gefunden.")
        if not ai.is_configured():
            raise ValueError("Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.")

        memory_enabled = mode == "weekly" and bool(job.get("use_previous_report"))
        previous_report = None
        if memory_enabled and job.get("previous_report_json"):
            previous_report = json.loads(job["previous_report_json"])
        result = ai.generate_daily_report(
            articles, job["period_label"], mode=mode, previous_report=previous_report,
        )
        if mode == "weekly":
            result["memory"] = {
                "enabled": memory_enabled,
                "previous_report_date": previous_report["date"] if previous_report else None,
            }
        db.save_report(job["report_key"], json.dumps(result, ensure_ascii=False), len(articles))
        label = "Tagesbericht" if mode == "daily" else "Wochenbericht"
        memory_message = ""
        if memory_enabled:
            memory_message = (f" Letzter Wochenbericht bis {previous_report['date']} wurde einbezogen."
                              if previous_report else " Kein früherer Wochenbericht verfügbar; ohne Berichtskontext erstellt.")
        db.mark_report_job_succeeded(
            job_id,
            f"{label} erstellt: {len(articles)} gepinnte Artikel wurden ausgewertet.{memory_message}",
        )
    except Exception as exc:
        db.mark_report_job_failed(job_id, exc)


def _start_report_job(job_id):
    thread = threading.Thread(target=_run_report_job, args=(job_id,), daemon=True)
    thread.start()


def _radar_payload(run):
    if not run:
        return None
    try:
        sectors = json.loads(run["sectors_json"] or "[]")
    except json.JSONDecodeError:
        sectors = []
    topic_rows = db.get_radar_topics(run["id"])
    topics = []
    for topic in topic_rows:
        try:
            article_ids = json.loads(topic["article_ids"] or "[]")
        except json.JSONDecodeError:
            article_ids = []
        articles = []
        for article in db.get_articles_by_ids(article_ids):
            articles.append({
                "id": article["id"],
                "title": article["title"],
                "url": article["url"],
                "source_name": article["source_name"],
                "date": (article["published_at"] or article["fetched_at"] or "")[:10],
                "category": article["category"],
                "geschaeftsfeld": article["geschaeftsfeld"],
                "tags": article["tags"],
            })
        topics.append({
            "id": topic["id"],
            "name": topic["name"],
            "sector": topic["sector"],
            "horizon": topic["horizon"],
            "summary": topic["summary"] or "",
            "evidence": topic["evidence"] or "",
            "confidence": topic["confidence"],
            "change_type": topic.get("change_type") or "",
            "previous_topic": topic.get("previous_topic") or "",
            "article_ids": article_ids,
            "article_count": len(articles),
            "articles": articles,
        })
    if not sectors:
        sectors = sorted({topic["sector"] for topic in topics})
    try:
        dropped_topics = json.loads(run.get("dropped_topics_json") or "[]")
    except json.JSONDecodeError:
        dropped_topics = []
    try:
        management_summary = json.loads(run.get("management_summary_json") or "[]")
    except json.JSONDecodeError:
        management_summary = []
    return {
        "id": run["id"],
        "label": run["label"],
        "created_at": run["created_at"],
        "model": run["model"],
        "previous_run_id": run.get("previous_run_id"),
        "change_summary": run.get("change_summary") or "",
        "dropped_topics": dropped_topics if isinstance(dropped_topics, list) else [],
        "article_count": run["article_count"],
        "sectors": sectors,
        "topics": topics,
        "management_summary": management_summary if isinstance(management_summary, list) else [],
    }


@app.route("/trendradar")
def trendradar():
    from datetime import date as date_type, timedelta

    weeks = request.args.get("wochen", "12")
    weeks = int(weeks) if weeks in ("4", "8", "12", "26") else 12
    radar_filters = _radar_filter_state(request.args)
    radar_job = None
    job_id = request.args.get("job", "").strip()
    if job_id:
        job = db.get_radar_job(job_id)
        if job:
            job_filters = _radar_filters_from_job(job)
            if job["status"] == "succeeded" and job["run_id"]:
                flash(job["message"] or "Trendradar wurde erstellt.", "success")
                return redirect(url_for("trendradar", **_radar_url_args(job_filters, run=job["run_id"])))
            if job["status"] == "failed":
                flash(f"Trendradar-Erstellung fehlgeschlagen: {job['error'] or job['message']}", "danger")
                return redirect(url_for("trendradar", **_radar_url_args(job_filters)))
            radar_job = job
            radar_filters = job_filters
    selected_run = None
    run_id = request.args.get("run", "").strip()
    if run_id.isdigit():
        selected_run = db.get_radar_run(int(run_id))
        if selected_run:
            radar_filters = _radar_filters_from_run(selected_run)
    if not selected_run:
        selected_run = db.get_latest_radar_run(
            category=radar_filters["category"] or None,
            geschaeftsfeld=radar_filters["geschaeftsfeld"] or None,
            days=radar_filters["days"] or None,
        )
    radar_articles = db.get_pinned_articles_for_radar(
        category=radar_filters["category"] or None,
        geschaeftsfeld=radar_filters["geschaeftsfeld"] or None,
        days=radar_filters["days"] or None,
    )
    radar_run = _radar_payload(selected_run)
    recent_radar_runs = db.get_recent_radar_runs(limit=8)

    # Build the complete sequence of ISO-week Mondays for the chosen window
    today    = date_type.today()
    monday   = today - timedelta(days=today.weekday())
    week_dates  = [monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    week_keys   = [d.isoformat() for d in week_dates]          # '2024-01-08'
    week_labels = [f"KW {d.strftime('%V')}" for d in week_dates]

    # ── Screening workload trend ─────────────────────────────────────────────
    volume_rows = db.get_screening_volume_trend(weeks)
    volume_map = {
        str(row["week_monday"])[:10]: {
            "fetched": row["fetched"] or 0,
            "pinned": row["pinned"] or 0,
            "manual": row["manual"] or 0,
        }
        for row in volume_rows
    }
    fetched_data = [volume_map.get(wk, {}).get("fetched", 0) for wk in week_keys]
    pinned_data = [volume_map.get(wk, {}).get("pinned", 0) for wk in week_keys]
    manual_data = [volume_map.get(wk, {}).get("manual", 0) for wk in week_keys]
    volume_datasets = [
        {
            "label": "Gefetchte Artikel",
            "data": fetched_data,
            "borderColor": "#0d6efd",
            "backgroundColor": "rgba(13,110,253,.14)",
            "tension": 0.3,
            "fill": True,
            "pointRadius": 3,
            "pointHoverRadius": 5,
        },
        {
            "label": "Gepinnte Artikel",
            "data": pinned_data,
            "borderColor": "#f0ad4e",
            "backgroundColor": "rgba(240,173,78,.18)",
            "tension": 0.3,
            "fill": False,
            "pointRadius": 3,
            "pointHoverRadius": 5,
        },
        {
            "label": "Manuell erfasst",
            "data": manual_data,
            "borderColor": "#198754",
            "backgroundColor": "rgba(25,135,84,.16)",
            "tension": 0.3,
            "fill": False,
            "pointRadius": 3,
            "pointHoverRadius": 5,
        },
    ]

    # ── Alert trend ──────────────────────────────────────────────────────────
    alert_rows = db.get_alert_trend(weeks)
    alert_map  = {str(r["week_monday"])[:10]: r["count"] for r in alert_rows}
    alert_data = [alert_map.get(wk, 0) for wk in week_keys]

    # ── Top tags (pinned articles) ───────────────────────────────────────────
    tag_rows   = db.get_top_tags(weeks, limit=12)
    tag_labels = [r["tag"]   for r in tag_rows]
    tag_counts = [r["count"] for r in tag_rows]

    # ── Source stats ─────────────────────────────────────────────────────────
    source_rows = db.get_source_stats(weeks, limit=12)

    # ── Summary KPIs ─────────────────────────────────────────────────────────
    stats = db.get_trend_stats(weeks)

    return render_template(
        "trendradar.html",
        weeks=weeks,
        week_labels=week_labels,
        volume_datasets=volume_datasets,
        volume_has_data=any(fetched_data) or any(pinned_data) or any(manual_data),
        alert_data=alert_data,
        tag_labels=tag_labels,
        tag_counts=tag_counts,
        source_rows=source_rows,
        stats=stats,
        categories=CATEGORIES,
        radar_filters=radar_filters,
        radar_articles_count=len(radar_articles),
        radar_run=radar_run,
        radar_job=radar_job,
        recent_radar_runs=recent_radar_runs,
        ai_configured=ai.is_configured(),
        radar_url_args=_radar_url_args,
    )


@app.route("/trendradar/regenerate", methods=["POST"])
@editor_required
def trendradar_regenerate():
    radar_filters = _radar_filter_state(request.form)
    articles = db.get_pinned_articles_for_radar(
        category=radar_filters["category"] or None,
        geschaeftsfeld=radar_filters["geschaeftsfeld"] or None,
        days=radar_filters["days"] or None,
    )
    if not articles:
        flash("Keine gepinnten Artikel für diese Radar-Filter gefunden.", "warning")
        return redirect(url_for("trendradar", **_radar_url_args(radar_filters)))
    if not ai.is_configured():
        flash("Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.", "warning")
        return redirect(url_for("trendradar", **_radar_url_args(radar_filters)))
    job_id = uuid.uuid4().hex
    db.create_radar_job(job_id, radar_filters, len(articles))
    _start_trendradar_job(job_id)
    flash(f"Trendradar-Erstellung gestartet: {len(articles)} Artikel werden im Hintergrund analysiert.", "info")
    return redirect(url_for("trendradar", **_radar_url_args(radar_filters, job=job_id)))


@app.route("/trendradar/job/<job_id>")
@editor_required
def trendradar_job_status(job_id):
    job = db.get_radar_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Radar-Job nicht gefunden."}), 404

    radar_filters = _radar_filters_from_job(job)
    payload = {
        "ok": True,
        "id": job["id"],
        "status": job["status"],
        "message": job["message"] or "",
        "error": job["error"] or "",
        "article_count": job["article_count"],
        "run_id": job["run_id"],
    }
    if job["status"] == "succeeded" and job["run_id"]:
        payload["redirect_url"] = url_for("trendradar", **_radar_url_args(radar_filters, run=job["run_id"]))
    elif job["status"] == "failed":
        payload["redirect_url"] = url_for("trendradar", **_radar_url_args(radar_filters))
    return jsonify(payload)


@app.route("/trendradar/management-summary/<int:run_id>", methods=["POST"])
@editor_required
def trendradar_generate_management_summary(run_id):
    run = db.get_radar_run(run_id)
    if not run:
        flash("Trendradar nicht gefunden.", "warning")
        return redirect(url_for("trendradar"))
    radar_filters = _radar_filters_from_run(run)
    weeks = request.form.get("wochen", "12")
    weeks = int(weeks) if weeks in ("4", "8", "12", "26") else 12

    if not ai.is_configured():
        flash("Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.", "warning")
        return redirect(url_for("trendradar", **_radar_url_args(radar_filters, run=run_id, wochen=weeks)))

    radar_payload = _radar_payload(run)
    if not radar_payload or not radar_payload.get("topics"):
        flash("Keine Trendradar-Themen für die Management Summary vorhanden.", "warning")
        return redirect(url_for("trendradar", **_radar_url_args(radar_filters, run=run_id, wochen=weeks)))

    try:
        bullets = ai.generate_radar_management_summary(radar_payload)
        db.update_radar_management_summary(run_id, bullets)
        flash("Management Summary wurde generiert.", "success")
    except Exception as exc:
        flash(f"Management Summary konnte nicht generiert werden: {exc}", "danger")

    return redirect(url_for("trendradar", **_radar_url_args(radar_filters, run=run_id, wochen=weeks)))


@app.route("/trendradar/topic/<int:topic_id>", methods=["PATCH", "POST"])
@editor_required
def trendradar_update_topic(topic_id):
    payload = request.get_json(silent=True) or request.form
    sector = (payload.get("sector") or "").strip()
    horizon = (payload.get("horizon") or "").strip()
    if not sector:
        return jsonify({"ok": False, "error": "Sektor fehlt."}), 400
    if horizon not in ("Act", "Prepare", "Monitor"):
        return jsonify({"ok": False, "error": "Ungültiger Horizont."}), 400

    topic = db.update_radar_topic(topic_id, sector, horizon)
    if not topic:
        return jsonify({"ok": False, "error": "Thema nicht gefunden."}), 404
    return jsonify({
        "ok": True,
        "topic": {
            "id": topic["id"],
            "run_id": topic["run_id"],
            "name": topic["name"],
            "sector": topic["sector"],
            "horizon": topic["horizon"],
        },
    })


@app.route("/trendradar/delete/<int:run_id>", methods=["POST"])
@editor_required
def trendradar_delete(run_id):
    db.delete_radar_run(run_id)
    flash("Trendradar gelöscht.", "success")
    return redirect(url_for("trendradar"))


def _topic_view():
    view = request.values.get("view", "active")
    return view if view in ("active", "archive", "trash") else "active"


def _themen_redirect(folder_id=None, view=None):
    args = {}
    if folder_id:
        args["folder"] = folder_id
    if view and view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


def _topic_tree_payload(folders):
    by_id = {}
    for row in folders:
        folder = dict(row)
        folder["children"] = []
        by_id[folder["id"]] = folder
    roots = []
    for folder in by_id.values():
        if folder["parent_id"] in by_id:
            by_id[folder["parent_id"]]["children"].append(folder)
        else:
            roots.append(folder)
    return roots


def _topic_header_options(folders, view="active"):
    if view != "active":
        return []
    return [folder for folder in folders if not folder["parent_id"]]


def _topic_area_groups(folders):
    area_labels = {
        "leben": "Lebensversicherung",
        "kranken": "Krankenversicherung",
    }
    tree = _topic_tree_payload(folders)
    groups = []
    for area, label in area_labels.items():
        nodes = [folder for folder in tree if folder.get("area") == area]
        if nodes:
            groups.append({"key": area, "label": label, "nodes": nodes})
    other_nodes = [folder for folder in tree if folder.get("area") not in area_labels]
    if other_nodes:
        groups.append({"key": "sonstige", "label": "Weitere Themen", "nodes": other_nodes})
    return groups


def _valid_iso_date(value):
    value = (value or "").strip()
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _topic_tags_from_form(raw_tags):
    tags = []
    for chunk in (raw_tags or "").replace("\n", ",").split(","):
        value = chunk.strip()
        if value:
            tags.append(value)
    return tags


def _product_update_payload_from_form(default_product_type=""):
    title = request.form.get("title", "").strip() or "Produktupdate"
    competitor = request.form.get("competitor", "").strip()
    product_type = request.form.get("product_type", "").strip() or default_product_type
    update_date = _valid_iso_date(request.form.get("update_date", ""))
    factual_summary = _clean_topic_html(request.form.get("factual_summary", ""))
    if not title:
        raise ValueError("Bitte einen Titel angeben.")
    if not competitor:
        raise ValueError("Bitte Wettbewerber/Versicherer angeben.")
    if not product_type:
        raise ValueError("Bitte Produktart angeben.")
    if update_date is None or not update_date:
        raise ValueError("Bitte ein gültiges Update-Datum angeben.")
    if not _plain_text_from_html(factual_summary):
        raise ValueError("Bitte eine kurze sachliche Zusammenfassung angeben.")
    return {
        "title": title[:180],
        "competitor": competitor[:160],
        "product_type": product_type[:160],
        "update_date": update_date,
        "factual_summary": factual_summary,
    }


def _topic_bullets_html(bullets):
    items = [str(escape(item)) for item in (bullets or []) if str(item or "").strip()]
    if not items:
        return ""
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def _topic_product_sections_html(sections):
    """Render model-provided product facts with controlled rich formatting."""
    blocks = []
    for section in sections or []:
        heading = str(section.get("heading") or "").strip()
        items = section.get("items") or []
        if not heading or not items:
            continue
        rendered_items = []
        for item in items:
            label = str(item.get("label") or "").strip()
            details = [str(detail).strip() for detail in (item.get("details") or []) if str(detail).strip()]
            if not details:
                continue
            if label:
                nested = "".join(f"<li>{escape(detail)}</li>" for detail in details)
                rendered_items.append(f"<li><strong>{escape(label)}</strong><ul>{nested}</ul></li>")
            else:
                rendered_items.extend(f"<li>{escape(detail)}</li>" for detail in details)
        if rendered_items:
            blocks.append(f"<h5>{escape(heading)}</h5><ul>{''.join(rendered_items)}</ul>")
    return "".join(blocks)


def _merge_topic_product_sections_html(existing_html, sections):
    """Append new section facts into matching knowledge-base headings when possible."""
    addition_html = _topic_product_sections_html(sections)
    if not addition_html:
        return ""
    existing = BeautifulSoup(existing_html or "", "html.parser")
    additions = BeautifulSoup(addition_html, "html.parser")
    for heading in list(additions.find_all("h5")):
        new_list = heading.find_next_sibling("ul")
        if not new_list:
            continue
        matching_heading = next(
            (
                candidate for candidate in existing.find_all("h5")
                if candidate.get_text(" ", strip=True).casefold()
                == heading.get_text(" ", strip=True).casefold()
            ),
            None,
        )
        if matching_heading:
            target_list = matching_heading.find_next_sibling("ul")
            if target_list:
                for item in list(new_list.find_all("li", recursive=False)):
                    target_list.append(item.extract())
                heading.extract()
                new_list.extract()
                continue
        existing.append(heading.extract())
        existing.append(new_list.extract())
    return _clean_topic_html(str(existing))


def _topic_source_fetch_warning(content_kind, fetch_error):
    """Describe a degraded source without presenting a teaser as full text."""
    if content_kind != "teaser":
        return None
    reason = (fetch_error or "Der Volltext war für diese URL nicht verfügbar.").strip()
    return f"Nur Teaser ausgewertet: {reason}"


def _analyse_topic_product_source(section, source, fetched=None):
    """Fetch and merge one source into a product update; persist audit status."""
    product_update = db.get_topic_product_update(section["id"])
    if not product_update:
        raise ValueError("Das Ziel ist kein Produktupdate.")

    source_url = source.get("url") or ""
    parsed = urlparse(source_url)
    if fetched is None:
        if parsed.scheme in ("http", "https"):
            fetched = text_fetcher.fetch_article_details(source_url, include_error=True)
        elif source.get("extracted_text"):
            fetched = {
                "title": source.get("article_title") or source.get("label") or "",
                "source_name": source.get("source_name") or source.get("label") or "",
                "published_at": source.get("published_at") or "",
                "full_text": source.get("extracted_text") or "",
                "content_kind": source.get("content_kind") or "manual_text",
            }
        else:
            db.update_topic_source_analysis(
                source["id"],
                analysis_status="manual",
                analysis_error="Für die Auswertung wird eine Web-URL oder eingefügter Text benötigt.",
            )
            raise ValueError("Für die Auswertung wird eine Web-URL oder eingefügter Text benötigt.")
    fetched = dict(fetched or {})
    if parsed.scheme in ("http", "https"):
        stored_article = db.find_duplicate_article(
            (fetched or {}).get("title") or source.get("label") or "",
            source_url,
            (fetched or {}).get("source_name") or "",
            (fetched or {}).get("published_at") or None,
        )
        fetched = text_fetcher.merge_stored_article_fallback(fetched, stored_article)
    content_kind = fetched.get("content_kind") or "unknown"
    fetch_error = (fetched.get("fetch_error") or "").strip()
    source_warning = _topic_source_fetch_warning(content_kind, fetch_error)
    full_text = (fetched.get("full_text") or "").strip()
    snippet = (fetched.get("content_snippet") or "").strip()
    if len(full_text) < 200 and len(snippet) > len(full_text):
        full_text = snippet
    metadata = {
        "article_title": (fetched.get("title") or source.get("label") or "").strip(),
        "source_name": (fetched.get("source_name") or "").strip(),
        "published_at": (fetched.get("published_at") or "").strip(),
        "extracted_text": full_text or None,
        "content_kind": content_kind,
    }
    if not full_text:
        db.update_topic_source_analysis(
            source["id"],
            **metadata,
            analysis_status="failed",
            analysis_error=fetch_error or "Der Artikeltext konnte nicht geladen werden.",
        )
        raise ValueError(fetch_error or "Der Artikeltext konnte nicht geladen werden.")
    if not ai.is_configured():
        db.update_topic_source_analysis(
            source["id"],
            **metadata,
            analysis_status="fetched",
            analysis_error=source_warning or "Kein KI-Schlüssel konfiguriert.",
        )
        raise ValueError("Artikeltext gespeichert, aber kein KI-Schlüssel konfiguriert.")

    article = {
        "url": source_url,
        "title": metadata["article_title"],
        "source_name": metadata["source_name"],
        "published_at": metadata["published_at"],
        "content_snippet": snippet,
        "full_text": full_text,
    }
    current = dict(product_update)
    current["title"] = section["title"]
    try:
        result = ai.analyse_product_update_source(article, current)
    except Exception as exc:
        db.update_topic_source_analysis(
            source["id"],
            **metadata,
            analysis_status="failed",
            analysis_error=str(exc)[:1000],
        )
        raise

    if not result["same_update"]:
        db.update_topic_source_analysis(
            source["id"],
            **metadata,
            ai_contribution="Keine Zusammenführung: Quelle behandelt offenbar ein anderes Produktupdate.",
            analysis_status="different_update",
            analysis_error=source_warning,
            ai_model=result.get("model_used"),
        )
        return "different_update", result

    had_summary = bool(_plain_text_from_html(product_update["factual_summary"]))
    if had_summary:
        added_html = _merge_topic_product_sections_html(
            product_update["factual_summary"], result.get("new_sections")
        )
        used_structured_sections = bool(added_html and result.get("new_sections"))
        if not added_html:
            added_html = _topic_bullets_html(result.get("new_facts"))
        if result["has_new_information"] and added_html:
            summary_html = added_html if used_structured_sections else f"{product_update['factual_summary']}\n{added_html}"
        else:
            summary_html = ""
    else:
        summary_html = _topic_product_sections_html(result.get("summary_sections"))
        if not summary_html:
            summary_html = _topic_bullets_html(
                result.get("summary_bullets") or result.get("new_facts")
            )
    changed = bool(summary_html)
    if changed:
        generic_titles = {"produktupdate", "neues produktupdate"}
        proposed_title = result.get("proposed_title") or ""
        next_title = section["title"]
        if proposed_title and next_title.strip().casefold() in generic_titles:
            next_title = proposed_title
        db.update_topic_product_update(
            section["id"],
            title=next_title,
            competitor=product_update["competitor"] or result.get("competitor") or "",
            product_type=product_update["product_type"] or result.get("product_type") or "",
            update_date=product_update["update_date"] or result.get("update_date") or "",
            factual_summary=summary_html,
        )

    new_facts = result.get("new_facts") or []
    contribution = "\n".join(f"- {fact}" for fact in new_facts)
    status = "complete" if changed else "no_new_info"
    db.update_topic_source_analysis(
        source["id"],
        **metadata,
        ai_contribution=contribution or "Keine zusätzlichen Fakten erkannt.",
        analysis_status=status,
        analysis_error=source_warning,
        ai_model=result.get("model_used"),
    )
    return status, result


def _add_topic_source_input(
    section,
    *,
    url="",
    label="",
    note="",
    source_text="",
    auto_analyse=True,
):
    """Persist a URL/text source and optionally run the product-update merge."""
    is_product_update = section.get("section_type") == "product_update"
    url = _normalize_reference_url(url)
    label = (label or "").strip()
    note = (note or "").strip()
    source_text = (source_text or "").strip() if is_product_update else ""
    if not url and not source_text:
        raise ValueError("Bitte eine Quellen-URL oder einen Artikeltext angeben.")
    if url and db.get_active_topic_source_by_url(section["id"], url):
        raise ValueError("Diese Quelle ist der Sektion bereits zugeordnet.")

    auto_analyse = bool(is_product_update and auto_analyse)
    fetched = {}
    if auto_analyse and urlparse(url).scheme in ("http", "https"):
        fetched = text_fetcher.fetch_article_details(url, include_error=True)
    if source_text:
        # Manually supplied text is authoritative and doubles as a fallback
        # when URL metadata loads but body extraction fails.
        fetched["full_text"] = source_text[:50000]
        fetched.setdefault("content_snippet", source_text[:500])
        fetched.setdefault("title", label)
        fetched.setdefault("source_name", label)
        fetched["content_kind"] = "manual_text"

    source = db.add_topic_source(
        section["id"],
        label or fetched.get("title"),
        url or None,
        note,
        article_title=fetched.get("title"),
        source_name=fetched.get("source_name"),
        published_at=fetched.get("published_at"),
        extracted_text=source_text[:50000] or fetched.get("full_text"),
        analysis_status="pending" if auto_analyse else "manual",
        source_kind="manual_text" if source_text else "url",
        content_kind=fetched.get("content_kind") or "unknown",
    )
    if not auto_analyse:
        return source, "manual", None
    try:
        status, result = _analyse_topic_product_source(section, source, fetched=fetched)
        return source, status, None
    except Exception as exc:
        return source, "failed", exc


def _flash_topic_source_result(status, error=None, created_update=False):
    if status == "complete":
        message = (
            "Produktupdate erstellt und Artikel ausgewertet. Bitte die KI-Felder kurz prüfen."
            if created_update
            else "Artikel ausgewertet und Produktupdate mit neuen Fakten ergänzt."
        )
        flash(message, "success")
    elif status == "different_update":
        flash("Quelle gespeichert, aber nicht zusammengeführt: Sie behandelt offenbar ein anderes Produktupdate.", "warning")
    elif status == "no_new_info":
        flash("Quelle ausgewertet: keine zusätzlichen Fakten gefunden.", "info")
    elif status == "failed":
        flash(f"Quelle gespeichert, automatische Auswertung nicht möglich: {error}", "warning")
    else:
        flash("Quelle gespeichert.", "success")


def _competitor_update_fields_from_form():
    is_competitor_update = request.form.get("is_competitor_update") == "1"
    if not is_competitor_update:
        return False, "", ""
    competitor_name = request.form.get("competitor_name", "").strip()
    observation_date = _valid_iso_date(request.form.get("observation_date", ""))
    if observation_date is None:
        raise ValueError("Bitte ein gültiges Beobachtungsdatum angeben.")
    return True, competitor_name[:160], observation_date or ""


def _topic_management_scope_label(scope, selected_folder=None, area=None):
    area_labels = {
        "leben": "Lebensversicherung",
        "kranken": "Krankenversicherung",
    }
    if scope == "folder" and selected_folder:
        return selected_folder["title"]
    if scope == "area" and area:
        return area_labels.get(area, area)
    return "Alle Produktupdates"


def _known_topic_competitors():
    competitors = []
    seen = set()
    for value in [*KNOWN_COMPETITORS, *db.get_topic_product_update_competitors()]:
        name = " ".join((value or "").strip().split())
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        competitors.append(name)
    return competitors


def _selected_topic_folder_ids_from_form():
    selected = []
    seen = set()
    for value in request.form.getlist("folder_ids"):
        if not str(value).isdigit():
            continue
        folder_id = int(value)
        if folder_id in seen:
            continue
        seen.add(folder_id)
        selected.append(folder_id)
    return selected


def _expand_topic_folder_scope(selected_folder_ids, folders):
    if not selected_folder_ids:
        return []
    selected = {int(folder_id) for folder_id in selected_folder_ids}
    by_parent = {}
    by_id = {}
    for folder in folders:
        folder_id = int(folder["id"])
        by_id[folder_id] = folder
        parent_id = folder["parent_id"]
        if parent_id:
            by_parent.setdefault(int(parent_id), []).append(folder_id)

    expanded = []
    seen = set()
    for folder_id in selected_folder_ids:
        folder = by_id.get(int(folder_id))
        if not folder:
            continue
        child_ids = by_parent.get(int(folder_id), []) if not folder["parent_id"] else [int(folder_id)]
        for child_id in child_ids:
            if child_id in seen:
                continue
            seen.add(child_id)
            expanded.append(child_id)
    return expanded


def _render_themen_page(management_table=None, management_scope=None):
    view = _topic_view()
    folders = db.get_topic_folders(view=view)
    selected_id = request.args.get("folder", "").strip()
    selected_folder = None
    if selected_id.isdigit():
        selected_folder = next((folder for folder in folders if int(folder["id"]) == int(selected_id)), None)
        if selected_folder and not selected_folder["parent_id"]:
            selected_folder = None
    if not selected_folder and folders:
        selected_folder = next((folder for folder in folders if folder["parent_id"]), None)

    sections = []
    sources_by_section = {}
    tags_by_section = {}
    if selected_folder:
        sections = db.get_topic_sections(selected_folder["id"], view=view)
        section_ids = [section["id"] for section in sections]
        sources_by_section = db.get_topic_sources_for_sections(
            section_ids,
            include_deleted=(view == "trash"),
        )
        tags_by_section = db.get_topic_tags_for_sections(section_ids)
        product_updates_by_section = db.get_topic_product_updates_for_sections(section_ids)
    else:
        product_updates_by_section = {}
    management_folder_groups = _topic_area_groups(db.get_topic_folders(view="active")) if view == "active" else []

    return render_template(
        "themen.html",
        view=view,
        folders=folders,
        folder_tree=_topic_tree_payload(folders),
        topic_area_groups=_topic_area_groups(folders),
        topic_header_options=_topic_header_options(folders, view),
        selected_folder=selected_folder,
        selected_is_subfolder=bool(selected_folder and selected_folder["parent_id"]),
        edit_section_id=int(request.args.get("edit")) if request.args.get("edit", "").isdigit() else None,
        open_section_id=int(request.args.get("open")) if request.args.get("open", "").isdigit() else None,
        sections=sections,
        sources_by_section=sources_by_section,
        tags_by_section=tags_by_section,
        product_updates_by_section=product_updates_by_section,
        known_competitors=_known_topic_competitors(),
        management_folder_groups=management_folder_groups,
        management_table=management_table,
        management_scope=management_scope,
        topic_counts=db.get_topic_counts(),
    )


@app.route("/themen")
def themen():
    return _render_themen_page()


@app.route("/themen/folder/add", methods=["POST"])
@editor_required
def themen_add_folder():
    title = request.form.get("title", "").strip()
    parent_id = request.form.get("parent_id", "").strip()
    area = request.form.get("area", "leben").strip()
    if not title:
        flash("Bitte einen Namen für den Ordner angeben.", "warning")
        return _themen_redirect(parent_id if parent_id.isdigit() else None, _topic_view())
    try:
        folder = db.add_topic_folder(title, int(parent_id) if parent_id.isdigit() else None, area=area)
    except ValueError as exc:
        flash(str(exc), "warning")
        return _themen_redirect(parent_id if parent_id.isdigit() else None, _topic_view())
    flash("Unterordner angelegt." if parent_id.isdigit() else "Header angelegt.", "success")
    return _themen_redirect(folder["id"] if folder["parent_id"] else None, "active")


@app.route("/themen/folder/<int:folder_id>/rename", methods=["POST"])
@editor_required
def themen_rename_folder(folder_id):
    title = request.form.get("title", "").strip()
    if not title:
        flash("Ordnername darf nicht leer sein.", "warning")
    else:
        db.update_topic_folder_title(folder_id, title)
        flash("Ordner umbenannt.", "success")
    return _themen_redirect(folder_id, _topic_view())


@app.route("/themen/folder/<int:folder_id>/archive", methods=["POST"])
@editor_required
def themen_archive_folder(folder_id):
    archived = request.form.get("archived") != "0"
    db.set_topic_folder_archived(folder_id, archived=archived)
    flash("Ordner archiviert." if archived else "Ordner wiederhergestellt.", "success")
    return _themen_redirect(folder_id if not archived else None, "archive" if archived else "active")


@app.route("/themen/folder/<int:folder_id>/delete", methods=["POST"])
@editor_required
def themen_delete_folder(folder_id):
    db.delete_topic_folder(folder_id)
    flash("Ordner in den Papierkorb verschoben.", "success")
    return _themen_redirect(None, "trash")


@app.route("/themen/folder/<int:folder_id>/restore", methods=["POST"])
@editor_required
def themen_restore_folder(folder_id):
    db.restore_topic_folder(folder_id)
    flash("Ordner wiederhergestellt.", "success")
    return _themen_redirect(folder_id, "active")


@app.route("/themen/section/add", methods=["POST"])
@editor_required
def themen_add_section():
    folder_id = request.form.get("folder_id", "").strip()
    title = request.form.get("title", "").strip() or "Neue Sektion"
    if not folder_id.isdigit():
        flash("Bitte zuerst einen Unterordner auswählen.", "warning")
        return _themen_redirect(None, _topic_view())
    folder = db.get_topic_folder(int(folder_id))
    if not folder or not folder["parent_id"]:
        flash("Sektionen können nur in Unterordnern angelegt werden.", "warning")
        return _themen_redirect(None, _topic_view())
    section = db.add_topic_section(int(folder_id), title)
    flash("Sektion hinzugefügt.", "success")
    args = {"folder": section["folder_id"], "edit": section["id"]}
    view = _topic_view()
    if view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


@app.route("/themen/product-update/add", methods=["POST"])
@editor_required
def themen_add_product_update():
    folder_id = request.form.get("folder_id", "").strip()
    if not folder_id.isdigit():
        flash("Bitte zuerst einen Unterordner auswählen.", "warning")
        return _themen_redirect(None, _topic_view())
    folder = db.get_topic_folder(int(folder_id))
    if not folder or not folder["parent_id"]:
        flash("Produktupdates können nur in Unterordnern angelegt werden.", "warning")
        return _themen_redirect(None, _topic_view())
    title = request.form.get("title", "").strip() or "Neues Produktupdate"
    if not title:
        flash("Bitte einen Titel für das Produktupdate angeben.", "warning")
        return _themen_redirect(int(folder_id), _topic_view())

    section = db.add_topic_product_update(int(folder_id), title[:180], product_type=folder["title"])
    source_url = request.form.get("url", "").strip()
    source_text = request.form.get("source_text", "").strip()
    if source_url or source_text:
        _source, status, error = _add_topic_source_input(
            section,
            url=source_url,
            label=request.form.get("label", "").strip(),
            source_text=source_text,
            auto_analyse=request.form.get("auto_analyse", "1") == "1",
        )
        _flash_topic_source_result(status, error=error, created_update=True)
    else:
        flash("Produktupdate angelegt. Ergänze jetzt die Kerndaten oder starte mit einer Quelle.", "success")
    return redirect(url_for("themen", folder=section["folder_id"], edit=section["id"]))


@app.route("/themen/product-update/<int:section_id>/save", methods=["POST"])
@editor_required
def themen_save_product_update(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Produktupdate nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    try:
        payload = _product_update_payload_from_form()
    except ValueError as exc:
        flash(str(exc), "warning")
        args = {"folder": section["folder_id"], "edit": section_id}
        view = _topic_view()
        if view != "active":
            args["view"] = view
        return redirect(url_for("themen", **args))
    db.update_topic_product_update(section_id, **payload)
    flash("Produktupdate gespeichert.", "success")
    return _themen_redirect(section["folder_id"], _topic_view())


def _product_update_management_table_from_request(flash_ai_messages=True):
    selected_folder_id = request.form.get("folder_id", "").strip()
    selected_folder = db.get_topic_folder(int(selected_folder_id)) if selected_folder_id.isdigit() else None
    scope = request.form.get("scope", "folder").strip()
    if scope not in ("folder", "area", "all"):
        scope = "folder"
    if scope == "folder" and not selected_folder:
        scope = "all"
    area = selected_folder["area"] if selected_folder and selected_folder.get("area") else request.form.get("area", "").strip()
    date_from = _valid_iso_date(request.form.get("date_from", ""))
    date_to = _valid_iso_date(request.form.get("date_to", ""))
    if date_from is None or date_to is None:
        raise ValueError("Bitte gültige Datumsfilter verwenden.")
    if date_from and date_to and date_from > date_to:
        raise ValueError("Der Von-Filter darf nicht nach dem Bis-Filter liegen.")
    selected_folder_ids = _selected_topic_folder_ids_from_form()
    if request.form.get("include_filter_present") == "1" and not selected_folder_ids:
        raise ValueError("Bitte mindestens einen Ordner für die Tabelle auswählen.")
    all_active_folders = db.get_topic_folders(view="active")
    expanded_folder_ids = _expand_topic_folder_scope(selected_folder_ids, all_active_folders)
    if selected_folder_ids and not expanded_folder_ids:
        raise ValueError("Für die ausgewählten Ordner wurden keine Unterordner gefunden.")
    selected_scope_label = _topic_management_scope_label(scope, selected_folder=selected_folder, area=area)
    if selected_folder_ids:
        folder_count = len(selected_folder_ids)
        selected_scope_label = "1 ausgewählter Ordner" if folder_count == 1 else f"{folder_count} ausgewählte Ordner"

    rows = db.get_topic_product_update_management_rows(
        scope=scope,
        folder_id=selected_folder["id"] if selected_folder else None,
        area=area if scope == "area" else None,
        date_from=date_from or None,
        date_to=date_to or None,
        folder_ids=expanded_folder_ids,
    )
    if not rows:
        raise ValueError("Keine Produktupdates für diesen Scope gefunden.")

    ai_used = False
    summaries_by_id = {}
    if ai.is_configured():
        try:
            summaries_by_id = ai.generate_product_update_management_summaries(rows)
            ai_used = bool(summaries_by_id)
        except Exception as exc:
            if flash_ai_messages:
                flash(f"KI-Zusammenfassungen konnten nicht erstellt werden: {exc}", "warning")
    elif flash_ai_messages:
        flash("Kein KI-Schlüssel konfiguriert. Die Tabelle nutzt die erfassten Kurzfassungen.", "info")

    table_rows = []
    for row in rows:
        table_rows.append({
            "section_id": row["section_id"],
            "product_type": row["product_type"],
            "competitor": row["competitor"],
            "update_date": row["update_date"],
            "summary": summaries_by_id.get(row["section_id"]) or _plain_text_from_html(row["factual_summary"]),
        })

    management_scope = {
        "scope": scope,
        "scope_label": selected_scope_label,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "selected_folder_ids": selected_folder_ids,
        "ai_used": ai_used,
        "row_count": len(table_rows),
    }
    return selected_folder, table_rows, management_scope


@app.route("/themen/product-updates/management-table", methods=["POST"])
@editor_required
def themen_product_update_management_table():
    selected_folder_id = request.form.get("folder_id", "").strip()
    selected_folder = db.get_topic_folder(int(selected_folder_id)) if selected_folder_id.isdigit() else None
    try:
        selected_folder, table_rows, management_scope = _product_update_management_table_from_request()
    except ValueError as exc:
        flash(str(exc), "warning")
        return _themen_redirect(selected_folder["id"] if selected_folder else None, _topic_view())
    return _render_themen_page(
        management_table=table_rows,
        management_scope=management_scope,
    )


@app.route("/themen/product-updates/management-table/export", methods=["POST"])
@editor_required
def themen_product_update_management_export():
    selected_folder_id = request.form.get("folder_id", "").strip()
    selected_folder = db.get_topic_folder(int(selected_folder_id)) if selected_folder_id.isdigit() else None
    try:
        _selected_folder, table_rows, management_scope = _product_update_management_table_from_request(
            flash_ai_messages=False,
        )
    except ValueError as exc:
        flash(str(exc), "warning")
        return _themen_redirect(selected_folder["id"] if selected_folder else None, _topic_view())

    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Produktart", "Wettbewerber", "Datum", "Änderung"])
    for row in table_rows:
        writer.writerow([
            row["product_type"],
            row["competitor"],
            monat_jahr_filter(row["update_date"]),
            row["summary"],
        ])

    filename_date = datetime.now().strftime("%Y%m%d")
    filename = f"produktupdates-management-{filename_date}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/themen/section/<int:section_id>/save", methods=["POST"])
@editor_required
def themen_save_section(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    if section.get("section_type") == "product_update":
        return redirect(url_for("themen", folder=section["folder_id"], edit=section_id))
    title = request.form.get("title", "").strip() or "Unbenannte Sektion"
    content_html = _clean_topic_html(request.form.get("content_html", ""))
    try:
        is_competitor_update, competitor_name, observation_date = _competitor_update_fields_from_form()
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("themen", folder=section["folder_id"], edit=section_id))
    db.update_topic_section(
        section_id,
        title,
        content_html,
        is_competitor_update=is_competitor_update,
        competitor_name=competitor_name,
        observation_date=observation_date,
    )
    flash("Sektion gespeichert.", "success")
    return _themen_redirect(section["folder_id"], _topic_view())


@app.route("/themen/section/<int:section_id>/tags", methods=["POST"])
@editor_required
def themen_save_section_tags(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    _save_topic_section_draft_from_form(section_id, section)
    tags = _topic_tags_from_form(request.form.get("tags", ""))
    db.set_topic_section_tags(section_id, tags)
    flash("Stichwörter gespeichert.", "success")
    args = {"folder": section["folder_id"], "edit": section_id}
    view = _topic_view()
    if view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


@app.route("/themen/section/<int:section_id>/archive", methods=["POST"])
@editor_required
def themen_archive_section(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    archived = request.form.get("archived") != "0"
    db.set_topic_section_archived(section_id, archived=archived)
    flash("Sektion archiviert." if archived else "Sektion wiederhergestellt.", "success")
    return _themen_redirect(section["folder_id"], _topic_view())


@app.route("/themen/section/<int:section_id>/delete", methods=["POST"])
@editor_required
def themen_delete_section(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    db.delete_topic_section(section_id)
    flash("Sektion in den Papierkorb verschoben.", "success")
    return _themen_redirect(section["folder_id"], _topic_view())


@app.route("/themen/section/<int:section_id>/restore", methods=["POST"])
@editor_required
def themen_restore_section(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    db.restore_topic_section(section_id)
    flash("Sektion wiederhergestellt.", "success")
    return _themen_redirect(section["folder_id"], "active")


@app.route("/themen/section/<int:section_id>/source/add", methods=["POST"])
@editor_required
def themen_add_source(section_id):
    section = db.get_topic_section(section_id)
    if not section:
        flash("Sektion nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    _save_topic_section_draft_from_form(section_id, section)
    try:
        _source, status, error = _add_topic_source_input(
            section,
            url=request.form.get("url", ""),
            label=request.form.get("label", ""),
            note=request.form.get("note", ""),
            source_text=request.form.get("source_text", ""),
            auto_analyse=request.form.get("auto_analyse") == "1",
        )
        _flash_topic_source_result(status, error=error)
    except ValueError as exc:
        flash(str(exc), "warning")
    args = {"folder": section["folder_id"], "edit": section_id}
    view = _topic_view()
    if view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


@app.route("/themen/source/<int:source_id>/analyse", methods=["POST"])
@editor_required
def themen_analyse_source(source_id):
    source = db.get_topic_source(source_id)
    if not source or source.get("deleted_at"):
        flash("Quelle nicht gefunden.", "warning")
        return _themen_redirect(None, _topic_view())
    section = db.get_topic_section(source["section_id"])
    if not section or section.get("section_type") != "product_update":
        flash("Nur Quellen eines Produktupdates können automatisch ausgewertet werden.", "warning")
        return _themen_redirect(section["folder_id"] if section else None, _topic_view())
    try:
        status, _result = _analyse_topic_product_source(section, source)
        if status == "complete":
            flash("Artikel erneut ausgewertet und Produktupdate ergänzt.", "success")
        elif status == "different_update":
            flash("Keine Zusammenführung: Die Quelle behandelt offenbar ein anderes Produktupdate.", "warning")
        else:
            flash("Artikel erneut ausgewertet: keine zusätzlichen Fakten gefunden.", "info")
    except Exception as exc:
        flash(f"Automatische Auswertung nicht möglich: {exc}", "warning")
    args = {"folder": section["folder_id"], "edit": section["id"]}
    view = _topic_view()
    if view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


@app.route("/themen/source/<int:source_id>/delete", methods=["POST"])
@editor_required
def themen_delete_source(source_id):
    folder_id = request.form.get("folder_id", "").strip()
    section_id = request.form.get("section_id", "").strip()
    db.delete_topic_source(source_id)
    flash("Quelle entfernt.", "success")
    args = {}
    if folder_id.isdigit():
        args["folder"] = int(folder_id)
    if section_id.isdigit():
        args["edit"] = int(section_id)
    view = _topic_view()
    if view != "active":
        args["view"] = view
    return redirect(url_for("themen", **args))


@app.route("/quellen")
def quellen():
    workspace = active_workspace()
    sources = db.get_sources(workspace=workspace)
    return render_template(
        "quellen.html", sources=sources, categories=CATEGORIES, workspace=workspace,
        can_edit_current_workspace=can_edit_workspace(workspace),
    )


@app.route("/quellen/add", methods=["POST"])
def add_quelle():
    name = request.form.get("name", "").strip()
    url = request.form.get("url", "").strip()
    src_type = request.form.get("type", "rss")
    category_hint = request.form.get("category_hint", "sonstige")
    scraper_config = request.form.get("scraper_config", "").strip() or None
    workspace = request.form.get("workspace", "core").strip()

    if workspace not in WORKSPACES or not can_edit_workspace(workspace):
        flash("Du hast keine Bearbeitungsberechtigung für diesen Quellenbereich.", "warning")
        return redirect(url_for("quellen", workspace=active_workspace()))

    if not name or not url:
        flash("Name und URL sind erforderlich.", "danger")
        return redirect(url_for("quellen", workspace=workspace))

    db.add_source(name, url, src_type, category_hint, scraper_config, workspace=workspace)
    flash(f'Quelle "{name}" wurde hinzugefügt.', "success")
    return redirect(url_for("quellen", workspace=workspace))


@app.route("/quellen/<int:source_id>/loeschen", methods=["POST"])
def delete_quelle(source_id):
    source = db.get_source(source_id)
    if not source or not can_edit_workspace(source.get("workspace") or "core"):
        flash("Du hast keine Bearbeitungsberechtigung für diese Quelle.", "warning")
        return redirect(url_for("quellen", workspace=active_workspace()))
    db.delete_source(source_id)
    flash("Quelle wurde gelöscht.", "success")
    return redirect(url_for("quellen", workspace=source.get("workspace") or "core"))


@app.route("/quellen/<int:source_id>/toggle", methods=["POST"])
def toggle_quelle(source_id):
    source = db.get_source(source_id)
    if not source or not can_edit_workspace(source.get("workspace") or "core"):
        flash("Du hast keine Bearbeitungsberechtigung für diese Quelle.", "warning")
        return redirect(url_for("quellen", workspace=active_workspace()))
    db.toggle_source(source_id)
    return redirect(url_for("quellen", workspace=source.get("workspace") or "core"))


@app.route("/api/fetch", methods=["POST"])
def api_fetch_all():
    total = rss_fetcher.fetch_all() + scraper_fetcher.fetch_all()
    flash(f"{total} neue Artikel importiert.", "success")
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/api/fetch/<int:source_id>", methods=["POST"])
def api_fetch_one(source_id):
    source = db.get_source(source_id)
    if source is None:
        flash("Quelle nicht gefunden.", "warning")
        return redirect(url_for("quellen"))
    if not can_edit_workspace(source.get("workspace") or "core"):
        flash("Du hast keine Bearbeitungsberechtigung für diese Quelle.", "warning")
        return redirect(url_for("quellen", workspace=active_workspace()))
    n = 0
    try:
        if source["type"] == "rss":
            n = rss_fetcher.fetch_source(source)
        elif source["type"] == "scraper":
            n = scraper_fetcher.fetch_source(source)
    except Exception as e:
        flash(f"Fehler beim Abruf: {e}", "danger")
        return redirect(url_for("quellen"))
    flash(f'{n} neue Artikel von "{source["name"]}" importiert.', "success")
    return redirect(url_for("quellen"))


@app.route("/bericht")
def bericht():
    from datetime import date as date_type
    today = date_type.today().isoformat()
    mode = request.args.get("mode", "daily")
    if mode not in ("daily", "weekly"):
        mode = "daily"
    date_param = request.args.get("date", today)
    report_key = _report_key(mode, date_param)
    report_row = db.get_report(report_key)
    report = json.loads(report_row["content"]) if report_row else None
    if report is not None:
        if mode == "daily":
            articles = db.get_articles_for_report(date_param)
        else:
            articles = db.get_articles_for_week_report(date_param)
        report = ai.attach_report_references(report, articles, max_sources=report_row["article_count"])
    report_job = None
    job_id = request.args.get("job", "").strip()
    if job_id:
        candidate = db.get_report_job(job_id)
        if candidate and candidate["mode"] == mode and candidate["target_date"] == date_param:
            report_job = candidate
    show_archived_reports = can_edit() and request.args.get("archiv") == "1"
    recent = db.get_recent_reports(limit=14, include_archived=show_archived_reports)
    previous_report = _previous_weekly_report_context(date_param) if mode == "weekly" else None
    memory_enabled = bool(report_job.get("use_previous_report")) if report_job else bool(
        report and report.get("memory", {}).get("enabled")
    )
    return render_template(
        "bericht.html",
        report=report,
        report_row=report_row,
        report_job=report_job,
        recent=recent,
        today=today,
        mode=mode,
        date_param=date_param,
        show_archived_reports=show_archived_reports,
        previous_report=previous_report,
        memory_enabled=memory_enabled,
    )


@app.route("/bericht/erstellen", methods=["POST"])
@editor_required
def bericht_erstellen():
    from datetime import date as date_type, timedelta
    mode = request.form.get("mode", "daily")
    if mode not in ("daily", "weekly"):
        mode = "daily"
    target_date = request.form.get("date", date_type.today().isoformat())
    use_previous_report = mode == "weekly" and request.form.get("use_previous_report") == "1"
    report_key = _report_key(mode, target_date)

    if mode == "daily":
        articles = db.get_articles_for_report(target_date)
        period_label = target_date
    else:
        articles = db.get_articles_for_week_report(target_date)
        end = date_type.fromisoformat(target_date)
        start = (end - timedelta(days=6)).isoformat()
        period_label = f"{start} bis {target_date}"

    if not articles:
        flash("Keine Artikel für diesen Zeitraum gefunden.", "warning")
        return redirect(url_for("bericht", mode=mode, date=target_date))
    if not ai.is_configured():
        flash("Bitte zuerst den OpenRouter API-Schlüssel in den Einstellungen hinterlegen.", "warning")
        return redirect(url_for("bericht", mode=mode, date=target_date))

    job_id = uuid.uuid4().hex
    previous_report = _previous_weekly_report_context(target_date) if use_previous_report else None
    db.create_report_job(
        job_id, mode, target_date, report_key, period_label, len(articles),
        use_previous_report=use_previous_report, previous_report=previous_report,
    )
    _start_report_job(job_id)
    label = "Tagesbericht" if mode == "daily" else "Wochenbericht"
    flash(f"{label}-Erstellung gestartet: {len(articles)} gepinnte Artikel werden im Hintergrund analysiert.", "info")
    return redirect(url_for("bericht", mode=mode, date=target_date, job=job_id))


@app.route("/bericht/job/<job_id>")
@editor_required
def bericht_job_status(job_id):
    job = db.get_report_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Bericht-Job nicht gefunden."}), 404

    mode, target_date = _report_mode_date_from_job(job)
    payload = {
        "ok": True,
        "id": job["id"],
        "status": job["status"],
        "message": job["message"] or "",
        "error": job["error"] or "",
        "article_count": job["article_count"],
        "mode": mode,
        "date": target_date,
    }
    if job["status"] == "succeeded":
        payload["redirect_url"] = url_for("bericht", mode=mode, date=target_date)
    return jsonify(payload)


@app.route("/bericht/archivieren", methods=["POST"])
@editor_required
def bericht_archivieren():
    mode = request.form.get("mode", "daily")
    if mode not in ("daily", "weekly"):
        mode = "daily"
    target_date = request.form.get("date", "")
    archived = request.form.get("archived") != "0"
    report_key = _report_key(mode, target_date)
    report = db.set_report_archived(report_key, archived=archived)
    if report:
        flash("Bericht archiviert." if archived else "Bericht wieder eingeblendet.", "success")
    else:
        flash("Bericht nicht gefunden.", "warning")
    return redirect(url_for("bericht", mode=mode, date=target_date))


@app.route("/bericht/loeschen", methods=["POST"])
@editor_required
def bericht_loeschen():
    mode = request.form.get("mode", "daily")
    if mode not in ("daily", "weekly"):
        mode = "daily"
    target_date = request.form.get("date", "")
    report_key = _report_key(mode, target_date)
    deleted = db.delete_report(report_key)
    if deleted:
        flash("Bericht gelöscht.", "success")
    else:
        flash("Bericht nicht gefunden.", "warning")
    return redirect(url_for("bericht", mode=mode, date=target_date))


@app.route("/bericht/pdf")
def bericht_pdf():
    mode = request.args.get("mode", "daily")
    if mode not in ("daily", "weekly"):
        mode = "daily"
    target_date = request.args.get("date", "")
    try:
        pdf_bytes = exporter.generate_report_pdf(mode, target_date)
    except Exception as e:
        flash(f"PDF-Export fehlgeschlagen: {e}", "danger")
        return redirect(url_for("bericht", mode=mode, date=target_date))
    if pdf_bytes is None:
        flash("Kein Bericht für diesen Zeitraum gefunden.", "warning")
        return redirect(url_for("bericht", mode=mode, date=target_date))
    label = "wochenbericht" if mode == "weekly" else "tagesbericht"
    filename = f"{label}_{target_date}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/einstellungen", methods=["GET", "POST"])
@editor_required
def einstellungen():
    if request.method == "POST":
        action = request.form.get("action")
        if action in ("add_user", "update_user", "delete_user") and not can_admin():
            flash("Nutzerverwaltung ist nur für Admins freigegeben.", "warning")
        elif action == "add_user":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            role = _normalise_role(request.form.get("role"))
            travel_health_access = _normalise_travel_access(request.form.get("travel_health_access"))
            if db.app_user_count() == 0:
                role = "admin"
            if not _is_valid_username(username):
                flash("Bitte einen Nutzernamen ohne Leerzeichen und maximal 80 Zeichen verwenden.", "warning")
            elif not password:
                flash("Bitte ein Startpasswort vergeben.", "warning")
            elif db.get_app_user(username):
                flash(f'Der Nutzer "{username}" existiert bereits.', "warning")
            else:
                db.add_app_user(
                    username, generate_password_hash(password), role, must_change_password=True,
                    travel_health_access=travel_health_access,
                )
                flash(f'Nutzer "{username}" angelegt.', "success")
        elif action == "update_user":
            username = request.form.get("username", "").strip()
            role = _normalise_role(request.form.get("role"))
            travel_health_access = _normalise_travel_access(request.form.get("travel_health_access"))
            is_active = request.form.get("is_active") == "1"
            password = request.form.get("password", "")
            if not db.get_app_user(username):
                flash("Nutzer nicht gefunden.", "warning")
            elif username == session.get("username") and not is_active:
                flash("Du kannst deinen eigenen Zugang nicht deaktivieren.", "warning")
            elif _would_remove_last_admin(username, role, is_active):
                flash("Mindestens ein aktiver Admin muss erhalten bleiben.", "warning")
            else:
                password_hash = generate_password_hash(password) if password else None
                must_change_password = (username != session.get("username")) if password_hash else None
                db.update_app_user(
                    username, role, is_active, password_hash, must_change_password,
                    travel_health_access=travel_health_access,
                )
                if username == session.get("username"):
                    session["role"] = role
                flash(f'Nutzer "{username}" aktualisiert.', "success")
        elif action == "delete_user":
            username = request.form.get("username", "").strip()
            if username == session.get("username"):
                flash("Du kannst deinen eigenen Zugang nicht löschen.", "warning")
            elif _would_remove_last_admin(username, deleting=True):
                flash("Mindestens ein aktiver Admin muss erhalten bleiben.", "warning")
            else:
                db.delete_app_user(username)
                flash(f'Nutzer "{username}" gelöscht.', "success")
        elif action == "add_keyword":
            cat = request.form.get("category", "")
            kw = request.form.get("keyword", "").strip()
            if cat and kw:
                db.add_keyword(cat, kw)
                categorizer.invalidate()
                flash(f'Stichwort "{kw}" hinzugefügt.', "success")
        elif action == "delete_keyword":
            kid = request.form.get("keyword_id")
            if kid:
                db.delete_keyword(int(kid))
                categorizer.invalidate()
                flash("Stichwort gelöscht.", "success")
        elif action == "add_alert_rule":
            name = request.form.get("rule_name", "").strip()
            keywords = request.form.get("rule_keywords", "").strip()
            if name and keywords:
                db.add_alert_rule(name, keywords)
                db.recheck_all_alerts()
                flash(f'Alert-Regel "{name}" gespeichert und auf alle Artikel angewendet.', "success")
        elif action == "delete_alert_rule":
            rid = request.form.get("rule_id")
            if rid:
                db.delete_alert_rule(int(rid))
                db.recheck_all_alerts()
                flash("Alert-Regel gelöscht.", "success")
        elif action == "toggle_alert_rule":
            rid = request.form.get("rule_id")
            if rid:
                db.toggle_alert_rule(int(rid))
                db.recheck_all_alerts()
        elif action == "save_api_key":
            key = request.form.get("openrouter_api_key", "").strip()
            management_key = request.form.get("openrouter_management_api_key", "").strip()
            if key:
                db.set_setting("openrouter_api_key", key)
            if management_key and can_admin():
                db.set_setting("openrouter_management_api_key", management_key)
            flash("Einstellungen gespeichert.", "success")
        elif action == "save_ai_models":
            model_settings = {
                "openrouter_model_article_fetch": request.form.get("article_fetch_model", "").strip(),
                "openrouter_model_article_summary": request.form.get("article_summary_model", "").strip(),
                "openrouter_model_daily_report": request.form.get("daily_report_model", "").strip(),
                "openrouter_model_trend_radar": request.form.get("trend_radar_model", "").strip(),
                "openrouter_model_trend_radar_summary": request.form.get("trend_radar_summary_model", "").strip(),
                "openrouter_model_assistant": request.form.get("assistant_model", "").strip(),
            }
            for key, value in model_settings.items():
                if value:
                    db.set_setting(key, value)
            flash("KI-Modelle gespeichert.", "success")
        elif action == "save_embedding_settings":
            key = request.form.get("openai_embedding_api_key", "").strip()
            model = request.form.get("openai_embedding_model", "").strip()
            base_url = request.form.get("openai_embedding_base_url", "").strip()
            if key:
                db.set_setting("openai_embedding_api_key", key)
            if model:
                db.set_setting("openai_embedding_model", model)
            db.set_setting("openai_embedding_base_url", base_url)
            flash("Embedding-Einstellungen gespeichert.", "success")
        elif action == "save_radar_sectors":
            raw = request.form.get("radar_preset_sectors", "")
            sectors = [s.strip() for s in raw.splitlines() if s.strip()]
            sector_setting = "\n".join(sectors)
            previous_sector_setting = db.get_setting("radar_preset_sectors", "")
            db.set_setting("radar_preset_sectors", sector_setting)
            cleared_count = 0
            if previous_sector_setting.strip() != sector_setting.strip():
                cleared_count = db.clear_article_radar_sectors()
            if sectors:
                flash(f"{len(sectors)} Radar-Sektoren gespeichert.", "success")
            else:
                flash("Sektoren-Vorgabe geleert – KI wählt Sektoren frei.", "success")
            if cleared_count:
                flash(
                    f"{cleared_count} gespeicherte Artikel-Sektorzuordnungen zurückgesetzt.",
                    "info",
                )
        return redirect(url_for("einstellungen"))

    keywords = db.get_keywords()
    return render_template(
        "einstellungen.html",
        keywords=keywords,
        categories={k: v for k, v in CATEGORIES.items() if k != "alle"},
        alert_rules=db.get_alert_rules(),
        ai_configured=ai.is_configured(),
        openrouter_key_saved=bool(db.get_setting("openrouter_api_key")),
        openrouter_management_key_saved=bool(db.get_setting("openrouter_management_api_key")),
        openrouter_account=ai.get_openrouter_account_status() if can_admin() else None,
        model_settings=ai.get_model_settings(),
        model_choices=ai.get_model_choices(),
        feature_models=ai.get_feature_models(),
        embedding_key_saved=bool(db.get_setting("openai_embedding_api_key") or os.environ.get("OPENAI_API_KEY")),
        embedding_model=ai.get_embedding_model(),
        embedding_model_choices=ai.get_embedding_model_choices(),
        embedding_base_url=db.get_setting("openai_embedding_base_url", "") or os.environ.get("OPENAI_EMBEDDING_BASE_URL", ""),
        radar_preset_sectors=ai.get_radar_preset_sectors(),
        app_users=db.get_app_users() if can_admin() else [],
        auth_uses_env_fallback=db.app_user_count() == 0,
        generated_start_password=_generate_start_password() if can_admin() else "",
    )


# --- Template helpers ---

@app.template_filter("compact_table_markup")
def compact_table_markup(value):
    """Remove formatting between curated table tags; preserve text and values."""
    return Markup(re.sub(r">[\t\r\n ]+<", "><", str(value)))


@app.template_filter("split_tags")
def split_tags_filter(value):
    if not value:
        return []
    return [t.strip() for t in value.split(",") if t.strip()]


@app.template_filter("datum")
def datum_filter(value):
    if not value:
        return "–"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            from datetime import datetime
            return datetime.strptime(value[:19], fmt).strftime("%d.%m.%Y")
        except ValueError:
            continue
    return value[:10]


@app.template_filter("topic_html")
def topic_html_filter(value):
    return Markup(_clean_topic_html(value))


@app.template_filter("monat_jahr")
def monat_jahr_filter(value):
    if not value:
        return "–"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            from datetime import datetime
            return datetime.strptime(value[:19], fmt).strftime("%m/%y")
        except ValueError:
            continue
    return value[:7]


@app.template_filter("source_logo")
def source_logo_filter(value):
    if not value:
        return ""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    domain = parsed.netloc or parsed.path
    domain = domain.lower().removeprefix("www.")
    if not domain:
        return ""
    return f"https://www.google.com/s2/favicons?domain={quote_plus(domain)}&sz=64"


@app.context_processor
def inject_globals():
    # These standalone pages need no AI settings or permission lookups. In
    # particular, the database error page must not access the failed database.
    if request.endpoint == "login" or getattr(g, "database_error", False):
        return {}
    return {
        "CATEGORIES": CATEGORIES,
        "ai_configured": ai.is_configured(),
        "NO_FULLTEXT": _NO_FULLTEXT,
        "current_user": current_user(),
        "can_edit": can_edit(),
        "can_admin": can_admin(),
        "can_edit_current_workspace": can_edit_workspace(active_workspace()) if current_user() else False,
        "workspaces": WORKSPACES,
        "available_workspaces": available_workspaces() if current_user() else ["core"],
        "active_workspace": active_workspace() if current_user() else "core",
    }


# Run on startup regardless of how the app is launched (gunicorn or direct)
for _startup_label, _startup_action in (
    ("database", db.init_db),
    ("auth bootstrap", _bootstrap_users_from_env),
    ("scheduler", scheduler.start),
):
    _startup_started = time.monotonic()
    print(f"[Startup] {_startup_label}: starting", flush=True)
    try:
        _startup_action()
    except Exception:
        app.logger.exception("[Startup] %s failed", _startup_label)
        raise
    print(f"[Startup] {_startup_label}: ready in {time.monotonic() - _startup_started:.2f}s", flush=True)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    app.run(debug=True, use_reloader=False, host="0.0.0.0", port=port)
