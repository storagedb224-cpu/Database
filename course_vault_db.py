import copy
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from pymongo import MongoClient, DESCENDING
import config

try:
    from zoneinfo import ZoneInfo
    PT_TZ = ZoneInfo("America/Los_Angeles")
except Exception:
    PT_TZ = timezone(timedelta(hours=-8))

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_str():
    return datetime.now(IST).strftime("%d-%m-%Y %I:%M:%S %p")


def ts_to_ist_str(ts):
    if not ts or int(ts) <= 0:
        return "--"
    return datetime.fromtimestamp(int(ts), IST).strftime("%d-%m-%Y %I:%M:%S %p IST")


def current_pt_date_str():
    return datetime.now(PT_TZ).strftime("%Y-%m-%d")


def get_next_yt_api_quota_reset():
    """YouTube Data API v3 daily quota resets at 00:00 Pacific Time (PT)."""
    now_pt = datetime.now(PT_TZ)
    next_midnight_pt = (now_pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    next_ist = next_midnight_pt.astimezone(IST)
    rem_sec = max(0, int((next_midnight_pt - now_pt).total_seconds()))
    hrs = rem_sec // 3600
    mins = (rem_sec % 3600) // 60
    return {
        "pt_date": now_pt.strftime("%Y-%m-%d"),
        "reset_ts": int(next_midnight_pt.timestamp()),
        "reset_ist": next_ist.strftime("%d-%m-%Y %I:%M %p IST"),
        "remaining_sec": rem_sec,
        "remaining_text": f"{hrs}h {mins}m"
    }


def _clean_doc(doc):
    if not doc:
        return doc
    d = dict(doc)
    if "_id" in d:
        d["_id"] = str(d["_id"])
    return d


def drive_image_url(file_id):
    fid = str(file_id or "").strip()
    if not fid:
        return ""
    return f"https://drive.google.com/thumbnail?id={fid}&sz=w1000"


def build_tg_msg_link(channel_id, msg_id, channel_link=""):
    mid = str(msg_id or "").strip()
    if not mid:
        return ""
    cl = str(channel_link or "").strip().rstrip("/")
    if cl.startswith("https://t.me/") and "/+" not in cl and "joinchat" not in cl:
        return f"{cl}/{mid}"
    cid = str(channel_id or "").strip()
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{mid}"
    return cl


DEFAULT_SETTINGS = {
    "telegram_core": {
        "enabled": True,
        "api_id": "",
        "api_hash": "",
        "master_backup_channel_id": "",
        "admin_chat_ids": "",
        "global_upload_mode": "both",
        "auto_forward_master": True,
        "topic_pinned_index": True,
        "sequential_indexing": True
    },
    "nightly_scan": {
        "enabled": True,
        "hour_ist": config.NIGHTLY_SCAN_HOUR_IST,
        "scan_target": "both",
        "token_expiry_alert": True,
        "last_run_date": ""
    },
    "captions": {
        "branding_tag": "RWB",
        "channel_link": "",
        "video_template": (
            "🎬 {course_name}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔢 Index   : #{seq_code}\n"
            "📚 Subject : {subject_name}\n"
            "📂 Topic   : {topic_name}\n"
            "📝 Class   : {title}\n"
            "🆔 Class ID: #{lecture_id}\n"
            "📅 Date    : {date_and_time}\n"
            "🏷️ Backup  : {branding_tag}"
        ),
        "pdf_template": (
            "📄 [PDF {pdf_num}] #{seq_code} {title}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🎓 Batch   : {course_name}\n"
            "📚 Subject : {subject_name}\n"
            "📂 Topic   : {topic_name}\n"
            "🆔 Class ID: #{lecture_id}\n"
            "🏷️ Backup  : {branding_tag}"
        )
    },
    "inline_buttons": {
        "enabled": False,
        "buttons": [
            {"text": "🌐 Open Portal", "url": ""},
            {"text": "📢 Join Main Channel", "url": ""}
        ]
    },
    "size_guard": {
        "enabled": True,
        "max_mb": 1950,
        "mode": "split"
    },
    "worker_control": {
        "state": "RUNNING",
        "yt_worker_enabled": True,
        "tg_worker_enabled": True,
        "skip_lecture_id": "",
        "download_threads": 12,
        "storage_guard_enabled": True,
        "min_free_gb": 2.0,
        "battery_guard_enabled": True,
        "min_battery_pct": 15
    },
    "retry_and_reports": {
        "auto_retry_enabled": True,
        "max_retries": 3,
        "retry_cooldown_mins": 10,
        "daily_report_enabled": True,
        "daily_report_hour_ist": 22,
        "last_daily_report_date": "",
        "auto_json_backup_enabled": True,
        "backup_every_uploads": 50,
        "backup_interval_hours": 24,
        "last_backup_ts": 0,
        "uploads_since_backup": 0
    }
}


def _deep_merge_defaults(stored):
    res = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(stored, dict):
        return res
    for sec in DEFAULT_SETTINGS:
        val = stored.get(sec)
        if isinstance(val, dict):
            for k, v in val.items():
                if k in res[sec]:
                    res[sec][k] = v
    return res


class RamTTLCache:
    def __init__(self, max_items=1000):
        self._store = {}
        self._lock = threading.RLock()
        self._max_items = max_items
        self.hits = 0
        self.misses = 0

    def get(self, key):
        now = time.time()
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                self.misses += 1
                return None
            exp, val = entry
            if now > exp:
                self._store.pop(key, None)
                self.misses += 1
                return None
            self.hits += 1
            return val

    def set(self, key, val, ttl_sec=60):
        now = time.time()
        with self._lock:
            if len(self._store) >= self._max_items:
                for k in [k for k, (e, _) in self._store.items() if now > e]:
                    self._store.pop(k, None)
                if len(self._store) >= self._max_items:
                    oldest = min(self._store.items(), key=lambda x: x[1][0])[0]
                    self._store.pop(oldest, None)
            self._store[key] = (now + ttl_sec, val)

    def invalidate_prefix(self, prefix):
        with self._lock:
            for k in list(self._store.keys()):
                if str(k).startswith(prefix):
                    self._store.pop(k, None)

    def clear_all(self):
        with self._lock:
            n = len(self._store)
            self._store.clear()
            return n

    def stats(self):
        with self._lock:
            return {"keys": len(self._store), "hits": self.hits, "misses": self.misses}


ram_cache = RamTTLCache()


class CourseVaultDB:
    def __init__(self):
        self.dbs = []
        self.connection_errors = []
        self._connect_all()

    def _connect_all(self):
        self.connection_errors = []
        for idx, uri in enumerate(config.COURSE_MONGO_URIS, start=1):
            try:
                client = MongoClient(
                    uri,
                    maxPoolSize=50,
                    minPoolSize=2,
                    serverSelectionTimeoutMS=10000,
                    connectTimeoutMS=10000,
                    socketTimeoutMS=15000,
                    retryWrites=True,
                    tls=True,
                    tlsAllowInvalidCertificates=True
                )
                client.admin.command("ping")
                db = client[config.COURSE_DB_NAME]
                self._ensure_indexes(db)
                self.dbs.append({
                    "index": idx,
                    "label": f"COURSE-DB-{idx}",
                    "client": client,
                    "db": db
                })
                print(f"✅ Connected to Course Vault MongoDB COURSE-DB-{idx}")
            except Exception as e:
                err = f"COURSE-DB-{idx}: {e}"
                self.connection_errors.append(err)
                print(f"❌ Failed connecting {err}")

    def _ensure_indexes(self, db):
        try:
            db.courses.create_index("course_id", unique=True)
            db.subjects.create_index([("course_id", 1), ("subject_id", 1)], unique=True)
            db.topics.create_index([("course_id", 1), ("subject_id", 1), ("topic_id", 1)], unique=True)
            db.lectures.create_index("lecture_id", unique=True)
            db.lectures.create_index([("course_id", 1), ("subject_id", 1), ("topic_id", 1)])
            db.lectures.create_index("status")
            db.lectures.create_index("yt_status")
            db.lectures.create_index("tg_status")
            db.lectures.create_index("priority_boost")
            db.scanner_tokens.create_index("user_id", unique=True)
            db.tg_bots.create_index("bot_id", unique=True)
            db.yt_channels.create_index("client_key", unique=True)
            db.restore_jobs.create_index("job_id", unique=True)
        except Exception:
            pass

    def get_primary_db(self):
        return self.dbs[0] if self.dbs else None

    def get_db_size_mb(self, entry):
        try:
            st = entry["db"].command("dbStats")
            return round((st.get("dataSize", 0) + st.get("indexSize", 0)) / (1024 * 1024), 2)
        except Exception:
            return 0.0

    def pick_best_shard(self):
        for entry in self.dbs:
            if self.get_db_size_mb(entry) < config.MAX_COURSE_DB_SIZE_MB:
                return entry
        return None

    def has_available_storage(self):
        return self.pick_best_shard() is not None

    def _find_lecture_shard(self, lecture_id):
        lid = str(lecture_id).strip()
        for entry in self.dbs:
            try:
                if entry["db"].lectures.find_one({"lecture_id": lid}, {"_id": 1}):
                    return entry
            except Exception:
                continue
        return None

    # =========================================================
    # MASTER SETTINGS (A-TO-Z ADMIN PANEL CONTROL)
    # =========================================================
    def get_all_settings(self):
        cached = ram_cache.get("cv_settings:master")
        if cached is not None:
            return copy.deepcopy(cached)
        primary = self.get_primary_db()
        stored = None
        if primary:
            try:
                stored = primary["db"].vault_settings.find_one({"_id": "master_config"})
            except Exception:
                pass
        merged = _deep_merge_defaults(stored)
        ram_cache.set("cv_settings:master", merged, ttl_sec=12)
        return copy.deepcopy(merged)

    def update_settings(self, patch):
        primary = self.get_primary_db()
        if not primary or not isinstance(patch, dict):
            return False
        current = self.get_all_settings()
        for sec, val in patch.items():
            if sec in DEFAULT_SETTINGS and isinstance(val, dict):
                for k, v in val.items():
                    if k in current[sec]:
                        current[sec][k] = v
        current["updated_at"] = now_ist_str()
        primary["db"].vault_settings.update_one(
            {"_id": "master_config"},
            {"$set": current},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_settings")
        ram_cache.invalidate_prefix("cv_summary")
        return True

    def reset_settings_section(self, section_name):
        primary = self.get_primary_db()
        if not primary or section_name not in DEFAULT_SETTINGS:
            return False
        default_sec = copy.deepcopy(DEFAULT_SETTINGS[section_name])
        primary["db"].vault_settings.update_one(
            {"_id": "master_config"},
            {"$set": {section_name: default_sec, "updated_at": now_ist_str()}},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_settings")
        ram_cache.invalidate_prefix("cv_summary")
        return True

    def set_worker_control(
        self, state=None, yt_worker_enabled=None, tg_worker_enabled=None,
        skip_lecture_id=None, download_threads=None
    ):
        wc = self.get_all_settings().get("worker_control", {})
        if state in ("RUNNING", "PAUSED"):
            wc["state"] = state
        if yt_worker_enabled is not None:
            wc["yt_worker_enabled"] = bool(yt_worker_enabled)
        if tg_worker_enabled is not None:
            wc["tg_worker_enabled"] = bool(tg_worker_enabled)
        if skip_lecture_id is not None:
            wc["skip_lecture_id"] = str(skip_lecture_id).strip()
        if download_threads is not None:
            try:
                wc["download_threads"] = max(1, min(24, int(download_threads)))
            except Exception:
                pass
        return self.update_settings({"worker_control": wc})

    # =========================================================
    # YOUTUBE QUOTA, DAILY LIMIT & PER-CHANNEL ANALYTICS
    # =========================================================
    def update_yt_channel_meta(self, client_key, daily_limit_est=None, daily_quota_cap=None, channel_title=None):
        primary = self.get_primary_db()
        ck = str(client_key or "").strip()
        if not primary or not ck:
            return False
        upd = {"updated_at": now_ist_str()}
        if daily_limit_est is not None:
            upd["daily_limit_est"] = max(1, int(daily_limit_est))
        if daily_quota_cap is not None:
            upd["daily_quota_cap"] = max(1600, int(daily_quota_cap))
        if channel_title is not None and str(channel_title).strip():
            upd["channel_title"] = str(channel_title).strip()
        primary["db"].yt_channels.update_one(
            {"client_key": ck},
            {"$set": upd},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_analytics")
        return True

    def record_yt_channel_event(
        self, client_key, channel_id="", channel_title="", status="READY",
        uploaded_bytes=0, error_msg="", hit_upload_limit=False, hit_api_quota=False
    ):
        primary = self.get_primary_db()
        ck = str(client_key or "").strip()
        if not primary or not ck:
            return False

        today_pt = current_pt_date_str()
        now_ts = int(time.time())
        doc = primary["db"].yt_channels.find_one({"client_key": ck}) or {}

        today_uploads = int(doc.get("today_uploads", 0)) if doc.get("today_date_pt") == today_pt else 0
        today_units = int(doc.get("today_quota_units", 0)) if doc.get("today_date_pt") == today_pt else 0
        today_bytes = int(doc.get("today_bytes", 0)) if doc.get("today_date_pt") == today_pt else 0

        if uploaded_bytes and uploaded_bytes > 0:
            today_uploads += 1
            today_units += 1600
            today_bytes += int(uploaded_bytes)

        set_fields = {
            "client_key": ck,
            "today_date_pt": today_pt,
            "today_uploads": today_uploads,
            "today_quota_units": today_units,
            "today_bytes": today_bytes,
            "status": status,
            "last_error": str(error_msg or "")[:180],
            "updated_at": now_ist_str(),
            "last_event_ts": now_ts
        }
        if channel_id:
            set_fields["channel_id"] = str(channel_id).strip()
        if channel_title:
            set_fields["channel_title"] = str(channel_title).strip()

        if hit_upload_limit:
            set_fields["status"] = "UPLOAD_LIMIT_FULL"
            set_fields["limit_hit_ts"] = now_ts
            set_fields["limit_resets_at_ts"] = now_ts + 86400
        elif hit_api_quota:
            set_fields["status"] = "API_QUOTA_FULL"
            set_fields["quota_hit_ts"] = now_ts
            set_fields["limit_resets_at_ts"] = get_next_yt_api_quota_reset()["reset_ts"]
        elif status == "READY":
            set_fields["last_error"] = ""

        on_insert = {
            "daily_limit_est": 15,
            "daily_quota_cap": 10000,
            "created_at": now_ist_str()
        }
        for k in list(set_fields.keys()):
            on_insert.pop(k, None)

        primary["db"].yt_channels.update_one(
            {"client_key": ck},
            {"$set": set_fields, "$setOnInsert": on_insert},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_analytics")
        return True

    def get_channel_analytics(self):
        """A-to-Z YouTube + Telegram Channel Analytics: daily uploads, quota renewal IST, per-channel videos & storage."""
        cached = ram_cache.get("cv_analytics:full")
        if cached is not None:
            return cached

        primary = self.get_primary_db()
        quota_reset = get_next_yt_api_quota_reset()
        today_pt = quota_reset["pt_date"]
        now_ts = int(time.time())

        course_map = {}
        if primary:
            try:
                for c in primary["db"].courses.find({}, {"course_id": 1, "course_name": 1, "tg_channel_id": 1}):
                    course_map[str(c.get("course_id"))] = {
                        "name": c.get("course_name", ""),
                        "tg_channel_id": str(c.get("tg_channel_id") or "")
                    }
            except Exception:
                pass

        yt_lec_agg = {}
        tg_lec_agg = {}
        total_yt_bytes = 0
        total_tg_bytes = 0
        total_drive_bytes = 0
        total_yt_videos = 0
        total_tg_videos = 0
        total_tg_pdfs = 0

        for entry in self.dbs:
            try:
                proj = {
                    "course_id": 1, "course_name": 1, "yt_video_id": 1,
                    "yt_channel_key": 1, "yt_channel_title": 1,
                    "tg_channel_id": 1, "tg_video_msg_id": 1,
                    "tg_pdf1_msg_id": 1, "tg_pdf2_msg_id": 1,
                    "video_size_bytes": 1, "pdf_size_bytes": 1
                }
                for d in entry["db"].lectures.find({}, proj):
                    v_bytes = int(d.get("video_size_bytes") or 0)
                    p_bytes = int(d.get("pdf_size_bytes") or 0)
                    total_drive_bytes += p_bytes

                    if d.get("yt_video_id"):
                        total_yt_videos += 1
                        total_yt_bytes += v_bytes
                        ck = str(d.get("yt_channel_key") or "legacy_untracked")
                        st = yt_lec_agg.setdefault(ck, {
                            "client_key": ck,
                            "channel_title": str(d.get("yt_channel_title") or ("Legacy / Untracked YT" if ck == "legacy_untracked" else ck)),
                            "videos": 0,
                            "bytes": 0,
                            "courses": set()
                        })
                        st["videos"] += 1
                        st["bytes"] += v_bytes
                        if d.get("course_name"):
                            st["courses"].add(str(d["course_name"]))

                    tg_ch = str(d.get("tg_channel_id") or "").strip()
                    has_tg_vid = bool(d.get("tg_video_msg_id"))
                    p_cnt = (1 if d.get("tg_pdf1_msg_id") else 0) + (1 if d.get("tg_pdf2_msg_id") else 0)
                    if has_tg_vid or p_cnt > 0:
                        if has_tg_vid:
                            total_tg_videos += 1
                            total_tg_bytes += v_bytes
                        total_tg_pdfs += p_cnt
                        total_tg_bytes += p_bytes
                        ch_key = tg_ch or "unknown_channel"
                        tst = tg_lec_agg.setdefault(ch_key, {
                            "channel_id": ch_key,
                            "videos": 0,
                            "pdfs": 0,
                            "bytes": 0,
                            "courses": set()
                        })
                        if has_tg_vid:
                            tst["videos"] += 1
                            tst["bytes"] += v_bytes
                        tst["pdfs"] += p_cnt
                        tst["bytes"] += p_bytes
                        if d.get("course_name"):
                            tst["courses"].add(str(d["course_name"]))
            except Exception:
                continue

        yt_channels_out = []
        seen_keys = set()
        if primary:
            try:
                for ch in primary["db"].yt_channels.find().sort("client_key", 1):
                    ck = str(ch.get("client_key") or "")
                    if not ck:
                        continue
                    seen_keys.add(ck)
                    agg = yt_lec_agg.get(ck, {})
                    same_day = (ch.get("today_date_pt") == today_pt)
                    today_up = int(ch.get("today_uploads", 0)) if same_day else 0
                    today_units = int(ch.get("today_quota_units", 0)) if same_day else 0
                    today_b = int(ch.get("today_bytes", 0)) if same_day else 0
                    daily_cap = int(ch.get("daily_quota_cap", 10000))
                    daily_lim = int(ch.get("daily_limit_est", 15))
                    resets_ts = int(ch.get("limit_resets_at_ts", 0))

                    status = str(ch.get("status") or "READY")
                    if status == "API_QUOTA_FULL" and not same_day:
                        status = "READY"
                    elif status == "UPLOAD_LIMIT_FULL" and resets_ts > 0 and now_ts >= resets_ts:
                        status = "READY"

                    rem_limit_sec = max(0, resets_ts - now_ts) if (status in ("UPLOAD_LIMIT_FULL", "API_QUOTA_FULL") and resets_ts > now_ts) else 0
                    if status == "API_QUOTA_FULL":
                        rem_limit_sec = quota_reset["remaining_sec"]
                        next_renew_ist = quota_reset["reset_ist"]
                    elif status == "UPLOAD_LIMIT_FULL" and resets_ts > now_ts:
                        next_renew_ist = ts_to_ist_str(resets_ts)
                    else:
                        next_renew_ist = quota_reset["reset_ist"]

                    rh, rm = rem_limit_sec // 3600, (rem_limit_sec % 3600) // 60
                    yt_channels_out.append({
                        "client_key": ck,
                        "channel_id": ch.get("channel_id", ""),
                        "channel_title": ch.get("channel_title") or agg.get("channel_title") or ck,
                        "status": status,
                        "today_uploads": today_up,
                        "daily_limit_est": daily_lim,
                        "remaining_uploads_est": max(0, daily_lim - today_up) if status == "READY" else 0,
                        "today_quota_units": today_units,
                        "daily_quota_cap": daily_cap,
                        "quota_used_pct": min(100, int((today_units / max(1, daily_cap)) * 100)),
                        "today_mb": round(today_b / (1024 * 1024), 2),
                        "total_videos": agg.get("videos", 0),
                        "total_gb": round(agg.get("bytes", 0) / (1024 ** 3), 3),
                        "total_mb": round(agg.get("bytes", 0) / (1024 * 1024), 1),
                        "courses": sorted(list(agg.get("courses", set()))),
                        "next_renew_ist": next_renew_ist,
                        "cooldown_remaining_text": f"{rh}h {rm}m" if rem_limit_sec > 0 else "Active Now",
                        "last_error": ch.get("last_error", ""),
                        "updated_at": ch.get("updated_at", "")
                    })
            except Exception:
                pass

        for ck, agg in yt_lec_agg.items():
            if ck in seen_keys:
                continue
            yt_channels_out.append({
                "client_key": ck,
                "channel_id": "",
                "channel_title": agg.get("channel_title", ck),
                "status": "LEGACY" if ck == "legacy_untracked" else "READY",
                "today_uploads": 0,
                "daily_limit_est": 15,
                "remaining_uploads_est": 15,
                "today_quota_units": 0,
                "daily_quota_cap": 10000,
                "quota_used_pct": 0,
                "today_mb": 0.0,
                "total_videos": agg.get("videos", 0),
                "total_gb": round(agg.get("bytes", 0) / (1024 ** 3), 3),
                "total_mb": round(agg.get("bytes", 0) / (1024 * 1024), 1),
                "courses": sorted(list(agg.get("courses", set()))),
                "next_renew_ist": quota_reset["reset_ist"],
                "cooldown_remaining_text": "Active Now",
                "last_error": "",
                "updated_at": ""
            })

        tg_channels_out = []
        for ch_id, tst in tg_lec_agg.items():
            linked = sorted(list(tst.get("courses", set())))
            if not linked:
                linked = [v["name"] for v in course_map.values() if v.get("tg_channel_id") == ch_id and v.get("name")]
            tg_channels_out.append({
                "channel_id": ch_id,
                "courses": linked,
                "videos": tst["videos"],
                "pdfs": tst["pdfs"],
                "total_gb": round(tst["bytes"] / (1024 ** 3), 3),
                "total_mb": round(tst["bytes"] / (1024 * 1024), 1)
            })
        tg_channels_out.sort(key=lambda x: x["videos"], reverse=True)

        result = {
            "quota_reset": quota_reset,
            "totals": {
                "yt_videos": total_yt_videos,
                "yt_gb": round(total_yt_bytes / (1024 ** 3), 3),
                "yt_mb": round(total_yt_bytes / (1024 * 1024), 1),
                "tg_videos": total_tg_videos,
                "tg_pdfs": total_tg_pdfs,
                "tg_gb": round(total_tg_bytes / (1024 ** 3), 3),
                "tg_mb": round(total_tg_bytes / (1024 * 1024), 1),
                "drive_pdf_mb": round(total_drive_bytes / (1024 * 1024), 1),
                "yt_channels_count": len([x for x in yt_channels_out if x["client_key"] != "legacy_untracked"]),
                "tg_channels_count": len(tg_channels_out)
            },
            "yt_channels": yt_channels_out,
            "tg_channels": tg_channels_out,
            "updated_at": now_ist_str()
        }
        ram_cache.set("cv_analytics:full", result, ttl_sec=15)
        return result

    # =========================================================
    # MULTI-BOT MANAGER (TELEGRAM ANTI-FLOOD ROTATION)
    # =========================================================
    def get_tg_bots(self, include_inactive=True):
        primary = self.get_primary_db()
        if not primary:
            return []
        q = {} if include_inactive else {"active": {"$ne": False}}
        try:
            return [_clean_doc(d) for d in primary["db"].tg_bots.find(q).sort("order", 1)]
        except Exception:
            return []

    def upsert_tg_bot(self, bot_id="", label="TG Bot", token="", active=True, order=0):
        primary = self.get_primary_db()
        tok = str(token or "").strip()
        if not primary or not tok:
            return False
        bid = str(bot_id or "").strip() or f"bot_{int(time.time())}_{uuid.uuid4().hex[:5]}"
        now_str = now_ist_str()
        primary["db"].tg_bots.update_one(
            {"bot_id": bid},
            {
                "$set": {
                    "bot_id": bid,
                    "label": str(label or "TG Bot").strip(),
                    "token": tok,
                    "active": bool(active),
                    "order": int(order or 0),
                    "updated_at": now_str
                },
                "$setOnInsert": {
                    "flood_until_ts": 0,
                    "last_error": "",
                    "uploads_count": 0,
                    "created_at": now_str
                }
            },
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_summary")
        return bid

    def toggle_tg_bot(self, bot_id, active):
        primary = self.get_primary_db()
        if not primary or not bot_id:
            return False
        res = primary["db"].tg_bots.update_one(
            {"bot_id": str(bot_id).strip()},
            {"$set": {"active": bool(active), "updated_at": now_ist_str()}}
        )
        ram_cache.invalidate_prefix("cv_summary")
        return res.matched_count > 0

    def delete_tg_bot(self, bot_id):
        primary = self.get_primary_db()
        if not primary or not bot_id:
            return False
        res = primary["db"].tg_bots.delete_one({"bot_id": str(bot_id).strip()})
        ram_cache.invalidate_prefix("cv_summary")
        return res.deleted_count > 0

    def record_bot_status(self, bot_id, flood_until_ts=0, last_error="", inc_upload=False):
        primary = self.get_primary_db()
        if not primary or not bot_id:
            return False
        upd = {
            "$set": {
                "flood_until_ts": int(flood_until_ts or 0),
                "last_error": str(last_error or "")[:160],
                "updated_at": now_ist_str()
            }
        }
        if inc_upload:
            upd["$inc"] = {"uploads_count": 1}
        primary["db"].tg_bots.update_one({"bot_id": str(bot_id).strip()}, upd)
        return True

    # =========================================================
    # SCANNER TOKENS (PERSISTENT LIST + COOKIES + CREDENTIALS FOR 3-LAYER AUTO-REFRESH)
    # =========================================================
    def get_scanner_tokens(self):
        tokens = []
        seen = set()

        primary = self.get_primary_db()
        if primary:
            try:
                for d in primary["db"].scanner_tokens.find({"active": {"$ne": False}}).sort("ts", DESCENDING):
                    tok = str(d.get("token") or "").strip()
                    if tok and tok not in seen:
                        seen.add(tok)
                        tokens.append({
                            "user_id": str(d.get("user_id") or ""),
                            "label": d.get("label") or "Scanner Account",
                            "token": tok,
                            "cookies": str(d.get("cookies") or ""),
                            "identifier": str(d.get("identifier") or ""),
                            "password": str(d.get("password") or ""),
                            "source": "db",
                            "added_at": d.get("added_at", ""),
                            "ts": int(d.get("ts") or 0)
                        })
            except Exception:
                pass

        if config.SCANNER_TOKENS_RAW:
            for idx, part in enumerate(config.SCANNER_TOKENS_RAW.replace("\n", ",").split(","), start=1):
                p = part.strip()
                if not p:
                    continue
                if ":" in p and not p.startswith("eyJ"):
                    uid, tok = p.split(":", 1)
                    uid, tok = uid.strip(), tok.strip()
                else:
                    uid, tok = f"env_{idx}", p
                if tok and tok not in seen:
                    seen.add(tok)
                    tokens.append({
                        "user_id": uid,
                        "label": f"ENV Account #{idx}",
                        "token": tok,
                        "cookies": "",
                        "identifier": "",
                        "password": "",
                        "source": "env",
                        "added_at": "Render ENV",
                        "ts": 0
                    })
        return tokens

    def get_scanner_token_by_uid(self, user_id):
        uid = str(user_id or "").strip()
        if not uid:
            return None
        for tk in self.get_scanner_tokens():
            if str(tk.get("user_id") or "").strip() == uid:
                return tk
        return None

    def upsert_scanner_token(self, user_id, token, label="Scanner Account", cookies="", identifier="", password=""):
        primary = self.get_primary_db()
        uid = str(user_id or "").strip()
        tok = str(token or "").strip()
        if not primary or not uid or not tok:
            return False
        set_doc = {
            "user_id": uid,
            "token": tok,
            "label": str(label or "Scanner Account"),
            "active": True,
            "added_at": now_ist_str(),
            "ts": int(time.time())
        }
        if cookies:
            set_doc["cookies"] = str(cookies).strip()
        if identifier:
            set_doc["identifier"] = str(identifier).strip()
        if password:
            set_doc["password"] = str(password).strip()

        primary["db"].scanner_tokens.update_one(
            {"user_id": uid},
            {"$set": set_doc},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_summary")
        return True

    def delete_scanner_token(self, user_id):
        primary = self.get_primary_db()
        if not primary:
            return False
        res = primary["db"].scanner_tokens.delete_one({"user_id": str(user_id).strip()}).deleted_count > 0
        ram_cache.invalidate_prefix("cv_summary")
        return res

    def clean_scanner_tokens(self, remove_uids):
        primary = self.get_primary_db()
        if not primary or not remove_uids:
            return 0
        res = primary["db"].scanner_tokens.delete_many({"user_id": {"$in": [str(u) for u in remove_uids]}})
        ram_cache.invalidate_prefix("cv_summary")
        return res.deleted_count

    def get_next_seq_index(self, course_id):
        primary = self.get_primary_db()
        cid = str(course_id or "").strip()
        if not primary or not cid:
            return 1
        try:
            doc = primary["db"].counters.find_one_and_update(
                {"_id": f"seq_course_{cid}"},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=True
            )
            return int(doc.get("seq", 1))
        except Exception:
            return 1

    # =========================================================
    # COURSES, SUBJECTS & TOPICS (WITH SKIP-VIDEO & QUALITY)
    # =========================================================
    def upsert_course(self, course_obj):
        primary = self.get_primary_db()
        cid = str(course_obj.get("id") or course_obj.get("course_id") or "").strip()
        if not primary or not cid:
            return False
        raw_logo = str(course_obj.get("exam_logo") or course_obj.get("course_thumbnail") or course_obj.get("thumbnailUrl") or "").replace("\\/", "/").strip()
        now_str = now_ist_str()
        now_ts = int(time.time())

        set_doc = {
            "course_id": cid,
            "id": cid,
            "course_name": str(course_obj.get("course_name") or course_obj.get("title") or f"Batch #{cid}").strip(),
            "exam_category": str(course_obj.get("exam_category") or "RWA PAID BATCH"),
            "source_logo": raw_logo,
            "test_series_id": str(course_obj.get("test_series_id") or ""),
            "updated_at": now_str,
            "ts": now_ts
        }
        on_insert = {
            "drive_thumb_id": "",
            "drive_thumb_url": "",
            "thumb_status": "pending" if raw_logo.startswith("http") else "none",
            "playback_mode": "vault_first",
            "upload_mode": "both",
            "priority": "normal",
            "preferred_quality": "auto",
            "skip_video": False,
            "auto_scan_enabled": True,
            "tg_channel_id": "",
            "tg_channel_link": "",
            "first_saved_at": now_str
        }
        for k in list(set_doc.keys()):
            on_insert.pop(k, None)

        primary["db"].courses.update_one(
            {"course_id": cid},
            {"$set": set_doc, "$setOnInsert": on_insert},
            upsert=True
        )
        ram_cache.invalidate_prefix("cv_courses")
        ram_cache.invalidate_prefix("cv_summary")
        return True

    def update_course_settings(
        self, course_id, tg_channel_id=None, tg_channel_link=None,
        upload_mode=None, priority=None, playback_mode=None,
        preferred_quality=None, skip_video=None, auto_scan_enabled=None
    ):
        primary = self.get_primary_db()
        cid = str(course_id or "").strip()
        if not primary or not cid:
            return False
        upd = {"updated_at": now_ist_str()}
        if tg_channel_id is not None:
            upd["tg_channel_id"] = str(tg_channel_id).strip()
        if tg_channel_link is not None:
            upd["tg_channel_link"] = str(tg_channel_link).strip()
        if upload_mode in ("both", "only_tg", "only_yt"):
            upd["upload_mode"] = upload_mode
        if priority in ("high", "normal"):
            upd["priority"] = priority
        if playback_mode in ("vault_first", "hls_live"):
            upd["playback_mode"] = playback_mode
        if preferred_quality in ("auto", "1080p", "720p", "480p", "360p"):
            upd["preferred_quality"] = preferred_quality
        if skip_video is not None:
            upd["skip_video"] = bool(skip_video)
        if auto_scan_enabled is not None:
            upd["auto_scan_enabled"] = bool(auto_scan_enabled)

        res = primary["db"].courses.update_one({"course_id": cid}, {"$set": upd})
        if skip_video is not None:
            self.apply_skip_video_to_existing_lectures(cid, skip_video=bool(skip_video))
        ram_cache.invalidate_prefix("cv_courses")
        ram_cache.invalidate_prefix("cv_summary")
        ram_cache.invalidate_prefix("cv_analytics")
        return res.matched_count > 0

    def delete_course(self, course_id):
        cid = str(course_id or "").strip()
        if not cid:
            return False
        primary = self.get_primary_db()
        if primary:
            try:
                primary["db"].courses.delete_many({"course_id": cid})
                primary["db"].subjects.delete_many({"course_id": cid})
                primary["db"].topics.delete_many({"course_id": cid})
            except Exception:
                pass
        for entry in self.dbs:
            try:
                entry["db"].lectures.delete_many({"course_id": cid})
            except Exception:
                continue
        ram_cache.invalidate_prefix("cv_")
        return True

    def clear_pending_queue(self, course_id=""):
        deleted = 0
        q = {"status": {"$in": ["pending", "processing", "failed"]}}
        if course_id:
            q["course_id"] = str(course_id).strip()
        for entry in self.dbs:
            try:
                res = entry["db"].lectures.delete_many(q)
                deleted += res.deleted_count
            except Exception:
                continue
        ram_cache.invalidate_prefix("cv_")
        return deleted

    def get_all_courses(self):
        cached = ram_cache.get("cv_courses:all")
        if cached is not None:
            return cached
        primary = self.get_primary_db()
        if not primary:
            return []
        docs = [_clean_doc(d) for d in primary["db"].courses.find().sort("ts", DESCENDING)]

        stats_map = {}
        for entry in self.dbs:
            try:
                proj = {
                    "course_id": 1, "status": 1, "yt_video_id": 1,
                    "yt_status": 1, "tg_status": 1, "tg_video_msg_id": 1,
                    "drive_pdf1_id": 1, "drive_pdf2_id": 1, "video_size_bytes": 1,
                    "skip_video": 1
                }
                for row in entry["db"].lectures.find({}, proj):
                    cid = str(row.get("course_id") or "")
                    st = stats_map.setdefault(cid, {
                        "total": 0, "ready": 0, "pending": 0, "failed": 0,
                        "yt_done": 0, "yt_pending": 0, "yt_failed": 0,
                        "tg_done": 0, "tg_pending": 0, "tg_failed": 0,
                        "pdf_done": 0, "skipped_vid": 0, "bytes": 0
                    })
                    st["total"] += 1
                    st["bytes"] += int(row.get("video_size_bytes") or 0)
                    if row.get("skip_video"):
                        st["skipped_vid"] += 1
                    overall = row.get("status") or "pending"
                    if overall == "completed":
                        st["ready"] += 1
                    elif overall == "failed":
                        st["failed"] += 1
                    else:
                        st["pending"] += 1

                    yt_st = row.get("yt_status") or ("completed" if row.get("yt_video_id") else ("failed" if overall == "failed" else "pending"))
                    if row.get("yt_video_id") or yt_st == "completed":
                        st["yt_done"] += 1
                    elif yt_st == "failed":
                        st["yt_failed"] += 1
                    elif yt_st != "skipped":
                        st["yt_pending"] += 1

                    tg_st = row.get("tg_status") or ("completed" if row.get("tg_video_msg_id") else "pending")
                    if row.get("tg_video_msg_id") or tg_st == "completed":
                        st["tg_done"] += 1
                    elif tg_st == "failed":
                        st["tg_failed"] += 1
                    elif tg_st != "skipped":
                        st["tg_pending"] += 1

                    if row.get("drive_pdf1_id") or row.get("drive_pdf2_id"):
                        st["pdf_done"] += 1
            except Exception:
                continue

        for d in docs:
            cid = d["course_id"]
            st = stats_map.get(cid, {})
            tot = st.get("total", 0)
            yt_d = st.get("yt_done", 0)
            tg_d = st.get("tg_done", 0)
            d["total_lectures"] = tot
            d["yt_ready_lectures"] = yt_d
            d["pending_lectures"] = st.get("pending", 0)
            d["failed_lectures"] = st.get("failed", 0)
            d["completed_lectures"] = st.get("ready", 0)
            d["pdf_ready_lectures"] = st.get("pdf_done", 0)
            d["skipped_video_lectures"] = st.get("skipped_vid", 0)
            d["storage_gb"] = round(st.get("bytes", 0) / (1024 ** 3), 2)
            d["yt_stats"] = {
                "completed": yt_d,
                "pending": st.get("yt_pending", 0),
                "failed": st.get("yt_failed", 0),
                "progress_pct": int((yt_d / tot) * 100) if tot else 0
            }
            d["tg_stats"] = {
                "completed": tg_d,
                "pending": st.get("tg_pending", 0),
                "failed": st.get("tg_failed", 0),
                "progress_pct": int((tg_d / tot) * 100) if tot else 0
            }
            d["upload_mode"] = d.get("upload_mode") or "both"
            d["priority"] = d.get("priority") or "normal"
            d["preferred_quality"] = d.get("preferred_quality") or "auto"
            d["skip_video"] = bool(d.get("skip_video", False))
            d["auto_scan_enabled"] = d.get("auto_scan_enabled", True) is not False
            d["tg_channel_id"] = d.get("tg_channel_id") or ""
            d["tg_channel_link"] = d.get("tg_channel_link") or ""
            d["exam_logo"] = drive_image_url(d.get("drive_thumb_id")) or d.get("source_logo") or ""

        docs.sort(key=lambda x: (0 if x.get("priority") == "high" else 1, -int(x.get("ts", 0))))
        ram_cache.set("cv_courses:all", docs, ttl_sec=25)
        return docs

    def set_course_playback_mode(self, course_id, mode):
        return self.update_course_settings(course_id, playback_mode=mode)

    def upsert_subject(self, course_id, sub_obj):
        primary = self.get_primary_db()
        cid = str(course_id or "").strip()
        sid = str(sub_obj.get("subjectid") or sub_obj.get("subject_id") or sub_obj.get("id") or "").strip()
        if not primary or not cid or not sid:
            return False
        raw_logo = str(sub_obj.get("subject_logo") or sub_obj.get("thumbnailUrl") or "").replace("\\/", "/").strip()
        now_str = now_ist_str()

        set_doc = {
            "course_id": cid,
            "subject_id": sid,
            "subjectid": sid,
            "subject_name": str(sub_obj.get("subject_name") or sub_obj.get("subjectname") or sub_obj.get("title") or f"Subject #{sid}").strip(),
            "source_logo": raw_logo,
            "updated_at": now_str,
            "ts": int(time.time())
        }
        on_insert = {
            "drive_logo_id": "",
            "drive_logo_url": "",
            "logo_status": "pending" if raw_logo.startswith("http") else "none",
            "tg_channel_id": "",
            "tg_topic_id": "",
            "tg_topic_index_msg_id": "",
            "skip_video": False,
            "first_saved_at": now_str
        }
        for k in list(set_doc.keys()):
            on_insert.pop(k, None)

        primary["db"].subjects.update_one(
            {"course_id": cid, "subject_id": sid},
            {"$set": set_doc, "$setOnInsert": on_insert},
            upsert=True
        )
        ram_cache.invalidate_prefix(f"cv_subjects:{cid}")
        return True

    def apply_skip_video_to_existing_lectures(self, course_id, subject_id="", topic_id="", skip_video=True):
        """Syncs skip_video flag immediately on existing lectures (Structure + Thumb + PDF stay intact)."""
        q = {"course_id": str(course_id).strip()}
        if subject_id:
            q["subject_id"] = str(subject_id).strip()
        if topic_id:
            q["topic_id"] = str(topic_id).strip()

        updated = 0
        for entry in self.dbs:
            try:
                for doc in entry["db"].lectures.find(q):
                    if doc.get("status") == "processing":
                        continue
                    upd = {"skip_video": bool(skip_video), "updated_at": now_ist_str()}
                    if skip_video:
                        has_p1 = bool(doc.get("has_pdf1"))
                        has_p2 = bool(doc.get("has_pdf2"))
                        raw_th = str(doc.get("source_thumb") or "")
                        eff = self._effective_course_config(
                            str(doc.get("course_id") or ""),
                            str(doc.get("subject_id") or ""),
                            str(doc.get("topic_id") or "")
                        )
                        mode = eff["upload_mode"]
                        need_yt_assets = (mode in ("both", "only_yt")) and (
                            (raw_th and not doc.get("drive_thumb_id"))
                            or (has_p1 and not doc.get("drive_pdf1_id"))
                            or (has_p2 and not doc.get("drive_pdf2_id"))
                        )
                        need_tg_assets = (mode in ("both", "only_tg")) and bool(eff["tg_channel_id"]) and (
                            (has_p1 and not doc.get("tg_pdf1_msg_id"))
                            or (has_p2 and not doc.get("tg_pdf2_msg_id"))
                        )
                        if not need_yt_assets and not need_tg_assets:
                            upd["status"] = "completed"
                            if not doc.get("yt_video_id"):
                                upd["yt_status"] = "skipped"
                            if not doc.get("tg_video_msg_id"):
                                upd["tg_status"] = "skipped"
                            upd["error_message"] = ""
                    entry["db"].lectures.update_one({"_id": doc["_id"]}, {"$set": upd})
                    updated += 1
            except Exception:
                continue
        ram_cache.invalidate_prefix("cv_")
        return updated

    def update_subject_settings(
        self, course_id, subject_id, tg_channel_id=None, tg_topic_id=None,
        tg_topic_index_msg_id=None, skip_video=None
    ):
        primary = self.get_primary_db()
        cid, sid = str(course_id or "").strip(), str(subject_id or "").strip()
        if not primary or not cid or not sid:
            return False
        upd = {"updated_at": now_ist_str()}
        if tg_channel_id is not None:
            upd["tg_channel_id"] = str(tg_channel_id).strip()
        if tg_topic_id is not None:
            upd["tg_topic_id"] = str(tg_topic_id).strip()
        if tg_topic_index_msg_id is not None:
            upd["tg_topic_index_msg_id"] = str(tg_topic_index_msg_id).strip()
        if skip_video is not None:
            upd["skip_video"] = bool(skip_video)
        res = primary["db"].subjects.update_one({"course_id": cid, "subject_id": sid}, {"$set": upd})
        if skip_video is not None:
            self.apply_skip_video_to_existing_lectures(cid, subject_id=sid, skip_video=bool(skip_video))
        ram_cache.invalidate_prefix(f"cv_subjects:{cid}")
        ram_cache.invalidate_prefix("cv_summary")
        ram_cache.invalidate_prefix("cv_courses")
        return res.matched_count > 0

    def get_course_subjects(self, course_id):
        cid = str(course_id or "").strip()
        cached = ram_cache.get(f"cv_subjects:{cid}")
        if cached is not None:
            return cached
        primary = self.get_primary_db()
        if not primary or not cid:
            return []
        docs = [_clean_doc(d) for d in primary["db"].subjects.find({"course_id": cid}).sort("ts", 1)]
        for d in docs:
            d["subject_logo"] = drive_image_url(d.get("drive_logo_id")) or d.get("source_logo") or ""
            d["tg_channel_id"] = d.get("tg_channel_id") or ""
            d["tg_topic_id"] = d.get("tg_topic_id") or ""
            d["tg_topic_index_msg_id"] = d.get("tg_topic_index_msg_id") or ""
            d["skip_video"] = bool(d.get("skip_video", False))
        ram_cache.set(f"cv_subjects:{cid}", docs, ttl_sec=45)
        return docs

    def upsert_topic(self, course_id, subject_id, top_obj):
        primary = self.get_primary_db()
        cid = str(course_id or "").strip()
        sid = str(subject_id or "").strip()
        tid = str(top_obj.get("topicid") or top_obj.get("topic_id") or top_obj.get("id") or "").strip()
        if not primary or not cid or not sid or not tid:
            return False
        now_str = now_ist_str()
        set_doc = {
            "course_id": cid,
            "subject_id": sid,
            "topic_id": tid,
            "topicid": tid,
            "topic_name": str(top_obj.get("topic_name") or top_obj.get("topicname") or top_obj.get("title") or f"Topic #{tid}").strip(),
            "updated_at": now_str,
            "ts": int(time.time())
        }
        on_insert = {
            "skip_video": False,
            "first_saved_at": now_str
        }
        primary["db"].topics.update_one(
            {"course_id": cid, "subject_id": sid, "topic_id": tid},
            {"$set": set_doc, "$setOnInsert": on_insert},
            upsert=True
        )
        ram_cache.invalidate_prefix(f"cv_topics:{cid}:{sid}")
        return True

    def update_topic_settings(self, course_id, subject_id, topic_id, skip_video=None):
        primary = self.get_primary_db()
        cid, sid, tid = str(course_id or "").strip(), str(subject_id or "").strip(), str(topic_id or "").strip()
        if not primary or not cid or not sid or not tid:
            return False
        upd = {"updated_at": now_ist_str()}
        if skip_video is not None:
            upd["skip_video"] = bool(skip_video)
        res = primary["db"].topics.update_one({"course_id": cid, "subject_id": sid, "topic_id": tid}, {"$set": upd})
        if skip_video is not None:
            self.apply_skip_video_to_existing_lectures(cid, subject_id=sid, topic_id=tid, skip_video=bool(skip_video))
        ram_cache.invalidate_prefix(f"cv_topics:{cid}:{sid}")
        ram_cache.invalidate_prefix("cv_summary")
        return res.matched_count > 0

    def get_subject_topics(self, course_id, subject_id):
        cid, sid = str(course_id or "").strip(), str(subject_id or "").strip()
        key = f"cv_topics:{cid}:{sid}"
        cached = ram_cache.get(key)
        if cached is not None:
            return cached
        primary = self.get_primary_db()
        if not primary or not cid or not sid:
            return []
        docs = [_clean_doc(d) for d in primary["db"].topics.find({"course_id": cid, "subject_id": sid}).sort("ts", 1)]
        for d in docs:
            d["skip_video"] = bool(d.get("skip_video", False))
        ram_cache.set(key, docs, ttl_sec=60)
        return docs

    # =========================================================
    # LECTURES (DUAL/SEPARATE YT & TG SCAN + SKIP-VIDEO + PRIORITY)
    # =========================================================
    def _effective_course_config(self, course_id, subject_id="", topic_id=""):
        settings = self.get_all_settings()
        tg_core = settings.get("telegram_core", {})
        primary = self.get_primary_db()
        c_doc = primary["db"].courses.find_one({"course_id": str(course_id)}) if primary else None
        s_doc = primary["db"].subjects.find_one({"course_id": str(course_id), "subject_id": str(subject_id)}) if (primary and subject_id) else None
        t_doc = primary["db"].topics.find_one({"course_id": str(course_id), "subject_id": str(subject_id), "topic_id": str(topic_id)}) if (primary and subject_id and topic_id) else None

        global_mode = tg_core.get("global_upload_mode", "both")
        course_mode = (c_doc or {}).get("upload_mode") or global_mode
        if not tg_core.get("enabled", True) and course_mode == "both":
            course_mode = "only_yt"

        tg_channel_id = (s_doc or {}).get("tg_channel_id") or (c_doc or {}).get("tg_channel_id") or ""
        tg_topic_id = (s_doc or {}).get("tg_topic_id") or ""
        tg_topic_index_msg_id = (s_doc or {}).get("tg_topic_index_msg_id") or ""
        tg_channel_link = (c_doc or {}).get("tg_channel_link") or ""
        skip_video = bool(
            (c_doc or {}).get("skip_video")
            or (s_doc or {}).get("skip_video")
            or (t_doc or {}).get("skip_video")
        )
        return {
            "upload_mode": course_mode,
            "tg_channel_id": str(tg_channel_id).strip(),
            "tg_topic_id": str(tg_topic_id).strip(),
            "tg_topic_index_msg_id": str(tg_topic_index_msg_id).strip(),
            "tg_channel_link": str(tg_channel_link).strip(),
            "priority": (c_doc or {}).get("priority", "normal"),
            "playback_mode": (c_doc or {}).get("playback_mode", "vault_first"),
            "preferred_quality": (c_doc or {}).get("preferred_quality", "auto"),
            "skip_video": skip_video
        }

    def _is_lecture_missing_assets(
        self, doc, course_id, subject_id="", topic_id="", raw_thumb="",
        has_pdf1=False, has_pdf2=False, scan_target="both"
    ):
        if not doc:
            return True, True, True
        cfg = self._effective_course_config(course_id, subject_id, topic_id)
        mode = cfg["upload_mode"]
        skip_vid = bool(cfg.get("skip_video") or doc.get("skip_video"))

        check_yt = (scan_target in ("both", "only_yt")) and (mode in ("both", "only_yt"))
        check_tg = (scan_target in ("both", "only_tg")) and (mode in ("both", "only_tg")) and bool(cfg["tg_channel_id"])

        yt_missing = False
        if check_yt:
            if (not skip_vid) and not str(doc.get("yt_video_id") or "").strip():
                yt_missing = True
            if raw_thumb and not str(doc.get("drive_thumb_id") or "").strip():
                yt_missing = True
            if has_pdf1 and not str(doc.get("drive_pdf1_id") or "").strip():
                yt_missing = True
            if has_pdf2 and not str(doc.get("drive_pdf2_id") or "").strip():
                yt_missing = True

        tg_missing = False
        if check_tg:
            if (not skip_vid) and not str(doc.get("tg_video_msg_id") or "").strip():
                tg_missing = True
            if has_pdf1 and not str(doc.get("tg_pdf1_msg_id") or "").strip():
                tg_missing = True
            if has_pdf2 and not str(doc.get("tg_pdf2_msg_id") or "").strip():
                tg_missing = True

        return (yt_missing or tg_missing), yt_missing, tg_missing

    def upsert_lecture_metadata(
        self, course_id, course_name, subject_id, subject_name,
        topic_id, topic_name, lec_obj, scan_target="both"
    ):
        lid = str(lec_obj.get("id") or lec_obj.get("lecture_id") or "").strip()
        if not lid:
            return {"ok": False, "reason": "missing_id"}

        existing_shard = self._find_lecture_shard(lid)
        existing_doc = None
        if existing_shard:
            target_shard = existing_shard
            existing_doc = existing_shard["db"].lectures.find_one({"lecture_id": lid})
            is_new = False
        else:
            target_shard = self.pick_best_shard()
            if not target_shard:
                return {"ok": False, "storage_full": True, "reason": f"All Course DBs hit {config.MAX_COURSE_DB_SIZE_MB} MB limit!"}
            is_new = True

        raw_thumb = str(lec_obj.get("thumbnail") or lec_obj.get("thumbnailUrl") or "").replace("\\/", "/").strip()
        pdf_cnt = int(lec_obj.get("pdfCount") or 0)
        has_pdf1 = pdf_cnt >= 1 or bool(str(lec_obj.get("pdf_link") or lec_obj.get("ypdf_link") or "").strip())
        has_pdf2 = pdf_cnt >= 2 or bool(str(lec_obj.get("pdf_link2") or "").strip())
        eff = self._effective_course_config(course_id, subject_id, topic_id)
        skip_vid = bool(eff.get("skip_video"))
        now_str = now_ist_str()

        set_fields = {
            "lecture_id": lid,
            "id": lid,
            "course_id": str(course_id),
            "course_name": str(course_name),
            "subject_id": str(subject_id),
            "subject_name": str(subject_name),
            "topic_id": str(topic_id),
            "topic_name": str(topic_name),
            "title": str(lec_obj.get("Title") or lec_obj.get("title") or f"Class #{lid}").strip(),
            "date_and_time": str(lec_obj.get("date_and_time") or ""),
            "source_thumb": raw_thumb,
            "has_pdf1": has_pdf1,
            "has_pdf2": has_pdf2,
            "skip_video": skip_vid,
            "db_shard": target_shard["label"],
            "updated_at": now_str
        }

        requeued = False
        if existing_doc:
            if not existing_doc.get("seq_index"):
                seq_num = self.get_next_seq_index(course_id)
                set_fields["seq_index"] = seq_num
                set_fields["seq_code"] = str(seq_num).zfill(3)

            any_miss, yt_miss, tg_miss = self._is_lecture_missing_assets(
                existing_doc, course_id, subject_id, topic_id, raw_thumb, has_pdf1, has_pdf2, scan_target=scan_target
            )
            if existing_doc.get("status") != "processing" and any_miss:
                set_fields["status"] = "pending"
                set_fields["error_message"] = ""
                set_fields["next_retry_ts"] = 0
                if yt_miss:
                    set_fields["yt_status"] = "pending"
                if tg_miss:
                    set_fields["tg_status"] = "pending"
                requeued = True
        else:
            seq_num = self.get_next_seq_index(course_id)
            set_fields["seq_index"] = seq_num
            set_fields["seq_code"] = str(seq_num).zfill(3)

        needs_asset_upload = (not skip_vid) or bool(raw_thumb) or has_pdf1 or has_pdf2
        init_status = "pending" if needs_asset_upload else "completed"
        init_yt_st = ("pending" if scan_target in ("both", "only_yt") else "skipped") if needs_asset_upload else "skipped"
        init_tg_st = ("pending" if scan_target in ("both", "only_tg") else "skipped") if needs_asset_upload else "skipped"

        on_insert = {
            "status": init_status,
            "yt_status": init_yt_st,
            "tg_status": init_tg_st,
            "priority_boost": 0,
            "source_video_url": "",
            "source_pdf1_url": "",
            "source_pdf2_url": "",
            "yt_video_id": "",
            "yt_channel_key": "",
            "yt_channel_title": "",
            "drive_pdf1_id": "",
            "drive_pdf2_id": "",
            "drive_thumb_id": "",
            "drive_thumb_url": "",
            "tg_channel_id": "",
            "tg_topic_id": "",
            "tg_video_msg_id": "",
            "tg_pdf1_msg_id": "",
            "tg_pdf2_msg_id": "",
            "tg_master_video_msg_id": "",
            "tg_master_pdf1_msg_id": "",
            "tg_master_pdf2_msg_id": "",
            "tg_video_link": "",
            "video_size_bytes": 0,
            "pdf_size_bytes": 0,
            "error_message": "",
            "yt_error": "",
            "tg_error": "",
            "retry_count": 0,
            "next_retry_ts": 0,
            "first_saved_at": now_str,
            "ts": int(time.time())
        }

        for k in list(set_fields.keys()):
            on_insert.pop(k, None)

        update_doc = {"$set": set_fields}
        if on_insert:
            update_doc["$setOnInsert"] = on_insert

        target_shard["db"].lectures.update_one({"lecture_id": lid}, update_doc, upsert=True)
        ram_cache.invalidate_prefix(f"cv_lectures:{course_id}:{subject_id}:{topic_id}")
        ram_cache.invalidate_prefix(f"cv_lec:{lid}")
        ram_cache.invalidate_prefix("cv_summary")
        ram_cache.invalidate_prefix("cv_courses")
        return {"ok": True, "is_new": is_new, "requeued": requeued, "shard": target_shard["label"]}

    def recheck_scope(self, course_id="", subject_id="", topic_id="", lecture_id="", force_all=False, target="both"):
        q = {}
        if lecture_id:
            q["lecture_id"] = str(lecture_id).strip()
        else:
            if course_id:
                q["course_id"] = str(course_id).strip()
            if subject_id:
                q["subject_id"] = str(subject_id).strip()
            if topic_id:
                q["topic_id"] = str(topic_id).strip()

        if not force_all and not lecture_id:
            ors = [{"status": {"$in": ["failed", "processing"]}}]
            if target in ("both", "yt"):
                ors.extend([
                    {"yt_video_id": {"$in": ["", None]}, "skip_video": {"$ne": True}},
                    {"drive_thumb_id": {"$in": ["", None]}, "source_thumb": {"$ne": ""}},
                    {"drive_pdf1_id": {"$in": ["", None]}, "has_pdf1": True},
                    {"yt_status": {"$in": ["failed", "pending"]}}
                ])
            if target in ("both", "tg"):
                ors.extend([
                    {"tg_video_msg_id": {"$in": ["", None]}, "skip_video": {"$ne": True}},
                    {"tg_pdf1_msg_id": {"$in": ["", None]}, "has_pdf1": True},
                    {"tg_status": {"$in": ["failed", "pending"]}}
                ])
            q["$or"] = ors

        upd = {
            "status": "pending",
            "error_message": "",
            "next_retry_ts": 0,
            "updated_at": now_ist_str()
        }
        if target in ("both", "yt"):
            upd["yt_status"] = "pending"
            upd["yt_error"] = ""
        if target in ("both", "tg"):
            upd["tg_status"] = "pending"
            upd["tg_error"] = ""

        count = 0
        for entry in self.dbs:
            try:
                res = entry["db"].lectures.update_many(q, {"$set": upd})
                count += res.modified_count
            except Exception:
                continue
        ram_cache.invalidate_prefix("cv_")
        return count

    # =========================================================
    # LIVE QUEUE MANAGER (VIEW / BOOST PRIORITY / SKIP)
    # =========================================================
    def get_queue_items(self, status_filter="pending", course_id="", limit=80):
        q = {}
        if status_filter in ("pending", "processing", "failed"):
            q["status"] = status_filter
        else:
            q["status"] = {"$in": ["processing", "pending", "failed"]}
        if course_id:
            q["course_id"] = str(course_id).strip()

        items = []
        proj = {
            "lecture_id": 1, "course_id": 1, "course_name": 1,
            "subject_id": 1, "subject_name": 1, "topic_id": 1, "topic_name": 1,
            "title": 1, "seq_code": 1, "seq_index": 1, "status": 1,
            "yt_status": 1, "tg_status": 1, "skip_video": 1,
            "has_pdf1": 1, "has_pdf2": 1, "priority_boost": 1,
            "error_message": 1, "yt_error": 1, "tg_error": 1,
            "retry_count": 1, "updated_at": 1, "ts": 1
        }
        for entry in self.dbs:
            try:
                cursor = entry["db"].lectures.find(q, proj).sort([("priority_boost", -1), ("seq_index", 1), ("ts", 1)]).limit(int(limit))
                for d in cursor:
                    items.append(_clean_doc(d))
            except Exception:
                continue

        status_rank = {"processing": 0, "pending": 1, "failed": 2}
        items.sort(key=lambda x: (
            status_rank.get(x.get("status"), 3),
            -int(x.get("priority_boost") or 0),
            int(x.get("seq_index") or 999999),
            int(x.get("ts") or 0)
        ))
        return items[:int(limit)]

    def boost_lecture_priority(self, lecture_id):
        lid = str(lecture_id or "").strip()
        shard = self._find_lecture_shard(lid)
        if not shard:
            return False
        res = shard["db"].lectures.update_one(
            {"lecture_id": lid},
            {"$set": {
                "priority_boost": int(time.time()),
                "status": "pending",
                "next_retry_ts": 0,
                "error_message": "",
                "updated_at": now_ist_str()
            }}
        )
        ram_cache.invalidate_prefix("cv_")
        return res.matched_count > 0

    def skip_queue_item(self, lecture_id, delete_doc=False):
        lid = str(lecture_id or "").strip()
        shard = self._find_lecture_shard(lid)
        if not shard:
            return False
        if delete_doc:
            res = shard["db"].lectures.delete_one({"lecture_id": lid})
            ram_cache.invalidate_prefix("cv_")
            return res.deleted_count > 0
        res = shard["db"].lectures.update_one(
            {"lecture_id": lid},
            {"$set": {
                "status": "completed",
                "yt_status": "skipped",
                "tg_status": "skipped",
                "error_message": "Skipped by Admin",
                "updated_at": now_ist_str()
            }}
        )
        ram_cache.invalidate_prefix("cv_")
        return res.matched_count > 0

    def claim_next_lecture_one_by_one(self):
        settings = self.get_all_settings()
        wc = settings.get("worker_control", {})
        yt_on = bool(wc.get("yt_worker_enabled", True))
        tg_on = bool(wc.get("tg_worker_enabled", True))
        if wc.get("state") == "PAUSED" or (not yt_on and not tg_on):
            return None

        skip_id = str(wc.get("skip_lecture_id") or "").strip()
        if skip_id:
            self.finish_lecture_item(skip_id, ok=False, error_message="Skipped by Admin", skipped=True)
            self.set_worker_control(skip_lecture_id="")

        for entry in self.dbs:
            try:
                if entry["db"].lectures.find_one({"status": "processing"}):
                    return None
            except Exception:
                continue

        now_ts = int(time.time())
        base_q = {
            "status": "pending",
            "$or": [{"next_retry_ts": {"$exists": False}}, {"next_retry_ts": {"$lte": now_ts}}]
        }
        if yt_on and not tg_on:
            base_q["$and"] = [{"$or": [{"yt_status": {"$in": ["pending", "failed", None]}}, {"yt_video_id": {"$in": ["", None]}}]}]
        elif tg_on and not yt_on:
            base_q["$and"] = [{"$or": [{"tg_status": {"$in": ["pending", "failed", None]}}, {"tg_video_msg_id": {"$in": ["", None]}}]}]

        primary = self.get_primary_db()
        high_cids = []
        if primary:
            try:
                high_cids = [str(d["course_id"]) for d in primary["db"].courses.find({"priority": "high"}, {"course_id": 1})]
            except Exception:
                pass

        q_boost = dict(base_q)
        q_boost["priority_boost"] = {"$gt": 0}
        queries = [q_boost]
        if high_cids:
            q_hi = dict(base_q)
            q_hi["course_id"] = {"$in": high_cids}
            queries.append(q_hi)
        queries.append(base_q)

        for q in queries:
            for entry in self.dbs:
                try:
                    doc = entry["db"].lectures.find_one_and_update(
                        q,
                        {"$set": {"status": "processing", "updated_at": now_ist_str()}},
                        sort=[("priority_boost", -1), ("seq_index", 1), ("ts", 1)],
                        return_document=True
                    )
                    if doc:
                        c = _clean_doc(doc)
                        eff = self._effective_course_config(
                            c.get("course_id", ""), c.get("subject_id", ""), c.get("topic_id", "")
                        )
                        c["effective_upload_mode"] = eff["upload_mode"]
                        c["effective_tg_channel_id"] = eff["tg_channel_id"]
                        c["effective_tg_topic_id"] = eff["tg_topic_id"]
                        c["effective_tg_topic_index_msg_id"] = eff["tg_topic_index_msg_id"]
                        c["effective_tg_channel_link"] = eff["tg_channel_link"]
                        c["skip_video"] = bool(eff["skip_video"] or c.get("skip_video"))
                        c["preferred_quality"] = eff["preferred_quality"]
                        ram_cache.invalidate_prefix("cv_summary")
                        return c
                except Exception:
                    continue
        return None

    def finish_lecture_item(
        self, lecture_id, ok=True, yt_video_id="", yt_channel_key="", yt_channel_title="",
        drive_pdf1_id="", drive_pdf2_id="", drive_thumb_id="", error_message="",
        yt_status="", tg_status="", tg_channel_id="", tg_topic_id="",
        tg_video_msg_id="", tg_pdf1_msg_id="", tg_pdf2_msg_id="",
        tg_master_video_msg_id="", tg_master_pdf1_msg_id="", tg_master_pdf2_msg_id="",
        video_size_bytes=0, pdf_size_bytes=0, yt_error="", tg_error="", skipped=False
    ):
        lid = str(lecture_id or "").strip()
        shard = self._find_lecture_shard(lid)
        if not shard:
            return False

        existing = shard["db"].lectures.find_one({"lecture_id": lid}) or {}
        settings = self.get_all_settings()
        rr = settings.get("retry_and_reports", {})

        final_yt_id = str(yt_video_id or existing.get("yt_video_id") or "").strip()
        final_tg_vid = str(tg_video_msg_id or existing.get("tg_video_msg_id") or "").strip()
        final_tg_ch = str(tg_channel_id or existing.get("tg_channel_id") or "").strip()

        eff = self._effective_course_config(
            existing.get("course_id", ""), existing.get("subject_id", ""), existing.get("topic_id", "")
        )
        tg_link = build_tg_msg_link(final_tg_ch or eff["tg_channel_id"], final_tg_vid, eff["tg_channel_link"])

        retry_count = int(existing.get("retry_count", 0))
        next_retry_ts = 0
        final_status = "completed" if ok else "failed"

        if not ok and not skipped and rr.get("auto_retry_enabled", True):
            max_r = int(rr.get("max_retries", 3))
            if retry_count < max_r:
                retry_count += 1
                cooldown = max(1, int(rr.get("retry_cooldown_mins", 10)))
                next_retry_ts = int(time.time()) + (cooldown * 60)
                final_status = "pending"

        upd = {
            "status": final_status,
            "priority_boost": 0,
            "error_message": "" if ok else str(error_message or "Upload/Download failed")[:220],
            "retry_count": retry_count,
            "next_retry_ts": next_retry_ts,
            "updated_at": now_ist_str()
        }
        if yt_status in ("completed", "pending", "failed", "skipped"):
            upd["yt_status"] = yt_status
        elif final_yt_id:
            upd["yt_status"] = "completed"
        elif ok and eff.get("skip_video"):
            upd["yt_status"] = "skipped"

        if tg_status in ("completed", "pending", "failed", "skipped"):
            upd["tg_status"] = tg_status
        elif final_tg_vid:
            upd["tg_status"] = "completed"
        elif ok and eff.get("skip_video"):
            upd["tg_status"] = "skipped"

        if yt_error is not None:
            upd["yt_error"] = "" if upd.get("yt_status") in ("completed", "skipped") else str(yt_error)[:180]
        if tg_error is not None:
            upd["tg_error"] = "" if upd.get("tg_status") in ("completed", "skipped") else str(tg_error)[:180]

        if yt_video_id:
            upd["yt_video_id"] = str(yt_video_id).strip()
        if yt_channel_key:
            upd["yt_channel_key"] = str(yt_channel_key).strip()
        if yt_channel_title:
            upd["yt_channel_title"] = str(yt_channel_title).strip()
        if drive_pdf1_id:
            upd["drive_pdf1_id"] = str(drive_pdf1_id).strip()
        if drive_pdf2_id:
            upd["drive_pdf2_id"] = str(drive_pdf2_id).strip()
        if drive_thumb_id:
            upd["drive_thumb_id"] = str(drive_thumb_id).strip()
            upd["drive_thumb_url"] = drive_image_url(drive_thumb_id)
        if tg_channel_id:
            upd["tg_channel_id"] = str(tg_channel_id).strip()
        if tg_topic_id:
            upd["tg_topic_id"] = str(tg_topic_id).strip()
        if tg_video_msg_id:
            upd["tg_video_msg_id"] = str(tg_video_msg_id).strip()
        if tg_pdf1_msg_id:
            upd["tg_pdf1_msg_id"] = str(tg_pdf1_msg_id).strip()
        if tg_pdf2_msg_id:
            upd["tg_pdf2_msg_id"] = str(tg_pdf2_msg_id).strip()
        if tg_master_video_msg_id:
            upd["tg_master_video_msg_id"] = str(tg_master_video_msg_id).strip()
        if tg_master_pdf1_msg_id:
            upd["tg_master_pdf1_msg_id"] = str(tg_master_pdf1_msg_id).strip()
        if tg_master_pdf2_msg_id:
            upd["tg_master_pdf2_msg_id"] = str(tg_master_pdf2_msg_id).strip()
        if video_size_bytes and int(video_size_bytes) > 0:
            upd["video_size_bytes"] = int(video_size_bytes)
        if pdf_size_bytes and int(pdf_size_bytes) > 0:
            upd["pdf_size_bytes"] = int(pdf_size_bytes)
        if tg_link:
            upd["tg_video_link"] = tg_link

        shard["db"].lectures.update_one({"lecture_id": lid}, {"$set": upd})

        if ok:
            primary = self.get_primary_db()
            if primary:
                try:
                    primary["db"].vault_settings.update_one(
                        {"_id": "master_config"},
                        {"$inc": {"retry_and_reports.uploads_since_backup": 1}},
                        upsert=True
                    )
                except Exception:
                    pass

        ram_cache.invalidate_prefix("cv_")
        return True

    def _decorate_portal_lecture(self, d, playback_mode="vault_first", include_admin_tg=False):
        """Portal-safe lecture object: ONLY clean stream & Drive PDFs (Zero TG links exposed to students)."""
        c = _clean_doc(d)
        c["playback_mode"] = playback_mode
        c["drive_thumb_url"] = drive_image_url(c.get("drive_thumb_id")) or c.get("drive_thumb_url") or ""
        c["thumbnail"] = c["drive_thumb_url"] or c.get("source_thumb") or ""
        c["drive_pdf1_url"] = f"https://drive.google.com/file/d/{c['drive_pdf1_id']}/preview" if c.get("drive_pdf1_id") else ""
        c["drive_pdf2_url"] = f"https://drive.google.com/file/d/{c['drive_pdf2_id']}/preview" if c.get("drive_pdf2_id") else ""
        c["skip_video"] = bool(c.get("skip_video", False))
        if not include_admin_tg:
            for k in (
                "tg_channel_id", "tg_topic_id", "tg_video_msg_id", "tg_pdf1_msg_id",
                "tg_pdf2_msg_id", "tg_master_video_msg_id", "tg_master_pdf1_msg_id",
                "tg_master_pdf2_msg_id", "tg_video_link", "tg_fallback_url", "tg_fallback_enabled"
            ):
                c.pop(k, None)
        return c

    def get_topic_lectures(self, course_id, subject_id, topic_id, include_admin_tg=False):
        cid, sid, tid = str(course_id), str(subject_id), str(topic_id)
        key = f"cv_lectures:{cid}:{sid}:{tid}:{'adm' if include_admin_tg else 'pub'}"
        cached = ram_cache.get(key)
        if cached is not None:
            return cached

        eff = self._effective_course_config(cid, sid, tid)
        merged = []
        for entry in self.dbs:
            try:
                for d in entry["db"].lectures.find({"course_id": cid, "subject_id": sid, "topic_id": tid}).sort([("seq_index", 1), ("ts", 1)]):
                    merged.append(self._decorate_portal_lecture(d, playback_mode=eff["playback_mode"], include_admin_tg=include_admin_tg))
            except Exception:
                continue

        ram_cache.set(key, merged, ttl_sec=40)
        return merged

    def get_single_lecture(self, lecture_id, include_admin_tg=False):
        lid = str(lecture_id or "").strip()
        key = f"cv_lec:{lid}:{'adm' if include_admin_tg else 'pub'}"
        cached = ram_cache.get(key)
        if cached is not None:
            return cached
        shard = self._find_lecture_shard(lid)
        if not shard:
            return None
        doc = shard["db"].lectures.find_one({"lecture_id": lid})
        if not doc:
            return None
        eff = self._effective_course_config(doc.get("course_id", ""), doc.get("subject_id", ""), doc.get("topic_id", ""))
        c = self._decorate_portal_lecture(doc, playback_mode=eff["playback_mode"], include_admin_tg=include_admin_tg)
        ram_cache.set(key, c, ttl_sec=60)
        return c

    def manual_override_lecture(
        self, lecture_id, yt_video_id="", drive_pdf1_id="", drive_pdf2_id="",
        drive_thumb_id="", tg_video_msg_id="", tg_pdf1_msg_id="", tg_pdf2_msg_id=""
    ):
        lid = str(lecture_id or "").strip()
        shard = self._find_lecture_shard(lid)
        if not shard:
            return False
        upd = {"updated_at": now_ist_str()}
        if yt_video_id is not None and str(yt_video_id).strip():
            upd["yt_video_id"] = str(yt_video_id).strip()
            upd["yt_status"] = "completed"
            upd["status"] = "completed"
            upd["error_message"] = ""
        if drive_pdf1_id is not None and str(drive_pdf1_id).strip():
            upd["drive_pdf1_id"] = str(drive_pdf1_id).strip()
        if drive_pdf2_id is not None and str(drive_pdf2_id).strip():
            upd["drive_pdf2_id"] = str(drive_pdf2_id).strip()
        if drive_thumb_id is not None and str(drive_thumb_id).strip():
            upd["drive_thumb_id"] = str(drive_thumb_id).strip()
            upd["drive_thumb_url"] = drive_image_url(drive_thumb_id)
        if tg_video_msg_id is not None and str(tg_video_msg_id).strip():
            upd["tg_video_msg_id"] = str(tg_video_msg_id).strip()
            upd["tg_status"] = "completed"
        if tg_pdf1_msg_id is not None and str(tg_pdf1_msg_id).strip():
            upd["tg_pdf1_msg_id"] = str(tg_pdf1_msg_id).strip()
        if tg_pdf2_msg_id is not None and str(tg_pdf2_msg_id).strip():
            upd["tg_pdf2_msg_id"] = str(tg_pdf2_msg_id).strip()

        shard["db"].lectures.update_one({"lecture_id": lid}, {"$set": upd})
        ram_cache.invalidate_prefix("cv_")
        return True

    def reset_failed_lectures_to_pending(self, lecture_id="", target="both"):
        count = 0
        q = {"lecture_id": str(lecture_id).strip()} if lecture_id else {"status": {"$in": ["failed", "processing"]}}
        upd = {"status": "pending", "error_message": "", "retry_count": 0, "next_retry_ts": 0}
        if target in ("both", "yt"):
            upd["yt_status"] = "pending"
            upd["yt_error"] = ""
        if target in ("both", "tg"):
            upd["tg_status"] = "pending"
            upd["tg_error"] = ""
        for entry in self.dbs:
            try:
                res = entry["db"].lectures.update_many(q, {"$set": upd})
                count += res.modified_count
            except Exception:
                continue
        ram_cache.invalidate_prefix("cv_")
        return count

    # =========================================================
    # 1-CLICK CHANNEL RESTORE QUEUE
    # =========================================================
    def create_restore_job(self, course_id, target_channel_id, subject_id="", target_topic_id=""):
        primary = self.get_primary_db()
        cid = str(course_id or "").strip()
        tch = str(target_channel_id or "").strip()
        if not primary or not cid or not tch:
            return None
        jid = f"rst_{int(time.time())}_{uuid.uuid4().hex[:5]}"
        now_str = now_ist_str()
        doc = {
            "job_id": jid,
            "course_id": cid,
            "subject_id": str(subject_id or "").strip(),
            "target_channel_id": tch,
            "target_topic_id": str(target_topic_id or "").strip(),
            "status": "pending",
            "done_count": 0,
            "total_count": 0,
            "error": "",
            "created_at": now_str,
            "updated_at": now_str,
            "ts": int(time.time())
        }
        primary["db"].restore_jobs.insert_one(doc)
        if subject_id:
            self.update_subject_settings(cid, subject_id, tg_channel_id=tch, tg_topic_id=target_topic_id)
        else:
            self.update_course_settings(cid, tg_channel_id=tch)
        ram_cache.invalidate_prefix("cv_summary")
        return _clean_doc(doc)

    def get_restore_jobs(self, limit=20):
        primary = self.get_primary_db()
        if not primary:
            return []
        try:
            return [_clean_doc(d) for d in primary["db"].restore_jobs.find().sort("ts", DESCENDING).limit(limit)]
        except Exception:
            return []

    def update_worker_heartbeat(self, payload):
        primary = self.get_primary_db()
        if not primary or not isinstance(payload, dict):
            return False
        doc = {
            "status": str(payload.get("status") or "ONLINE"),
            "current_task": str(payload.get("current_task") or "")[:200],
            "progress": int(payload.get("progress") or 0),
            "free_gb": payload.get("free_gb"),
            "battery_pct": payload.get("battery_pct"),
            "active_bot": str(payload.get("active_bot") or ""),
            "active_yt_project": str(payload.get("active_yt_project") or ""),
            "updated_at": now_ist_str(),
            "ts": int(time.time())
        }
        primary["db"].worker_status.update_one({"_id": "termux_archiver"}, {"$set": doc}, upsert=True)
        ram_cache.invalidate_prefix("cv_summary")
        return True

    def get_worker_heartbeat(self):
        primary = self.get_primary_db()
        if not primary:
            return {"online": False, "status": "OFFLINE"}
        doc = primary["db"].worker_status.find_one({"_id": "termux_archiver"})
        if not doc:
            return {"online": False, "status": "OFFLINE", "message": "Termux worker abhi tak connect nahi hua."}
        d = _clean_doc(doc)
        age = int(time.time()) - int(d.get("ts", 0))
        d["online"] = age <= 90
        d["seconds_ago"] = max(0, age)
        if not d["online"]:
            d["status"] = "OFFLINE"
        return d

    # =========================================================
    # FULL JSON BACKUP & RESTORE
    # =========================================================
    def export_full_json_backup(self):
        primary = self.get_primary_db()
        data = {
            "exported_at": now_ist_str(),
            "settings": self.get_all_settings(),
            "tg_bots": self.get_tg_bots(include_inactive=True),
            "yt_channels": [],
            "courses": [],
            "subjects": [],
            "topics": [],
            "lectures": []
        }
        if primary:
            data["yt_channels"] = [_clean_doc(d) for d in primary["db"].yt_channels.find()]
            data["courses"] = [_clean_doc(d) for d in primary["db"].courses.find()]
            data["subjects"] = [_clean_doc(d) for d in primary["db"].subjects.find()]
            data["topics"] = [_clean_doc(d) for d in primary["db"].topics.find()]
        for entry in self.dbs:
            try:
                for d in entry["db"].lectures.find():
                    data["lectures"].append(_clean_doc(d))
            except Exception:
                continue
        return data

    def import_full_json_backup(self, data):
        if not isinstance(data, dict):
            return {"ok": False, "message": "Invalid JSON backup"}
        primary = self.get_primary_db()
        if not primary:
            return {"ok": False, "message": "No primary DB"}
        counts = {"courses": 0, "subjects": 0, "topics": 0, "lectures": 0, "bots": 0}

        if isinstance(data.get("settings"), dict):
            self.update_settings(data["settings"])
        for b in (data.get("tg_bots") or []):
            if isinstance(b, dict) and b.get("token"):
                self.upsert_tg_bot(b.get("bot_id", ""), b.get("label", "TG Bot"), b["token"], b.get("active", True), b.get("order", 0))
                counts["bots"] += 1
        for yc in (data.get("yt_channels") or []):
            if isinstance(yc, dict) and yc.get("client_key"):
                d = dict(yc)
                d.pop("_id", None)
                primary["db"].yt_channels.update_one({"client_key": str(d["client_key"])}, {"$set": d}, upsert=True)
        for c in (data.get("courses") or []):
            if isinstance(c, dict) and c.get("course_id"):
                d = dict(c)
                d.pop("_id", None)
                primary["db"].courses.update_one({"course_id": str(d["course_id"])}, {"$set": d}, upsert=True)
                counts["courses"] += 1
        for s in (data.get("subjects") or []):
            if isinstance(s, dict) and s.get("course_id") and s.get("subject_id"):
                d = dict(s)
                d.pop("_id", None)
                primary["db"].subjects.update_one(
                    {"course_id": str(d["course_id"]), "subject_id": str(d["subject_id"])},
                    {"$set": d}, upsert=True
                )
                counts["subjects"] += 1
        for t in (data.get("topics") or []):
            if isinstance(t, dict) and t.get("course_id") and t.get("subject_id") and t.get("topic_id"):
                d = dict(t)
                d.pop("_id", None)
                primary["db"].topics.update_one(
                    {"course_id": str(d["course_id"]), "subject_id": str(d["subject_id"]), "topic_id": str(d["topic_id"])},
                    {"$set": d}, upsert=True
                )
                counts["topics"] += 1

        shard = self.pick_best_shard() or primary
        for l in (data.get("lectures") or []):
            if isinstance(l, dict) and l.get("lecture_id"):
                d = dict(l)
                d.pop("_id", None)
                lid = str(d["lecture_id"])
                target = self._find_lecture_shard(lid) or shard
                target["db"].lectures.update_one({"lecture_id": lid}, {"$set": d}, upsert=True)
                counts["lectures"] += 1

        ram_cache.invalidate_prefix("cv_")
        return {"ok": True, "restored": counts}

    # =========================================================
    # DIRECT SUMMARY
    # =========================================================
    def get_direct_summary(self):
        cached = ram_cache.get("cv_summary:main")
        if cached is not None:
            return cached

        primary = self.get_primary_db()
        total_courses = total_subjects = total_topics = 0
        courses_thumbs_ready = subjects_logos_ready = 0
        tg_bots_total = tg_bots_active = active_restore_jobs = 0

        if primary:
            try:
                total_courses = primary["db"].courses.count_documents({})
                courses_thumbs_ready = primary["db"].courses.count_documents({"drive_thumb_id": {"$ne": ""}})
                total_subjects = primary["db"].subjects.count_documents({})
                subjects_logos_ready = primary["db"].subjects.count_documents({"drive_logo_id": {"$ne": ""}})
                total_topics = primary["db"].topics.count_documents({})
                tg_bots_total = primary["db"].tg_bots.count_documents({})
                tg_bots_active = primary["db"].tg_bots.count_documents({"active": {"$ne": False}})
                active_restore_jobs = primary["db"].restore_jobs.count_documents({"status": {"$in": ["pending", "running"]}})
            except Exception:
                pass

        total_lectures = yt_ready = pdf_ready = thumbs_ready = pending = failed = processing = completed = 0
        yt_pending = yt_failed = 0
        tg_ready = tg_pending = tg_failed = tg_pdf_ready = 0
        per_shard = []
        any_space = False

        for entry in self.dbs:
            db = entry["db"]
            try:
                l_cnt = db.lectures.count_documents({})
                y_cnt = db.lectures.count_documents({"yt_video_id": {"$ne": ""}})
                y_fail = db.lectures.count_documents({"yt_status": "failed"})
                y_pend = db.lectures.count_documents({"yt_video_id": {"$in": ["", None]}, "yt_status": {"$nin": ["failed", "skipped"]}})

                t_vid = db.lectures.count_documents({"tg_video_msg_id": {"$ne": ""}})
                t_fail = db.lectures.count_documents({"tg_status": "failed"})
                t_pend = db.lectures.count_documents({"tg_video_msg_id": {"$in": ["", None]}, "tg_status": {"$nin": ["failed", "skipped"]}})
                t_pdf = db.lectures.count_documents({"$or": [{"tg_pdf1_msg_id": {"$ne": ""}}, {"tg_pdf2_msg_id": {"$ne": ""}}]})

                p_cnt = db.lectures.count_documents({"$or": [{"drive_pdf1_id": {"$ne": ""}}, {"drive_pdf2_id": {"$ne": ""}}]})
                th_cnt = db.lectures.count_documents({"drive_thumb_id": {"$ne": ""}})
                comp_cnt = db.lectures.count_documents({"status": "completed"})
                pen_cnt = db.lectures.count_documents({"status": "pending"})
                fail_cnt = db.lectures.count_documents({"status": "failed"})
                proc_cnt = db.lectures.count_documents({"status": "processing"})
                mb = self.get_db_size_mb(entry)
                is_full = mb >= config.MAX_COURSE_DB_SIZE_MB
                if not is_full:
                    any_space = True

                total_lectures += l_cnt
                yt_ready += y_cnt
                yt_pending += y_pend
                yt_failed += y_fail
                tg_ready += t_vid
                tg_pending += t_pend
                tg_failed += t_fail
                tg_pdf_ready += t_pdf
                pdf_ready += p_cnt
                thumbs_ready += th_cnt
                completed += comp_cnt
                pending += pen_cnt
                failed += fail_cnt
                processing += proc_cnt

                per_shard.append({
                    "label": entry["label"],
                    "lectures": l_cnt,
                    "yt_ready": y_cnt,
                    "tg_ready": t_vid,
                    "size_mb": mb,
                    "max_mb": config.MAX_COURSE_DB_SIZE_MB,
                    "is_full": is_full
                })
            except Exception:
                per_shard.append({"label": entry["label"], "error": True})

        yt_pct = int((yt_ready / total_lectures) * 100) if total_lectures else 0
        tg_pct = int((tg_ready / total_lectures) * 100) if total_lectures else 0
        all_settings = self.get_all_settings()

        summary = {
            "connected_dbs": len(self.dbs),
            "storage_full": (len(self.dbs) > 0 and not any_space),
            "max_mb_per_db": config.MAX_COURSE_DB_SIZE_MB,
            "total_courses": total_courses,
            "courses_thumbs_ready": courses_thumbs_ready,
            "total_subjects": total_subjects,
            "subjects_logos_ready": subjects_logos_ready,
            "total_topics": total_topics,
            "total_lectures": total_lectures,
            "completed_lectures": completed,
            "yt_ready": yt_ready,
            "tg_ready": tg_ready,
            "tg_pdf_ready": tg_pdf_ready,
            "pdf_ready": pdf_ready,
            "thumbs_ready": thumbs_ready,
            "pending_queue": pending,
            "processing_now": processing,
            "failed_queue": failed,
            "yt_stats": {
                "completed": yt_ready,
                "pending": yt_pending,
                "failed": yt_failed,
                "progress_pct": yt_pct
            },
            "tg_stats": {
                "completed": tg_ready,
                "pending": tg_pending,
                "failed": tg_failed,
                "progress_pct": tg_pct
            },
            "tg_bots_total": tg_bots_total,
            "tg_bots_active": tg_bots_active,
            "active_restore_jobs": active_restore_jobs,
            "worker_control": all_settings.get("worker_control", {}),
            "nightly_scan": all_settings.get("nightly_scan", {}),
            "quota_reset": get_next_yt_api_quota_reset(),
            "per_shard": per_shard,
            "worker": self.get_worker_heartbeat(),
            "ram_cache": ram_cache.stats(),
            "updated_at": now_ist_str()
        }
        ram_cache.set("cv_summary:main", summary, ttl_sec=15)
        return summary


course_vault_db = CourseVaultDB()
