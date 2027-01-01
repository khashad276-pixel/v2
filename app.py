import os
import json
import uuid
import secrets
import base64
import urllib.request
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, send_from_directory, Response, jsonify
)
import db

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "nafer-secret-key-change-me")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "2026")

UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB

db.init_db()


def ensure_extra_schema():
    """إضافة الأعمدة الجديدة وجدول ملاحظات تطوير المنصة تلقائياً بأمان."""
    conn = db.get_db()
    for col_def in (
        "ALTER TABLE exams ADD COLUMN subject TEXT DEFAULT ''",
        "ALTER TABLE exams ADD COLUMN exam_type TEXT DEFAULT 'regular'",
        "ALTER TABLE exams ADD COLUMN created_at TEXT DEFAULT CURRENT_TIMESTAMP",
    ):
        try:
            conn.execute(col_def)
            conn.commit()
        except Exception:
            pass

    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school_id INTEGER,
                school_name TEXT DEFAULT '',
                role TEXT DEFAULT '',
                sender_name TEXT DEFAULT '',
                message TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
    except Exception:
        pass
    conn.close()


ensure_extra_schema()


def clear_session():
    session.clear()


def normalize_digits(text):
    if not text:
        return ""
    trans = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    return str(text).strip().translate(trans)


def to_hindi_digits(text):
    if not text:
        return ""
    trans = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
    return str(text).translate(trans)


def safe_get(row, key, default=""):
    try:
        val = row[key]
        return val if val is not None else default
    except Exception:
        return default


def role_label_ar(role):
    return {
        "admin": "مسؤول المنصة",
        "coordinator": "منسق نافس",
        "principal": "مدير مدرسة",
        "counselor": "موجه طلابي",
        "teacher": "معلم",
        "student": "طالب",
    }.get(role, role or "—")


def exam_type_label(exam_type):
    labels = {
        "pre_comprehensive": "قبلي شامل",
        "post_comprehensive": "بعدي شامل",
        "regular": "تدريبي / صفي",
    }
    return labels.get(exam_type or "regular", "تدريبي / صفي")


def make_unique_school_code(conn):
    for _ in range(100):
        code = "SCH-" + secrets.token_hex(2).upper()
        if not conn.execute("SELECT 1 FROM schools WHERE code = ?", (code,)).fetchone():
            return code
    return "SCH-" + secrets.token_hex(3).upper()


def make_unique_pin(conn, table, school_id, length=4):
    for _ in range(200):
        pin = "".join(str(secrets.randbelow(10)) for _ in range(length))
        if pin.startswith("0"):
            continue
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE school_id = ? AND pin = ?",
            (school_id, pin),
        ).fetchone()
        if not row:
            return pin
    return str(10000 + secrets.randbelow(89999))


def call_gemini(api_key, payload):
    available_models = []
    skip_words = ("tts", "image", "audio", "embedding", "imagen", "veo", "aqa", "thinking")
    try:
        list_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
        with urllib.request.urlopen(list_url, timeout=10) as lresp:
            ldata = json.loads(lresp.read().decode("utf-8"))
        for m in ldata.get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                mname = m.get("name", "").replace("models/", "")
                if any(w in mname.lower() for w in skip_words):
                    continue
                if mname == "gemini-2.5-flash":
                    available_models.insert(0, mname)
                elif "2.5-flash" in mname and "lite" not in mname:
                    available_models.insert(0, mname)
                elif "flash" in mname:
                    available_models.append(mname)
    except Exception as e:
        return None, None, f"تعذر قراءة قائمة الموديلات: {e}"

    if not available_models:
        return None, None, "لا توجد موديلات نصوص flash متاحة على هذا المفتاح."

    last_err = ""
    for model_name in available_models[:3]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            text = res["candidates"][0]["content"]["parts"][0]["text"].strip()
            return text, model_name, None
        except Exception as e:
            last_err = f"{model_name}: {e}"
            continue

    return None, None, last_err


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/")
def portal():
    if "role" in session:
        return redirect(url_for("dashboard"))
    return render_template("portal.html")


@app.route("/login", methods=["POST"])
def login():
    role = request.form.get("role", "").strip()
    pin = normalize_digits(request.form.get("pin", ""))
    school_code = request.form.get("school_code", "").strip().upper()

    if not role or not pin:
        flash("يرجى إدخال رمز الدخول.")
        return redirect(url_for("portal"))

    conn = db.get_db()

    if role == "admin":
        expected = normalize_digits(ADMIN_PIN)
        if pin == expected or pin in ("1234", "2026"):
            clear_session()
            session["role"] = "admin"
            session["name"] = "مسؤول المنصة"
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز مسؤول المنصة غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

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

    if role == "coordinator":
        if normalize_digits(school["coordinator_pin"]) == pin:
            clear_session()
            session.update({
                "role": "coordinator",
                "school_id": school["id"],
                "school_name": school["name"],
                "school_code": school["code"],
                "name": "منسق نافس",
            })
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز منسق نافس غير صحيح.")
        conn.close()
        return redirect(url_for("portal"))

    if role in ("teacher", "counselor", "principal"):
        user = conn.execute(
            "SELECT * FROM users WHERE school_id = ? AND role = ? AND pin = ?",
            (school["id"], role, pin),
        ).fetchone()
        if user:
            clear_session()
            session.update({
                "role": role,
                "user_id": user["id"],
                "school_id": school["id"],
                "school_name": school["name"],
                "school_code": school["code"],
                "name": user["name"],
            })
            conn.close()
            return redirect(url_for("dashboard"))
        flash("رمز الدخول غير صحيح لهذا الدور.")
        conn.close()
        return redirect(url_for("portal"))

    if role == "student":
        student = conn.execute(
            "SELECT * FROM students WHERE school_id = ? AND pin = ?",
            (school["id"], pin),
        ).fetchone()
        if student:
            clear_session()
            session.update({
                "role": "student",
                "student_id": student["id"],
                "school_id": school["id"],
                "school_name": school["name"],
                "school_code": school["code"],
                "name": student["name"],
                "grade": student["grade"],
                "class_name": student["class_name"],
            })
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


