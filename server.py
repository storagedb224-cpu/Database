import io
import json
import threading
import time
from datetime import datetime, timezone, timedelta
from functools import wraps
import requests
from flask import Flask, request, jsonify, make_response
from waitress import serve

import config
from course_vault_db import course_vault_db, ram_cache
from course_scanner import course_scanner, clean_jwt_token, extract_uid_from_jwt

app = Flask(__name__)
IST = timezone(timedelta(hours=5, minutes=30))


def _is_valid_admin_req():
    key = (request.headers.get("X-Course-Admin-Key") or request.args.get("key") or "").strip()
    return bool(key) and key == config.ADMIN_KEY


def _get_tg_bot_token_and_chats():
    settings = course_vault_db.get_all_settings()
    tg_core = settings.get("telegram_core", {})

    chats = []
    raw_chats = str(tg_core.get("admin_chat_ids") or "").replace("\n", ",")
    for part in raw_chats.split(","):
        p = part.strip()
        if p and p not in chats:
            chats.append(p)
    for aid in (config.ADMIN_IDS or []):
        s = str(aid).strip()
        if s and s not in chats:
            chats.append(s)

    bot_token = ""
    bots = course_vault_db.get_tg_bots(include_inactive=False)
    for b in bots:
        if b.get("token"):
            bot_token = str(b["token"]).strip()
            break
    if not bot_token:
        bot_token = str(config.BOT_TOKEN or "").strip()

    return bot_token, chats


def send_tg_alert(text, target_chat_id=""):
    bot_token, chats = _get_tg_bot_token_and_chats()
    if not bot_token:
        return False
    dest_chats = [str(target_chat_id).strip()] if target_chat_id else chats
    if not dest_chats:
        return False
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    sent_any = False
    for cid in dest_chats:
        try:
            r = requests.post(url, json={"chat_id": cid, "text": text, "parse_mode": "HTML"}, timeout=12)
            if r.ok:
                sent_any = True
        except Exception:
            pass
    return sent_any


def send_json_backup_to_telegram(reason="Scheduled Backup", target_chat_id=""):
    bot_token, chats = _get_tg_bot_token_and_chats()
    dest_chats = [str(target_chat_id).strip()] if target_chat_id else chats
    if not bot_token or not dest_chats:
        return False, "Admin Panel mein kam se kam 1 Active TG Bot aur Admin Chat ID set karein."
    try:
        backup = course_vault_db.export_full_json_backup()
        raw_bytes = json.dumps(backup, ensure_ascii=False, indent=2).encode("utf-8")
        fname = f"RWA_Vault_Backup_{datetime.now(IST).strftime('%Y%m%d_%H%M')}.json"
        caption = (
            f"💾 <b>RWA Course Vault — MongoDB JSON Backup</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 Reason   : {reason}\n"
            f"🎓 Courses  : {len(backup.get('courses', []))}\n"
            f"📚 Subjects : {len(backup.get('subjects', []))}\n"
            f"🎬 Classes  : {len(backup.get('lectures', []))}\n"
            f"🤖 TG Bots  : {len(backup.get('tg_bots', []))}\n"
            f"🕒 Time     : {backup.get('exported_at', '')}"
        )
        url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
        sent = 0
        for cid in dest_chats:
            try:
                files = {"document": (fname, io.BytesIO(raw_bytes), "application/json")}
                data = {"chat_id": cid, "caption": caption, "parse_mode": "HTML"}
                r = requests.post(url, data=data, files=files, timeout=30)
                if r.ok:
                    sent += 1
            except Exception:
                pass
        if sent > 0:
            rr = course_vault_db.get_all_settings().get("retry_and_reports", {})
            rr["last_backup_ts"] = int(time.time())
            rr["uploads_since_backup"] = 0
            course_vault_db.update_settings({"retry_and_reports": rr})
            return True, f"Backup sent to {sent} Admin chat(s)!"
        return False, "Telegram API par backup send fail hua (Bot Token / Chat ID check karein)."
    except Exception as e:
        return False, f"Backup error: {str(e)[:120]}"


