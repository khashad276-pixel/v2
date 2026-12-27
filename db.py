import os
import secrets
import sqlite3

try:
    import libsql_client
except ImportError:
    libsql_client = None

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


class _TursoCursor:
    def __init__(self, result_set=None, client=None):
        self._client = client
        self._rows = []
        self.lastrowid = None
        self.rowcount = 0
        if result_set is not None:
            cols = list(getattr(result_set, "columns", []))
            raw_rows = getattr(result_set, "rows", [])
            self._rows = [_DictRow(cols, r) for r in raw_rows]
            self.lastrowid = getattr(result_set, "last_insert_rowid", None)
            self.rowcount = getattr(result_set, "rows_affected", 0)
        self._index = 0

    def execute(self, sql, params=()):
        res = self._client.execute(sql, list(params) if params else [])
        cols = list(getattr(res, "columns", []))
        raw_rows = getattr(res, "rows", [])
        self._rows = [_DictRow(cols, r) for r in raw_rows]
        self.lastrowid = getattr(res, "last_insert_rowid", None)
        self.rowcount = getattr(res, "rows_affected", 0)
        self._index = 0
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
    def __init__(self, client):
        self._client = client

    def cursor(self):
        return _TursoCursor(client=self._client)

    def execute(self, sql, params=()):
        res = self._client.execute(sql, list(params) if params else [])
        return _TursoCursor(result_set=res, client=self._client)

    def commit(self):
        # libsql-client يحفظ العمليات تلقائياً في Turso
        pass

    def rollback(self):
        pass

    def close(self):
        self._client.close()


def _normalize_turso_url(url: str) -> str:
    """تحويل رابط libsql:// إلى https:// لتوافق أفضل مع libsql-client على Render."""
    if url.startswith("libsql://"):
        return "https://" + url[len("libsql://"):]
    return url


def get_db():
    """الاتصال بقاعدة Turso السحابية عبر libsql-client إن كانت متاحة، وإلا بـ SQLite محلياً."""
    if libsql_client and TURSO_DATABASE_URL and TURSO_AUTH_TOKEN:
        url = _normalize_turso_url(TURSO_DATABASE_URL)
        client = libsql_client.create_client_sync(
            url=url,
            auth_token=TURSO_AUTH_TOKEN,
        )
        client.execute("PRAGMA foreign_keys = ON;")
        return _TursoConnection(client)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    """إنشاء الجداول الـ 6 الأساسية لمنصة بصيرة."""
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
    mode = "Turso" if (libsql_client and TURSO_DATABASE_URL and TURSO_AUTH_TOKEN) else "SQLite"
    print(f"OK: {mode} ({DB_PATH})")