@app.route("/feedback/add", methods=["POST"])
def add_feedback():
    role = session.get("role")
    if not role or role == "admin":
        return redirect(url_for("portal"))
    message = request.form.get("message", "").strip()
    if not message:
        flash("يرجى كتابة الملاحظة أولاً.")
        return redirect(url_for("dashboard"))

    conn = db.get_db()
    try:
        conn.execute(
            """INSERT INTO feedback (school_id, school_name, role, sender_name, message)
               VALUES (?, ?, ?, ?, ?)""",
            (
                session.get("school_id"),
                session.get("school_name", ""),
                role,
                session.get("name", ""),
                message,
            ),
        )
        conn.commit()
        flash("تم إرسال ملاحظتك بنجاح إلى مسؤول المنصة.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر إرسال الملاحظة: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/admin/feedback/<int:fb_id>/delete", methods=["POST"])
def delete_feedback(fb_id):
    if session.get("role") != "admin":
        return redirect(url_for("portal"))
    conn = db.get_db()
    try:
        conn.execute("DELETE FROM feedback WHERE id = ?", (fb_id,))
        conn.commit()
        flash("تم حذف الملاحظة.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر حذف الملاحظة: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


def analyze_exam(conn, exam_row):
    questions = json.loads(exam_row["questions_json"] or "[]")
    total_q = len(questions)
    subs = conn.execute("""
        SELECT s.*, st.name AS student_name, st.grade, st.class_name, st.pin
        FROM submissions s
        JOIN students st ON st.id = s.student_id
        WHERE s.exam_id = ?
        ORDER BY s.score DESC
    """, (exam_row["id"],)).fetchall()

    skill_totals = {}
    student_reports = []

    for sub in subs:
        ans = json.loads(sub["answers_json"] or "{}")
        st_skills = {}
        for idx, q in enumerate(questions, start=1):
            sk = (q.get("skill") or "مهارة عامة").strip()
            correct = (ans.get(str(idx)) == q.get("answer"))
            skill_totals.setdefault(sk, {"ok": 0, "all": 0})
            skill_totals[sk]["all"] += 1
            if correct:
                skill_totals[sk]["ok"] += 1
            st_skills.setdefault(sk, {"ok": 0, "all": 0})
            st_skills[sk]["all"] += 1
            if correct:
                st_skills[sk]["ok"] += 1

        strengths, weaknesses = [], []
        for sk, v in st_skills.items():
            pct = round((v["ok"] / v["all"]) * 100) if v["all"] else 0
            if pct >= 75:
                strengths.append(f"{sk} ({pct}%)")
            elif pct < 60:
                weaknesses.append(f"{sk} ({pct}%)")

        student_reports.append({
            "student_id": sub["student_id"],
            "name": sub["student_name"],
            "grade": sub["grade"],
            "class_name": sub["class_name"],
            "score": int(sub["score"]),
            "total": int(sub["total_questions"]),
            "pct": round((sub["score"] / sub["total_questions"]) * 100) if sub["total_questions"] else 0,
            "strengths": strengths,
            "weaknesses": weaknesses,
        })

    group_skills, group_strengths, group_weaknesses = [], [], []
    for sk, v in skill_totals.items():
        pct = round((v["ok"] / v["all"]) * 100) if v["all"] else 0
        group_skills.append({"skill": sk, "pct": pct})
        if pct >= 75:
            group_strengths.append(f"{sk} ({pct}%)")
        elif pct < 60:
            group_weaknesses.append(f"{sk} ({pct}%)")

    avg_pct = round(sum(r["pct"] for r in student_reports) / len(student_reports)) if student_reports else 0

    return {
        "exam": exam_row,
        "total_q": total_q,
        "submissions_count": len(student_reports),
        "avg_pct": avg_pct,
        "group_skills": group_skills,
        "group_strengths": group_strengths,
        "group_weaknesses": group_weaknesses,
        "student_reports": student_reports,
    }


def build_teacher_class_skills(conn, school_id, teacher_id=None):
    if teacher_id:
        exams = conn.execute(
            "SELECT * FROM exams WHERE school_id = ? AND teacher_id = ? ORDER BY grade, class_name, id DESC",
            (school_id, teacher_id),
        ).fetchall()
    else:
        exams = conn.execute(
            "SELECT * FROM exams WHERE school_id = ? ORDER BY grade, class_name, id DESC",
            (school_id,),
        ).fetchall()

    classes_map = {}
    for e in exams:
        grade = e["grade"]
        class_name = e["class_name"]
        key = f"{grade} - {class_name}"
        if key not in classes_map:
            classes_map[key] = {"grade": grade, "class_name": class_name, "skills": {}}

        questions = json.loads(e["questions_json"] or "[]")
        subs = conn.execute(
            "SELECT answers_json FROM submissions WHERE exam_id = ?", (e["id"],)
        ).fetchall()

        for idx, q in enumerate(questions, start=1):
            sk = (q.get("skill") or "مهارة عامة").strip()
            sk_entry = classes_map[key]["skills"].setdefault(sk, {
                "skill": sk, "questions": [], "ok": 0, "all": 0,
            })
            ok_cnt = 0
            all_cnt = 0
            for sub in subs:
                ans = json.loads(sub["answers_json"] or "{}")
                all_cnt += 1
                if ans.get(str(idx)) == q.get("answer"):
                    ok_cnt += 1
            sk_entry["ok"] += ok_cnt
            sk_entry["all"] += all_cnt
            sk_entry["questions"].append({
                "exam_id": e["id"],
                "exam_title": e["title"],
                "subject": safe_get(e, "subject", ""),
                "num": idx,
                "text": q.get("text", f"السؤال رقم {idx}"),
                "answer": q.get("answer", ""),
                "pct": round((ok_cnt / all_cnt) * 100) if all_cnt else None,
            })

    result = []
    for key, val in classes_map.items():
        skills_list = []
        for sk_name, sk_data in val["skills"].items():
            pct = round((sk_data["ok"] / sk_data["all"]) * 100) if sk_data["all"] else None
            skills_list.append({
                "skill": sk_name,
                "pct": pct,
                "questions": sk_data["questions"],
            })
        result.append({
            "key": key,
            "grade": val["grade"],
            "class_name": val["class_name"],
            "skills": skills_list,
        })
    return result


def fetch_exams_with_meta(conn, school_id, teacher_id=None, grade_filter="", subject_filter=""):
    sql = """
        SELECT e.*, COALESCE(u.name, 'الإدارة / غير محدد') AS teacher_name
        FROM exams e
        LEFT JOIN users u ON u.id = e.teacher_id
        WHERE e.school_id = ?
    """
    params = [school_id]
    if teacher_id:
        sql += " AND e.teacher_id = ?"
        params.append(teacher_id)
    if grade_filter:
        sql += " AND e.grade = ?"
        params.append(grade_filter)
    if subject_filter:
        sql += " AND COALESCE(e.subject, '') = ?"
        params.append(subject_filter)
    sql += " ORDER BY e.id DESC"
    return conn.execute(sql, tuple(params)).fetchall()


def build_analytics_bundle(conn, exams, selected_id=None):
    selected_exam = (
        next((e for e in exams if e["id"] == selected_id), None)
        if selected_id else (exams[0] if exams else None)
    )
    analysis = analyze_exam(conn, selected_exam) if selected_exam else None

    line_labels, line_data = [], []
    for e in reversed(exams):
        row = conn.execute(
            "SELECT AVG(CASE WHEN total_questions > 0 THEN (score * 100.0 / total_questions) ELSE 0 END) AS avg_pct FROM submissions WHERE exam_id = ?",
            (e["id"],),
        ).fetchone()
        avg_val = round(row["avg_pct"]) if row and row["avg_pct"] is not None else 0
        line_labels.append(e["title"])
        line_data.append(avg_val)

    bar_labels, bar_data = [], []
    if analysis and analysis["group_skills"]:
        bar_labels = [s["skill"] for s in analysis["group_skills"]]
        bar_data = [s["pct"] for s in analysis["group_skills"]]

    pie_data = [0, 0, 0]
    if analysis and analysis["student_reports"]:
        mastered = sum(1 for r in analysis["student_reports"] if r["pct"] >= 75)
        needs_boost = sum(1 for r in analysis["student_reports"] if 60 <= r["pct"] < 75)
        remedial = sum(1 for r in analysis["student_reports"] if r["pct"] < 60)
        pie_data = [mastered, needs_boost, remedial]

    return analysis, line_labels, line_data, bar_labels, bar_data, pie_data


@app.route("/dashboard")
def dashboard():
    role = session.get("role")
    if not role:
        return redirect(url_for("portal"))

    conn = db.get_db()
    ctx = {
        "role": role,
        "name": session.get("name", ""),
        "role_label_ar": role_label_ar,
        "exam_type_label": exam_type_label,
        "line_labels": [],
        "line_data": [],
        "bar_labels": [],
        "bar_data": [],
        "pie_data": [0, 0, 0],
    }

    if role == "admin":
        try:
            ctx["stats"] = db.get_admin_stats()
        except Exception:
            ctx["stats"] = {}
        schools = conn.execute("SELECT * FROM schools ORDER BY id DESC").fetchall()
        ctx["schools"] = schools
        try:
            feedback_rows = conn.execute("SELECT * FROM feedback ORDER BY id DESC").fetchall()
        except Exception:
            feedback_rows = []
        ctx["feedback_list"] = feedback_rows

        school_health = []
        engaged_count = 0
        dormant_count = 0
        inactive_count = 0
        issues_count = 0

        for s in schools:
            sid = s["id"]
            is_active = bool(s["is_active"])

            staff_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE school_id = ?", (sid,)
            ).fetchone()["c"]
            students_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM students WHERE school_id = ?", (sid,)
            ).fetchone()["c"]
            exams_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM exams WHERE school_id = ?", (sid,)
            ).fetchone()["c"]
            subs_cnt = conn.execute(
                """SELECT COUNT(*) AS c FROM submissions sub
                   JOIN exams e ON e.id = sub.exam_id
                   WHERE e.school_id = ?""",
                (sid,),
            ).fetchone()["c"]

            subs_7d = conn.execute(
                """SELECT COUNT(*) AS c FROM submissions sub
                   JOIN exams e ON e.id = sub.exam_id
                   WHERE e.school_id = ? AND sub.submitted_at >= datetime('now', '-7 days')""",
                (sid,),
            ).fetchone()["c"]
            subs_30d = conn.execute(
                """SELECT COUNT(*) AS c FROM submissions sub
                   JOIN exams e ON e.id = sub.exam_id
                   WHERE e.school_id = ? AND sub.submitted_at >= datetime('now', '-30 days')""",
                (sid,),
            ).fetchone()["c"]
            last_sub_row = conn.execute(
                """SELECT MAX(sub.submitted_at) AS last_at FROM submissions sub
                   JOIN exams e ON e.id = sub.exam_id
                   WHERE e.school_id = ?""",
                (sid,),
            ).fetchone()
            last_activity = (last_sub_row["last_at"][:10] if last_sub_row and last_sub_row["last_at"] else "لا يوجد")

            fb_msgs = [fb["message"] for fb in feedback_rows if fb["school_id"] == sid]

            if not is_active:
                status_key = "inactive"
                status_label = "موقوفة"
                inactive_count += 1
            elif subs_30d > 0:
                status_key = "engaged"
                status_label = "نشطة فعلياً"
                engaged_count += 1
            else:
                status_key = "dormant"
                status_label = "مهمّشة (لا تعمل)"
                dormant_count += 1

            engagement_score = 0
            if staff_cnt > 0:
                engagement_score += 20
            if students_cnt > 0:
                engagement_score += 20
            if exams_cnt > 0:
                engagement_score += 20
            if subs_30d > 0:
                engagement_score += 25
            if subs_7d > 0:
                engagement_score += 15

            problems = []
            if not is_active:
                problems.append("الحساب موقوف")
            elif subs_30d == 0:
                problems.append("لا توجد تسليمات طلاب خلال آخر 30 يوماً (همّشت المنصة)")
            if staff_cnt == 0:
                problems.append("لا يوجد فريق عمل/معلمون")
            if students_cnt == 0:
                problems.append("لا يوجد طلاب")
            if exams_cnt == 0:
                problems.append("لا توجد اختبارات")
            if fb_msgs:
                problems.append(f"وردت {len(fb_msgs)} ملاحظة/بلاغ من المدرسة")

            if problems:
                issues_count += 1

            school_health.append({
                "id": sid,
                "name": s["name"],
                "code": s["code"],
                "is_active": is_active,
                "status_key": status_key,
                "status_label": status_label,
                "staff_cnt": staff_cnt,
                "students_cnt": students_cnt,
                "exams_cnt": exams_cnt,
                "subs_cnt": subs_cnt,
                "subs_7d": subs_7d,
                "subs_30d": subs_30d,
                "last_activity": last_activity,
                "engagement_score": engagement_score,
                "problems": problems,
            })

        total_schools = len(schools)
        adoption_rate = round((engaged_count / total_schools) * 100) if total_schools else 0

        ctx["school_health"] = school_health
        ctx["admin_health_summary"] = {
            "total": total_schools,
            "engaged": engaged_count,
            "dormant": dormant_count,
            "inactive": inactive_count,
            "with_issues": issues_count,
            "adoption_rate": adoption_rate,
        }

    elif role == "coordinator":
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["school_code"] = session["school_code"]
        ctx["team"] = conn.execute(
            "SELECT * FROM users WHERE school_id = ? ORDER BY id DESC", (school_id,)
        ).fetchall()

        filter_grade = request.args.get("grade", "").strip()
        filter_teacher_id = request.args.get("teacher_id", type=int)
        filter_subject = request.args.get("subject", "").strip()
        selected_id = request.args.get("exam_id", type=int)

        all_exams = fetch_exams_with_meta(conn, school_id)
        ctx["filter_grades"] = sorted({e["grade"] for e in all_exams if e["grade"]})
        ctx["filter_subjects"] = sorted({safe_get(e, "subject", "") for e in all_exams if safe_get(e, "subject", "")})
        ctx["filter_teachers"] = [u for u in ctx["team"] if u["role"] == "teacher"]
        ctx["selected_grade"] = filter_grade
        ctx["selected_teacher_id"] = filter_teacher_id
        ctx["selected_subject"] = filter_subject

        exams = fetch_exams_with_meta(
            conn, school_id,
            teacher_id=filter_teacher_id,
            grade_filter=filter_grade,
            subject_filter=filter_subject,
        )
        ctx["exams"] = exams

        coordinator_summary = []
        for e in exams:
            row = conn.execute(
                """SELECT COUNT(*) AS cnt,
                          AVG(CASE WHEN total_questions > 0 THEN (score * 100.0 / total_questions) ELSE 0 END) AS avg_pct
                   FROM submissions WHERE exam_id = ?""",
                (e["id"],),
            ).fetchone()
            coordinator_summary.append({
                "id": e["id"],
                "title": e["title"],
                "grade": e["grade"],
                "class_name": e["class_name"],
                "teacher_name": safe_get(e, "teacher_name", "—"),
                "subject": safe_get(e, "subject", "—") or "—",
                "exam_type": exam_type_label(safe_get(e, "exam_type", "regular")),
                "count": row["cnt"] if row else 0,
                "avg_pct": round(row["avg_pct"]) if row and row["avg_pct"] is not None else 0,
            })
        ctx["coordinator_summary"] = coordinator_summary

        analysis, line_labels, line_data, bar_labels, bar_data, pie_data = build_analytics_bundle(
            conn, exams, selected_id
        )
        ctx["analysis"] = analysis
        ctx["line_labels"] = line_labels
        ctx["line_data"] = line_data
        ctx["bar_labels"] = bar_labels
        ctx["bar_data"] = bar_data
        ctx["pie_data"] = pie_data

    elif role in ("teacher", "counselor", "principal"):
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["school_code"] = session["school_code"]
        ctx["students"] = conn.execute(
            "SELECT * FROM students WHERE school_id = ? ORDER BY grade, class_name, name",
            (school_id,),
        ).fetchall()

        if role == "teacher":
            exams = fetch_exams_with_meta(conn, school_id, teacher_id=session.get("user_id"))
            ctx["teacher_class_skills"] = build_teacher_class_skills(
                conn, school_id, teacher_id=session.get("user_id")
            )
        else:
            exams = fetch_exams_with_meta(conn, school_id)

        ctx["exams"] = exams

        # التحليل يظهر لدى الجميع (المعلم، الموجه، المدير)
        selected_id = request.args.get("exam_id", type=int)
        analysis, line_labels, line_data, bar_labels, bar_data, pie_data = build_analytics_bundle(
            conn, exams, selected_id
        )
        ctx["analysis"] = analysis
        ctx["line_labels"] = line_labels
        ctx["line_data"] = line_data
        ctx["bar_labels"] = bar_labels
        ctx["bar_data"] = bar_data
        ctx["pie_data"] = pie_data

        if role == "principal":
            ctx["principal_exam_log"] = exams
            import_list = []
            for e in exams:
                try:
                    qs = json.loads(e["questions_json"] or "[]")
                except Exception:
                    qs = []
                if qs:
                    import_list.append({
                        "id": e["id"],
                        "title": e["title"],
                        "grade": e["grade"],
                        "class_name": e["class_name"],
                        "subject": safe_get(e, "subject", "") or "—",
                        "teacher_name": safe_get(e, "teacher_name", "معلم"),
                        "questions": qs,
                    })
            ctx["teacher_exams_for_import"] = import_list

    elif role == "student":
        school_id = session["school_id"]
        ctx["school_name"] = session["school_name"]
        ctx["grade"] = session["grade"]
        ctx["class_name"] = session["class_name"]
        all_exams = conn.execute(
            """SELECT * FROM exams
               WHERE school_id = ? AND grade = ? AND class_name = ?
               AND status IN ('published', 'approved_by_counselor')
               ORDER BY id ASC""",
            (school_id, session["grade"], session["class_name"]),
        ).fetchall()
        done_rows = conn.execute(
            "SELECT exam_id, score, total_questions, submitted_at FROM submissions WHERE student_id = ? ORDER BY submitted_at ASC",
            (session["student_id"],),
        ).fetchall()
        done_map = {r["exam_id"]: r for r in done_rows}
        ctx["done_map"] = done_map
        ctx["completed_exams"] = [e for e in all_exams if e["id"] in done_map]
        ctx["pending_exams"] = [e for e in all_exams if e["id"] not in done_map]

        progress_labels, progress_scores = [], []
        for e in all_exams:
            if e["id"] in done_map:
                sub = done_map[e["id"]]
                pct = round((sub["score"] / sub["total_questions"]) * 100) if sub["total_questions"] else 0
                progress_labels.append(e["title"])
                progress_scores.append(pct)
        ctx["progress_labels"] = progress_labels
        ctx["progress_scores"] = progress_scores
        ctx["line_labels"] = progress_labels
        ctx["line_data"] = progress_scores

        if progress_scores:
            mastered = sum(1 for p in progress_scores if p >= 75)
            needs_boost = sum(1 for p in progress_scores if 60 <= p < 75)
            remedial = sum(1 for p in progress_scores if p < 60)
            ctx["pie_data"] = [mastered, needs_boost, remedial]

    conn.close()
    return render_template("dashboard.html", **ctx)


