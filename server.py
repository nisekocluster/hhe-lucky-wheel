from flask import Flask, request, jsonify, send_from_directory, abort
from flask_cors import CORS
import psycopg2, psycopg2.extras, os, traceback, re, hmac, time, secrets, unicodedata

app = Flask(__name__)

# ── CORS ───────────────────────────────────────────────────────────────
CORS(app, resources={r"/*": {"origins": "*"}})

# ── Config ─────────────────────────────────────────────────────────────
DATABASE_URL   = os.environ.get("DATABASE_URL", "")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
# Required: no default password, the app refuses to start without it.
if not ADMIN_PASSWORD:
    raise RuntimeError("Missing env var: ADMIN_PASSWORD")
# PIN for the Analytics section of admin.html. Set it in Railway → Variables.
# If it is not set, analytics stays locked (no default PIN on purpose).
ANALYTICS_PIN  = os.environ.get("ANALYTICS_PIN", "").strip()
# Lucky draw: every Nth draw wins. Web (index.html), media (media.html) and
# beer (spin.html) guests have separate counters, each with its own N.
def _env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default

LUCKY_DRAW_EVERY       = _env_int("LUCKY_DRAW_EVERY", 35)
LUCKY_DRAW_EVERY_MEDIA = _env_int("LUCKY_DRAW_EVERY_MEDIA", 35)
LUCKY_DRAW_EVERY_BEER  = _env_int("LUCKY_DRAW_EVERY_BEER", 3)


def get_db():
    return psycopg2.connect(DATABASE_URL)


def run_sql(cur, label, sql):
    """Execute a SQL statement, printing errors without raising."""
    try:
        cur.execute(sql)
    except Exception as e:
        print(f"[init_db] WARNING — step '{label}' failed: {e}")


