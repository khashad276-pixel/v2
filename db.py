import os
import secrets
import sqlite3

DB_PATH = os.environ.get("DATABASE_PATH", "nafes_v2.db")


def get_db():
    """إنشاء اتصال بقاعدة البيانات مع إرجاع الصفوف كقواميس."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    """إنشاء الجداول الـ 6 الأساسية لمنصة نافس الذكية."""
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
                (school_id, pin)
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
    print(f"OK: {DB_PATH}")