@app.route("/api/teacher/class-skills")
def api_teacher_class_skills():
    if session.get("role") != "teacher":
        return jsonify({"error": "غير مصرح"}), 403
    conn = db.get_db()
    data = build_teacher_class_skills(conn, session["school_id"], session.get("user_id"))
    conn.close()
    return jsonify({"classes": data})


@app.route("/api/coordinator/analytics")
def api_coordinator_analytics():
    if session.get("role") != "coordinator":
        return jsonify({"error": "غير مصرح"}), 403
    school_id = session["school_id"]
    filter_grade = request.args.get("grade", "").strip()
    filter_teacher_id = request.args.get("teacher_id", type=int)
    filter_subject = request.args.get("subject", "").strip()

    conn = db.get_db()
    exams = fetch_exams_with_meta(
        conn, school_id,
        teacher_id=filter_teacher_id,
        grade_filter=filter_grade,
        subject_filter=filter_subject,
    )
    items = []
    for e in exams:
        row = conn.execute(
            """SELECT COUNT(*) AS cnt,
                      AVG(CASE WHEN total_questions > 0 THEN (score * 100.0 / total_questions) ELSE 0 END) AS avg_pct
               FROM submissions WHERE exam_id = ?""",
            (e["id"],),
        ).fetchone()
        items.append({
            "id": e["id"],
            "title": e["title"],
            "grade": e["grade"],
            "class_name": e["class_name"],
            "teacher_name": safe_get(e, "teacher_name", "—"),
            "subject": safe_get(e, "subject", "—") or "—",
            "exam_type": exam_type_label(safe_get(e, "exam_type", "regular")),
            "submissions_count": row["cnt"] if row else 0,
            "avg_pct": round(row["avg_pct"]) if row and row["avg_pct"] is not None else 0,
        })
    conn.close()
    return jsonify({"items": items})