def _build_summary_report_html(title="Daily Course Vault Report"):
    s = course_vault_db.get_direct_summary()
    an = course_vault_db.get_channel_analytics()
    yt = s.get("yt_stats", {})
    tg = s.get("tg_stats", {})
    w = s.get("worker", {})
    ns = s.get("nightly_scan", {})
    tots = an.get("totals", {})
    qr = an.get("quota_reset", {})

    return (
        f"📊 <b>{title}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎓 Batches      : <b>{s.get('total_courses', 0)}</b>\n"
        f"🎬 Total Classes: <b>{s.get('total_lectures', 0)}</b>\n\n"
        f"▶️ <b>YouTube ({yt.get('progress_pct', 0)}%)</b> — {tots.get('yt_gb', 0)} GB\n"
        f"   ✅ Done: {yt.get('completed', 0)} | ⏳ Pend: {yt.get('pending', 0)} | ❌ Fail: {yt.get('failed', 0)}\n"
        f"   ⏳ API Quota Renew: <b>{qr.get('reset_ist', '--')}</b> ({qr.get('remaining_text', '--')})\n\n"
        f"✈️ <b>Telegram ({tg.get('progress_pct', 0)}%)</b> — {tots.get('tg_gb', 0)} GB\n"
        f"   ✅ Done: {tg.get('completed', 0)} | ⏳ Pend: {tg.get('pending', 0)} | ❌ Fail: {tg.get('failed', 0)}\n\n"
        f"📄 Drive PDFs   : <b>{s.get('pdf_ready', 0)}</b> | TG PDFs: <b>{s.get('tg_pdf_ready', 0)}</b>\n"
        f"📱 Worker       : <b>{'🟢 ONLINE' if w.get('online') else '⚪ OFFLINE'}</b>\n"
        f"🌙 Nightly Scan : <b>{'🟢 ON' if ns.get('enabled', True) else '🔴 OFF'} ({ns.get('hour_ist', 23)}:00 IST)</b>\n"
        f"🤖 Active Bots  : <b>{s.get('tg_bots_active', 0)}/{s.get('tg_bots_total', 0)}</b>\n"
        f"🕒 Time (IST)   : {s.get('updated_at', '')}"
    )


def send_daily_report_to_telegram(title="Daily Course Vault Report", target_chat_id=""):
    msg = _build_summary_report_html(title=title)
    ok = send_tg_alert(msg, target_chat_id=target_chat_id)
    return ok, ("Daily report sent to Telegram!" if ok else "Telegram alert fail (Bot Token / Admin Chat ID check karein).")


course_scanner.alert_callback = send_tg_alert


def _cors(resp):
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    if origin and (not config.ALLOWED_ORIGINS or origin.lower() in config.ALLOWED_ORIGINS):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    else:
        resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Course-Admin-Key"
    resp.headers["Access-Control-Max-Age"] = "600"
    return resp


@app.before_request
def handle_options():
    if request.method == "OPTIONS":
        return _cors(make_response("", 204))
    return None


@app.after_request
def apply_cors(resp):
    return _cors(resp)


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _is_valid_admin_req():
            return jsonify({"status": "error", "message": "Invalid Course Admin Key"}), 401
        return fn(*args, **kwargs)
    return wrapper


# =========================================================
# HEALTH & PORTAL PUBLIC ENDPOINTS (STREAM ONLY — ZERO TG LEAK)
# =========================================================
@app.route("/", methods=["GET"])
def health():
    ns = course_vault_db.get_all_settings().get("nightly_scan", {})
    return jsonify({
        "status": "online",
        "service": "RWA Course Vault Backend (v1 Server + YT/TG Pro)",
        "rwa_api_base": config.RWA_API_BASE,
        "course_dbs": len(course_vault_db.dbs),
        "scanner_running": course_scanner.get_status().get("running", False),
        "nightly_scan_enabled": bool(ns.get("enabled", True)),
        "termux_worker_online": course_vault_db.get_worker_heartbeat().get("online", False)
    }), 200


@app.route("/api/cv/courses", methods=["GET"])
def api_cv_courses():
    is_admin = _is_valid_admin_req()
    courses = course_vault_db.get_all_courses()
    if not is_admin:
        safe_courses = []
        for c in courses:
            d = dict(c)
            d.pop("tg_channel_id", None)
            d.pop("tg_channel_link", None)
            d.pop("tg_stats", None)
            safe_courses.append(d)
        courses = safe_courses
    return jsonify({"status": "success", "courses": courses})


@app.route("/api/cv/subjects/<course_id>", methods=["GET"])
def api_cv_subjects(course_id):
    is_admin = _is_valid_admin_req()
    subs = course_vault_db.get_course_subjects(course_id)
    if not is_admin:
        safe_subs = []
        for s in subs:
            d = dict(s)
            d.pop("tg_channel_id", None)
            d.pop("tg_topic_id", None)
            d.pop("tg_topic_index_msg_id", None)
            safe_subs.append(d)
        subs = safe_subs
    return jsonify({"status": "success", "subjects": subs})


@app.route("/api/cv/topics/<course_id>/<subject_id>", methods=["GET"])
def api_cv_topics(course_id, subject_id):
    return jsonify({"status": "success", "topics": course_vault_db.get_subject_topics(course_id, subject_id)})


@app.route("/api/cv/lectures/<course_id>/<subject_id>/<topic_id>", methods=["GET"])
def api_cv_lectures(course_id, subject_id, topic_id):
    is_admin = _is_valid_admin_req()
    return jsonify({
        "status": "success",
        "lectures": course_vault_db.get_topic_lectures(course_id, subject_id, topic_id, include_admin_tg=is_admin)
    })


@app.route("/api/cv/lecture/<lecture_id>", methods=["GET"])
def api_cv_single_lecture(lecture_id):
    is_admin = _is_valid_admin_req()
    doc = course_vault_db.get_single_lecture(lecture_id, include_admin_tg=is_admin)
    if not doc:
        return jsonify({"status": "not_found"}), 404
    return jsonify({"status": "success", "lecture": doc})


