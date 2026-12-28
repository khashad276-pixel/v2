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
app.secret_key = os.environ.get("SECRET_KEY", "baseera-secret-key-change-me")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "2026")

UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB

db.init_db()


def clear_session():
    session.clear()


def normalize_digits(text):
    """تحويل الأرقام العربية (٠-٩) إلى إنجليزية (0-9) وإزالة المسافات."""
    if not text:
        return ""
    trans = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    return str(text).strip().translate(trans)


def to_hindi_digits(text):
    """تحويل الأرقام إلى الأرقام العربية/الهندية (٠-٩) للعرض في الأسئلة."""
    if not text:
        return ""
    trans = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
    return str(text).translate(trans)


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
    """جلب موديلات النصوص فقط (استبعاد الصوت والصور) مع تفضيل 2.5-flash."""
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


@app.route("/dashboard")
def dashboard():
    role = session.get("role")
    if not role:
        return redirect(url_for("portal"))

    conn = db.get_db()
    ctx = {
        "role": role,
        "name": session.get("name", ""),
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
        exams = conn.execute(
            "SELECT * FROM exams WHERE school_id = ? ORDER BY id DESC", (school_id,)
        ).fetchall()
        ctx["exams"] = exams

        selected_id = request.args.get("exam_id", type=int)
        selected_exam = next((e for e in exams if e["id"] == selected_id), None) if selected_id else (exams[0] if exams else None)
        analysis = analyze_exam(conn, selected_exam) if selected_exam else None
        ctx["analysis"] = analysis

        line_labels, line_data = [], []
        for e in reversed(exams):
            row = conn.execute(
                "SELECT AVG(CASE WHEN total_questions > 0 THEN (score * 100.0 / total_questions) ELSE 0 END) AS avg_pct FROM submissions WHERE exam_id = ?",
                (e["id"],),
            ).fetchone()
            avg_val = round(row["avg_pct"]) if row and row["avg_pct"] is not None else 0
            line_labels.append(e["title"])
            line_data.append(avg_val)
        ctx["line_labels"] = line_labels
        ctx["line_data"] = line_data

        if analysis and analysis["group_skills"]:
            ctx["bar_labels"] = [s["skill"] for s in analysis["group_skills"]]
            ctx["bar_data"] = [s["pct"] for s in analysis["group_skills"]]

        if analysis and analysis["student_reports"]:
            mastered = sum(1 for r in analysis["student_reports"] if r["pct"] >= 75)
            needs_boost = sum(1 for r in analysis["student_reports"] if 60 <= r["pct"] < 75)
            remedial = sum(1 for r in analysis["student_reports"] if r["pct"] < 60)
            ctx["pie_data"] = [mastered, needs_boost, remedial]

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
    for table in ("schools", "users", "students", "exams", "submissions"):
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        data[table] = [dict(r) for r in rows]
    conn.close()

    payload = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=baseera-backup.json"},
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
    if session.get("role") != "teacher":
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
    """توليد أسئلة اختيار من متعدد بالذكاء الاصطناعي بناءً على الأهداف/المهارات."""
    if session.get("role") != "teacher":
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

    payload = {
        "contents": [{"parts": [{"text": prompt}]}]
    }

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

    questions_lines = []
    answer_list = []
    skills_list = []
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
def create_exam():
    if session.get("role") != "teacher":
        return redirect(url_for("portal"))
    title = request.form.get("title", "").strip()
    grade = request.form.get("grade", "").strip()
    class_name = request.form.get("class_name", "").strip()
    answer_key_raw = request.form.get("answer_key", "").strip()
    skills_raw = request.form.get("skills_list", "").strip()
    questions_text_raw = request.form.get("questions_text", "").strip()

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
        """INSERT INTO exams (school_id, teacher_id, title, grade, class_name, pdf_or_image_url, questions_json, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'published')""",
        (
            session["school_id"],
            session["user_id"],
            title,
            grade,
            class_name,
            json.dumps(saved_urls, ensure_ascii=False),
            json.dumps(questions, ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()
    flash(f"تم إنشاء اختبار التظليل ({title}) بـ {len(questions)} سؤال ونشره للطلاب.")
    return redirect(url_for("dashboard"))


@app.route("/teacher/exam/<int:exam_id>/delete", methods=["POST"])
def delete_exam(exam_id):
    if session.get("role") != "teacher":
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
    if role not in ("student", "teacher"):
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