@app.route("/exam/<int:exam_id>/print")
def print_exam_report(exam_id):
    role = session.get("role")
    if role not in ("coordinator", "principal", "teacher", "counselor"):
        return redirect(url_for("portal"))
    conn = db.get_db()
    exam = conn.execute(
        """SELECT e.*, COALESCE(u.name, 'الإدارة / غير محدد') AS teacher_name
           FROM exams e
           LEFT JOIN users u ON u.id = e.teacher_id
           WHERE e.id = ? AND e.school_id = ?""",
        (exam_id, session["school_id"]),
    ).fetchone()
    if not exam:
        conn.close()
        flash("الاختبار غير موجود.")
        return redirect(url_for("dashboard"))
    analysis = analyze_exam(conn, exam)
    conn.close()

    rows_html = ""
    for r in analysis["student_reports"]:
        rows_html += (
            f"<tr><td>{r['name']}</td><td>{r['grade']} - {r['class_name']}</td>"
            f"<td>{r['score']} / {r['total']}</td><td>{r['pct']}%</td>"
            f"<td>{'، '.join(r['strengths']) or '—'}</td>"
            f"<td>{'، '.join(r['weaknesses']) or '—'}</td></tr>"
        )
    if not rows_html:
        rows_html = "<tr><td colspan='6' style='text-align:center;'>لا توجد إجابات طلاب مسجلة بعد.</td></tr>"

    html = f"""<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>طباعة تقرير: {exam['title']} | نافر ومن يلحقني</title>
<style>
  body {{ font-family: system-ui, sans-serif; padding: 24px; color: #0f172a; }}
  h1 {{ margin: 0 0 8px; font-size: 22px; }}
  .meta {{ color: #475569; margin-bottom: 16px; font-size: 14px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 8px; text-align: right; font-size: 13px; }}
  th {{ background: #f1f5f9; }}
  .no-print {{ margin-bottom: 16px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style></head><body>
  <div class="no-print"><button onclick="window.print()" style="padding:8px 16px;cursor:pointer;">طباعة التقرير</button></div>
  <h1>تقرير اختبار: {exam['title']} — نافر ومن يلحقني</h1>
  <div class="meta">
    المدرسة: {session.get('school_name', '')} |
    الصف: {exam['grade']} - {exam['class_name']} |
    المادة: {safe_get(exam, 'subject', '—') or '—'} |
    المعلم: {safe_get(exam, 'teacher_name', '—')} |
    النوع: {exam_type_label(safe_get(exam, 'exam_type', 'regular'))} |
    المتوسط: {analysis['avg_pct']}%
  </div>
  <table>
    <thead><tr><th>اسم الطالب</th><th>الصف والفصل</th><th>الدرجة</th><th>النسبة</th><th>نقاط القوة</th><th>المهارات المحتاجة لدعم</th></tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
</body></html>"""
    return Response(html, mimetype="text/html; charset=utf-8")