# =========================================================
# TERMUX WORKER API ENDPOINTS (OPTIONAL SYNC)
# =========================================================
@app.route("/api/worker/config", methods=["GET"])
@require_admin
def api_worker_config():
    return jsonify({
        "status": "success",
        "settings": course_vault_db.get_all_settings(),
        "tg_bots": course_vault_db.get_tg_bots(include_inactive=False)
    }), 200


@app.route("/api/worker/heartbeat", methods=["POST"])
def api_worker_heartbeat():
    data = request.get_json(silent=True) or {}
    course_vault_db.update_worker_heartbeat(data)
    settings = course_vault_db.get_all_settings()
    return jsonify({
        "status": "success",
        "worker_control": settings.get("worker_control", {}),
        "size_guard": settings.get("size_guard", {})
    }), 200


@app.route("/api/worker/next_lecture", methods=["GET"])
def api_worker_next_lecture():
    doc = course_vault_db.claim_next_lecture_one_by_one()
    if not doc:
        return jsonify({"status": "success", "lecture": None}), 200

    pref_qual = doc.get("effective_preferred_quality", "best")
    fresh = course_scanner.fetch_fresh_links_for_lecture(
        doc.get("course_id", ""),
        doc.get("lecture_id", ""),
        preferred_quality=pref_qual
    )
    if doc.get("effective_skip_video") or doc.get("skip_video"):
        doc["source_video_url"] = ""
    else:
        doc["source_video_url"] = fresh.get("source_video_url", "")
    doc["source_pdf1_url"] = fresh.get("source_pdf1_url", "")
    doc["source_pdf2_url"] = fresh.get("source_pdf2_url", "")
    return jsonify({"status": "success", "lecture": doc}), 200


@app.route("/api/worker/report_lecture", methods=["POST"])
def api_worker_report_lecture():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.finish_lecture_item(
        lecture_id=data.get("lecture_id", ""),
        ok=bool(data.get("ok", False)),
        yt_video_id=data.get("yt_video_id", ""),
        yt_channel_key=data.get("yt_channel_key", ""),
        yt_channel_title=data.get("yt_channel_title", ""),
        drive_pdf1_id=data.get("drive_pdf1_id", ""),
        drive_pdf2_id=data.get("drive_pdf2_id", ""),
        drive_thumb_id=data.get("drive_thumb_id", ""),
        error_message=data.get("error_message", ""),
        yt_status=data.get("yt_status", ""),
        tg_status=data.get("tg_status", ""),
        tg_channel_id=data.get("tg_channel_id", ""),
        tg_topic_id=data.get("tg_topic_id", ""),
        tg_video_msg_id=data.get("tg_video_msg_id", ""),
        tg_pdf1_msg_id=data.get("tg_pdf1_msg_id", ""),
        tg_pdf2_msg_id=data.get("tg_pdf2_msg_id", ""),
        tg_master_video_msg_id=data.get("tg_master_video_msg_id", ""),
        tg_master_pdf1_msg_id=data.get("tg_master_pdf1_msg_id", ""),
        tg_master_pdf2_msg_id=data.get("tg_master_pdf2_msg_id", ""),
        video_size_bytes=int(data.get("video_size_bytes") or 0),
        pdf_size_bytes=int(data.get("pdf_size_bytes") or 0),
        yt_error=data.get("yt_error"),
        tg_error=data.get("tg_error"),
        skipped=bool(data.get("skipped", False))
    )
    return jsonify({"status": "success" if ok else "error"}), 200


@app.route("/api/worker/yt_channel_event", methods=["POST"])
def api_worker_yt_channel_event():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.record_yt_channel_event(
        client_key=data.get("client_key", ""),
        channel_id=data.get("channel_id", ""),
        channel_title=data.get("channel_title", ""),
        status=data.get("status", "READY"),
        uploaded_bytes=int(data.get("uploaded_bytes") or 0),
        error_msg=data.get("error_msg", ""),
        hit_upload_limit=bool(data.get("hit_upload_limit", False)),
        hit_api_quota=bool(data.get("hit_api_quota", False))
    )
    return jsonify({"status": "success" if ok else "error"}), 200


@app.route("/api/worker/bot_status", methods=["POST"])
def api_worker_bot_status():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.record_bot_status(
        bot_id=data.get("bot_id", ""),
        flood_until_ts=data.get("flood_until_ts", 0),
        last_error=data.get("last_error", ""),
        inc_upload=bool(data.get("inc_upload", False))
    )
    return jsonify({"status": "success" if ok else "error"}), 200


@app.route("/api/worker/notify", methods=["POST"])
def api_worker_notify():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if text:
        send_tg_alert(text)
    return jsonify({"status": "success"}), 200


