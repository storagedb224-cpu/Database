import base64
import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import config
from course_vault_db import course_vault_db

IST = timezone(timedelta(hours=5, minutes=30))
APPX_AES_KEY = b"638udh3829162018"
FALLBACK_DEVICE_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "rwa-course-vault-scanner"))


def _now_ist():
    return datetime.now(IST)


def _now_ist_str():
    return _now_ist().strftime("%d-%m-%Y %I:%M:%S %p")


def clean_jwt_token(raw_token):
    t = str(raw_token or "").strip().strip('"').strip("'")
    t = re.sub(r"^(Authorization:\s*|Bearer\s+)", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s+", "", t)
    return t


def _decode_jwt_payload(jwt_str):
    try:
        tok = clean_jwt_token(jwt_str)
        parts = tok.split(".")
        if len(parts) < 2:
            return {}
        b64 = parts[1].replace("-", "+").replace("_", "/")
        b64 += "=" * (-len(b64) % 4)
        return json.loads(base64.b64decode(b64).decode("utf-8", errors="ignore"))
    except Exception:
        return {}


def is_new_server_jwt(jwt_str):
    payload = _decode_jwt_payload(jwt_str)
    if not isinstance(payload, dict) or not payload:
        return False
    return bool(payload.get("sub") or payload.get("did") or payload.get("sid"))


def is_jwt_expired(jwt_str, grace_seconds=30):
    payload = _decode_jwt_payload(jwt_str)
    if not isinstance(payload, dict) or not payload.get("exp"):
        return False
    try:
        return (time.time() + grace_seconds) >= float(payload["exp"])
    except Exception:
        return False


def get_jwt_expiry_info(jwt_str):
    payload = _decode_jwt_payload(jwt_str)
    if not isinstance(payload, dict) or not payload.get("exp"):
        return {"expired": False, "expires_ist": "No Expiry", "remaining_text": "Active"}
    try:
        exp_ts = int(float(payload["exp"]))
        now_ts = int(time.time())
        exp_ist = datetime.fromtimestamp(exp_ts, IST).strftime("%d-%m-%Y %I:%M %p IST")
        if now_ts >= exp_ts:
            return {"expired": True, "expires_ist": exp_ist, "remaining_text": "Expired"}
        rem = exp_ts - now_ts
        days, rem = divmod(rem, 86400)
        hrs, rem = divmod(rem, 3600)
        mins = rem // 60
        rem_txt = f"{days}d {hrs}h" if days > 0 else f"{hrs}h {mins}m"
        return {"expired": False, "expires_ist": exp_ist, "remaining_text": rem_txt}
    except Exception:
        return {"expired": False, "expires_ist": "--", "remaining_text": "Active"}


def extract_uid_from_jwt(jwt_str):
    tok = clean_jwt_token(jwt_str)
    payload = _decode_jwt_payload(tok)
    if not isinstance(payload, dict):
        return ""
    for k in ("sub", "id", "userid", "user_id"):
        if payload.get(k):
            return str(payload[k]).strip()
    if payload.get("session"):
        nested = _decode_jwt_payload(str(payload["session"]))
        for k in ("sub", "id", "userid", "user_id"):
            if nested.get(k):
                return str(nested[k]).strip()
    return ""


def extract_did_from_jwt(jwt_str):
    payload = _decode_jwt_payload(jwt_str)
    if isinstance(payload, dict) and payload.get("did"):
        return str(payload["did"]).strip()
    return FALLBACK_DEVICE_ID


def build_v1_headers(token="", extra_headers=None, cookie_str=""):
    tok = clean_jwt_token(token)
    did = extract_did_from_jwt(tok) if tok else FALLBACK_DEVICE_ID
    headers = {
        "Accept": "application/json",
        "x-device-id": did,
        "x-device-hw-id": did,
        "x-platform": "web",
        "x-os-version": "Android 13",
        "x-device-model": "Chrome 126",
        "x-app-version": "0.1.0",
        "x-app-build": "web",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if cookie_str:
        headers["x-rwa-cookie"] = cookie_str
    if isinstance(extra_headers, dict):
        headers.update(extra_headers)
    return headers


def decrypt_appx_str(enc_str):
    if not enc_str or not isinstance(enc_str, str):
        return ""
    s = enc_str.strip()
    if s.startswith("http"):
        return s.replace("\\/", "/")
    if ":" not in s:
        return s.replace("\\/", "/")
    try:
        cipher_b64, iv_b64 = s.split(":", 1)
        cipher_b64 = cipher_b64.replace("\\/", "/").strip()
        iv_b64 = iv_b64.strip()
        cipher_b64 += "=" * (-len(cipher_b64) % 4)
        iv_b64 += "=" * (-len(iv_b64) % 4)
        ct = base64.b64decode(cipher_b64)
        iv = base64.b64decode(iv_b64)
        cipher = Cipher(algorithms.AES(APPX_AES_KEY), modes.CBC(iv))
        dec = cipher.decryptor()
        padded = dec.update(ct) + dec.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        cleaned = re.sub(r"[\x00-\x1F\x7F]", "", plain.decode("utf-8", errors="ignore")).strip()
        return cleaned.replace("\\/", "/")
    except Exception:
        return ""


def resolve_pdf_url(enc_pdf, signed_pdf=""):
    dec = decrypt_appx_str(enc_pdf)
    if dec.startswith("http"):
        return dec
    if signed_pdf and str(signed_pdf).startswith("http"):
        return str(signed_pdf).replace("\\/", "/").strip()
    if signed_pdf and "URLPrefix=" in str(signed_pdf):
        try:
            b64 = str(signed_pdf).split("URLPrefix=")[1].split("&")[0].split("~")[0]
            b64 += "=" * (-len(b64) % 4)
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore").strip()
            if decoded.startswith("http"):
                return decoded
        except Exception:
            pass
    return dec or ""


def pick_best_video_url(item, preferred_quality="best"):
    """Handles New RWA v1 `video.url` + multi-quality preference (best/1080p/720p/480p/360p)."""
    if not isinstance(item, dict):
        return ""

    pref = str(preferred_quality or "best").lower().strip()
    candidates = []

    def _score_url(u, qual_hint=""):
        qual = str(qual_hint or "").lower()
        u_low = u.lower()
        score = 10
        if "1080" in qual or "1080p" in u_low or "fhd" in qual:
            score = 90
        elif "720" in qual or "720p" in u_low or "hd" in qual:
            score = 70
        elif "480" in qual or "480p" in u_low:
            score = 45
        elif "360" in qual or "360p" in u_low:
            score = 25
        elif "240" in qual or "240p" in u_low:
            score = 12

        if pref != "best" and (pref in qual or pref in u_low):
            score += 200

        if "master.m3u8" in u_low or "playlist.m3u8" in u_low:
            score += 15
        elif ".m3u8" in u_low:
            score += 10
        elif ".mp4" in u_low:
            score += 8
        return score

    # 1. New RWA Server v1 primary format: { "video": { "url": "https://..." } }
    v_obj = item.get("video")
    if isinstance(v_obj, dict) and v_obj.get("url"):
        u = decrypt_appx_str(str(v_obj.get("url")))
        if u.startswith("http") and "playlist_eof.m3u8" not in u:
            candidates.append((_score_url(u, v_obj.get("quality", "")), u))
    elif isinstance(v_obj, str) and v_obj.strip():
        u = decrypt_appx_str(v_obj)
        if u.startswith("http") and "playlist_eof.m3u8" not in u:
            candidates.append((_score_url(u), u))

    # 2. Fallback for quality arrays / encrypted_links
    for key in ("videos", "qualities", "encrypted_links", "livestream_links", "download_links"):
        arr = item.get(key) or []
        if isinstance(arr, list):
            for entry in arr:
                if not isinstance(entry, dict):
                    continue
                u = decrypt_appx_str(str(entry.get("url") or entry.get("path") or ""))
                if u.startswith("http") and "playlist_eof.m3u8" not in u:
                    qual = str(entry.get("quality") or entry.get("label") or "")
                    candidates.append((_score_url(u, qual), u))

    dec_file = decrypt_appx_str(str(item.get("file_link") or item.get("url") or ""))
    if dec_file:
        if dec_file.startswith("http") and "playlist_eof.m3u8" not in dec_file:
            candidates.append((_score_url(dec_file), dec_file))
        elif not dec_file.startswith("http") and 10 <= len(dec_file) <= 15:
            candidates.append((10, dec_file))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def _extract_date_yyyy_mm_dd(raw_dt):
    s = str(raw_dt or "").strip()
    if not s:
        return ""
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_dmy = re.search(r"(\d{2})[-/](\d{2})[-/](\d{4})", s)
    if m_dmy:
        return f"{m_dmy.group(3)}-{m_dmy.group(2)}-{m_dmy.group(1)}"
    return ""


class CourseMetadataScanner:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread = None
        self._stop_flag = False
        self.alert_callback = None
        self.state = self._make_idle_state()
        self._cloud_tokens_cache = []
        self._cloud_tokens_at = 0
        self._pending_otps = {}
        self._alerted_expired_uids = set()

    def _make_idle_state(self):
        return {
            "running": False,
            "status": "IDLE",
            "mode": "none",
            "scan_target": "both",
            "started_at": "",
            "finished_at": "",
            "current_phase": "Saved Token select karein ya naya Token/Login verify karein",
            "current_course": "",
            "current_subject": "",
            "courses_total": 0,
            "courses_done": 0,
            "subjects_found": 0,
            "topics_found": 0,
            "lectures_found": 0,
            "new_lectures_queued": 0,
            "requeued_missing": 0,
            "db_audit_requeued": 0,
            "existing_skipped": 0,
            "video_skipped_count": 0,
            "date_filtered_skipped": 0,
            "errors": 0,
            "progress_percent": 0,
            "logs": []
        }

    def _log(self, msg):
        line = f"[{_now_ist().strftime('%I:%M:%S %p')}] {msg}"
        with self._lock:
            self.state["logs"].insert(0, line)
            self.state["logs"] = self.state["logs"][:70]
        print(f"🎓 [CourseScanner v1] {msg}")

    def _notify(self, text):
        if callable(self.alert_callback):
            try:
                self.alert_callback(text)
            except Exception:
                pass

    def _alert_token_expired_once(self, uid, label=""):
        today_tag = f"{_now_ist().strftime('%Y-%m-%d')}:{uid}"
        if today_tag in self._alerted_expired_uids:
            return
        ns = course_vault_db.get_all_settings().get("nightly_scan", {})
        if not ns.get("notify_token_expiry", True):
            return
        self._alerted_expired_uids.add(today_tag)
        self._notify(
            f"⚠️ <b>RWA v1 Scanner Token Expired!</b>\n"
            f"👤 Account : <b>{label or 'User'}</b> (UID: <code>{uid}</code>)\n"
            f"📌 Admin Panel → <b>Token &amp; Scan</b> mein jaakar Password/OTP se fresh login karein."
        )

    def get_status(self):
        with self._lock:
            return dict(self.state)

    def _fetch_rwa(self, endpoint, token="", uid=""):
        """Fetches New RWA v1 API directly first, then auto-falls back to Cloudflare Worker /api?url=."""
        url = endpoint if str(endpoint).startswith("http") else f"{config.RWA_API_BASE}{endpoint}"
        headers = build_v1_headers(token)
        last_err = ""

        try:
            r = requests.get(url, headers=headers, timeout=15)
            if r.ok:
                return r.json()
            last_err = f"Direct HTTP {r.status_code}"
            if r.status_code == 401 and uid:
                self._alert_token_expired_once(uid)
        except Exception as e:
            last_err = f"DirectErr: {str(e)[:50]}"

        if config.WORKER_PROXY_URL:
            try:
                wurl = f"{config.WORKER_PROXY_URL}{quote(url, safe='')}"
                r = requests.get(wurl, headers=headers, timeout=18)
                if r.ok:
                    return r.json()
                if r.status_code == 401 and uid:
                    self._alert_token_expired_once(uid)
                self._log(f"⚠️ Fetch failed {endpoint} ({last_err} | Worker HTTP {r.status_code})")
            except Exception as e:
                self._log(f"⚠️ Fetch failed {endpoint} ({last_err} | WorkerErr: {str(e)[:50]})")
        else:
            self._log(f"⚠️ Fetch failed {endpoint} ({last_err})")
        return None

    def _post_rwa_auth(self, target_url, body_dict, cookie_map=None):
        """Posts JSON to New RWA Auth endpoints via Cloudflare Worker proxy with cookie persistence."""
        if cookie_map is None:
            cookie_map = {"base_url": "https%3A%2F%2Frozgarapinew.teachx.in%2F"}
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_map.items() if k and v)
        headers = build_v1_headers("", {"Content-Type": "application/json"}, cookie_str=cookie_str)
        body_json = json.dumps(body_dict or {})

        def _merge_cookies(resp_headers):
            sc = resp_headers.get("x-rwa-set-cookie") or resp_headers.get("Set-Cookie") or ""
            for pair in str(sc).split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k and v and k.lower() not in ("path", "domain", "expires", "max-age", "samesite", "httponly", "secure"):
                        cookie_map[k] = v

        if config.WORKER_PROXY_URL:
            try:
                wurl = f"{config.WORKER_PROXY_URL}{quote(target_url, safe='')}"
                r = requests.post(wurl, headers=headers, data=body_json, timeout=18)
                _merge_cookies(r.headers)
                try:
                    data = r.json()
                except Exception:
                    data = {"raw": r.text[:200]}
                return r.ok, r.status_code, data, cookie_map
            except Exception:
                pass

        try:
            r = requests.post(target_url, headers=headers, data=body_json, timeout=18)
            _merge_cookies(r.headers)
            try:
                data = r.json()
            except Exception:
                data = {"raw": r.text[:200]}
            return r.ok, r.status_code, data, cookie_map
        except Exception as e:
            return False, 0, {"message": str(e)[:120]}, cookie_map

    # =========================================================
    # DIRECT RWA v1 PASSWORD & OTP LOGIN FROM ADMIN PANEL
    # =========================================================
    def login_with_password(self, identifier, password, label=""):
        ident = str(identifier or "").strip()
        pwd = str(password or "").strip()
        if not ident or not pwd:
            return {"ok": False, "message": "Phone/Email aur Password dono dalein."}
        if "@" not in ident:
            ident = re.sub(r"^\+91", "", ident).replace(" ", "")

        auth_base = getattr(config, "RWA_WEB_AUTH_BASE", "https://rojgarwithankit.co.in")
        ok1, st1, d1, cmap = self._post_rwa_auth(
            f"{auth_base}/api/app-session/start",
            {"identifier": ident, "supports": ["old_password"]}
        )
        if ok1 and isinstance(d1, dict) and d1.get("next") == "otp":
            return {"ok": False, "message": "Is account par Password set nahi hai — OTP Login tab use karein."}

        ok2, st2, d2, _ = self._post_rwa_auth(
            f"{auth_base}/api/app-session/password",
            {"identifier": ident, "password": pwd},
            cookie_map=cmap
        )
        access_tok = ""
        if isinstance(d2, dict):
            access_tok = clean_jwt_token(
                d2.get("accessToken") or (d2.get("session") or {}).get("accessToken") or ""
            )

        if not ok2 or not access_tok:
            err_msg = ""
            if isinstance(d2, dict):
                err_msg = (d2.get("error") or {}).get("message") or d2.get("message") or ""
            return {"ok": False, "message": f"Login failed ({err_msg or f'HTTP {st2}'})."}

        ver = self.verify_token_and_fetch_courses(access_tok)
        if not ver.get("ok"):
            return ver

        final_label = str(label or "").strip() or ver.get("user_name") or f"User #{ver['user_id']}"
        course_vault_db.upsert_scanner_token(ver["user_id"], access_tok, final_label)
        return {
            **ver,
            "token": access_tok,
            "user_name": final_label,
            "message": f"✅ Password Login & Saved ({final_label})! {len(ver.get('courses', []))} course(s) mile."
        }

    def send_login_otp(self, phone):
        ph = re.sub(r"^\+91", "", str(phone or "").strip()).replace(" ", "")
        if len(ph) < 10:
            return {"ok": False, "message": "Sahi 10-digit mobile number dalein."}

        auth_base = getattr(config, "RWA_WEB_AUTH_BASE", "https://rojgarwithankit.co.in")
        _, _, _, cmap = self._post_rwa_auth(
            f"{auth_base}/api/app-session/start",
            {"identifier": ph, "supports": ["old_password"]}
        )
        ok, st, data, cmap = self._post_rwa_auth(
            f"{auth_base}/api/app-session/otp-send",
            {"phone": ph, "purpose": "login"},
            cookie_map=cmap
        )
        req_id = str((data or {}).get("otpRequestId") or "").strip() if isinstance(data, dict) else ""
        if ok and req_id:
            self._pending_otps[req_id] = {
                "phone": ph,
                "cookie_map": cmap,
                "ts": time.time()
            }
            return {
                "ok": True,
                "otp_request_id": req_id,
                "masked_phone": (data or {}).get("maskedPhone") or ph,
                "message": f"✅ OTP bhej diya gaya hai ({(data or {}).get('maskedPhone') or ph})!"
            }

        err_msg = ""
        if isinstance(data, dict):
            err_msg = (data.get("error") or {}).get("message") or data.get("message") or ""
        return {"ok": False, "message": f"OTP send failed ({err_msg or f'HTTP {st}'})."}

    def verify_login_otp(self, otp_request_id, code, label=""):
        req_id = str(otp_request_id or "").strip()
        otp_code = str(code or "").strip()
        sess = self._pending_otps.get(req_id)
        if not sess:
            return {"ok": False, "message": "OTP session expire ho gaya hai, dobara Send OTP karein."}
        if not otp_code:
            return {"ok": False, "message": "SMS mein aaya OTP enter karein."}

        auth_base = getattr(config, "RWA_WEB_AUTH_BASE", "https://rojgarwithankit.co.in")
        ok, st, data, _ = self._post_rwa_auth(
            f"{auth_base}/api/app-session/otp-verify",
            {"otpRequestId": req_id, "code": otp_code},
            cookie_map=sess["cookie_map"]
        )
        access_tok = ""
        if isinstance(data, dict):
            access_tok = clean_jwt_token(
                (data.get("session") or {}).get("accessToken") or data.get("accessToken") or ""
            )

        if not ok or not access_tok:
            err_msg = ""
            if isinstance(data, dict):
                err_msg = (data.get("error") or {}).get("message") or data.get("message") or ""
            return {"ok": False, "message": f"OTP verify failed ({err_msg or f'HTTP {st}'})."}

        self._pending_otps.pop(req_id, None)
        ver = self.verify_token_and_fetch_courses(access_tok)
        if not ver.get("ok"):
            return ver

        final_label = str(label or "").strip() or ver.get("user_name") or f"User #{ver['user_id']}"
        course_vault_db.upsert_scanner_token(ver["user_id"], access_tok, final_label)
        return {
            **ver,
            "token": access_tok,
            "user_name": final_label,
            "message": f"✅ OTP Verified & Saved ({final_label})! {len(ver.get('courses', []))} course(s) mile."
        }

    # =========================================================
    # SAVED TOKENS LIST, CLOUD SYNC & 1-CLICK COURSE LOADER
    # =========================================================
    def get_tokens_with_status(self):
        raw_list = course_vault_db.get_scanner_tokens()
        enriched = []
        for t in raw_list:
            tok = clean_jwt_token(t.get("token"))
            uid = str(t.get("user_id") or "").strip() or extract_uid_from_jwt(tok)
            is_v1 = is_new_server_jwt(tok)
            exp_info = get_jwt_expiry_info(tok) if is_v1 else {
                "expired": True,
                "expires_ist": "Old TeachX Token",
                "remaining_text": "Legacy"
            }
            preview = f"{tok[:22]}...{tok[-10:]}" if len(tok) > 36 else tok
            enriched.append({
                "user_id": uid,
                "label": t.get("label") or f"User #{uid}",
                "source": t.get("source", "db"),
                "added_at": t.get("added_at", ""),
                "token_preview": preview,
                "is_v1": is_v1,
                "expired": bool(exp_info["expired"]),
                "expires_ist": exp_info["expires_ist"],
                "remaining_text": exp_info["remaining_text"]
            })
        return enriched

    def sync_tokens_from_cloud_db(self):
        api_url = getattr(config, "BOT_TOKENS_API_URL", "").strip()
        if not api_url:
            return {"ok": False, "message": "BOT_TOKENS_API_URL configure nahi hai."}
        try:
            r = requests.get(api_url, timeout=12)
            if not r.ok:
                return {"ok": False, "message": f"Cloud Server HTTP {r.status_code}"}
            j = r.json()
            raw_arr = j if isinstance(j, list) else (j.get("tokens") or j.get("data") or [])
            imported = 0
            skipped_exp = 0
            skipped_leg = 0
            for idx, item in enumerate(raw_arr):
                raw_tok = clean_jwt_token(
                    item if isinstance(item, str) else (
                        item.get("token") or item.get("jwt_token") or item.get("jwt") or item.get("accessToken") or ""
                    )
                )
                if not raw_tok:
                    continue
                if not is_new_server_jwt(raw_tok):
                    skipped_leg += 1
                    continue
                if is_jwt_expired(raw_tok):
                    skipped_exp += 1
                    continue
                uid = ""
                lbl = ""
                if isinstance(item, dict):
                    uid = str(item.get("user_id") or item.get("userId") or item.get("id") or "").strip()
                    lbl = str(item.get("name") or item.get("label") or "").strip()
                uid = uid or extract_uid_from_jwt(raw_tok)
                if not uid:
                    continue
                course_vault_db.upsert_scanner_token(uid, raw_tok, lbl or f"Cloud Account #{uid}")
                imported += 1

            return {
                "ok": True,
                "imported": imported,
                "skipped_expired": skipped_exp,
                "skipped_legacy": skipped_leg,
                "message": f"✅ {imported} active v1 token(s) import hue! ({skipped_exp} expired, {skipped_leg} old TeachX skipped)"
            }
        except Exception as e:
            return {"ok": False, "message": f"Cloud Sync Error: {str(e)[:100]}"}

    def load_courses_for_saved_token(self, user_id):
        saved = course_vault_db.get_scanner_token_by_uid(user_id)
        if not saved or not saved.get("token"):
            return {"ok": False, "message": f"UID #{user_id} ka token database mein nahi mila."}
        tok = clean_jwt_token(saved["token"])
        res = self.verify_token_and_fetch_courses(tok, explicit_uid=str(user_id))
        if not res.get("ok"):
            self._alert_token_expired_once(str(user_id), saved.get("label", ""))
            return res
        res["token"] = tok
        res["user_name"] = saved.get("label") or res.get("user_name")
        return res

    def _fetch_paginated_items(self, base_endpoint, token, uid="", max_pages=15):
        items = []
        cursor = None
        for _ in range(max_pages):
            sep = "&" if "?" in base_endpoint else "?"
            ep = f"{base_endpoint}{sep}cursor={quote(str(cursor), safe='')}" if cursor else base_endpoint
            res = self._fetch_rwa(ep, token, uid)
            if not isinstance(res, dict) or not isinstance(res.get("items"), list):
                break
            items.extend(res["items"])
            nxt = res.get("nextCursor")
            if not nxt:
                break
            cursor = nxt
        return items

    def _get_cloud_fallback_tokens(self):
        api_url = getattr(config, "BOT_TOKENS_API_URL", "").strip()
        if not api_url:
            return []
        if self._cloud_tokens_cache and (time.time() - self._cloud_tokens_at) < 120:
            return self._cloud_tokens_cache
        try:
            r = requests.get(api_url, timeout=10)
            if not r.ok:
                return self._cloud_tokens_cache
            j = r.json()
            raw_arr = j if isinstance(j, list) else (j.get("tokens") or j.get("data") or [])
            out = []
            seen = set()
            for t in raw_arr:
                raw_tok = clean_jwt_token(
                    t if isinstance(t, str) else (
                        t.get("token") or t.get("jwt_token") or t.get("jwt") or t.get("accessToken") or ""
                    )
                )
                if not raw_tok or raw_tok in seen or not is_new_server_jwt(raw_tok) or is_jwt_expired(raw_tok):
                    continue
                seen.add(raw_tok)
                out.append({
                    "user_id": extract_uid_from_jwt(raw_tok),
                    "token": raw_tok,
                    "source": "cloud_db"
                })
            self._cloud_tokens_cache = out
            self._cloud_tokens_at = time.time()
            return out
        except Exception:
            return self._cloud_tokens_cache

    def _fetch_courses_for_token(self, tok, uid):
        """Fetches all purchased courses using New RWA v1 /me/purchases + /me/course-ids."""
        purchases_json = self._fetch_rwa("/api/v1/app/me/purchases", tok, uid)
        owned_ids_json = self._fetch_rwa("/api/v1/app/me/course-ids", tok, uid)

        owned_ids = []
        if isinstance(owned_ids_json, dict) and isinstance(owned_ids_json.get("ids"), list):
            owned_ids = [str(x).strip() for x in owned_ids_json["ids"] if str(x).strip()]
        owned_set = set(owned_ids)

        items = []
        if isinstance(purchases_json, dict) and isinstance(purchases_json.get("items"), list):
            items = purchases_json["items"]

        courses_map = {}
        seen_ids = set()

        for item in items:
            if not isinstance(item, dict):
                continue
            p = item.get("product")
            if not isinstance(p, dict) or p.get("type") != "course":
                continue
            cid = str(p.get("appId") or p.get("id") or "").strip()
            if not cid:
                continue
            seen_ids.add(cid)
            if p.get("id"):
                seen_ids.add(str(p.get("id")).strip())

            is_active = (not item.get("isExpired")) if not owned_set else (cid in owned_set or str(p.get("id") or "") in owned_set)
            is_expired = bool(item.get("isExpired")) and not is_active

            entry = {
                "id": cid,
                "course_id": cid,
                "slug": str(p.get("slug") or ""),
                "course_name": str(p.get("title") or f"Batch #{cid}").strip(),
                "exam_logo": str(p.get("thumbnailUrl") or "").replace("\\/", "/").strip(),
                "test_series_id": "",
                "isExpired": is_expired
            }
            existing = courses_map.get(cid)
            if not existing or (existing.get("isExpired") and not is_expired):
                courses_map[cid] = entry

        for oid in owned_ids:
            if oid in seen_ids or oid in courses_map:
                continue
            c = self._fetch_rwa(f"/api/v1/digital-courses/paid-courses/{oid}", tok, uid)
            if not isinstance(c, dict) or not c.get("id"):
                c = self._fetch_rwa(f"/api/v1/digital-courses/paid-courses/owned/{oid}", tok, uid)
            c = c if isinstance(c, dict) else {}
            cid = str(c.get("id") or oid).strip()
            courses_map[cid] = {
                "id": cid,
                "course_id": cid,
                "slug": str(c.get("slug") or ""),
                "course_name": str(c.get("title") or f"Batch #{cid}").strip(),
                "exam_logo": str(c.get("thumbnailUrl") or "").replace("\\/", "/").strip(),
                "test_series_id": "",
                "isExpired": False
            }

        out = list(courses_map.values())
        out.sort(key=lambda x: (1 if x.get("isExpired") else 0))
        return out

    def fetch_fresh_links_for_lecture(self, course_id, lecture_id, preferred_quality="best"):
        """Fetches fresh video & PDF URLs from New RWA v1 /lessons/{lecture_id}/access."""
        lid = str(lecture_id or "").strip()
        if not lid:
            return {"source_video_url": "", "source_pdf1_url": "", "source_pdf2_url": ""}

        ep = f"/api/v1/digital-courses/paid-courses/lessons/{lid}/access"

        candidates = []
        seen = set()
        for src_list in (course_vault_db.get_scanner_tokens(), self._get_cloud_fallback_tokens()):
            for tk in src_list:
                tok = clean_jwt_token(tk.get("token"))
                if not tok or tok in seen or not is_new_server_jwt(tok):
                    continue
                seen.add(tok)
                candidates.append((0 if not is_jwt_expired(tok) else 1, tok, str(tk.get("user_id") or "")))

        candidates.sort(key=lambda x: x[0])

        for _, tok, uid in candidates:
            access_data = self._fetch_rwa(ep, tok, uid)
            if not isinstance(access_data, dict):
                continue

            vid = pick_best_video_url(access_data, preferred_quality=preferred_quality)
            pdfs = access_data.get("pdfs") if isinstance(access_data.get("pdfs"), list) else []
            p1 = resolve_pdf_url(pdfs[0].get("url"), pdfs[0].get("url")) if len(pdfs) >= 1 and isinstance(pdfs[0], dict) else ""
            p2 = resolve_pdf_url(pdfs[1].get("url"), pdfs[1].get("url")) if len(pdfs) >= 2 and isinstance(pdfs[1], dict) else ""

            if vid or p1 or p2:
                return {
                    "source_video_url": vid,
                    "source_pdf1_url": p1,
                    "source_pdf2_url": p2
                }

        return {"source_video_url": "", "source_pdf1_url": "", "source_pdf2_url": ""}

    def verify_token_and_fetch_courses(self, raw_token, explicit_uid=""):
        tok = clean_jwt_token(raw_token)
        if not tok or "." not in tok:
            return {"ok": False, "message": "Invalid JWT token format!"}

        if not is_new_server_jwt(tok):
            return {
                "ok": False,
                "message": "Yeh purane TeachX server ka token hai! Naye RWA v1 server ka Bearer Token paste karein."
            }

        if is_jwt_expired(tok):
            return {
                "ok": False,
                "message": "Yeh RWA v1 token expire ho chuka hai! Fresh token paste karein."
            }

        uid = str(explicit_uid or "").strip() or extract_uid_from_jwt(tok)
        if not uid:
            return {"ok": False, "message": "Token se User-ID (sub) nahi nikla. Sahi Bearer JWT paste karein."}

        prof = self._fetch_rwa("/api/v1/app/me", tok, uid)
        if not isinstance(prof, dict) or not (prof.get("id") or prof.get("fullName") or prof.get("phone")):
            return {
                "ok": False,
                "user_id": uid,
                "message": "Token verify nahi hua (Expired ya Rejected by New Server v1)."
            }

        uid = str(prof.get("id") or uid).strip()
        user_name = str(prof.get("fullName") or prof.get("name") or f"User #{uid}").strip()
        courses = self._fetch_courses_for_token(tok, uid)

        return {
            "ok": True,
            "user_id": uid,
            "user_name": user_name,
            "courses": courses,
            "message": f"v1 Token Verified ({user_name})! {len(courses)} purchased course(s) mile."
        }

    def start_scan(self, mode="manual", target_course_id="", override_token=None, scan_target="both"):
        clean_target = scan_target if scan_target in ("both", "only_yt", "only_tg") else "both"
        target_label = {"both": "YT + TG", "only_yt": "ONLY YT", "only_tg": "ONLY TG"}[clean_target]

        with self._lock:
            if self.state["running"]:
                return False, "Course metadata scan pehle se chal raha hai!"
            if not course_vault_db.has_available_storage():
                self.state["status"] = "PAUSED_STORAGE_FULL"
                return False, f"All Course DBs reached {config.MAX_COURSE_DB_SIZE_MB} MB limit!"

            if override_token and override_token.get("token"):
                tok = clean_jwt_token(override_token["token"])
                if not is_new_server_jwt(tok):
                    return False, "Selected token purane TeachX server ka hai! Naya v1 Bearer token verify karein."
                if is_jwt_expired(tok):
                    return False, "Selected token expire ho chuka hai! Fresh token login karein."
                uid = str(override_token.get("user_id") or "").strip() or extract_uid_from_jwt(tok)
                tokens = [{"user_id": uid, "token": tok, "source": "selected"}]
            else:
                raw_tokens = course_vault_db.get_scanner_tokens()
                tokens = []
                for tk in raw_tokens:
                    t_str = clean_jwt_token(tk.get("token"))
                    if not is_new_server_jwt(t_str):
                        continue
                    if is_jwt_expired(t_str):
                        self._alert_token_expired_once(str(tk.get("user_id") or ""), tk.get("label", ""))
                        continue
                    tokens.append(tk)

            if not tokens:
                return False, "Koi active RWA v1 Scanner Token nahi hai! Pehle Saved Tokens ya Password/OTP se login karein."

            target_cid = str(target_course_id or "").strip()
            self._stop_flag = False
            self.state = self._make_idle_state()
            self.state["running"] = True
            self.state["status"] = "RUNNING"
            self.state["mode"] = mode
            self.state["scan_target"] = clean_target
            self.state["started_at"] = _now_ist_str()
            self.state["current_phase"] = (
                f"[{target_label}] Scanning Batch #{target_cid}..."
                if target_cid else f"[{target_label}] Fetching Purchased Batches (v1)..."
            )

            self._thread = threading.Thread(
                target=self._worker,
                args=(mode, tokens, target_cid, clean_target),
                daemon=True
            )
            self._thread.start()
            msg = (
                f"[{target_label}] Batch #{target_cid} Scan started!"
                if target_cid else f"[{target_label}] {mode.upper()} Scan started!"
            )
            return True, msg

    def stop_scan(self):
        with self._lock:
            self._stop_flag = True
            if self.state["running"]:
                self.state["current_phase"] = "Stopping process immediately..."
            return True, "Stop signal sent."

    def _should_stop(self, mode):
        if self._stop_flag:
            return True
        if mode == "nightly":
            ns = course_vault_db.get_all_settings().get("nightly_scan", {})
            if not ns.get("enabled", True):
                return True
            target_hr = int(ns.get("hour_ist", config.NIGHTLY_SCAN_HOUR_IST))
            if _now_ist().hour != target_hr:
                return True
        return False

    def _audit_course_db_missing(self, course_id, scan_target="both"):
        """MongoDB audit: re-queues missing classes (respecting subject/topic skip_video!)."""
        requeued_db = 0
        cid = str(course_id or "").strip()
        if not cid:
            return 0
        for entry in course_vault_db.dbs:
            try:
                for doc in entry["db"].lectures.find({"course_id": cid}):
                    if doc.get("status") == "processing":
                        continue
                    any_miss, yt_miss, tg_miss = course_vault_db._is_lecture_missing_assets(
                        doc,
                        cid,
                        subject_id=str(doc.get("subject_id") or ""),
                        raw_thumb=str(doc.get("source_thumb") or ""),
                        has_pdf1=bool(doc.get("has_pdf1")),
                        has_pdf2=bool(doc.get("has_pdf2")),
                        scan_target=scan_target,
                        topic_id=str(doc.get("topic_id") or "")
                    )
                    if any_miss and doc.get("status") != "pending":
                        upd = {
                            "status": "pending",
                            "error_message": "",
                            "next_retry_ts": 0,
                            "updated_at": _now_ist_str()
                        }
                        if yt_miss:
                            upd["yt_status"] = "pending"
                        if tg_miss:
                            upd["tg_status"] = "pending"
                        entry["db"].lectures.update_one({"_id": doc["_id"]}, {"$set": upd})
                        requeued_db += 1
            except Exception:
                continue
        return requeued_db

    def _worker(self, mode, tokens, target_course_id="", scan_target="both"):
        storage_full_hit = False
        target_label = {"both": "YT + TG", "only_yt": "ONLY YT", "only_tg": "ONLY TG"}.get(scan_target, "YT + TG")
        try:
            self._log(f"Started {mode.upper()} v1 Scan [{target_label}] (target={target_course_id or 'ALL'})...")
            courses = []
            seen_cids = set()

            for tk in tokens:
                if self._should_stop(mode):
                    break
                tok = clean_jwt_token(tk.get("token"))
                uid = str(tk.get("user_id") or "").strip() or extract_uid_from_jwt(tok)
                if not tok or not uid or not is_new_server_jwt(tok):
                    continue

                arr = self._fetch_courses_for_token(tok, uid)
                self._log(f"UID {uid} (v1 purchases) -> {len(arr)} course(s)")
                for c in arr:
                    cid = str(c.get("id") or c.get("course_id") or "").strip()
                    if not cid:
                        continue
                    if target_course_id and cid != target_course_id:
                        continue
                    if cid not in seen_cids:
                        seen_cids.add(cid)
                        courses.append((c, {"user_id": uid, "token": tok}))
                        course_vault_db.upsert_course(c)

            with self._lock:
                self.state["courses_total"] = len(courses)
            self._log(f"Selected {len(courses)} batch(es) for [{target_label}] v1 Scan.")

            if not courses:
                with self._lock:
                    self.state["running"] = False
                    self.state["finished_at"] = _now_ist_str()
                    self.state["status"] = "STOPPED" if self._stop_flag else "COMPLETED"
                    self.state["progress_percent"] = 100
                    self.state["current_phase"] = "Stopped" if self._stop_flag else "0 batches found."
                return

            for c_idx, (c_obj, tk) in enumerate(courses, start=1):
                if self._should_stop(mode) or storage_full_hit:
                    break
                cid = str(c_obj.get("id") or c_obj.get("course_id")).strip()
                cname = str(c_obj.get("course_name") or f"Batch #{cid}").strip()
                uid, tok = tk["user_id"], tk["token"]

                eff = course_vault_db._effective_course_config(cid)
                min_date = eff.get("min_date", "")
                self._log(
                    f"Batch #{cid} ({cname}) | Scan: {target_label} | Mode: {eff['upload_mode'].upper()} | "
                    f"Qual: {eff.get('preferred_quality', 'best')} | TG CH: {eff['tg_channel_id'] or 'Not Set'}"
                )

                with self._lock:
                    self.state["current_phase"] = f"[{target_label}] Batch {c_idx}/{len(courses)}: {cname}"
                    self.state["current_course"] = f"{cname} (#{cid})"
                    self.state["courses_done"] = c_idx - 1
                    self.state["progress_percent"] = int(((c_idx - 1) / max(1, len(courses))) * 100)

                subjects = self._fetch_paginated_items(
                    f"/api/v1/digital-courses/paid-courses/{cid}/subjects?limit=50", tok, uid
                )
                if not subjects:
                    subjects = self._fetch_paginated_items(
                        f"/api/v1/digital-courses/paid-courses/owned/{cid}/subjects?limit=50", tok, uid
                    )
                self._log(f"Batch #{cid} -> {len(subjects)} subject(s)")

                for sub in subjects:
                    if self._should_stop(mode) or storage_full_hit:
                        break
                    sid = str(sub.get("id") or sub.get("subjectid") or sub.get("subject_id") or "").strip()
                    sname = str(sub.get("title") or sub.get("name") or sub.get("subject_name") or f"Subject #{sid}").strip()
                    if not sid:
                        continue

                    norm_sub = {
                        "subjectid": sid,
                        "subject_id": sid,
                        "subject_name": sname,
                        "subject_logo": str(sub.get("thumbnailUrl") or sub.get("imageUrl") or sub.get("subject_logo") or "").replace("\\/", "/").strip()
                    }
                    course_vault_db.upsert_subject(cid, norm_sub)

                    sub_cfg = course_vault_db._effective_course_config(cid, sid)
                    if sub_cfg.get("skip_video"):
                        self._log(f"⏭️ Subject '{sname}' (#{sid}): Video Skip ON (Saving Structure + Thumb + PDFs)")

                    with self._lock:
                        self.state["subjects_found"] += 1
                        self.state["current_subject"] = sname

                    chapters = self._fetch_paginated_items(
                        f"/api/v1/digital-courses/paid-courses/{cid}/subjects/{sid}/chapters?limit=50", tok, uid
                    )
                    if not chapters:
                        chapters = self._fetch_paginated_items(
                            f"/api/v1/digital-courses/paid-courses/owned/{cid}/subjects/{sid}/chapters?limit=50", tok, uid
                        )

                    for top in chapters:
                        if self._should_stop(mode) or storage_full_hit:
                            break
                        tid = str(top.get("id") or top.get("chapterId") or top.get("topicid") or top.get("topic_id") or "").strip()
                        tname = str(top.get("title") or top.get("name") or top.get("topic_name") or f"Chapter #{tid}").strip()
                        if not tid:
                            continue

                        norm_top = {
                            "topicid": tid,
                            "topic_id": tid,
                            "topic_name": tname
                        }
                        course_vault_db.upsert_topic(cid, sid, norm_top)
                        with self._lock:
                            self.state["topics_found"] += 1

                        lessons = self._fetch_paginated_items(
                            f"/api/v1/digital-courses/paid-courses/{cid}/subjects/{sid}/chapters/{tid}/lessons?limit=50",
                            tok, uid
                        )
                        if not lessons:
                            lessons = self._fetch_paginated_items(
                                f"/api/v1/digital-courses/paid-courses/owned/{cid}/subjects/{sid}/chapters/{tid}/lessons?limit=50",
                                tok, uid
                            )

                        for lec in lessons:
                            if self._should_stop(mode):
                                break
                            lid = str(lec.get("id") or lec.get("lecture_id") or "").strip()
                            if not lid:
                                continue

                            raw_dt = str(lec.get("date_and_time") or lec.get("publishedAt") or lec.get("createdAt") or "").strip()
                            if min_date:
                                lec_ymd = _extract_date_yyyy_mm_dd(raw_dt)
                                if lec_ymd and lec_ymd < min_date:
                                    with self._lock:
                                        self.state["date_filtered_skipped"] += 1
                                    continue

                            pdf_cnt = int(lec.get("pdfCount") or 0)
                            norm_lec = {
                                "id": lid,
                                "lecture_id": lid,
                                "title": str(lec.get("title") or lec.get("Title") or f"Class #{lid}").strip(),
                                "Title": str(lec.get("title") or lec.get("Title") or f"Class #{lid}").strip(),
                                "date_and_time": raw_dt,
                                "thumbnail": str(lec.get("thumbnailUrl") or lec.get("thumbnail") or "").replace("\\/", "/").strip(),
                                "pdfCount": pdf_cnt,
                                "pdf_link": "v1_pdf1" if pdf_cnt >= 1 else "",
                                "pdf_link2": "v1_pdf2" if pdf_cnt >= 2 else ""
                            }

                            res = course_vault_db.upsert_lecture_metadata(
                                cid, cname, sid, sname, tid, tname, norm_lec, scan_target=scan_target
                            )
                            if res.get("storage_full"):
                                storage_full_hit = True
                                break
                            if res.get("ok"):
                                with self._lock:
                                    self.state["lectures_found"] += 1
                                    if res.get("skip_video"):
                                        self.state["video_skipped_count"] += 1
                                    if res.get("is_new"):
                                        self.state["new_lectures_queued"] += 1
                                    elif res.get("requeued"):
                                        self.state["requeued_missing"] += 1
                                    else:
                                        self.state["existing_skipped"] += 1

                if not self._should_stop(mode) and not storage_full_hit:
                    db_rq = self._audit_course_db_missing(cid, scan_target=scan_target)
                    if db_rq:
                        with self._lock:
                            self.state["db_audit_requeued"] += db_rq
                        self._log(f"🔎 MongoDB Audit Batch #{cid} [{target_label}]: {db_rq} missing class(es) re-queued.")

                with self._lock:
                    self.state["courses_done"] = c_idx
                    self.state["progress_percent"] = int((c_idx / max(1, len(courses))) * 100)

            with self._lock:
                self.state["running"] = False
                self.state["finished_at"] = _now_ist_str()
                if storage_full_hit:
                    self.state["status"] = "PAUSED_STORAGE_FULL"
                    self.state["current_phase"] = f"Paused: All Course DBs hit {config.MAX_COURSE_DB_SIZE_MB} MB limit!"
                    self._notify(f"🚨 <b>Course Vault Storage Full!</b> All DBs reached {config.MAX_COURSE_DB_SIZE_MB} MB.")
                elif self._stop_flag:
                    self.state["status"] = "STOPPED"
                    self.state["current_phase"] = "Process Stopped by Admin"
                    self._log("⏹ Scan process stopped by Admin.")
                else:
                    self.state["status"] = "COMPLETED"
                    self.state["progress_percent"] = 100
                    nq = self.state["new_lectures_queued"]
                    rq = self.state["requeued_missing"] + self.state["db_audit_requeued"]
                    sk = self.state["existing_skipped"]
                    vs = self.state["video_skipped_count"]
                    extra_vs = f" • {vs} vid-skipped" if vs else ""
                    self.state["current_phase"] = f"[{target_label}] Done! {nq} new + {rq} re-queued ({sk} skipped{extra_vs})."
                    self._log(f"✅ [{target_label}] v1 Scan Done: {nq} new, {rq} re-queued, {sk} skipped{extra_vs}.")
        except Exception as e:
            with self._lock:
                self.state["running"] = False
                self.state["status"] = "STOPPED"
                self.state["finished_at"] = _now_ist_str()
                self.state["current_phase"] = f"Error: {str(e)[:120]}"
                self.state["errors"] += 1
            self._log(f"❌ Scanner error: {e}")


course_scanner = CourseMetadataScanner()