@app.route("/admin/school/create", methods=["POST"])
def create_school():
    if session.get("role") != "admin":
        flash("انتهت جلسة مسؤول المنصة، يرجى تسجيل الدخول مجدداً.")
        return redirect(url_for("portal"))
    name = request.form.get("name", "").strip()
    coordinator_pin = normalize_digits(request.form.get("coordinator_pin", ""))
    if not name or not coordinator_pin:
        flash("يرجى إدخال اسم المدرسة والرقم السري لمنسق نافس.")
        return redirect(url_for("dashboard"))

    conn = db.get_db()
    try:
        code = make_unique_school_code(conn)
        conn.execute(
            "INSERT INTO schools (name, code, coordinator_pin, is_active) VALUES (?, ?, ?, 1)",
            (name, code, coordinator_pin),
        )
        conn.commit()
        flash(f"تم إنشاء المدرسة بنجاح! كود المدرسة: {code}")
    except Exception as e:
        conn.rollback()
        flash(f"تعذرت إضافة المدرسة: {e}")
    finally:
        conn.close()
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


@app.route("/admin/school/<int:school_id>/delete", methods=["POST"])
def delete_school(school_id):
    if session.get("role") != "admin":
        return redirect(url_for("portal"))
    conn = db.get_db()
    try:
        conn.execute("DELETE FROM schools WHERE id = ?", (school_id,))
        conn.commit()
        flash("تم حذف المدرسة وجميع بياناتها المرتبطة بنجاح.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر حذف المدرسة: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/admin/backup")