# =========================================================
# TELEGRAM REMOTE CONTROL WEBHOOK (/status, /pause, /resume, /scan, /nightly)
# =========================================================
@app.route("/api/tg/webhook", methods=["POST"])
def api_tg_webhook():
    update = request.get_json(silent=True) or {}
    msg = update.get("message") or update.get("edited_message") or {}
    text = str(msg.get("text") or "").strip()
    chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
    from_id = str((msg.get("from") or {}).get("id") or "").strip()

    if not text.startswith("/") or not chat_id:
        return jsonify({"ok": True}), 200

    _, allowed_chats = _get_tg_bot_token_and_chats()
    if chat_id not in allowed_chats and from_id not in allowed_chats:
        return jsonify({"ok": True}), 200

    cmd = text.split()[0].split("@")[0].lower()
    arg = text[len(text.split()[0]):].strip().lower()

    if cmd in ("/start", "/help"):
        help_txt = (
            "🤖 <b>RWA Course Vault Remote Commands</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📊 /status — Live YT/TG &amp; Worker Stats\n"
            "⏸ /pause — Pause Termux Worker\n"
            "▶️ /resume — Resume Termux Worker\n"
            "🔍 /scan — Start Full Course Scan (Both)\n"
            "⏹ /stopscan — Stop Running Scan\n"
            "🌙 /nightly on | off — Toggle Nightly Auto-Scan\n"
            "💾 /backup — Send MongoDB JSON Backup\n"
            "📈 /report — Send Detailed Summary Report"
        )
        send_tg_alert(help_txt, target_chat_id=chat_id)
    elif cmd in ("/status", "/report"):
        send_daily_report_to_telegram(title="Live Course Vault Status", target_chat_id=chat_id)
    elif cmd == "/pause":
        course_vault_db.set_worker_control(state="PAUSED")
        send_tg_alert("⏸ <b>Termux Upload Worker PAUSED!</b>", target_chat_id=chat_id)
    elif cmd == "/resume":
        course_vault_db.set_worker_control(state="RUNNING")
        send_tg_alert("▶️ <b>Termux Upload Worker RESUMED!</b>", target_chat_id=chat_id)
    elif cmd == "/scan":
        target = arg if arg in ("both", "only_yt", "only_tg") else "both"
        ok, m = course_scanner.start_scan(mode="manual", scan_target=target)
        send_tg_alert(f"{'🚀' if ok else '⚠️'} {m}", target_chat_id=chat_id)
    elif cmd == "/stopscan":
        _, m = course_scanner.stop_scan()
        send_tg_alert(f"⏹ {m}", target_chat_id=chat_id)
    elif cmd == "/nightly":
        if arg in ("on", "1", "true", "enable"):
            course_vault_db.set_nightly_scan_control(enabled=True)
            send_tg_alert("🌙 <b>Nightly Auto-Scan ENABLED (ON)!</b>", target_chat_id=chat_id)
        elif arg in ("off", "0", "false", "disable"):
            course_vault_db.set_nightly_scan_control(enabled=False)
            send_tg_alert("🌙 <b>Nightly Auto-Scan DISABLED (OFF)!</b>", target_chat_id=chat_id)
        else:
            ns = course_vault_db.get_all_settings().get("nightly_scan", {})
            st_lbl = "🟢 ON" if ns.get("enabled", True) else "🔴 OFF"
            send_tg_alert(
                f"🌙 Nightly Auto-Scan is currently <b>{st_lbl}</b> ({ns.get('hour_ist', 23)}:00 IST).\nUse <code>/nightly on</code> or <code>/nightly off</code>.",
                target_chat_id=chat_id
            )
    elif cmd == "/backup":
        send_json_backup_to_telegram(reason="Telegram /backup Command", target_chat_id=chat_id)

    return jsonify({"ok": True}), 200


@app.route("/api/admin/tg/set_webhook", methods=["POST"])
@require_admin
def api_admin_tg_set_webhook():
    bot_token, _ = _get_tg_bot_token_and_chats()
    if not bot_token:
        return jsonify({"status": "error", "message": "Pehle kam se kam 1 Active TG Bot add karein."}), 400
    base_url = request.host_url.rstrip("/").replace("http://", "https://")
    webhook_url = f"{base_url}/api/tg/webhook"
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{bot_token}/setWebhook",
            json={"url": webhook_url, "drop_pending_updates": True},
            timeout=15
        )
        j = r.json()
        if j.get("ok"):
            return jsonify({"status": "success", "message": f"✅ TG Remote Commands Active ({webhook_url})!"})
        return jsonify({"status": "error", "message": j.get("description", "Webhook error")}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)[:120]}), 500


# =========================================================
# ADMIN AUTH, SUMMARY, ANALYTICS & SCAN CONTROLS
# =========================================================
@app.route("/api/admin/auth", methods=["POST"])
def api_admin_auth():
    data = request.get_json(silent=True) or {}
    if str(data.get("key") or "").strip() == config.ADMIN_KEY:
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": "Wrong Admin Key!"}), 401


@app.route("/api/admin/summary", methods=["GET"])
@require_admin
def api_admin_summary():
    return jsonify({
        "status": "success",
        "summary": course_vault_db.get_direct_summary(),
        "scan": course_scanner.get_status(),
        "analytics": course_vault_db.get_channel_analytics()
    })