def init_db():
    if not DATABASE_URL:
        print("[init_db] ERROR — DATABASE_URL is not set. Skipping DB init.")
        return

    with get_db() as con:
        with con.cursor() as cur:

            # 1. Create table if it doesn't exist
            run_sql(cur, "create table", """
                CREATE TABLE IF NOT EXISTS registrations (
                    id          SERIAL PRIMARY KEY,
                    first_name  TEXT    NOT NULL,
                    last_name   TEXT    NOT NULL,
                    email       TEXT    NOT NULL,
                    phone       TEXT,
                    country     TEXT,
                    lang        TEXT      DEFAULT 'en',
                    source      TEXT      DEFAULT 'web',
                    ticket_used BOOLEAN   DEFAULT FALSE,
                    deleted     BOOLEAN   DEFAULT FALSE,
                    deleted_at  TIMESTAMP,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            con.commit()

            # 2. Add deleted / deleted_at columns to existing installs
            run_sql(cur, "add deleted cols", """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='registrations' AND column_name='deleted'
                    ) THEN
                        ALTER TABLE registrations ADD COLUMN deleted BOOLEAN DEFAULT FALSE;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='registrations' AND column_name='deleted_at'
                    ) THEN
                        ALTER TABLE registrations ADD COLUMN deleted_at TIMESTAMP;
                    END IF;
                END $$;
            """)
            con.commit()

            # 2b. Add source column to existing installs
            #     'web'   → index.html (con drink ticket)
            #     'media' → media.html (sin ticket)
            #     'beer'  → spin.html  (sin ticket, ruleta con premio de cerveza)
            run_sql(cur, "add source col", """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='registrations' AND column_name='source'
                    ) THEN
                        ALTER TABLE registrations ADD COLUMN source TEXT DEFAULT 'web';
                    END IF;
                END $$;
            """)
            con.commit()

            # 3. Make room column nullable (existing DB has it NOT NULL)
            run_sql(cur, "room nullable", """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='registrations' AND column_name='room'
                        AND is_nullable = 'NO'
                    ) THEN
                        ALTER TABLE registrations ALTER COLUMN room DROP NOT NULL;
                    END IF;
                END $$;
            """)
            con.commit()

            # 4. Drop old combined unique constraint if it exists
            run_sql(cur, "drop old constraint", """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'registrations_first_name_last_name_email_key'
                    ) THEN
                        ALTER TABLE registrations
                            DROP CONSTRAINT registrations_first_name_last_name_email_key;
                    END IF;
                END $$;
            """)
            con.commit()

            # 5. Deduplicate by email — keep most recent
            run_sql(cur, "dedup email", """
                DELETE FROM registrations
                WHERE id NOT IN (
                    SELECT MAX(id) FROM registrations GROUP BY email
                );
            """)
            con.commit()

            # 6. Deduplicate by (first_name, last_name) — keep most recent
            run_sql(cur, "dedup name", """
                DELETE FROM registrations
                WHERE id NOT IN (
                    SELECT MAX(id) FROM registrations GROUP BY first_name, last_name
                );
            """)
            con.commit()

            # 7. Add unique constraints if missing
            run_sql(cur, "add unique constraints", """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'registrations_email_key'
                    ) THEN
                        ALTER TABLE registrations
                            ADD CONSTRAINT registrations_email_key UNIQUE (email);
                    END IF;

                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'registrations_first_name_last_name_key'
                    ) THEN
                        ALTER TABLE registrations
                            ADD CONSTRAINT registrations_first_name_last_name_key
                            UNIQUE (first_name, last_name);
                    END IF;
                END $$;
            """)
            con.commit()

            # 8. Create settings table (key/value store, e.g. wifi_password)
            run_sql(cur, "create settings table", """
                CREATE TABLE IF NOT EXISTS settings (
                    key         TEXT PRIMARY KEY,
                    value       TEXT NOT NULL,
                    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            con.commit()

            # 9. Seed default wifi_password if not present
            run_sql(cur, "seed wifi_password", """
                INSERT INTO settings (key, value)
                VALUES ('wifi_password', '2026aug')
                ON CONFLICT (key) DO NOTHING
            """)
            con.commit()

            # 10. Lucky draw columns + global draw counter
            #     draw_number IS NULL → the guest has not drawn yet
            run_sql(cur, "add lucky draw cols", """
                ALTER TABLE registrations
                    ADD COLUMN IF NOT EXISTS draw_number INTEGER,
                    ADD COLUMN IF NOT EXISTS draw_won    BOOLEAN DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS draw_code   TEXT,
                    ADD COLUMN IF NOT EXISTS draw_at     TIMESTAMP
            """)
            con.commit()

            run_sql(cur, "create lucky draw sequence",
                    "CREATE SEQUENCE IF NOT EXISTS lucky_draw_seq START 1")
            con.commit()

            run_sql(cur, "create media lucky draw sequence",
                    "CREATE SEQUENCE IF NOT EXISTS lucky_draw_seq_media START 1")
            con.commit()

            run_sql(cur, "create beer lucky draw sequence",
                    "CREATE SEQUENCE IF NOT EXISTS lucky_draw_seq_beer START 1")
            con.commit()

            # 11. Which version of the form the guest used: with lucky wheel
            #     (/luckydraw, /media-luckydraw, /spin) or without (/, /media). Guests registered
            #     before this column existed all had the wheel, hence DEFAULT TRUE.
            run_sql(cur, "add lucky_draw col", """
                ALTER TABLE registrations
                    ADD COLUMN IF NOT EXISTS lucky_draw BOOLEAN DEFAULT TRUE
            """)
            con.commit()

            # 12. Prize handed over (NULL → not yet), and the beer draw in its
            #     own columns. beer_ok → the guest registered on spin.html
            run_sql(cur, "add beer draw cols", """
                ALTER TABLE registrations
                    ADD COLUMN IF NOT EXISTS draw_used_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS beer_ok      BOOLEAN DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS beer_number  INTEGER,
                    ADD COLUMN IF NOT EXISTS beer_won     BOOLEAN DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS beer_code    TEXT,
                    ADD COLUMN IF NOT EXISTS beer_at      TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS beer_used_at TIMESTAMPTZ
            """)
            con.commit()

            # Beer guests from before these columns existed
            run_sql(cur, "move beer draws", """
                UPDATE registrations
                SET beer_ok = TRUE,
                    beer_number = draw_number, beer_won = draw_won,
                    beer_code = draw_code, beer_at = draw_at,
                    draw_number = NULL, draw_won = FALSE,
                    draw_code = NULL, draw_at = NULL
                WHERE source = 'beer' AND beer_ok IS NOT TRUE
            """)
            con.commit()

    print("[init_db] Done.")


# ── Check what the guest typed ─────────────────────────────────────────
#    The forms check this too, but anybody can send data straight to the
#    server without using a form, so the server has the last word.
#    Keep the email lists equal to the ones in index/media/spin.html.
_NOT_LATIN  = re.compile(r"[^A-Za-zÀ-ɏ\s\-'’.]")
_PHONE_RE   = re.compile(r"[0-9]{7,17}")
_EMAIL_RE   = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
                         r"((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24})")
_FAKE_TLDS  = {"con", "cmo", "comm", "coom", "ccom", "vom", "xom", "cim", "cpm",
               "ocm", "copm", "nett", "nte", "ogr", "jpp"}
_ONE_DOMAIN = {"gmail": "gmail.com", "icloud": "icloud.com", "naver": "naver.com",
               "qq": "qq.com", "docomo": "docomo.ne.jp", "ezweb": "ezweb.ne.jp"}
