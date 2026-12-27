import os
import json
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
import db

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "nafes-v2-secret-key-change-me")

# رمز مسؤول المنصة (يُفضّل تغييره من Environment في Render)
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1234")

# إنشاء الجداول تلقائياً عند تشغيل السيرفر
db.init_db()


def clear_session():
    session.clear()


@app.route("/")
def portal():
    """البوابة الرئيسية: تعرض البطاقات الـ 6 منفصلة فقط."""
    if "role" in session:
        return redirect(url_for("dashboard"))
    return render_template("portal.html")


@app.route("/login", methods=["POST"])
def login():
    """تسجيل الدخول وعزل الجلسة حسب الدور."""
    role = request.form.get("role", "").strip()
    pin = str(request.form.get("pin", "")).strip()
    school_code = request.form.get("school_code", "").strip().upper()

    if not role or not pin:
        flash("يرجى إدخال رمز الدخول.")
        return redirect(url_for("portal"))

    conn = db.get_db()

    # 1. مسؤول المنصة
    if role == "admin":
        if pin == str(ADMIN_PIN).strip():
            clear_session()
            session["role"] = "admin"
            session["name"] = "مسؤول المنصة"
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز مسؤول المنصة غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

    # بقية الأدوار مرتبطة بمدرسة
    school = conn.execute(
        "SELECT * FROM schools WHERE code = ?", (school_code,)
    ).fetchone() if school_code else None

    if not school:
        flash("كود المدرسة غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

    if not school["is_active"]:
        flash("منصة هذه المدرسة موقوفة حالياً من قِبل مسؤول المنصة.")
        conn.close()
        return redirect(url_for("portal"))

    # 2. منسق نافس
    if role == "coordinator":
        if str(school["coordinator_pin"]).strip() == pin:
            clear_session()
            session["role"] = "coordinator"
            session["school_id"] = school["id"]
            session["school_name"] = school["name"]
            session["school_code"] = school["code"]
            session["name"] = "منسق نافس"
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز منسق نافس غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

    # 3. معلم / موجه / مدير
    if role in ("teacher", "counselor", "principal"):
        user = conn.execute(
            "SELECT * FROM users WHERE school_id = ? AND role = ? AND pin = ?",
            (school["id"], role, pin),
        ).fetchone()
        if user:
            clear_session()
            session["role"] = role
            session["user_id"] = user["id"]
            session["school_id"] = school["id"]
            session["school_name"] = school["name"]
            session["school_code"] = school["code"]
            session["name"] = user["name"]
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز الدخول غير صحيح لهذا الدور.")
        conn.close()
        return redirect(url_for("portal"))

    # 4. الطالب
    if role == "student":
        student = conn.execute(
            "SELECT * FROM students WHERE school_id = ? AND pin = ?",
            (school["id"], pin),
        ).fetchone()
        if student:
            clear_session()
            session["role"] = "student"
            session["student_id"] = student["id"]
            session["school_id"] = school["id"]
            session["school_name"] = school["name"]
            session["school_code"] = school["code"]
            session["name"] = student["name"]
            session["grade"] = student["grade"]
            session["class_name"] = student["class_name"]
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز الطالب غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

    conn.close()
    flash("دور غير معروف.")
    return redirect(url_for("portal"))


@app.route("/logout")
def logout():
    clear_session()
    return redirect(url_for("portal"))


@app.route("/dashboard")
def dashboard():
    """الشاشة المعزولة: تعرض وحدة الدور المسجل دخوله فقط."""
    role = session.get("role")
    if not role:
        return redirect(url_for("portal"))

    conn = db.get_db()
    ctx = {"role": role, "name": session.get("name", "")}

    if role == "admin":
        ctx["stats"] = db.get_admin_stats()
        ctx["schools"] = conn.execute("SELECT * FROM schools ORDER BY id DESC").fetchall()

    elif role == "coordinator":
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["school_code"] = session["school_code"]
        ctx["team"] = conn.execute(
            "SELECT * FROM users WHERE school_id = ? ORDER BY id DESC", (school_id,)
        ).fetchall()

    elif role in ("teacher", "counselor", "principal"):
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["school_code"] = session["school_code"]
        ctx["students"] = conn.execute(
            "SELECT * FROM students WHERE school_id = ? ORDER BY grade, class_name, name",
            (school_id,),
        ).fetchall()
        ctx["exams"] = conn.execute(
            "SELECT * FROM exams WHERE school_id = ? ORDER BY id DESC", (school_id,)
        ).fetchall()

    elif role == "student":
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["grade"] = session["grade"]
        ctx["class_name"] = session["class_name"]
        ctx["exams"] = conn.execute(
            """SELECT * FROM exams
               WHERE school_id = ? AND grade = ? AND class_name = ?
               AND status IN ('published', 'approved_by_counselor')
               ORDER BY id DESC""",
            (school_id, session["grade"], session["class_name"]),
        ).fetchall()

    conn.close()
    return render_template("dashboard.html", **ctx)


# --- إجراءات مسؤول المنصة ---

@app.route("/admin/school/create", methods=["POST"])
def create_school():
    if session.get("role") != "admin":
        return redirect(url_for("portal"))
    name = request.form.get("name", "").strip()
    coordinator_pin = str(request.form.get("coordinator_pin", "")).strip()
    if not name or not coordinator_pin:
        flash("يرجى إدخال اسم المدرسة والرقم السري لمنسق نافس.")
        return redirect(url_for("dashboard"))

    conn = db.get_db()
    code = db.generate_school_code(conn)
    conn.execute(
        "INSERT INTO schools (name, code, coordinator_pin, is_active) VALUES (?, ?, ?, 1)",
        (name, code, coordinator_pin),
    )
    conn.commit()
    conn.close()
    flash(f"تم إنشاء المدرسة بنجاح. كود المدرسة: {code}")
    return redirect(url_for("dashboard"))


@app.route("/admin/school/<int:school_id>/toggle", methods=["POST"])
def toggle_school(school_id):
    if session.get("role") != "admin":
        return redirect(url_for("portal"))
    conn = db.get_db()
    conn.execute(
        "UPDATE schools SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?",
        (school_id,),
    )
    conn.commit()
    conn.close()
    return redirect(url_for("dashboard"))


# --- إجراءات منسق نافس ---

@app.route("/coordinator/user/add", methods=["POST"])
def add_team_member():
    if session.get("role") != "coordinator":
        return redirect(url_for("portal"))
    name = request.form.get("name", "").strip()
    role = request.form.get("role", "").strip()
    if not name or role not in ("teacher", "counselor", "principal"):
        flash("بيانات غير مكتملة.")
        return redirect(url_for("dashboard"))

    conn = db.get_db()
    school_id = session["school_id"]
    pin = db.generate_pin(conn, "users", school_id=school_id)
    token = db.generate_token(conn)
    conn.execute(
        "INSERT INTO users (school_id, name, role, pin, access_token) VALUES (?, ?, ?, ?, ?)",
        (school_id, name, role, pin, token),
    )
    conn.commit()
    conn.close()
    flash(f"تمت إضافة {name} برمز دخول: {pin}")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(debug=True)