@app.route("/api/admin/analytics", methods=["GET"])
@require_admin
def api_admin_analytics():
    return jsonify({
        "status": "success",
        "analytics": course_vault_db.get_channel_analytics()
    })


@app.route("/api/admin/yt_channel/meta", methods=["POST"])
@require_admin
def api_admin_yt_channel_meta():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.update_yt_channel_meta(
        client_key=data.get("client_key", ""),
        daily_limit_est=data.get("daily_limit_est"),
        daily_quota_cap=data.get("daily_quota_cap"),
        channel_title=data.get("channel_title")
    )
    return jsonify({
        "status": "success" if ok else "error",
        "analytics": course_vault_db.get_channel_analytics()
    })


# =========================================================
# TOKEN VERIFY, PASSWORD/OTP LOGIN, SAVED TOKENS & CLOUD SYNC
# =========================================================
@app.route("/api/admin/token/verify", methods=["POST"])
@require_admin
def api_admin_token_verify():
    data = request.get_json(silent=True) or {}
    raw_token = clean_jwt_token(data.get("token", ""))
    label = str(data.get("label") or "").strip()
    if not raw_token:
        return jsonify({"status": "error", "message": "Token paste karein."}), 400

    res = course_scanner.verify_token_and_fetch_courses(raw_token)
    if not res.get("ok"):
        return jsonify({"status": "error", "message": res.get("message", "Token invalid!")}), 400

    uid = res["user_id"]
    final_label = label or res.get("user_name") or f"User #{uid}"
    course_vault_db.upsert_scanner_token(uid, raw_token, final_label)
    return jsonify({
        "status": "success",
        "user_id": uid,
        "user_name": final_label,
        "token": raw_token,
        "courses": res.get("courses", []),
        "message": res.get("message", "Token Verified!")
    })


@app.route("/api/admin/token/login_password", methods=["POST"])
@require_admin
def api_admin_token_login_password():
    data = request.get_json(silent=True) or {}
    res = course_scanner.login_with_password(
        identifier=data.get("identifier", ""),
        password=data.get("password", ""),
        label=data.get("label", "")
    )
    if not res.get("ok"):
        return jsonify({"status": "error", "message": res.get("message", "Login failed")}), 400
    return jsonify({"status": "success", **res})


@app.route("/api/admin/token/otp_send", methods=["POST"])
@require_admin
def api_admin_token_otp_send():
    data = request.get_json(silent=True) or {}
    res = course_scanner.send_login_otp(data.get("phone", ""))
    if not res.get("ok"):
        return jsonify({"status": "error", "message": res.get("message", "OTP send failed")}), 400
    return jsonify({"status": "success", **res})


@app.route("/api/admin/token/otp_verify", methods=["POST"])
@require_admin
def api_admin_token_otp_verify():
    data = request.get_json(silent=True) or {}
    res = course_scanner.verify_login_otp(
        otp_request_id=data.get("otp_request_id", ""),
        code=data.get("code", ""),
        label=data.get("label", "")
    )
    if not res.get("ok"):
        return jsonify({"status": "error", "message": res.get("message", "OTP verify failed")}), 400
    return jsonify({"status": "success", **res})


@app.route("/api/admin/token/load_courses", methods=["POST"])
@require_admin
def api_admin_token_load_courses():
    data = request.get_json(silent=True) or {}
    uid = str(data.get("user_id") or "").strip()
    if not uid:
        return jsonify({"status": "error", "message": "User ID missing"}), 400
    res = course_scanner.load_courses_for_saved_token(uid)
    if not res.get("ok"):
        return jsonify({"status": "error", "message": res.get("message", "Courses load failed")}), 400
    return jsonify({"status": "success", **res})


@app.route("/api/admin/tokens/sync_cloud", methods=["POST"])
@require_admin
def api_admin_tokens_sync_cloud():
    res = course_scanner.sync_tokens_from_cloud_db()
    return jsonify({
        "status": "success" if res.get("ok") else "error",
        "tokens": course_scanner.get_tokens_with_status(),
        **res
    })


@app.route("/api/admin/tokens/clean_expired", methods=["POST"])
@require_admin
def api_admin_tokens_clean_expired():
    all_toks = course_scanner.get_tokens_with_status()
    exp_uids = [t["user_id"] for t in all_toks if t.get("source") == "db" and (t.get("expired") or not t.get("is_v1"))]
    removed = course_vault_db.delete_tokens_by_uids(exp_uids)
    return jsonify({
        "status": "success",
        "removed_count": removed,
        "tokens": course_scanner.get_tokens_with_status()
    })