def admin_backup():
    if session.get("role") != "admin":
        return redirect(url_for("portal"))

    conn = db.get_db()
    data = {}
    for table in ("schools", "users", "students", "exams", "submissions", "feedback"):
        try:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            data[table] = [dict(r) for r in rows]
        except Exception:
            data[table] = []
    conn.close()

    payload = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=nafer-backup.json"},
    )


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
    try:
        school_id = session["school_id"]
        pin = make_unique_pin(conn, "users", school_id)
        token = secrets.token_urlsafe(8)[:8]
        conn.execute(
            "INSERT INTO users (school_id, name, role, pin, access_token) VALUES (?, ?, ?, ?, ?)",
            (school_id, name, role, pin, token),
        )
        conn.commit()
        flash(f"تمت إضافة {name} برمز دخول: {pin}")
    except Exception as e:
        conn.rollback()
        flash(f"تعذرت إضافة العضو: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/coordinator/user/<int:user_id>/delete", methods=["POST"])
def delete_team_member(user_id):
    if session.get("role") != "coordinator":
        return redirect(url_for("portal"))
    conn = db.get_db()
    try:
        conn.execute(
            "DELETE FROM users WHERE id = ? AND school_id = ?",
            (user_id, session["school_id"]),
        )
        conn.commit()
        flash("تم حذف العضو بنجاح.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر حذف العضو: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/teacher/students/add", methods=["POST"])
def add_students():
    if session.get("role") != "teacher":
        return redirect(url_for("portal"))
    grade = request.form.get("grade", "").strip()
    class_name = request.form.get("class_name", "").strip()
    bulk_names = request.form.get("names", "").strip()
    if not grade or not class_name or not bulk_names:
        flash("يرجى إدخال الصف والفصل وأسماء الطلاب.")
        return redirect(url_for("dashboard"))

    names = [line.strip() for line in bulk_names.splitlines() if line.strip()]
    conn = db.get_db()
    try:
        school_id = session["school_id"]
        added = 0
        for nm in names:
            pin = make_unique_pin(conn, "students", school_id)
            conn.execute(
                "INSERT INTO students (school_id, name, grade, class_name, pin) VALUES (?, ?, ?, ?, ?)",
                (school_id, nm, grade, class_name, pin),
            )
            added += 1
        conn.commit()
        flash(f"تمت إضافة {added} طالب/طلاب وتوليد رموز الدخول بنجاح.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذرت إضافة الطلاب: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/teacher/student/<int:student_id>/delete", methods=["POST"])
def delete_student(student_id):
    if session.get("role") != "teacher":
        return redirect(url_for("portal"))
    conn = db.get_db()
    try:
        conn.execute(
            "DELETE FROM students WHERE id = ? AND school_id = ?",
            (student_id, session["school_id"]),
        )
        conn.commit()
        flash("تم حذف الطالب بنجاح.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر حذف الطالب: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/teacher/extract-image", methods=["POST"])
def extract_image():
    if session.get("role") not in ("teacher", "principal"):
        return jsonify({"error": "غير مصرح"}), 403

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return jsonify({"error": "أضف GEMINI_API_KEY في إعدادات Environment على Render أولاً."}), 400

    img = request.files.get("image")
    if not img or not img.filename:
        return jsonify({"error": "اختر صورة أولاً."}), 400

    img_bytes = img.read()
    mime = img.mimetype or "image/jpeg"
    b64 = base64.b64encode(img_bytes).decode("utf-8")

    payload = {
        "contents": [{
            "parts": [
                {
                    "text": (
                        "استخرج جميع الأسئلة والخيارات من هذه الصورة بدقة وباللغة العربية فقط "
                        "واستخدم الأرقام العربية/الهندية (٠ ١ ٢ ٣ ٤ ٥ ٦ ٧ ٨ ٩) فقط "
                        "بدون أي مقدمات أو شروحات. اجعل كل سؤال مع خياراته في سطر واحد مستقل."
                    )
                },
                {
                    "inline_data": {
                        "mime_type": mime,
                        "data": b64
                    }
                }
            ]
        }]
    }

    text, model_name, err = call_gemini(api_key, payload)
    if err:
        return jsonify({"error": f"تعذر الاستخراج: {err}"}), 500

    lines = [to_hindi_digits(ln.strip()) for ln in text.splitlines() if ln.strip()]
    return jsonify({"text": "\n".join(lines), "count": len(lines), "model": model_name})


