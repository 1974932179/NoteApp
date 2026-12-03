"""NotesApp - a small grades application.

Deliberately insecure teaching app for the EPITA Computer Security course.
Do not deploy this anywhere real.
"""
import os
import csv
import io
import json
import hmac
import time
import base64
import hashlib
import subprocess
import psycopg2
import psycopg2.extras
import secrets

from threading import Lock
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from comment_crypto import encrypt_comment, decrypt_comment
from csv_integrity import parse_hmac_key, sign_csv
from flask import (
    Flask, g, request, session, redirect, url_for,
    render_template, Response, jsonify, abort,
)

# --- Configuration ------------------------------------------------------------
# All configuration comes from the environment (set in docker-compose.yml).
DB_HOST = os.environ.get("DB_HOST", "db")
DB_NAME = os.environ.get("DB_NAME", "notesapp")
DB_USER = os.environ.get("DB_USER", "notesapp")
DB_PASSWORD = os.environ["POSTGRES_PASSWORD"]
JWT_SECRET = os.environ["JWT_SECRET"]
SECRET_KEY = os.environ["SECRET_KEY"]

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    if request.method != "POST" or request.endpoint == "login":
        return

    expected = session.get("csrf")
    submitted = request.form.get("csrf_token", "")
    if (
        not expected
        or not submitted.isascii()
        or not hmac.compare_digest(submitted, expected)
    ):
        abort(400, "CSRF token missing or wrong")


ph = PasswordHasher()


def is_argon2_hash(value: str) -> bool:
    return value.startswith("$argon2")

LOG_FILE = os.environ.get("NOTESAPP_LOG", "/var/log/notesapp/app.log")


def log(msg):
    """Very small access log. No rotation, no policy (see flaw #14)."""
    try:
        with open(LOG_FILE, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


# --- Database -----------------------------------------------------------------
def get_db():
    conn = psycopg2.connect(
        host=DB_HOST, dbname=DB_NAME, user=DB_USER, password=DB_PASSWORD,
        cursor_factory=psycopg2.extras.RealDictCursor,
    )
    conn.autocommit = True
    return conn


# --- Minimal JWT (deliberately weak) ------------------------------------------
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s)


def make_jwt(payload: dict) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h = _b64url(json.dumps(header).encode())
    p = _b64url(json.dumps(payload).encode())
    signing_input = f"{h}.{p}".encode()
    sig = hmac.new(JWT_SECRET.encode(), signing_input, hashlib.sha256).digest()
    return f"{h}.{p}.{_b64url(sig)}"