@app.route("/api/admin/tokens", methods=["GET", "POST", "DELETE"])
@require_admin
def api_admin_tokens():
    if request.method == "GET":
        return jsonify({"status": "success", "tokens": course_scanner.get_tokens_with_status()})
    data = request.get_json(silent=True) or {}
    if request.method == "POST":
        raw_tok = clean_jwt_token(data.get("token", ""))
        uid = str(data.get("user_id") or "").strip() or extract_uid_from_jwt(raw_tok)
        ok = course_vault_db.upsert_scanner_token(uid, raw_tok, data.get("label", "Scanner"))
        return jsonify({"status": "success" if ok else "error", "user_id": uid, "tokens": course_scanner.get_tokens_with_status()})
    ok = course_vault_db.delete_scanner_token(data.get("user_id", ""))
    return jsonify({"status": "success" if ok else "error", "tokens": course_scanner.get_tokens_with_status()})


# =========================================================
# COURSE, SUBJECT, TOPIC & QUEUE CONTROLS
# =========================================================
@app.route("/api/admin/course/delete", methods=["POST", "DELETE"])
@require_admin
def api_admin_course_delete():
    data = request.get_json(silent=True) or {}
    cid = str(data.get("course_id") or request.args.get("course_id") or "").strip()
    ok = course_vault_db.delete_course(cid)
    return jsonify({"status": "success" if ok else "error", "deleted_course_id": cid})


@app.route("/api/admin/recheck", methods=["POST"])
@require_admin
def api_admin_recheck():
    data = request.get_json(silent=True) or {}
    cnt = course_vault_db.recheck_scope(
        course_id=data.get("course_id", ""),
        subject_id=data.get("subject_id", ""),
        topic_id=data.get("topic_id", ""),
        lecture_id=data.get("lecture_id", ""),
        force_all=bool(data.get("force_all", False)),
        target=str(data.get("target") or "both")
    )
    return jsonify({"status": "success", "requeued_count": cnt})


@app.route("/api/admin/queue/list", methods=["GET"])
@require_admin
def api_admin_queue_list():
    lim = int(request.args.get("limit") or 40)
    return jsonify({"status": "success", "items": course_vault_db.get_queue_items(limit=max(5, min(100, lim)))})


@app.route("/api/admin/queue/prioritize", methods=["POST"])
@require_admin
def api_admin_queue_prioritize():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.prioritize_lecture(data.get("lecture_id", ""))
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/queue/skip_item", methods=["POST"])
@require_admin
def api_admin_queue_skip_item():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.remove_queue_lecture(data.get("lecture_id", ""))
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/queue/clear", methods=["POST"])
@require_admin
def api_admin_queue_clear():
    data = request.get_json(silent=True) or {}
    cid = str(data.get("course_id") or "").strip()
    deleted = course_vault_db.clear_pending_queue(cid)
    return jsonify({"status": "success", "deleted_count": deleted})


@app.route("/api/admin/scan/start", methods=["POST"])
@require_admin
def api_admin_scan_start():
    data = request.get_json(silent=True) or {}
    course_id = str(data.get("course_id") or "").strip()
    scan_target = str(data.get("scan_target") or "both").strip()
    raw_token = clean_jwt_token(data.get("token", ""))
    user_id = str(data.get("user_id") or "").strip()

    override = None
    if raw_token:
        override = {"token": raw_token, "user_id": user_id or extract_uid_from_jwt(raw_token)}
    elif user_id:
        saved = course_vault_db.get_scanner_token_by_uid(user_id)
        if saved and saved.get("token"):
            override = {"token": saved["token"], "user_id": user_id}

    ok, msg = course_scanner.start_scan(
        mode="manual",
        target_course_id=course_id,
        override_token=override,
        scan_target=scan_target
    )
    return jsonify({"status": "success" if ok else "error", "message": msg, "scan": course_scanner.get_status()})


@app.route("/api/admin/scan/stop", methods=["POST"])
@require_admin
def api_admin_scan_stop():
    ok, msg = course_scanner.stop_scan()
    return jsonify({"status": "success" if ok else "error", "message": msg, "scan": course_scanner.get_status()})


@app.route("/api/admin/scan/status", methods=["GET"])
@require_admin
def api_admin_scan_status():
    return jsonify({
        "status": "success",
        "scan": course_scanner.get_status(),
        "summary": course_vault_db.get_direct_summary()
    })


@app.route("/api/admin/nightly/control", methods=["POST"])
@require_admin
def api_admin_nightly_control():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.set_nightly_scan_control(
        enabled=data.get("enabled"),
        hour_ist=data.get("hour_ist"),
        scan_target=data.get("scan_target"),
        notify_token_expiry=data.get("notify_token_expiry")
    )
    return jsonify({
        "status": "success" if ok else "error",
        "nightly_scan": course_vault_db.get_all_settings().get("nightly_scan", {})
    })