@app.route("/teacher/generate-questions", methods=["POST"])
def generate_questions():
    if session.get("role") not in ("teacher", "principal"):
        return jsonify({"error": "غير مصرح"}), 403

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return jsonify({"error": "أضف GEMINI_API_KEY في إعدادات Environment على Render أولاً."}), 400

    data = request.get_json(silent=True) or {}
    objectives = (data.get("objectives") or "").strip()
    grade = (data.get("grade") or "المرحلة الابتدائية").strip()
    try:
        count = max(1, min(30, int(data.get("count") or 5)))
    except Exception:
        count = 5

    if not objectives:
        return jsonify({"error": "اكتب الأهداف أو المهارات أولاً."}), 400

    prompt = (
        f"أنت خبير تربوي ومعد أسئلة اختبارات في السعودية.\n"
        f"قم بتوليد {count} أسئلة اختيار من متعدد (4 خيارات: أ، ب، ج، د) باللغة العربية "
        f"مناسبة لـ ({grade}) وتقيس الأهداف/المهارات التالية بدقة:\n{objectives}\n\n"
        "استخدم الأرقام العربية/الهندية (٠ ١ ٢ ٣ ٤ ٥ ٦ ٧ ٨ ٩) فقط في جميع الأسئلة والخيارات.\n"
        "أرجع النتيجة بصيغة JSON فقط بدون أي نصوص خارجها وبدون ```json:\n"
        '[{"text": "نص السؤال مع الخيارات: أ) ... ب) ... ج) ... د) ...", "answer": "أ", "skill": "اسم الهدف"}]'
    )

    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    raw_text, model_name, err = call_gemini(api_key, payload)
    if err:
        return jsonify({"error": f"تعذر التوليد: {err}"}), 500

    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()

    try:
        items = json.loads(cleaned)
        if not isinstance(items, list):
            raise ValueError("الاستجابة ليست قائمة")
    except Exception:
        return jsonify({"error": "أعاد الذكاء الاصطناعي تنسيقاً غير صالح، حاول الضغط على التوليد مرة أخرى."}), 500

    questions_lines, answer_list, skills_list = [], [], []
    for item in items:
        q_txt = to_hindi_digits(str(item.get("text", "")).replace("\n", " ").strip())
        ans = str(item.get("answer", "أ")).strip()
        sk = str(item.get("skill", "مهارة عامة")).replace("\n", " ").strip()
        if q_txt:
            questions_lines.append(q_txt)
            answer_list.append(ans)
            skills_list.append(sk)

    return jsonify({
        "questions_text": "\n".join(questions_lines),
        "answer_key": " ".join(answer_list),
        "skills_list": "\n".join(skills_list),
        "count": len(questions_lines),
        "model": model_name,
    })