_TYPO_NAMES = {"gmial", "gamil", "gmai", "gmal", "gnail", "gmaill", "gmil", "hotmial",
               "hotmai", "hotmal", "homail", "yahooo", "yaho", "yhoo", "iclod", "icoud",
               "outlok", "outloook"}
_SHORT_TLD  = re.compile(r"(yahoo|hotmail|outlook|live|msn)\.(co|cm|om|ne)")


def _text(data, key):
    value = data.get(key)
    return value.strip()[:200] if isinstance(value, str) else ""


def _latin(value):
    return _NOT_LATIN.sub("", value).strip()


def _digits(value):
    return re.sub(r"[^0-9]", "", unicodedata.normalize("NFKC", value))


def _valid_email(value):
    m = _EMAIL_RE.fullmatch(value)
    if not m or len(value) > 190:
        return False
    host  = m.group(1)
    parts = host.split(".")
    if parts[-1] in _FAKE_TLDS or parts[0] in _TYPO_NAMES:
        return False
    if parts[0] in _ONE_DOMAIN:
        return host == _ONE_DOMAIN[parts[0]]
    return not _SHORT_TLD.fullmatch(host)


# ── Who is the same guest? ─────────────────────────────────────────────
#    SQL expressions, applied both to the column and to what the guest typed.
#    Email: ana+1@gmail.com and a.na@gmail.com are ana@gmail.com.
#    Phone: last 8 digits, so +81 90-1234-5678 equals 09012345678.
#    Name:  ignores upper/lower case and extra spaces.
def _email_key(x):
    user = f"regexp_replace(split_part(lower({x}), '@', 1), '[+].*$', '')"
    host = f"split_part(lower({x}), '@', 2)"
    return (f"(CASE WHEN {host} IN ('gmail.com', 'googlemail.com') "
            f"THEN replace({user}, '.', '') || '@gmail.com' "
            f"ELSE {user} || '@' || {host} END)")


def _phone_key(x):
    return f"NULLIF(right(regexp_replace({x}, '[^0-9]', '', 'g'), 8), '')"


def _name_key(first, last):
    return f"lower(regexp_replace(trim({first}) || ' ' || trim({last}), '[[:space:]]+', ' ', 'g'))"


# ── Auth helper ────────────────────────────────────────────────────────
def check_admin_auth():
    username = request.headers.get("X-Admin-Username", "")
    password = request.headers.get("X-Admin-Password", "")
    return username == ADMIN_USERNAME and password == ADMIN_PASSWORD


