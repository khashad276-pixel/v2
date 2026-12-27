import json
import os
import secrets
import sqlite3
import urllib.error
import urllib.request

DB_PATH = os.environ.get("DATABASE_PATH", "nafes_v2.db")
TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()


class _DictRow(dict):
    """صف يعمل كقاموس (row['name']) وكصف مرقّم (row[0]) مثل sqlite3.Row."""
    def __init__(self, columns, values):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def _encode_arg(val):
    if val is None:
        return {"type": "null"}
    if isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    if isinstance(val, bytes):
        import base64
        return {"type": "blob", "base64": base64.b64encode(val).decode("ascii")}
    return {"type": "text", "value": str(val)}


def _decode_cell(cell):
    if not isinstance(cell, dict):
        return cell
    ctype = cell.get("type")
    if ctype == "null":
        return None
    if ctype == "integer":
        return int(cell["value"])
    if ctype == "float":
        return float(cell["value"])
    if ctype == "blob":
        import base64
        return base64.b64decode(cell["base64"])
    return cell.get("value")


def _turso_http_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    return f"{url}/v2/pipeline"


class _TursoCursor:
    def __init__(self, client, result_data=None):
        self._client = client
        self._rows = []
        self.lastrowid = None
        self.rowcount = 0
        self._index = 0
        if result_data is not None:
            self._load_result(result_data)

    def _load_result(self, res):
        cols = [c.get("name") for c in res.get("cols", [])]
        raw_rows = res.get("rows", [])
        self._rows = [
            _DictRow(cols, [_decode_cell(cell) for cell in r])
            for r in raw_rows
        ]
        lid = res.get("last_insert_rowid")
        self.lastrowid = int(lid) if lid is not None else None
        self.rowcount = res.get("affected_row_count", 0)
        self._index = 0

    def execute(self, sql, params=()):
        res = self._client._exec(sql, params)
        self._load_result(res)
        return self

    def fetchone(self):
        if self._index < len(self._rows):
            row = self._rows[self._index]
            self._index += 1
            return row
        return None

    def fetchall(self):
        if self._index == 0:
            self._index = len(self._rows)
            return self._rows
        remaining = self._rows[self._index:]
        self._index = len(self._rows)
        return remaining


class _TursoConnection:
    def __init__(self, url, auth_token):
        self._endpoint = _turso_http_url(url)
        self._auth_token = auth_token

    def _exec(self, sql, params=()):
        stmt = {"sql": sql}
        if params:
            stmt["args"] = [_encode_arg(p) for p in params]

        payload = json.dumps({
            "requests": [
                {"type": "execute", "stmt": stmt},
                {"type": "close"},
            ]
        }).encode("utf-8")

        req = urllib.request.Request(
            self._endpoint,
            data=payload,
            headers={
                "Authorization": f"Bearer {self._auth_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Turso HTTP {e.code}: {body}") from e

        results = data.get("results", [])
        if not results:
            raise RuntimeError(f"Turso empty response: {data}")
        first = results[0]
        if first.get("type") == "error":
            raise RuntimeError(f"Turso SQL error: {first.get('error')}")
        return first.get("response", {}).get("result", {})

    def cursor(self):
        return _TursoCursor(self)

    def execute(self, sql, params=()):
        res = self._exec(sql, params)
        return _TursoCursor(self, result_data=res)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def get_db():
    """الاتصال بقاعدة Turso السحابية عبر HTTP API الرسمي إن كانت متاحة، وإلا بـ SQLite محلياً."""
    if TURSO_DATABASE_URL and TURSO_AUTH_TOKEN:
        return _TursoConnection(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    """إنشاء الجداول الـ 6 الأساسية لمنصة بصيرة وترقية الأعمدة الناقصة."""
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS schools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            code TEXT UNIQUE NOT NULL,
            coordinator_pin TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('coordinator', 'teacher', 'counselor', 'principal')),
            pin TEXT NOT NULL,
            access_token TEXT UNIQUE NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (school_id) REFERENCES schools(id) ON DELETE CASCADE,
            UNIQUE (school_id, pin)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            grade TEXT NOT NULL,
            class_name TEXT NOT NULL,
            pin TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (school_id) REFERENCES schools(id) ON DELETE CASCADE,
            UNIQUE (school_id, pin)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS exams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL,
            teacher_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            grade TEXT NOT NULL,
            class_name TEXT NOT NULL,
            pdf_or_image_url TEXT,
            questions_json TEXT NOT NULL,
            status TEXT DEFAULT 'draft' CHECK(
                status IN ('draft', 'published', 'approved_for_counselor', 'approved_by_counselor')
            ),
            in_library INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (school_id) REFERENCES schools(id) ON DELETE CASCADE,
            FOREIGN KEY (teacher_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            answers_json TEXT NOT NULL,
            score REAL NOT NULL,
            total_questions INTEGER NOT NULL,
            submitted_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            plan_type TEXT NOT NULL CHECK(plan_type IN ('remedial', 'enrichment')),
            weak_skills_json TEXT,
            note TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
        )
    """)

    # إضافة الأعمدة الناقصة تلقائياً إذا كان الجدول موجوداً مسبقاً في Turso
    for alter_sql in (
        "ALTER TABLE schools ADD COLUMN is_active INTEGER DEFAULT 1",
        "ALTER TABLE schools ADD COLUMN coordinator_pin TEXT",
        "ALTER TABLE schools ADD COLUMN code TEXT",
    ):
        try:
            cur.execute(alter_sql)
        except Exception:
            pass

    conn.commit()
    conn.close()


def generate_pin(conn, table, school_id=None, length=4):
    """توليد رمز سري مكون من 4 أرقام كنص مع منع التكرار."""
    while True:
        pin = "".join(str(secrets.randbelow(10)) for _ in range(length))
        if pin.startswith("0"):
            continue
        if school_id is None:
            row = conn.execute(f"SELECT 1 FROM {table} WHERE pin = ?", (pin,)).fetchone()
        else:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE school_id = ? AND pin = ?",
                (school_id, pin),
            ).fetchone()
        if not row:
            return pin


def generate_token(conn, length=8):
    """توليد رابط/رمز فريد للمعلم."""
    while True:
        token = secrets.token_urlsafe(length)[:length]
        row = conn.execute("SELECT 1 FROM users WHERE access_token = ?", (token,)).fetchone()
        if not row:
            return token


def generate_school_code(conn, length=6):
    """توليد كود فريد للمدرسة."""
    while True:
        code = "SCH-" + secrets.token_hex(length // 2).upper()
        row = conn.execute("SELECT 1 FROM schools WHERE code = ?", (code,)).fetchone()
        if not row:
            return code


def get_admin_stats():
    """إحصائيات لوحة مسؤول المنصة."""
    conn = get_db()
    stats = {
        "total_schools": conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0],
        "active_schools": conn.execute("SELECT COUNT(*) FROM schools WHERE is_active = 1").fetchone()[0],
        "inactive_schools": conn.execute("SELECT COUNT(*) FROM schools WHERE is_active = 0").fetchone()[0],
        "total_teachers": conn.execute("SELECT COUNT(*) FROM users WHERE role = 'teacher'").fetchone()[0],
        "total_students": conn.execute("SELECT COUNT(*) FROM students").fetchone()[0],
    }
    conn.close()
    return stats


if __name__ == "__main__":
    init_db()
    mode = "Turso" if (TURSO_DATABASE_URL and TURSO_AUTH_TOKEN) else "SQLite"
    print(f"OK: {mode} ({DB_PATH})")