@app.route("/api/admin/course/mode", methods=["POST"])
@require_admin
def api_admin_course_mode():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.set_course_playback_mode(data.get("course_id", ""), data.get("mode", "vault_first"))
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/lecture/override", methods=["POST"])
@require_admin
def api_admin_lecture_override():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.manual_override_lecture(
        lecture_id=data.get("lecture_id", ""),
        yt_video_id=data.get("yt_video_id", ""),
        drive_pdf1_id=data.get("drive_pdf1_id", ""),
        drive_pdf2_id=data.get("drive_pdf2_id", ""),
        drive_thumb_id=data.get("drive_thumb_id", ""),
        tg_video_msg_id=data.get("tg_video_msg_id", ""),
        tg_pdf1_msg_id=data.get("tg_pdf1_msg_id", ""),
        tg_pdf2_msg_id=data.get("tg_pdf2_msg_id", "")
    )
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/queue/retry_failed", methods=["POST"])
@require_admin
def api_admin_retry_failed():
    data = request.get_json(silent=True) or {}
    cnt = course_vault_db.reset_failed_lectures_to_pending(
        lecture_id=data.get("lecture_id", ""),
        target=str(data.get("target") or "both")
    )
    return jsonify({"status": "success", "reset_count": cnt})


@app.route("/api/admin/cache/flush", methods=["POST"])
@require_admin
def api_admin_flush():
    cleared = ram_cache.clear_all()
    return jsonify({"status": "success", "cleared": cleared})


# =========================================================
# A-TO-Z ADMIN PANEL CONTROLS
# =========================================================
@app.route("/api/admin/settings", methods=["GET", "POST"])
@require_admin
def api_admin_settings():
    if request.method == "GET":
        return jsonify({"status": "success", "settings": course_vault_db.get_all_settings()})
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.update_settings(data)
    return jsonify({
        "status": "success" if ok else "error",
        "settings": course_vault_db.get_all_settings()
    })


@app.route("/api/admin/settings/reset", methods=["POST"])
@require_admin
def api_admin_settings_reset():
    data = request.get_json(silent=True) or {}
    sec = str(data.get("section") or "").strip()
    ok = course_vault_db.reset_settings_section(sec)
    return jsonify({
        "status": "success" if ok else "error",
        "settings": course_vault_db.get_all_settings()
    })


@app.route("/api/admin/worker/control", methods=["POST"])
@require_admin
def api_admin_worker_control():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.set_worker_control(
        state=data.get("state"),
        yt_worker_enabled=data.get("yt_worker_enabled"),
        tg_worker_enabled=data.get("tg_worker_enabled"),
        skip_lecture_id=data.get("skip_lecture_id"),
        download_threads=data.get("download_threads")
    )
    return jsonify({
        "status": "success" if ok else "error",
        "worker_control": course_vault_db.get_all_settings().get("worker_control", {})
    })


@app.route("/api/admin/tg_bots", methods=["GET", "POST", "DELETE"])
@require_admin
def api_admin_tg_bots():
    if request.method == "GET":
        return jsonify({"status": "success", "bots": course_vault_db.get_tg_bots(include_inactive=True)})
    data = request.get_json(silent=True) or {}
    if request.method == "POST":
        bid = course_vault_db.upsert_tg_bot(
            bot_id=data.get("bot_id", ""),
            label=data.get("label", "TG Bot"),
            token=data.get("token", ""),
            active=bool(data.get("active", True)),
            order=int(data.get("order") or 0)
        )
        return jsonify({"status": "success" if bid else "error", "bot_id": bid, "bots": course_vault_db.get_tg_bots(True)})
    ok = course_vault_db.delete_tg_bot(data.get("bot_id", ""))
    return jsonify({"status": "success" if ok else "error", "bots": course_vault_db.get_tg_bots(True)})


@app.route("/api/admin/tg_bots/toggle", methods=["POST"])
@require_admin
def api_admin_tg_bots_toggle():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.toggle_tg_bot(data.get("bot_id", ""), bool(data.get("active", True)))
    return jsonify({"status": "success" if ok else "error", "bots": course_vault_db.get_tg_bots(True)})


@app.route("/api/admin/course/settings", methods=["POST"])
@require_admin
def api_admin_course_settings():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.update_course_settings(
        course_id=data.get("course_id", ""),
        tg_channel_id=data.get("tg_channel_id"),
        tg_channel_link=data.get("tg_channel_link"),
        upload_mode=data.get("upload_mode"),
        priority=data.get("priority"),
        playback_mode=data.get("playback_mode"),
        preferred_quality=data.get("preferred_quality"),
        min_date=data.get("min_date")
    )
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/subject/settings", methods=["POST"])
@require_admin
def api_admin_subject_settings():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.update_subject_settings(
        course_id=data.get("course_id", ""),
        subject_id=data.get("subject_id", ""),
        tg_channel_id=data.get("tg_channel_id"),
        tg_topic_id=data.get("tg_topic_id"),
        tg_topic_index_msg_id=data.get("tg_topic_index_msg_id"),
        skip_video=data.get("skip_video")
    )
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/topic/settings", methods=["POST"])
@require_admin
def api_admin_topic_settings():
    data = request.get_json(silent=True) or {}
    ok = course_vault_db.update_topic_settings(
        course_id=data.get("course_id", ""),
        subject_id=data.get("subject_id", ""),
        topic_id=data.get("topic_id", ""),
        skip_video=data.get("skip_video")
    )
    return jsonify({"status": "success" if ok else "error"})