# ── POST /register ─────────────────────────────────────────────────────
@app.route("/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}

    first_name = _latin(_text(data, "firstName"))
    last_name  = _latin(_text(data, "lastName"))
    email      = _text(data, "email").lower()
    phone      = _digits(_text(data, "phone"))
    country    = _latin(_text(data, "country"))
    lang       = _text(data, "lang")
    if not re.fullmatch(r"[a-z]{2}", lang):
        lang = "en"

    # De qué formulario viene el registro. Solo se aceptan valores conocidos:
    # cualquier otra cosa se guarda como 'web' para no ensuciar la columna.
    source     = _text(data, "source").lower()
    if source not in ("web", "media", "beer"):
        source = "web"
    # Registered from the version with the lucky wheel?
    lucky_draw = data.get("luckyDraw") is True

    if not first_name or not last_name or not email:
        return jsonify({"error": "missing_fields"}), 400
    if not _PHONE_RE.fullmatch(phone):
        return jsonify({"error": "invalid_field", "field": "phone"}), 400
    if not _valid_email(email):
        return jsonify({"error": "invalid_field", "field": "email"}), 400

    beer = source == "beer"

    def taken(field):
        return jsonify({"error": "guest_already_registered", "field": field}), 409

    try:
        with get_db() as con:
            with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                # One registration at a time: two phones can't slip in together
                cur.execute("SELECT pg_advisory_xact_lock(7301)")
                cur.execute(
                    f"""SELECT * FROM (
                            SELECT id, first_name, last_name, email, beer_ok,
                                   {_email_key("email")} = {_email_key("%(email)s")} AS same_email,
                                   {_name_key("first_name", "last_name")}
                                       = {_name_key("%(first)s", "%(last)s")}        AS same_name,
                                   COALESCE({_phone_key("phone")}
                                       = {_phone_key("%(phone)s")}, FALSE)           AS same_phone
                            FROM registrations WHERE deleted = FALSE
                        ) r WHERE same_email OR same_name OR same_phone
                        ORDER BY id""",
                    {"email": email, "first": first_name, "last": last_name, "phone": phone}
                )
                matches = cur.fetchall()
                # The phone only counts among beer guests: families may share one
                # number, and that must not stop them from joining on the other forms.
                phone_beer = next((m for m in matches if m["same_phone"] and m["beer_ok"]), None)

                if beer:
                    # Email AND phone match → same guest: back to their own wheel.
                    # Both are required, so nobody opens another guest's prize.
                    known = next((m for m in matches if m["same_email"] and m["same_phone"]), None)
                    if known and known["beer_ok"]:
                        return jsonify({"success": True, "existing": True,
                                        "name":  known["first_name"] + " " + known["last_name"],
                                        "email": known["email"]}), 200

                    # Already registered on another form: the registration is
                    # personal and unique, and this draw is for new ones only.
                    if any((m["same_email"] or m["same_name"]) and not m["beer_ok"] for m in matches):
                        return taken("other_form")

                if any(m["same_email"] for m in matches):
                    return taken("email")
                if any(m["same_name"] for m in matches):
                    return taken("name")
                if beer and phone_beer:
                    return taken("phone")

                cur.execute(
                    """INSERT INTO registrations
                       (first_name, last_name, email, phone, country, lang, source, lucky_draw, beer_ok)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (first_name, last_name, email, phone, country, lang, source, lucky_draw, beer)
                )
            con.commit()
    except psycopg2.errors.UniqueViolation as e:
        return taken("email" if "email" in str(e) else "name")

    return jsonify({"success": True}), 201


# ── GET /check-ticket ──────────────────────────────────────────────────
@app.route("/check-ticket", methods=["GET"])
def check_ticket():
    email  = request.args.get("email", "").strip().lower()
    nombre = request.args.get("nombre", "").strip()

    if not email and not nombre:
        return jsonify({"registered": False, "ticket_used": False})

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = None

            if email:
                cur.execute(
                    """SELECT first_name, last_name, ticket_used, created_at
                       FROM registrations WHERE email = %s AND deleted = FALSE""",
                    (email,)
                )
                row = cur.fetchone()

            if not row and nombre:
                parts = nombre.strip().split(" ", 1)
                first = parts[0] if len(parts) > 0 else ""
                last  = parts[1] if len(parts) > 1 else ""
                if first and last:
                    cur.execute(
                        """SELECT first_name, last_name, ticket_used, created_at
                           FROM registrations
                           WHERE first_name = %s AND last_name = %s AND deleted = FALSE""",
                        (first, last)
                    )
                    row = cur.fetchone()

    if not row:
        return jsonify({"registered": False, "ticket_used": False})

    return jsonify({
        "registered":  True,
        "ticket_used": bool(row["ticket_used"]),
        "name":        row["first_name"] + " " + row["last_name"],
        "at":          str(row["created_at"])
    })


# ── POST /use-ticket ───────────────────────────────────────────────────
@app.route("/use-ticket", methods=["POST"])
def use_ticket():
    data   = request.get_json(silent=True) or {}
    email  = data.get("email", "").strip().lower()
    nombre = data.get("nombre", "").strip()

    if not email and not nombre:
        return jsonify({"error": "missing_fields"}), 400

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = None

            if email:
                cur.execute(
                    "SELECT id, ticket_used FROM registrations WHERE email = %s AND deleted = FALSE",
                    (email,)
                )
                row = cur.fetchone()

            if not row and nombre:
                parts = nombre.strip().split(" ", 1)
                first = parts[0] if len(parts) > 0 else ""
                last  = parts[1] if len(parts) > 1 else ""
                if first and last:
                    cur.execute(
                        """SELECT id, ticket_used FROM registrations
                           WHERE first_name = %s AND last_name = %s AND deleted = FALSE""",
                        (first, last)
                    )
                    row = cur.fetchone()

            if not row:
                return jsonify({"error": "not_found"}), 404

            if row["ticket_used"]:
                return jsonify({"error": "already_used"}), 409

            cur.execute(
                "UPDATE registrations SET ticket_used = TRUE WHERE id = %s",
                (row["id"],)
            )
        con.commit()

    return jsonify({"success": True}), 200


# ── Lucky draw (omikuji) ───────────────────────────────────────────────
#    One draw per registration. Each source has its own sequence:
#    web guests → lucky_draw_seq (every LUCKY_DRAW_EVERY-th draw wins),
#    media guests → lucky_draw_seq_media (every LUCKY_DRAW_EVERY_MEDIA-th),
#    beer guests → lucky_draw_seq_beer (every LUCKY_DRAW_EVERY_BEER-th).
#    The draw number itself is never sent to the client, so guests can't
#    time their draw.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I
_FORTUNES      = 4   # non-winning fortunes shown by wheel.html and spin-wheel.html


# Two kinds of draw, kept in columns with these prefixes:
# "draw" (wheel.html) and "beer" (spin-wheel.html).
def _draw_kind(value, row=None):
    return "beer" if value == "beer" or (row and row["source"] == "beer") else "draw"


def _find_registration(cur, email, nombre, lock=False):
    cols = ("id, first_name, last_name, source, lucky_draw, beer_ok, "
            "draw_number, draw_won, draw_code, draw_used_at, "
            "beer_number, beer_won, beer_code, beer_used_at")
    tail = " FOR UPDATE" if lock else ""
    if email:
        cur.execute(
            f"SELECT {cols} FROM registrations WHERE email = %s AND deleted = FALSE{tail}",
            (email,)
        )
        row = cur.fetchone()
        if row:
            return row
    if nombre:
        parts = nombre.strip().split(" ", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            cur.execute(
                f"""SELECT {cols} FROM registrations
                    WHERE first_name = %s AND last_name = %s AND deleted = FALSE{tail}""",
                (parts[0], parts[1])
            )
            return cur.fetchone()
    return None


def _find_guest(cur, data, lock=False):
    """Guest for a draw request. The beer wheel needs the email AND the name."""
    email  = (data.get("email") or "").strip().lower()
    nombre = (data.get("nombre") or "").strip()
    row    = _find_registration(cur, email, nombre, lock)
    if row and data.get("draw") == "beer":
        norm = lambda v: " ".join(v.lower().split())
        if not email or norm(nombre) != norm(row["first_name"] + " " + row["last_name"]):
            return None
    return row


def _epoch_ms(dt):
    return int(dt.timestamp() * 1000) if dt else None


def _draw_result(row, already_played, kind):
    won = bool(row[kind + "_won"])
    return {
        "played":         True,
        "already_played": already_played,
        "won":            won,
        "code":           row[kind + "_code"] if won else None,
        "used_at":        _epoch_ms(row[kind + "_used_at"]) if won else None,
        "fortune":        None if won else (row[kind + "_number"] * 7) % _FORTUNES,
        "name":           row["first_name"] + " " + row["last_name"],
    }


# ── GET /lucky-draw/status ─────────────────────────────────────────────
@app.route("/lucky-draw/status", methods=["GET"])
def lucky_draw_status():
    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = _find_guest(cur, request.args)

    if not row:
        return jsonify({"registered": False, "played": False})
    # wheel.html sends beer-only guests to spin-wheel.html when source is "beer"
    base = {"registered": True, "source": row["source"] or "web"}
    kind = _draw_kind(request.args.get("draw"), row)
    if not (row["beer_ok"] if kind == "beer" else row["lucky_draw"] is not False):
        return jsonify({**base, "eligible": False, "played": False})
    base["eligible"] = True
    if row[kind + "_number"] is None:
        return jsonify({**base, "played": False})
    return jsonify({**base, **_draw_result(row, True, kind)})


# ── POST /lucky-draw ───────────────────────────────────────────────────
@app.route("/lucky-draw", methods=["POST"])
def lucky_draw():
    data   = request.get_json(silent=True) or {}
    email  = data.get("email", "").strip().lower()
    nombre = data.get("nombre", "").strip()

    if not email and not nombre:
        return jsonify({"error": "missing_fields"}), 400

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # FOR UPDATE: two taps at once can't both draw for the same guest
            row = _find_guest(cur, data, lock=True)
            if not row:
                return jsonify({"error": "not_found"}), 404

            # registered on a version without this wheel
            kind = _draw_kind(data.get("draw"), row)
            if not (row["beer_ok"] if kind == "beer" else row["lucky_draw"] is not False):
                return jsonify({"error": "not_eligible"}), 403

            if row[kind + "_number"] is not None:
                return jsonify(_draw_result(row, True, kind)), 200

            if kind == "beer":
                seq, every = "lucky_draw_seq_beer", LUCKY_DRAW_EVERY_BEER
            elif row["source"] == "media":
                seq, every = "lucky_draw_seq_media", LUCKY_DRAW_EVERY_MEDIA
            else:
                seq, every = "lucky_draw_seq", LUCKY_DRAW_EVERY
            cur.execute("SELECT nextval(%s) AS n", (seq,))
            n    = cur.fetchone()["n"]
            won  = (n % every == 0)
            code = ("HNV-" + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(5))) if won else None

            cur.execute(
                f"""UPDATE registrations
                    SET {kind}_number = %s, {kind}_won = %s, {kind}_code = %s,
                        {kind}_at = CURRENT_TIMESTAMP
                    WHERE id = %s""",
                (n, won, code, row["id"])
            )
            row.update({kind + "_number": n, kind + "_won": won, kind + "_code": code})
        con.commit()

    return jsonify(_draw_result(row, False, kind)), 200


# ── POST /lucky-draw/redeem ────────────────────────────────────────────
#    Staff double-tap the code on the guest's phone: the prize is handed over.
#    Works once per code. already_used tells staff not to give a second prize;
#    it stays false for a minute, so a repeated request after a lost reply
#    is not taken for a second use.
@app.route("/lucky-draw/redeem", methods=["POST"])
def lucky_draw_redeem():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    if not code:
        return jsonify({"error": "missing_fields"}), 400

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = _find_guest(cur, data, lock=True)
            if not row:
                return jsonify({"error": "not_found"}), 404
            kind = _draw_kind(data.get("draw"), row)
            if not row[kind + "_won"] or row[kind + "_code"] != code:
                return jsonify({"error": "not_found"}), 404

            cur.execute(
                f"""UPDATE registrations
                    SET {kind}_used_at = COALESCE({kind}_used_at, CURRENT_TIMESTAMP)
                    WHERE id = %s
                    RETURNING {kind}_used_at AS used_at,
                              {kind}_used_at < CURRENT_TIMESTAMP - INTERVAL '1 minute' AS already""",
                (row["id"],)
            )
            done = cur.fetchone()
        con.commit()

    return jsonify({"used_at": _epoch_ms(done["used_at"]), "already_used": done["already"]}), 200


# ── GET /admin/version — changes whenever any registration changes ─────
#    admin.html asks for this every few seconds and loads the full lists
#    again only when the answer is different.
@app.route("/admin/version", methods=["GET"])
def admin_version():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    with get_db() as con:
        with con.cursor() as cur:
            cur.execute("SELECT md5(COALESCE(string_agg(md5(r::text), '' ORDER BY r.id), '')) FROM registrations r")
            version = cur.fetchone()[0]
    return jsonify({"version": version})


# ── GET /admin/registrations — active records only ─────────────────────
@app.route("/admin/registrations", methods=["GET"])
def admin_registrations():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT first_name, last_name, email, phone,
                          country, lang, source, ticket_used, created_at,
                          (draw_number IS NOT NULL) AS draw_played,
                          draw_won, draw_code, draw_at, draw_used_at,
                          (beer_number IS NOT NULL) AS beer_played,
                          beer_won, beer_code, beer_at, beer_used_at
                   FROM registrations
                   WHERE deleted = FALSE
                   ORDER BY created_at DESC"""
            )
            rows = cur.fetchall()
    return jsonify([dict(r) for r in rows])


# ── GET /admin/trash — soft-deleted records ────────────────────────────
@app.route("/admin/trash", methods=["GET"])
def admin_trash():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT first_name, last_name, email, phone,
                          country, lang, source, ticket_used, created_at, deleted_at
                   FROM registrations
                   WHERE deleted = TRUE
                   ORDER BY deleted_at DESC"""
            )
            rows = cur.fetchall()
    return jsonify([dict(r) for r in rows])


# ── POST /admin/soft-delete ────────────────────────────────────────────
@app.route("/admin/soft-delete", methods=["POST"])
def admin_soft_delete():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    data  = request.get_json(silent=True) or {}
    email = data.get("email", "").strip().lower()

    if not email:
        return jsonify({"error": "missing_email"}), 400

    with get_db() as con:
        with con.cursor() as cur:
            cur.execute(
                """UPDATE registrations
                   SET deleted = TRUE, deleted_at = CURRENT_TIMESTAMP
                   WHERE email = %s AND deleted = FALSE""",
                (email,)
            )
            updated = cur.rowcount
        con.commit()

    if updated == 0:
        return jsonify({"error": "not_found"}), 404

    return jsonify({"success": True}), 200


# ── POST /admin/restore ────────────────────────────────────────────────
@app.route("/admin/restore", methods=["POST"])
def admin_restore():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    data  = request.get_json(silent=True) or {}
    email = data.get("email", "").strip().lower()

    if not email:
        return jsonify({"error": "missing_email"}), 400

    with get_db() as con:
        with con.cursor() as cur:
            cur.execute(
                """UPDATE registrations
                   SET deleted = FALSE, deleted_at = NULL
                   WHERE email = %s AND deleted = TRUE""",
                (email,)
            )
            updated = cur.rowcount
        con.commit()

    if updated == 0:
        return jsonify({"error": "not_found"}), 404

    return jsonify({"success": True}), 200


# ── DELETE /admin/delete — permanent ──────────────────────────────────
@app.route("/admin/delete", methods=["DELETE"])
def admin_delete():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    data  = request.get_json(silent=True) or {}
    email = data.get("email", "").strip().lower()

    if not email:
        return jsonify({"error": "missing_email"}), 400

    with get_db() as con:
        with con.cursor() as cur:
            cur.execute("DELETE FROM registrations WHERE email = %s", (email,))
            deleted = cur.rowcount
        con.commit()

    if deleted == 0:
        return jsonify({"error": "not_found"}), 404

    return jsonify({"success": True, "deleted": deleted}), 200


# ── GET /admin/analytics — protected by admin auth + ANALYTICS_PIN ────
#    Query params: from=YYYY-MM-DD, to=YYYY-MM-DD (both optional, JST dates)
#    Header:       X-Analytics-Pin
#    Only active records (deleted = FALSE). Days are grouped in JST.
#    created_at is stored in UTC (Postgres CURRENT_TIMESTAMP on Railway),
#    so it is converted UTC → Asia/Tokyo before taking the date.

# Simple brute-force protection: after 5 wrong PINs from the same IP,
# lock that IP out for 5 minutes. In-memory, resets on redeploy.
_PIN_MAX_FAILS   = 5
_PIN_LOCK_SECS   = 300
_pin_failures    = {}   # ip -> (fail_count, locked_until)
_DATE_RE         = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote_addr or "?")


@app.route("/admin/analytics", methods=["GET"])
def admin_analytics():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    if not ANALYTICS_PIN:
        return jsonify({"error": "analytics_pin_not_set"}), 503

    ip = _client_ip()
    fails, locked_until = _pin_failures.get(ip, (0, 0))
    now = time.time()
    if locked_until > now:
        return jsonify({"error": "too_many_attempts",
                        "retry_after": int(locked_until - now)}), 429

    pin = request.headers.get("X-Analytics-Pin", "").strip()
    if not hmac.compare_digest(pin.encode(), ANALYTICS_PIN.encode()):
        fails += 1
        if fails >= _PIN_MAX_FAILS:
            _pin_failures[ip] = (0, now + _PIN_LOCK_SECS)
            return jsonify({"error": "too_many_attempts",
                            "retry_after": _PIN_LOCK_SECS}), 429
        _pin_failures[ip] = (fails, 0)
        return jsonify({"error": "invalid_pin",
                        "attempts_left": _PIN_MAX_FAILS - fails}), 403
    _pin_failures.pop(ip, None)

    date_from = request.args.get("from", "").strip() or None
    date_to   = request.args.get("to", "").strip() or None
    for d in (date_from, date_to):
        if d and not _DATE_RE.match(d):
            return jsonify({"error": "invalid_date"}), 400
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    with get_db() as con:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """WITH r AS (
                       SELECT ((created_at AT TIME ZONE 'UTC')
                                AT TIME ZONE 'Asia/Tokyo')::date AS day,
                              COALESCE(source, 'web')   AS src,
                              (ticket_used IS TRUE)     AS used,
                              (draw_number IS NOT NULL OR beer_number IS NOT NULL) AS spun,
                              (lucky_draw IS NOT FALSE OR beer_ok IS TRUE)         AS lucky
                       FROM registrations
                       WHERE deleted = FALSE
                   )
                   SELECT day,
                          COUNT(*)                                        AS total,
                          COUNT(*) FILTER (WHERE src NOT IN ('media', 'beer')) AS web,
                          COUNT(*) FILTER (WHERE src = 'media')           AS media,
                          COUNT(*) FILTER (WHERE src = 'beer')            AS beer,
                          COUNT(*) FILTER (WHERE src NOT IN ('media', 'beer') AND used)     AS used,
                          COUNT(*) FILTER (WHERE src NOT IN ('media', 'beer') AND NOT used) AS pending,
                          COUNT(*) FILTER (WHERE spun)                    AS spun,
                          COUNT(*) FILTER (WHERE lucky)                   AS lucky
                   FROM r
                   WHERE (%(f)s::date IS NULL OR day >= %(f)s::date)
                     AND (%(t)s::date IS NULL OR day <= %(t)s::date)
                   GROUP BY day
                   ORDER BY day NULLS FIRST""",
                {"f": date_from, "t": date_to}
            )
            rows = cur.fetchall()

            # Lucky wheel: grouped by the day of the spin (not the registration)
            cur.execute(
                """WITH d AS (
                       SELECT first_name, last_name, source, draw_at, draw_won, draw_code, draw_used_at
                       FROM registrations WHERE deleted = FALSE AND draw_number IS NOT NULL
                       UNION ALL
                       SELECT first_name, last_name, 'beer', beer_at, beer_won, beer_code, beer_used_at
                       FROM registrations WHERE deleted = FALSE AND beer_number IS NOT NULL
                   )
                   SELECT ((draw_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Tokyo') AS at_local,
                          first_name, last_name, source, draw_won, draw_code,
                          (draw_used_at AT TIME ZONE 'Asia/Tokyo') AS used_local
                   FROM d
                   WHERE TRUE
                     AND (%(f)s::date IS NULL OR ((draw_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Tokyo')::date >= %(f)s::date)
                     AND (%(t)s::date IS NULL OR ((draw_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Tokyo')::date <= %(t)s::date)
                   ORDER BY draw_at DESC NULLS LAST""",
                {"f": date_from, "t": date_to}
            )
            draws = cur.fetchall()

    keys   = ("total", "web", "media", "beer", "used", "pending", "spun", "lucky")
    totals = {k: 0 for k in keys}
    by_day = {}
    for r in rows:
        day = r["day"].isoformat() if r["day"] else "Unknown"
        entry = {"day": day, **{k: int(r[k]) for k in keys}, "spins": 0, "wins": 0}
        by_day[day] = entry
        for k in keys:
            totals[k] += entry[k]

    wheel   = {"spins": 0, "spins_web": 0, "spins_media": 0, "spins_beer": 0, "wins": 0}
    winners = []
    for d in draws:
        day = d["at_local"].date().isoformat() if d["at_local"] else "Unknown"
        entry = by_day.setdefault(day, {"day": day, **{k: 0 for k in keys}, "spins": 0, "wins": 0})
        entry["spins"] += 1
        wheel["spins"] += 1
        wheel["spins_" + (d["source"] if d["source"] in ("media", "beer") else "web")] += 1
        if d["draw_won"]:
            entry["wins"] += 1
            wheel["wins"] += 1
            winners.append({
                "at":     d["at_local"].strftime("%Y-%m-%d %H:%M") if d["at_local"] else "",
                "name":   f'{d["first_name"]} {d["last_name"]}',
                "source": d["source"] or "web",
                "code":   d["draw_code"] or "",
                "used":   d["used_local"].strftime("%Y-%m-%d %H:%M") if d["used_local"] else "",
            })

    days = sorted(by_day.values(), key=lambda e: (e["day"] != "Unknown", e["day"]))
    return jsonify({"from": date_from, "to": date_to,
                    "totals": totals, "days": days,
                    "wheel": wheel, "winners": winners})


# ── GET /wifi-password — public, used by ticket.html ──────────────────
@app.route("/wifi-password", methods=["GET"])
def get_wifi_password():
    with get_db() as con:
        with con.cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key = 'wifi_password'")
            row = cur.fetchone()

    return jsonify({"wifi_password": row[0] if row else ""})


# ── POST /admin/wifi-password — protected, used by admin.html ─────────
@app.route("/admin/wifi-password", methods=["POST"])
def set_wifi_password():
    if not check_admin_auth():
        return jsonify({"error": "unauthorized"}), 401

    data     = request.get_json(silent=True) or {}
    password = data.get("wifi_password", "").strip()

    if not password:
        return jsonify({"error": "missing_password"}), 400

    with get_db() as con:
        with con.cursor() as cur:
            cur.execute(
                """INSERT INTO settings (key, value, updated_at)
                   VALUES ('wifi_password', %s, CURRENT_TIMESTAMP)
                   ON CONFLICT (key) DO UPDATE
                   SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP""",
                (password,)
            )
        con.commit()

    return jsonify({"success": True, "wifi_password": password}), 200


# ── GET /health ────────────────────────────────────────────────────────
@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


# ── Web pages ──────────────────────────────────────────────────────────
#    Railway also serves the guest/admin pages. Only the files listed here
#    are public, so server.py and other project files are never exposed.
_BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
_PUBLIC_FILES = {"index.html", "ticket.html", "wheel.html", "media.html",
                 "luckydraw.html", "media-luckydraw.html",
                 "spin.html", "spin-wheel.html",
                 "admin.html", "Steps.png", "ticket-cheers.png"}

@app.route("/", methods=["GET"])
def page_index():
    return send_from_directory(_BASE_DIR, "index.html")

# Same pages, version with the lucky wheel (the page reads its own address)
#    /luckydraw is the registration page; the wheel itself is wheel.html
@app.route("/luckydraw/", methods=["GET"], strict_slashes=False)
def page_index_lucky():
    return send_from_directory(_BASE_DIR, "index.html")

@app.route("/media-luckydraw/", methods=["GET"], strict_slashes=False)
def page_media_lucky():
    return send_from_directory(_BASE_DIR, "media.html")

@app.route("/<path:filename>", methods=["GET"])
def page_file(filename):
    # short addresses without ".html" also work, e.g. /admin → admin.html
    if filename + ".html" in _PUBLIC_FILES:
        filename += ".html"
    if filename not in _PUBLIC_FILES:
        abort(404)
    return send_from_directory(_BASE_DIR, filename)


# ── Startup ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

# Gunicorn entry point
try:
    init_db()
except Exception:
    traceback.print_exc()