def verify_jwt(token: str):
    """Decode a JWT. Accepts alg:none (no signature) and HS256 with a short key.

    This is intentionally broken (flaw #4): an attacker can forge any identity
    by setting "alg":"none", and the HS256 key is trivially guessable.
    """
    try:
        h_b64, p_b64, sig_b64 = token.split(".")
    except ValueError:
        return None
    try:
        header = json.loads(_b64url_decode(h_b64))
        payload = json.loads(_b64url_decode(p_b64))
    except Exception:
        return None

    # The SERVER decides the algorithm. The token's header does not get to choose.
    # Anything that is not exactly HS256 (including "none") is rejected.
    if header.get("alg") != "HS256":
        return None
    signing_input = f"{h_b64}.{p_b64}".encode()
    expected = _b64url(hmac.new(JWT_SECRET.encode(), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(expected, sig_b64):
        return None
    return payload


def current_identity():
    """Return the acting identity from a Bearer JWT if present, else the session."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        payload = verify_jwt(auth[7:].strip())
        if payload:
            return payload
    if "user_id" in session:
        return {"user_id": session["user_id"], "username": session.get("username"),
                "role": session.get("role")}
    return None


# --- Auth helpers -------------------------------------------------------------
def login_required(role=None):
    if "user_id" not in session:
        return False
    if role and session.get("role") != role:
        return False
    return True


# --- Routes -------------------------------------------------------------------
@app.route("/")
def index():
    if "user_id" in session:
        role = session.get("role")
        if role == "student":
            return redirect(url_for("dashboard"))
        if role == "teacher":
            return redirect(url_for("teacher"))
        if role == "admin":
            return redirect(url_for("admin"))
    return redirect(url_for("login"))

LOGIN_WINDOW = 60
MAX_ACCOUNT_FAILURES = 5
MAX_IP_FAILURES = 20

_login_buckets = {}
_login_lock = Lock()
_login_cleanup_at = 0.0


def _prune_login_bucket(key, now):
    bucket = _login_buckets.get(key)
    if bucket is None:
        return

    for ticket, failed_at in list(bucket.items()):
        if failed_at is not None and now - failed_at >= LOGIN_WINDOW:
            del bucket[ticket]

    if not bucket:
        del _login_buckets[key]


def _reserve_login_attempt(username, client_ip):
    global _login_cleanup_at

    limits = (
        (("account", username), MAX_ACCOUNT_FAILURES),
        (("ip", client_ip), MAX_IP_FAILURES),
    )
    keys = tuple(key for key, _ in limits)

    with _login_lock:
        now = time.monotonic()
        if now >= _login_cleanup_at:
            for key in list(_login_buckets):
                _prune_login_bucket(key, now)
            _login_cleanup_at = now + LOGIN_WINDOW

        for key, limit in limits:
            _prune_login_bucket(key, now)
            if len(_login_buckets.get(key, ())) >= limit:
                return False

        ticket = object()
        for key in keys:
            _login_buckets.setdefault(key, {})[ticket] = None

    g.login_attempt = (keys, ticket)
    return True


@app.teardown_request
def _finish_login_attempt(_error):
    attempt = g.pop("login_attempt", None)
    failed = g.pop("login_failed", False)
    if attempt is None:
        return

    keys, ticket = attempt

    with _login_lock:
        for key in keys:
            bucket = _login_buckets[key]
            if failed:
                bucket[ticket] = time.monotonic()
            else:
                del bucket[ticket]
                if not bucket:
                    del _login_buckets[key]

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        client_ip = request.remote_addr or "unknown"
        if os.environ.get("TRUST_NGINX_IP") == "1":
            client_ip = request.headers.get("X-Real-IP") or client_ip

        if not _reserve_login_attempt(username, client_ip):
            log(f"login blocked username={username!r}")
            return render_template(
                "login.html", error="Too many attempts. Please try again later."
            ), 429
        query = "SELECT id, username, role, password FROM users WHERE username = %s"
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(query, (username,))
            row = cur.fetchone()
        except Exception as e:
            # Keep the raw error visible - helps the SQLi session.
            error = f"Query error: {e}"
            row = None
        authenticated = False
        if row:
            stored = row["password"]
            if is_argon2_hash(stored):
                try:
                    ph.verify(stored, password)
                    authenticated = True
                except (VerificationError, InvalidHashError):
                    authenticated = False
            elif stored == password:
                new_hash = ph.hash(password)
                cur.execute(
                    "UPDATE users SET password = %s WHERE id = %s",
                    (new_hash, row["id"]),
                )
                authenticated = True
                log(f"upgraded {row['username']} to argon2")
        conn.close()
        if authenticated:
            session["user_id"] = row["id"]
            session["username"] = row["username"]
            session["role"] = row["role"]
            # Issue a weak JWT the dashboard uses to call the API.
            session["token"] = make_jwt({
                "user_id": row["id"], "username": row["username"], "role": row["role"],
            })
            log(f"login success user={row['username']} role={row['role']}")
            return redirect(url_for("index"))
        if not error:
            g.login_failed = True
            error = "Invalid credentials."
        log(f"login failure username={username!r}")
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
def dashboard():
    if not login_required():
        return redirect(url_for("login"))
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT n.id, n.grade, n.comment, c.name AS class_name "
        "FROM notes n JOIN classes c ON c.id = n.class_id "
        "WHERE n.student_id = %s ORDER BY c.name",
        (session["user_id"],),
    )
    notes = cur.fetchall()
    conn.close()

    for note in notes:
        note["comment"] = decrypt_comment(note["comment"])

    return render_template("dashboard.html", notes=notes, token=session.get("token"))


@app.route("/api/notes/<int:note_id>")
def api_notes(note_id):
    ident = current_identity()
    if not ident:
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    cur = conn.cursor()
    # Flaw #7 (IDOR): the owner of the note is never checked. Any authenticated
    # caller can read any note id. Flaw #4: `ident` may come from a forged token.
    # Fetch the note and its owner for the authorization check below.
    cur.execute(
        "SELECT n.id, n.student_id, n.class_id, n.grade, n.comment, "
        "u.username AS student, c.name AS class_name "
        "FROM notes n JOIN users u ON u.id = n.student_id "
        "JOIN classes c ON c.id = n.class_id WHERE n.id = %s",
        (note_id,),
    )
    note = cur.fetchone()
    conn.close()

    if not note:
        return jsonify({"error": "not found"}), 404

    is_owner = note["student_id"] == ident["user_id"]
    is_staff = ident.get("role") in ("teacher", "admin")

    if not is_owner and not is_staff:
        return jsonify({"error": "not found"}), 404

    note["comment"] = decrypt_comment(note["comment"])
    note["grade"] = float(note["grade"]) if note["grade"] is not None else None
    return jsonify(note)


@app.route("/teacher")
def teacher():
    if not login_required("teacher"):
        return redirect(url_for("login"))
    conn = get_db()
    cur = conn.cursor()
    # A teacher sees every class (no owner scoping - broken access control).
    cur.execute("SELECT id, name, teacher_id FROM classes ORDER BY name")
    classes = cur.fetchall()
    cur.execute(
        "SELECT n.id, n.grade, n.comment, n.student_id, n.class_id, "
        "u.username AS student, c.name AS class_name "
        "FROM notes n JOIN users u ON u.id = n.student_id "
        "JOIN classes c ON c.id = n.class_id ORDER BY c.name, u.username"
    )
    notes = cur.fetchall()
    cur.execute("SELECT id, username FROM users WHERE role = 'student' ORDER BY username")
    students = cur.fetchall()
    conn.close()

    for note in notes:
        note["comment"] = decrypt_comment(note["comment"])

    return render_template("teacher.html", classes=classes, notes=notes, students=students)


@app.route("/grades", methods=["POST"])
def grades():
    # Flaw #11: no CSRF token checked on this state-changing POST.
    if not login_required("teacher"):
        return redirect(url_for("login"))
    note_id = request.form.get("note_id", "").strip()
    student_id = request.form.get("student_id")
    class_id = request.form.get("class_id")
    grade = request.form.get("grade")
    comment = encrypt_comment(request.form.get("comment", ""))
    conn = get_db()
    cur = conn.cursor()
    if note_id:
        cur.execute(
            "UPDATE notes SET grade = %s, comment = %s WHERE id = %s",
            (grade, comment, note_id),
        )
    else:
        cur.execute(
            "INSERT INTO notes (student_id, class_id, grade, comment) "
            "VALUES (%s, %s, %s, %s)",
            (student_id, class_id, grade, comment),
        )
    conn.close()
    log(f"grade write by {session.get('username')} note_id={note_id or 'new'}")
    return redirect(url_for("teacher"))


@app.route("/export.csv")
def export_csv():
    if not login_required("teacher"):
        return redirect(url_for("login"))
    try:
        key = parse_hmac_key(os.environ.get("HMAC_KEY"))
    except ValueError as exc:
        abort(503, description=f"Signed CSV export is unavailable: {exc}.")
    class_id = request.args.get("class_id")
    conn = get_db()
    cur = conn.cursor()
    if class_id:
        cur.execute(
            "SELECT u.username AS student, c.name AS class, n.grade, n.comment "
            "FROM notes n JOIN users u ON u.id = n.student_id "
            "JOIN classes c ON c.id = n.class_id WHERE n.class_id = %s "
            "ORDER BY u.username",
            (class_id,),
        )
    else:
        cur.execute(
            "SELECT u.username AS student, c.name AS class, n.grade, n.comment "
            "FROM notes n JOIN users u ON u.id = n.student_id "
            "JOIN classes c ON c.id = n.class_id ORDER BY c.name, u.username"
        )
    rows = cur.fetchall()
    conn.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["student", "class", "grade", "comment"])
    for r in rows:
        writer.writerow([
            r["student"],
            r["class"],
            r["grade"],
            decrypt_comment(r["comment"]),
        ])
    data = buf.getvalue().encode("utf-8")
    return Response(
        sign_csv(data, key), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=grades_signed.csv"},
    )


@app.route("/admin")
def admin():
    if not login_required("admin"):
        return redirect(url_for("login"))
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, username, role, teacher_id FROM users ORDER BY id")
    users = cur.fetchall()
    cur.execute("SELECT id, name, teacher_id FROM classes ORDER BY id")
    classes = cur.fetchall()
    conn.close()
    return render_template("admin.html", users=users, classes=classes,
                           ping_result=request.args.get("ping_result"))


@app.route("/admin/ping", methods=["POST"])
def admin_ping():
    # Flaw #11: no CSRF token.
    if not login_required("admin"):
        return redirect(url_for("login"))
    host = request.form.get("host", "")
    try:
        result = subprocess.run(
            ["ping", "-c", "1", host],
            capture_output=True, text=True, timeout=10,
        )
        output = result.stdout + result.stderr
    except Exception as e:
        output = str(e)
    log(f"admin ping host={host!r}")
    return render_template("admin.html", users=_all_users(), classes=_all_classes(),
                           ping_result=output)


def _all_users():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, username, role, teacher_id FROM users ORDER BY id")
    rows = cur.fetchall()
    conn.close()
    return rows


def _all_classes():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, name, teacher_id FROM classes ORDER BY id")
    rows = cur.fetchall()
    conn.close()
    return rows


@app.route("/admin/users", methods=["POST"])
def admin_users():
    if not login_required("admin"):
        return redirect(url_for("login"))
    action = request.form.get("action")
    conn = get_db()
    cur = conn.cursor()
    if action == "create":
        cur.execute(
            "INSERT INTO users (username, password, role, teacher_id) "
            "VALUES (%s, %s, %s, %s)",
            (request.form.get("username"), request.form.get("password"),
             request.form.get("role", "student"), None),
        )
    elif action == "delete":
        cur.execute("DELETE FROM users WHERE id = %s", (request.form.get("user_id"),))
    conn.close()
    return redirect(url_for("admin"))


@app.route("/healthz")
def healthz():
    try:
        conn = get_db()
        conn.close()
        return "ok", 200
    except Exception as e:
        return f"db error: {e}", 500


if __name__ == "__main__":
    # Plain HTTP on purpose (flaw #3). Nginx + TLS is added in a later lab.
    app.run(host="0.0.0.0", port=5000, debug=True)