@app.route("/api/admin/restore_jobs", methods=["GET"])
@require_admin
def api_admin_restore_jobs():
    return jsonify({"status": "success", "jobs": course_vault_db.get_restore_jobs()})


@app.route("/api/admin/restore_jobs/create", methods=["POST"])
@require_admin
def api_admin_restore_jobs_create():
    data = request.get_json(silent=True) or {}
    job = course_vault_db.create_restore_job(
        course_id=data.get("course_id", ""),
        target_channel_id=data.get("target_channel_id", ""),
        subject_id=data.get("subject_id", ""),
        target_topic_id=data.get("target_topic_id", "")
    )
    if not job:
        return jsonify({"status": "error", "message": "Course ID aur Target Channel ID dalein."}), 400
    return jsonify({"status": "success", "job": job})


@app.route("/api/admin/backup/export", methods=["GET"])
@require_admin
def api_admin_backup_export():
    backup = course_vault_db.export_full_json_backup()
    resp = make_response(json.dumps(backup, ensure_ascii=False, indent=2))
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="RWA_Vault_Backup_{datetime.now(IST).strftime("%Y%m%d_%H%M")}.json"'
    return resp


@app.route("/api/admin/backup/import", methods=["POST"])
@require_admin
def api_admin_backup_import():
    data = request.get_json(silent=True) or {}
    res = course_vault_db.import_full_json_backup(data)
    return jsonify({"status": "success" if res.get("ok") else "error", **res})


@app.route("/api/admin/backup/send_tg", methods=["POST"])
@require_admin
def api_admin_backup_send_tg():
    ok, msg = send_json_backup_to_telegram(reason="Manual Admin Trigger")
    return jsonify({"status": "success" if ok else "error", "message": msg})


@app.route("/api/admin/report/send_now", methods=["POST"])
@require_admin
def api_admin_report_send_now():
    ok, msg = send_daily_report_to_telegram(title="Manual Course Vault Summary Report")
    return jsonify({"status": "success" if ok else "error", "message": msg})


# =========================================================
# BACKGROUND SCHEDULERS (DYNAMIC NIGHTLY SCAN + REPORT + JSON BACKUP)
# =========================================================
def start_background_schedulers():
    def _loop():
        while True:
            try:
                now = datetime.now(IST)
                today = now.strftime("%Y-%m-%d")
                settings = course_vault_db.get_all_settings()

                # 1. Dynamic Nightly Auto-Scan (Toggleable ON/OFF + Hour + Target)
                ns = settings.get("nightly_scan", {})
                if ns.get("enabled", True):
                    target_hr = int(ns.get("hour_ist", config.NIGHTLY_SCAN_HOUR_IST))
                    if now.hour == target_hr and ns.get("last_run_date") != today:
                        scan_tgt = ns.get("scan_target") if ns.get("scan_target") in ("both", "only_yt", "only_tg") else "both"
                        ok, msg = course_scanner.start_scan(mode="nightly", scan_target=scan_tgt)
                        ns["last_run_date"] = today
                        course_vault_db.update_settings({"nightly_scan": ns})
                        print(f"🕚 [Nightly Course Scanner] {today} ({target_hr}h IST, {scan_tgt}): ok={ok} | {msg}")

                # 2. Daily Telegram Summary Report
                rr = settings.get("retry_and_reports", {})
                if rr.get("daily_report_enabled", True):
                    rep_hr = int(rr.get("daily_report_hour_ist", 22))
                    if now.hour == rep_hr and rr.get("last_daily_report_date") != today:
                        ok, _ = send_daily_report_to_telegram()
                        if ok:
                            rr["last_daily_report_date"] = today
                            course_vault_db.update_settings({"retry_and_reports": rr})

                # 3. Auto JSON Backup to Telegram
                if rr.get("auto_json_backup_enabled", True):
                    every_n = max(1, int(rr.get("backup_every_uploads", 50)))
                    interval_sec = max(1, int(rr.get("backup_interval_hours", 24))) * 3600
                    uploads_since = int(rr.get("uploads_since_backup", 0))
                    last_bk = int(rr.get("last_backup_ts", 0))
                    now_ts = int(time.time())

                    if uploads_since >= every_n:
                        send_json_backup_to_telegram(reason=f"Auto Backup ({uploads_since} new uploads)")
                    elif last_bk > 0 and (now_ts - last_bk) >= interval_sec:
                        send_json_backup_to_telegram(reason=f"Auto Backup ({rr.get('backup_interval_hours', 24)}h schedule)")
            except Exception as e:
                print(f"⚠️ Background scheduler error: {e}")
            time.sleep(55)

    threading.Thread(target=_loop, daemon=True).start()


if __name__ == "__main__":
    start_background_schedulers()
    print(f"🚀 RWA Course Vault Backend (v1 Server + YT/TG Pro) running on port {config.PORT} (DBs={len(course_vault_db.dbs)})")
    serve(app, host="0.0.0.0", port=config.PORT, threads=config.WAITRESS_THREADS, connection_limit=500, channel_timeout=60)