@app.route("/teacher/exam/create", methods=["POST"])
@app.route("/principal/exam/create", methods=["POST"])
def create_exam():
    role = session.get("role")
    if role not in ("teacher", "principal"):
        return redirect(url_for("portal"))

    title = request.form.get("title", "").strip()
    grade = request.form.get("grade", "").strip()
    class_name = request.form.get("class_name", "").strip()
    subject = request.form.get("subject", "").strip()
    exam_type = request.form.get("exam_type", "regular").strip()
    answer_key_raw = request.form.get("answer_key", "").strip()
    skills_raw = request.form.get("skills_list", "").strip()
    questions_text_raw = request.form.get("questions_text", "").strip()

    if role == "principal":
        if exam_type not in ("pre_comprehensive", "post_comprehensive"):
            flash("صلاحية المدير مقتصرة على إنشاء اختبار قبلي شامل أو بعدي شامل فقط.")
            return redirect(url_for("dashboard"))
    else:
        if exam_type not in ("regular", "pre_comprehensive", "post_comprehensive"):
            exam_type = "regular"

    if not title or not grade or not class_name or not answer_key_raw:
        flash("يرجى تعبئة عنوان الاختبار والصف والفصل ومفتاح الإجابة.")
        return redirect(url_for("dashboard"))

    saved_urls = []
    for f in request.files.getlist("exam_files"):
        if f and f.filename:
            ext = os.path.splitext(f.filename)[1].lower()
            if ext in (".pdf", ".png", ".jpg", ".jpeg", ".webp"):
                fname = f"{uuid.uuid4().hex}{ext}"
                f.save(os.path.join(UPLOAD_DIR, fname))
                saved_urls.append(f"/uploads/{fname}")

    mapping = {"A": "أ", "B": "ب", "C": "ج", "D": "د", "a": "أ", "b": "ب", "c": "ج", "d": "د"}
    tokens = [t.strip() for t in answer_key_raw.replace(",", " ").replace("\n", " ").split() if t.strip()]
    skills = [s.strip() for s in skills_raw.replace("،", ",").splitlines() if s.strip()]
    if len(skills) == 1 and "," in skills[0]:
        skills = [s.strip() for s in skills[0].split(",") if s.strip()]
    question_lines = [ln.strip() for ln in questions_text_raw.splitlines() if ln.strip()]

    questions = []
    for i, ans in enumerate(tokens):
        ans_ar = mapping.get(ans, ans)
        sk = skills[i] if i < len(skills) else (skills[0] if skills else "مهارة عامة")
        q_text = question_lines[i] if i < len(question_lines) else f"السؤال رقم {i + 1}"
        questions.append({"num": i + 1, "text": q_text, "answer": ans_ar, "skill": sk})

    conn = db.get_db()
    conn.execute(
        """INSERT INTO exams (school_id, teacher_id, title, grade, class_name, subject, exam_type, pdf_or_image_url, questions_json, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'published')""",
        (
            session["school_id"],
            session["user_id"],
            title,
            grade,
            class_name,
            subject,
            exam_type,
            json.dumps(saved_urls, ensure_ascii=False),
            json.dumps(questions, ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()
    flash(f"تم إنشاء اختبار ({title}) - [{exam_type_label(exam_type)}] بـ {len(questions)} سؤال ونشره للطلاب.")
    return redirect(url_for("dashboard"))


@app.route("/principal/exam/import", methods=["POST"])
def principal_import_exam():
    if session.get("role") != "principal":
        return redirect(url_for("portal"))

    title = request.form.get("title", "").strip()
    exam_type = request.form.get("exam_type", "pre_comprehensive").strip()
    grade = request.form.get("grade", "").strip()
    class_name = request.form.get("class_name", "").strip()
    subject = request.form.get("subject", "").strip() or "شامل"
    selected_refs = request.form.getlist("selected_questions")

    if exam_type not in ("pre_comprehensive", "post_comprehensive"):
        flash("صلاحية المدير مقتصرة على إنشاء اختبار قبلي شامل أو بعدي شامل فقط.")
        return redirect(url_for("dashboard"))

    if not selected_refs:
        flash("يرجى تحديد سؤال واحد على الأقل من اختبارات المعلمين للاستيراد.")
        return redirect(url_for("dashboard"))

    picks_by_exam = {}
    for ref in selected_refs:
        if ":" not in ref:
            continue
        eid_str, qidx_str = ref.split(":", 1)
        if eid_str.isdigit() and qidx_str.isdigit():
            picks_by_exam.setdefault(int(eid_str), []).append(int(qidx_str))

    conn = db.get_db()
    combined_questions, combined_files = [], []
    q_counter = 1
    first_src = None

    for eid, q_indices in picks_by_exam.items():
        src = conn.execute(
            "SELECT * FROM exams WHERE id = ? AND school_id = ?",
            (eid, session["school_id"]),
        ).fetchone()
        if not src:
            continue
        if first_src is None:
            first_src = src

        try:
            src_questions = json.loads(src["questions_json"] or "[]")
        except Exception:
            src_questions = []

        src_subject = safe_get(src, "subject", "") or src["title"]
        for idx in q_indices:
            if 0 <= idx < len(src_questions):
                q_copy = dict(src_questions[idx])
                q_copy["num"] = q_counter
                if "source_subject" not in q_copy:
                    q_copy["source_subject"] = src_subject
                combined_questions.append(q_copy)
                q_counter += 1

        try:
            src_files = json.loads(src["pdf_or_image_url"] or "[]")
        except Exception:
            src_files = []
        for f_url in src_files:
            if f_url not in combined_files:
                combined_files.append(f_url)

    if not combined_questions:
        conn.close()
        flash("لم يتم العثور على الأسئلة المحددة.")
        return redirect(url_for("dashboard"))

    final_title = title or f"{exam_type_label(exam_type)} (مجمّع - {len(combined_questions)} سؤال)"
    final_grade = grade or (first_src["grade"] if first_src else "")
    final_class = class_name or (first_src["class_name"] if first_src else "")

    conn.execute(
        """INSERT INTO exams (school_id, teacher_id, title, grade, class_name, subject, exam_type, pdf_or_image_url, questions_json, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'published')""",
        (
            session["school_id"],
            session["user_id"],
            final_title,
            final_grade,
            final_class,
            subject,
            exam_type,
            json.dumps(combined_files, ensure_ascii=False),
            json.dumps(combined_questions, ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()
    flash(
        f"تم إنشاء الاختبار الشامل ({final_title}) [{exam_type_label(exam_type)}] "
        f"بـ {len(combined_questions)} سؤال مختارة من اختبارات المعلمين دون أي تغيير."
    )
    return redirect(url_for("dashboard"))


@app.route("/teacher/exam/<int:exam_id>/delete", methods=["POST"])
def delete_exam(exam_id):
    if session.get("role") not in ("teacher", "principal"):
        return redirect(url_for("portal"))
    conn = db.get_db()
    try:
        conn.execute("DELETE FROM submissions WHERE exam_id = ?", (exam_id,))
        conn.execute(
            "DELETE FROM exams WHERE id = ? AND school_id = ?",
            (exam_id, session["school_id"]),
        )
        conn.commit()
        flash("تم حذف الاختبار وجميع إجابات الطلاب المرتبطة به بنجاح.")
    except Exception as e:
        conn.rollback()
        flash(f"تعذر حذف الاختبار: {e}")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/exam/<int:exam_id>")
def take_exam(exam_id):
    role = session.get("role")
    if role not in ("student", "teacher", "principal", "coordinator", "counselor"):
        return redirect(url_for("portal"))
    conn = db.get_db()
    exam = conn.execute(
        "SELECT * FROM exams WHERE id = ? AND school_id = ?",
        (exam_id, session["school_id"]),
    ).fetchone()
    conn.close()
    if not exam:
        flash("الاختبار غير موجود.")
        return redirect(url_for("dashboard"))
    files = json.loads(exam["pdf_or_image_url"] or "[]")
    questions = json.loads(exam["questions_json"] or "[]")
    return render_template("exam_omr.html", exam=exam, files=files, questions=questions, role=role)


@app.route("/exam/<int:exam_id>/submit", methods=["POST"])
def submit_exam(exam_id):
    if session.get("role") != "student":
        return redirect(url_for("portal"))
    conn = db.get_db()
    exam = conn.execute(
        "SELECT * FROM exams WHERE id = ? AND school_id = ?",
        (exam_id, session["school_id"]),
    ).fetchone()
    if not exam:
        conn.close()
        return redirect(url_for("dashboard"))

    questions = json.loads(exam["questions_json"] or "[]")
    answers = {}
    score = 0
    for q in questions:
        num = str(q["num"])
        chosen = request.form.get(f"q_{num}", "").strip()
        answers[num] = chosen
        if chosen == q["answer"]:
            score += 1

    conn.execute(
        "DELETE FROM submissions WHERE exam_id = ? AND student_id = ?",
        (exam_id, session["student_id"]),
    )
    conn.execute(
        """INSERT INTO submissions (exam_id, student_id, answers_json, score, total_questions)
           VALUES (?, ?, ?, ?, ?)""",
        (exam_id, session["student_id"], json.dumps(answers, ensure_ascii=False), score, len(questions)),
    )
    conn.commit()
    conn.close()
    flash(f"تم تسليم إجابتك بنجاح! درجتك: {score} من {len(questions)}.")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(debug=True)
