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
from course_vault_db import course_vault_db, ts_to_ist_str

IST = timezone(timedelta(hours=5, minutes=30))
APPX_AES_KEY = b"638udh3829162018"
FALLBACK_DEVICE_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "rwa-course-vault-scanner"))
BASE_RWA_COOKIE = "base_url=https%3A%2F%2Frozgarapinew.teachx.in%2F"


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


def is_jwt_expired(jwt_str, grace_seconds=0):
    payload = _decode_jwt_payload(jwt_str)
    if not isinstance(payload, dict) or not payload.get("exp"):
        return False
    try:
        return (time.time() + float(grace_seconds)) >= float(payload["exp"])
    except Exception:
        return False


def get_jwt_expiry_info(jwt_str):
    tok = clean_jwt_token(jwt_str)
    if not tok or "." not in tok:
        return {"status": "INVALID", "is_v1": False, "expired": True, "exp_ts": 0, "exp_ist": "--", "remaining_text": "Invalid", "remaining_sec": 0}
    if not is_new_server_jwt(tok):
        return {"status": "LEGACY_TEACHX", "is_v1": False, "expired": True, "exp_ts": 0, "exp_ist": "Old TeachX", "remaining_text": "Replace", "remaining_sec": 0}

    payload = _decode_jwt_payload(tok)
    exp_ts = int(payload.get("exp") or 0)
    if not exp_ts:
        return {"status": "ACTIVE", "is_v1": True, "expired": False, "exp_ts": 0, "exp_ist": "No Expiry", "remaining_text": "Active", "remaining_sec": 999999}

    rem = exp_ts - int(time.time())
    if rem <= 0:
        return {"status": "EXPIRED", "is_v1": True, "expired": True, "exp_ts": exp_ts, "exp_ist": ts_to_ist_str(exp_ts), "remaining_text": "Expired", "remaining_sec": 0}

    days = rem // 86400
    hrs = (rem % 86400) // 3600
    mins = (rem % 3600) // 60
    rem_txt = f"{days}d {hrs}h left" if days > 0 else f"{hrs}h {mins}m left"
    return {
        "status": "ACTIVE",
        "is_v1": True,
        "expired": False,
        "exp_ts": exp_ts,
        "exp_ist": ts_to_ist_str(exp_ts),
        "remaining_text": rem_txt,
        "remaining_sec": rem
    }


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


def build_v1_headers(token="", include_json=False, cookie_str="", extra_headers=None, device_id=""):
    tok = clean_jwt_token(token)
    did = str(device_id or "").strip() or (extract_did_from_jwt(tok) if tok else FALLBACK_DEVICE_ID)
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
    if include_json:
        headers["Content-Type"] = "application/json"
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if cookie_str:
        headers["x-rwa-cookie"] = cookie_str
    if isinstance(extra_headers, dict):
        headers.update(extra_headers)
    return headers


def _merge_cookie_map(cookie_map, raw_header):
    """Safely parses single OR comma-joined Set-Cookie / x-rwa-set-cookie headers without breaking rwa_app_refresh."""
    if not raw_header:
        return cookie_map
    cleaned = re.sub(r"expires=[^;]+", "", str(raw_header), flags=re.IGNORECASE)
    skip_keys = {"path", "domain", "expires", "max-age", "samesite", "secure", "httponly", "priority"}
    for part in re.split(r"[;,]\s*", cleaned):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v and k.lower() not in skip_keys:
                cookie_map[k] = v
    return cookie_map


def _format_cookie_map(cookie_map):
    if "base_url" not in cookie_map:
        cookie_map["base_url"] = "https%3A%2F%2Frozgarapinew.teachx.in%2F"
    return "; ".join(f"{k}={v}" for k, v in cookie_map.items())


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


def _parse_lecture_date_ymd(date_str):
    s = str(date_str or "").strip()
    if not s:
        return ""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m2 = re.search(r"(\d{2})-(\d{2})-(\d{4})", s)
    if m2:
        return f"{m2.group(3)}-{m2.group(2)}-{m2.group(1)}"
    return ""


def pick_best_video_url(item, preferred_quality="auto"):
    """Handles New RWA v1 `video.url` + multi-quality fallback respecting per-course preferred_quality."""
    if not isinstance(item, dict):
        return ""

    pref = str(preferred_quality or "auto").lower().strip()

    v_obj = item.get("video")
    if isinstance(v_obj, dict) and v_obj.get("url"):
        u = decrypt_appx_str(str(v_obj.get("url")))
        if u.startswith("http") and "playlist_eof.m3u8" not in u:
            return u
    elif isinstance(v_obj, str) and v_obj.strip():
        u = decrypt_appx_str(v_obj)
        if u.startswith("http") and "playlist_eof.m3u8" not in u:
            return u

    candidates = []
    for key in ("videos", "qualities", "encrypted_links", "livestream_links", "download_links"):
        arr = item.get(key) or []
        if isinstance(arr, list):
            for entry in arr:
                if not isinstance(entry, dict):
                    continue
                u = decrypt_appx_str(str(entry.get("url") or entry.get("path") or ""))
                if u.startswith("http") and "playlist_eof.m3u8" not in u:
                    qual = str(entry.get("quality") or entry.get("label") or "").lower()
                    u_low = u.lower()
                    score = 10
                    if pref != "auto" and (pref in qual or pref in u_low):
                        score = 150
                    elif "1080" in qual or "1080p" in u_low or "fhd" in qual:
                        score = 90
                    elif "720" in qual or "720p" in u_low or "hd" in qual:
                        score = 70
                    elif "480" in qual or "480p" in u_low:
                        score = 45
                    elif "360" in qual or "360p" in u_low:
                        score = 25
                    elif "240" in qual or "240p" in u_low:
                        score = 12
                    if "master.m3u8" in u_low or "playlist.m3u8" in u_low:
                        score += 15
                    elif ".m3u8" in u_low:
                        score += 10
                    elif ".mp4" in u_low:
                        score += 8
                    candidates.append((score, u))

    dec_file = decrypt_appx_str(str(item.get("file_link") or item.get("url") or ""))
    if dec_file:
        if dec_file.startswith("http") and "playlist_eof.m3u8" not in dec_file:
            candidates.append((30, dec_file))
        elif not dec_file.startswith("http") and 10 <= len(dec_file) <= 15:
            candidates.append((10, dec_file))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


class CourseMetadataScanner:
    def __init__(self):
        self._lock = threading.RLock()
        self._refresh_lock = threading.RLock()
        self._thread = None
        self._stop_flag = False
        self.alert_callback = None
        self.state = self._make_idle_state()
        self._cloud_tokens_cache = []
        self._cloud_tokens_at = 0
        self._otp_sessions = {}
        self._token_alerted_ts = {}

    def _make_idle_state(self):
        return {
            "running": False,
            "status": "IDLE",
            "mode": "none",
            "scan_target": "both",
            "since_date": "",
            "started_at": "",
            "finished_at": "",
            "current_phase": "Token select ya verify karke course scan karein",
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
            "skipped_video_count": 0,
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

    def _save_token_safe(self, user_id, token, label="Scanner Account", cookies="", identifier="", password=""):
        try:
            return course_vault_db.upsert_scanner_token(
                user_id, token, label,
                cookies=cookies, identifier=identifier, password=password
            )
        except TypeError:
            return course_vault_db.upsert_scanner_token(user_id, token, label, cookies=cookies)

    def _alert_token_expired_once(self, uid, label="", reason="HTTP 401 / Expired"):
        settings = course_vault_db.get_all_settings()
        ns = settings.get("nightly_scan", {})
        if not ns.get("token_expiry_alert", True):
            return
        key = str(uid or "unknown")
        now_ts = time.time()
        last_ts = self._token_alerted_ts.get(key, 0)
        if (now_ts - last_ts) < 21600:
            return
        self._token_alerted_ts[key] = now_ts
        self._notify(
            f"⚠️ <b>RWA v1 Scanner Token Expired!</b>\n"
            f"👤 Account: <b>{label or 'UID #' + key}</b> (UID: <code>{key}</code>)\n"
            f"📌 Reason: {reason}\n"
            f"💡 Admin Panel → Token & Scan tab me Password/OTP Login karein taaki Auto-Refresh active ho jaye."
        )

    def get_status(self):
        with self._lock:
            return dict(self.state)

    # =========================================================
    # WORKER PROXY & AUTH CALLER (GET / POST + COOKIE JAR)
    # =========================================================
    def _worker_post(self, full_url, payload_dict, cookie_map=None, token="", device_id=""):
        cmap = dict(cookie_map or {})
        c_str = _format_cookie_map(cmap)
        headers = build_v1_headers(token, include_json=True, cookie_str=c_str, device_id=device_id)
        body_str = json.dumps(payload_dict or {})

        targets = []
        if config.WORKER_PROXY_URL:
            targets.append(f"{config.WORKER_PROXY_URL}{quote(full_url, safe='')}")
        targets.append(full_url)

        last_err = ""
        for target in targets:
            try:
                r = requests.post(target, headers=headers, data=body_str, timeout=18)
                set_c = r.headers.get("x-rwa-set-cookie") or r.headers.get("Set-Cookie") or ""
                if set_c:
                    _merge_cookie_map(cmap, set_c)
                if r.cookies:
                    for ck_k, ck_v in r.cookies.items():
                        if ck_k and ck_v:
                            cmap[ck_k] = ck_v
                try:
                    data = r.json()
                except Exception:
                    data = {"raw": r.text[:250]}
                return {"ok": r.ok, "status": r.status_code, "data": data, "cookies": cmap}
            except Exception as e:
                last_err = str(e)[:80]
        return {"ok": False, "status": 0, "data": {"message": last_err or "Network Error"}, "cookies": cmap}

    def _try_refresh_v1_token(self, uid, cookie_str, label="", old_token="", identifier="", password=""):
        """
        3-Layer Automatic Token Renewal:
        1. Refresh via saved rwa_app_refresh cookie (/api/app-session/refresh)
        2. Silent re-login via saved identifier + password (if logged in with password)
        3. Pull newer active token for same UID from Cloud Server DB (/api/get_tokens)
        """
        uid_str = str(uid or "").strip()
        did = extract_did_from_jwt(old_token) if old_token else FALLBACK_DEVICE_ID

        # LAYER 1: Refresh Cookie (/api/app-session/refresh)
        if cookie_str and "rwa_app_refresh=" in str(cookie_str):
            try:
                cmap = {}
                _merge_cookie_map(cmap, str(cookie_str))
                res = self._worker_post(
                    f"{config.RWA_WEB_AUTH_BASE}/api/app-session/refresh",
                    {},
                    cookie_map=cmap,
                    device_id=did
                )
                rdata = res.get("data") if isinstance(res.get("data"), dict) else {}
                new_tok = clean_jwt_token(
                    rdata.get("accessToken") or (rdata.get("session") or {}).get("accessToken") or ""
                )
                if res.get("ok") and new_tok and is_new_server_jwt(new_tok) and not is_jwt_expired(new_tok):
                    new_cookie = _format_cookie_map(res.get("cookies") or cmap)
                    self._save_token_safe(
                        uid_str or extract_uid_from_jwt(new_tok),
                        new_tok,
                        label or f"User #{uid_str}",
                        cookies=new_cookie,
                        identifier=identifier,
                        password=password
                    )
                    self._log(f"🔄 [Cookie Refresh] Auto-renewed token for {label or uid_str}")
                    return new_tok
            except Exception as e:
                self._log(f"⚠️ Cookie refresh failed for {uid_str}: {str(e)[:60]}")

        # LAYER 2: Silent Password Re-Login Fallback
        if identifier and password:
            try:
                res = self.login_with_password(identifier, password, save_courses_check=False)
                if res.get("ok") and res.get("token"):
                    self._log(f"🔄 [Password Auto-Relogin] Renewed token for {label or uid_str}")
                    return clean_jwt_token(res["token"])
            except Exception as e:
                self._log(f"⚠️ Password re-login failed for {uid_str}: {str(e)[:60]}")

        # LAYER 3: Cloud Server DB Newer Token Fallback (for same UID)
        if uid_str:
            try:
                for ct in self._get_cloud_fallback_tokens(force=True):
                    if str(ct.get("user_id") or "").strip() == uid_str:
                        ctok = clean_jwt_token(ct.get("token"))
                        if ctok and ctok != clean_jwt_token(old_token) and not is_jwt_expired(ctok):
                            self._save_token_safe(
                                uid_str, ctok, label or ct.get("label") or f"User #{uid_str}",
                                cookies=cookie_str, identifier=identifier, password=password
                            )
                            self._log(f"🔄 [Cloud Sync] Pulled fresh token for {label or uid_str}")
                            return ctok
            except Exception:
                pass

        return ""

    def auto_refresh_all_tokens(self, force_uid="", threshold_sec=1500):
        """
        Proactively checks all DB tokens. Any token expiring within 25 mins (1500s) or already expired
        is automatically renewed in background so it never sits EXPIRED.
        """
        with self._refresh_lock:
            refreshed_count = 0
            checked_count = 0
            failed_uids = []
            raw_tokens = course_vault_db.get_scanner_tokens()

            for tk in raw_tokens:
                if tk.get("source") != "db":
                    continue
                uid = str(tk.get("user_id") or "").strip()
                if force_uid and uid != str(force_uid).strip():
                    continue
                raw = clean_jwt_token(tk.get("token"))
                if not is_new_server_jwt(raw):
                    continue

                checked_count += 1
                info = get_jwt_expiry_info(raw)
                needs_refresh = bool(force_uid) or info["expired"] or (info.get("remaining_sec", 0) <= threshold_sec)
                if not needs_refresh:
                    continue

                ck = str(tk.get("cookies") or "")
                ident = str(tk.get("identifier") or "")
                pwd = str(tk.get("password") or "")
                lbl = str(tk.get("label") or f"User #{uid}")

                new_tok = self._try_refresh_v1_token(
                    uid, ck, label=lbl, old_token=raw, identifier=ident, password=pwd
                )
                if new_tok:
                    refreshed_count += 1
                else:
                    failed_uids.append(uid)
                    if info["expired"]:
                        self._alert_token_expired_once(uid, lbl, "Auto-refresh possible nahi (No Cookie/Password saved)")

            return {
                "ok": True,
                "checked": checked_count,
                "refreshed": refreshed_count,
                "failed_uids": failed_uids,
                "tokens": self.list_enriched_tokens()
            }

    def _fetch_rwa(self, endpoint, token="", uid=""):
        """Fetches New RWA v1 API directly first, then auto-falls back to Cloudflare Worker /api?url=."""
        url = endpoint if str(endpoint).startswith("http") else f"{config.RWA_API_BASE}{endpoint}"
        headers = build_v1_headers(token)
        last_err = ""
        got_401 = False

        try:
            r = requests.get(url, headers=headers, timeout=15)
            if r.ok:
                return r.json()
            if r.status_code == 401:
                got_401 = True
            last_err = f"Direct HTTP {r.status_code}"
        except Exception as e:
            last_err = f"DirectErr: {str(e)[:50]}"

        if config.WORKER_PROXY_URL:
            try:
                wurl = f"{config.WORKER_PROXY_URL}{quote(url, safe='')}"
                r = requests.get(wurl, headers=headers, timeout=18)
                if r.ok:
                    return r.json()
                if r.status_code == 401:
                    got_401 = True
                self._log(f"⚠️ Fetch failed {endpoint} ({last_err} | Worker HTTP {r.status_code})")
            except Exception as e:
                self._log(f"⚠️ Fetch failed {endpoint} ({last_err} | WorkerErr: {str(e)[:50]})")
        else:
            self._log(f"⚠️ Fetch failed {endpoint} ({last_err})")

        if got_401 and token:
            self._alert_token_expired_once(uid or extract_uid_from_jwt(token), reason=f"401 on {endpoint[:40]}")
        return None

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

    # =========================================================
    # DIRECT RWA v1 PASSWORD LOGIN & OTP LOGIN (FROM ADMIN PANEL)
    # =========================================================
    def login_with_password(self, raw_identifier, raw_password, save_courses_check=True):
        ident = str(raw_identifier or "").strip()
        pwd = str(raw_password or "").strip()
        if not ident or not pwd:
            return {"ok": False, "message": "Phone/Email aur Password dono dalein."}

        if "@" not in ident:
            ident = re.sub(r"^\+91", "", ident).replace(" ", "")

        cmap = {"base_url": "https%3A%2F%2Frozgarapinew.teachx.in%2F"}
        start_res = self._worker_post(
            f"{config.RWA_WEB_AUTH_BASE}/api/app-session/start",
            {"identifier": ident, "supports": ["old_password"]},
            cookie_map=cmap
        )
        cmap = start_res["cookies"]
        if start_res["status"] == 0:
            return {"ok": False, "message": "Worker proxy reachable nahi hai!"}

        if start_res["ok"] and isinstance(start_res["data"], dict) and start_res["data"].get("next") == "otp":
            return {"ok": False, "message": "Is account par password set nahi hai — OTP Login tab use karein."}

        pass_res = self._worker_post(
            f"{config.RWA_WEB_AUTH_BASE}/api/app-session/password",
            {"identifier": ident, "password": pwd},
            cookie_map=cmap
        )
        pdata = pass_res["data"] if isinstance(pass_res["data"], dict) else {}
        access_token = (
            pdata.get("accessToken")
            or (pdata.get("session") or {}).get("accessToken")
            or ""
        )
        if not pass_res["ok"] or not access_token:
            err_msg = (
                (pdata.get("error") or {}).get("message")
                or pdata.get("message")
                or f"HTTP {pass_res['status']}"
            )
            return {"ok": False, "message": f"Password Login Failed: {err_msg}"}

        clean_tok = clean_jwt_token(access_token)
        saved_cookie = _format_cookie_map(pass_res.get("cookies") or cmap)

        if not save_courses_check:
            uid = extract_uid_from_jwt(clean_tok)
            prof = self._fetch_rwa("/api/v1/app/me", clean_tok, uid) or {}
            uname = str(prof.get("fullName") or prof.get("name") or f"User #{uid}").strip()
            self._save_token_safe(uid, clean_tok, uname, cookies=saved_cookie, identifier=ident, password=pwd)
            return {"ok": True, "user_id": uid, "user_name": uname, "token": clean_tok}

        ver = self.verify_token_and_fetch_courses(clean_tok)
        if not ver.get("ok"):
            return ver

        self._save_token_safe(
            ver["user_id"], clean_tok, ver["user_name"],
            cookies=saved_cookie, identifier=ident, password=pwd
        )
        return {**ver, "token": clean_tok}

    def send_otp_login(self, raw_phone):
        phone = re.sub(r"^\+91", "", str(raw_phone or "").strip()).replace(" ", "")
        if len(phone) < 10:
            return {"ok": False, "message": "Sahi 10-digit mobile number dalein."}

        cmap = {"base_url": "https%3A%2F%2Frozgarapinew.teachx.in%2F"}
        start_res = self._worker_post(
            f"{config.RWA_WEB_AUTH_BASE}/api/app-session/start",
            {"identifier": phone, "supports": ["old_password"]},
            cookie_map=cmap
        )
        cmap = start_res["cookies"]
        if start_res["status"] == 0:
            return {"ok": False, "message": "Worker proxy reachable nahi hai!"}

        otp_res = self._worker_post(
            f"{config.RWA_WEB_AUTH_BASE}/api/app-session/otp-send",
            {"phone": phone, "purpose": "login"},
            cookie_map=cmap
        )
        odata = otp_res["data"] if isinstance(otp_res["data"], dict) else {}
        req_id = str(odata.get("otpRequestId") or "").strip()
        if not otp_res["ok"] or not req_id:
            err_msg = (odata.get("error") or {}).get("message") or odata.get("message") or f"HTTP {otp_res['status']}"
            return {"ok": False, "message": f"OTP send failed: {err_msg}"}

        now_ts = time.time()
        self._otp_sessions = {k: v for k, v in self._otp_sessions.items() if (now_ts - v["ts"]) < 900}
        self._otp_sessions[req_id] = {"cookies": otp_res["cookies"], "phone": phone, "ts": now_ts}
        return {
            "ok": True,
            "otp_request_id": req_id,
            "masked_phone": odata.get("maskedPhone") or phone,
            "message": f"OTP bhej diya gaya hai ({odata.get('maskedPhone') or phone})!"
        }

    def verify_otp_login(self, otp_request_id, code, phone=""):
        req_id = str(otp_request_id or "").strip()
        otp_code = str(code or "").strip()
        if not req_id or not otp_code:
            return {"ok": False, "message": "OTP Request ID aur SMS OTP dono zaroori hain."}

        sess = self._otp_sessions.get(req_id) or {}
        cmap = dict(sess.get("cookies") or {"base_url": "https%3A%2F%2Frozgarapinew.teachx.in%2F"})

        v_res = self._worker_post(
            f"{config.RWA_WEB_AUTH_BASE}/api/app-session/otp-verify",
            {"otpRequestId": req_id, "code": otp_code},
            cookie_map=cmap
        )
        vdata = v_res["data"] if isinstance(v_res["data"], dict) else {}
        access_token = (
            (vdata.get("session") or {}).get("accessToken")
            or vdata.get("accessToken")
            or ""
        )
        if not v_res["ok"] or not access_token:
            err_msg = (vdata.get("error") or {}).get("message") or vdata.get("message") or f"HTTP {v_res['status']}"
            return {"ok": False, "message": f"OTP Verify Failed: {err_msg}"}

        self._otp_sessions.pop(req_id, None)
        clean_tok = clean_jwt_token(access_token)
        ver = self.verify_token_and_fetch_courses(clean_tok)
        if not ver.get("ok"):
            return ver

        saved_cookie = _format_cookie_map(v_res.get("cookies") or cmap)
        self._save_token_safe(ver["user_id"], clean_tok, ver["user_name"], cookies=saved_cookie)
        return {**ver, "token": clean_tok}

    # =========================================================
    # SAVED TOKENS MANAGEMENT, CLOUD SYNC & EXPIRED CLEANER
    # =========================================================
    def list_enriched_tokens(self):
        raw_tokens = course_vault_db.get_scanner_tokens()
        enriched = []
        for tk in raw_tokens:
            raw = clean_jwt_token(tk.get("token"))
            info = get_jwt_expiry_info(raw)
            uid = str(tk.get("user_id") or "").strip() or extract_uid_from_jwt(raw)
            masked = f"{raw[:18]}...{raw[-10:]}" if len(raw) > 32 else raw
            has_ref = "rwa_app_refresh=" in str(tk.get("cookies") or "")
            has_pwd = bool(tk.get("identifier") and tk.get("password"))
            enriched.append({
                "user_id": uid,
                "label": tk.get("label") or f"User #{uid}",
                "source": tk.get("source") or "db",
                "added_at": tk.get("added_at") or "",
                "token_preview": masked,
                "has_refresh": has_ref,
                "has_password": has_pwd,
                "auto_refresh_ready": has_ref or has_pwd,
                "status": info["status"],
                "is_v1": info["is_v1"],
                "expired": info["expired"],
                "exp_ist": info["exp_ist"],
                "remaining_text": info["remaining_text"]
            })
        enriched.sort(key=lambda x: (0 if x["status"] == "ACTIVE" else 1, x["label"].lower()))
        return enriched

    def _get_cloud_fallback_tokens(self, force=False):
        if not config.BOT_TOKENS_API_URL:
            return []
        if not force and self._cloud_tokens_cache and (time.time() - self._cloud_tokens_at) < 120:
            return self._cloud_tokens_cache
        try:
            r = requests.get(config.BOT_TOKENS_API_URL, timeout=12)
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
                uid = extract_uid_from_jwt(raw_tok)
                lbl = (t.get("name") or t.get("label") or f"Cloud #{uid}") if isinstance(t, dict) else f"Cloud #{uid}"
                ident = (t.get("phone") or t.get("email") or "") if isinstance(t, dict) else ""
                pwd = (t.get("password") or "") if isinstance(t, dict) else ""
                if str(pwd).strip().lower() in ("n/a", "otp verified", "logged via token", "none"):
                    pwd = ""
                out.append({
                    "user_id": uid,
                    "label": str(lbl),
                    "token": raw_tok,
                    "identifier": str(ident).strip(),
                    "password": str(pwd).strip(),
                    "source": "cloud_db"
                })
            self._cloud_tokens_cache = out
            self._cloud_tokens_at = time.time()
            return out
        except Exception:
            return self._cloud_tokens_cache

    def sync_tokens_from_cloud_db(self):
        cloud_list = self._get_cloud_fallback_tokens(force=True)
        imported = 0
        for tk in cloud_list:
            uid = str(tk.get("user_id") or "").strip()
            tok = clean_jwt_token(tk.get("token"))
            if not uid or not tok:
                continue
            label = tk.get("label") or f"Cloud #{uid}"
            prof = self._fetch_rwa("/api/v1/app/me", tok, uid)
            if isinstance(prof, dict) and (prof.get("fullName") or prof.get("name")):
                label = str(prof.get("fullName") or prof.get("name")).strip()
                self._save_token_safe(
                    uid, tok, label,
                    identifier=tk.get("identifier", ""),
                    password=tk.get("password", "")
                )
                imported += 1
        return {
            "ok": True,
            "found_cloud_active": len(cloud_list),
            "imported_count": imported,
            "tokens": self.list_enriched_tokens(),
            "message": f"Cloud DB se {imported} active v1 token(s) sync ho gaye!"
        }

    def clean_expired_tokens(self):
        raw_tokens = course_vault_db.get_scanner_tokens()
        to_remove = []
        for tk in raw_tokens:
            if tk.get("source") != "db":
                continue
            info = get_jwt_expiry_info(tk.get("token"))
            can_auto = ("rwa_app_refresh=" in str(tk.get("cookies") or "")) or bool(tk.get("identifier") and tk.get("password"))
            if (info["expired"] and not can_auto) or not info["is_v1"]:
                to_remove.append(tk.get("user_id"))
        removed = course_vault_db.clean_scanner_tokens(to_remove)
        return {
            "ok": True,
            "removed_count": removed,
            "tokens": self.list_enriched_tokens(),
            "message": f"Removed {removed} expired / old TeachX token(s)!"
        }

    def load_courses_for_saved_uid(self, user_id):
        tk = course_vault_db.get_scanner_token_by_uid(user_id)
        if not tk or not tk.get("token"):
            return {"ok": False, "message": f"UID {user_id} ka saved token DB me nahi mila."}

        tok = clean_jwt_token(tk["token"])
        ck = str(tk.get("cookies") or "")
        lbl = str(tk.get("label") or "")
        ident = str(tk.get("identifier") or "")
        pwd = str(tk.get("password") or "")

        if is_jwt_expired(tok, grace_seconds=120):
            refreshed = self._try_refresh_v1_token(user_id, ck, lbl, old_token=tok, identifier=ident, password=pwd)
            if refreshed:
                tok = refreshed

        res = self.verify_token_and_fetch_courses(tok, explicit_uid=user_id)
        if not res.get("ok"):
            refreshed = self._try_refresh_v1_token(user_id, ck, lbl, old_token=tok, identifier=ident, password=pwd)
            if refreshed:
                res = self.verify_token_and_fetch_courses(refreshed, explicit_uid=user_id)

        if not res.get("ok"):
            self._alert_token_expired_once(user_id, lbl, res.get("message", "Expired"))
        return res

    # =========================================================
    # COURSES & FRESH LESSON ACCESS LINKS (NEW RWA v1)
    # =========================================================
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

    def fetch_fresh_links_for_lecture(self, course_id, lecture_id, preferred_quality="auto", skip_video=False):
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
                uid = str(tk.get("user_id") or "").strip()
                ck = str(tk.get("cookies") or "")
                lbl = str(tk.get("label") or "")
                ident = str(tk.get("identifier") or "")
                pwd = str(tk.get("password") or "")
                if not tok or not is_new_server_jwt(tok):
                    continue
                if is_jwt_expired(tok, grace_seconds=120):
                    refreshed = self._try_refresh_v1_token(uid, ck, lbl, old_token=tok, identifier=ident, password=pwd)
                    if refreshed:
                        tok = refreshed
                if tok in seen:
                    continue
                seen.add(tok)
                candidates.append((0 if not is_jwt_expired(tok) else 1, tok, uid))

        candidates.sort(key=lambda x: x[0])

        for _, tok, uid in candidates:
            access_data = self._fetch_rwa(ep, tok, uid)
            if not isinstance(access_data, dict):
                continue

            vid = "" if skip_video else pick_best_video_url(access_data, preferred_quality=preferred_quality)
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
                "message": "Yeh RWA v1 token expire ho chuka hai! Password/OTP Login karke fresh token banayein."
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

    # =========================================================
    # SCAN ORCHESTRATOR (MANUAL + NIGHTLY + DATE FILTER + SKIP VIDEO)
    # =========================================================
    def start_scan(
        self, mode="manual", target_course_id="", override_token=None,
        scan_target="both", since_date="", saved_uid=""
    ):
        clean_target = scan_target if scan_target in ("both", "only_yt", "only_tg") else "both"
        target_label = {"both": "YT + TG", "only_yt": "ONLY YT", "only_tg": "ONLY TG"}[clean_target]
        clean_since = _parse_lecture_date_ymd(since_date)

        with self._lock:
            if self.state["running"]:
                return False, "Course metadata scan pehle se chal raha hai!"
            if not course_vault_db.has_available_storage():
                self.state["status"] = "PAUSED_STORAGE_FULL"
                return False, f"All Course DBs reached {config.MAX_COURSE_DB_SIZE_MB} MB limit!"

            tokens = []
            if override_token and override_token.get("token"):
                tok = clean_jwt_token(override_token["token"])
                if not is_new_server_jwt(tok):
                    return False, "Selected token purane TeachX server ka hai! Naya v1 token verify karein."
                uid = str(override_token.get("user_id") or "").strip() or extract_uid_from_jwt(tok)
                tokens = [{"user_id": uid, "token": tok, "source": "selected"}]
            elif saved_uid:
                tk = course_vault_db.get_scanner_token_by_uid(saved_uid)
                if not tk or not is_new_server_jwt(tk.get("token")):
                    return False, f"Saved UID #{saved_uid} ka token invalid hai! Re-login karein."
                tok = clean_jwt_token(tk.get("token"))
                if is_jwt_expired(tok, grace_seconds=120):
                    refreshed = self._try_refresh_v1_token(
                        saved_uid, tk.get("cookies", ""), tk.get("label", ""),
                        old_token=tok, identifier=tk.get("identifier", ""), password=tk.get("password", "")
                    )
                    if refreshed:
                        tk = {**tk, "token": refreshed}
                    else:
                        return False, f"Saved UID #{saved_uid} ka token expire ho gaya hai! Password/OTP se login karein."
                tokens = [tk]
            else:
                raw_tokens = course_vault_db.get_scanner_tokens()
                for tk in raw_tokens:
                    if is_new_server_jwt(tk.get("token")):
                        tok = clean_jwt_token(tk.get("token"))
                        if is_jwt_expired(tok, grace_seconds=120):
                            refreshed = self._try_refresh_v1_token(
                                tk.get("user_id"), tk.get("cookies", ""), tk.get("label", ""),
                                old_token=tok, identifier=tk.get("identifier", ""), password=tk.get("password", "")
                            )
                            if refreshed:
                                tokens.append({**tk, "token": refreshed})
                            else:
                                self._alert_token_expired_once(tk.get("user_id"), tk.get("label", ""), "JWT Expired")
                        else:
                            tokens.append(tk)

            if not tokens:
                return False, "Koi active RWA v1 Scanner Token nahi hai! Token & Scan tab me Password/OTP Login karein."

            target_cid = str(target_course_id or "").strip()
            self._stop_flag = False
            self.state = self._make_idle_state()
            self.state["running"] = True
            self.state["status"] = "RUNNING"
            self.state["mode"] = mode
            self.state["scan_target"] = clean_target
            self.state["since_date"] = clean_since
            self.state["started_at"] = _now_ist_str()
            self.state["current_phase"] = (
                f"[{target_label}] Scanning Batch #{target_cid}..."
                if target_cid else f"[{target_label}] Fetching Purchased Batches (v1)..."
            )

            self._thread = threading.Thread(
                target=self._worker,
                args=(mode, tokens, target_cid, clean_target, clean_since),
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
                        topic_id=str(doc.get("topic_id") or ""),
                        raw_thumb=str(doc.get("source_thumb") or ""),
                        has_pdf1=bool(doc.get("has_pdf1")),
                        has_pdf2=bool(doc.get("has_pdf2")),
                        scan_target=scan_target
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

    def _worker(self, mode, tokens, target_course_id="", scan_target="both", since_date=""):
        storage_full_hit = False
        target_label = {"both": "YT + TG", "only_yt": "ONLY YT", "only_tg": "ONLY TG"}.get(scan_target, "YT + TG")
        try:
            self._log(
                f"Started {mode.upper()} v1 Scan [{target_label}] "
                f"(target={target_course_id or 'ALL'}{f' | since>={since_date}' if since_date else ''})..."
            )
            courses = []
            seen_cids = set()

            primary = course_vault_db.get_primary_db()
            disabled_auto_cids = set()
            if mode == "nightly" and primary:
                try:
                    for cdoc in primary["db"].courses.find({"auto_scan_enabled": False}, {"course_id": 1}):
                        disabled_auto_cids.add(str(cdoc.get("course_id")))
                except Exception:
                    pass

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
                    if mode == "nightly" and cid in disabled_auto_cids:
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

                eff_course = course_vault_db._effective_course_config(cid)
                self._log(
                    f"Batch #{cid} ({cname}) | Scan: {target_label} | Mode: {eff_course['upload_mode'].upper()} | "
                    f"Qual: {eff_course['preferred_quality']} | TG CH: {eff_course['tg_channel_id'] or 'Not Set'}"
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

                    eff_sub = course_vault_db._effective_course_config(cid, sid)
                    if eff_sub.get("skip_video"):
                        self._log(f"⏭️ Subject '{sname}' has SKIP VIDEO ON -> Saving structure + thumbnail + PDFs only.")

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

                        eff_top = course_vault_db._effective_course_config(cid, sid, tid)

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
                            if since_date:
                                lec_ymd = _parse_lecture_date_ymd(raw_dt)
                                if lec_ymd and lec_ymd < since_date:
                                    with self._lock:
                                        self.state["existing_skipped"] += 1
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
                                    if eff_top.get("skip_video"):
                                        self.state["skipped_video_count"] += 1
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
                    sv = self.state["skipped_video_count"]
                    self.state["current_phase"] = (
                        f"[{target_label}] Done! {nq} new + {rq} re-queued ({sk} skipped, {sv} vid-skipped)."
                    )
                    self._log(f"✅ [{target_label}] v1 Scan Done: {nq} new, {rq} re-queued, {sk} skipped, {sv} vid-skipped.")
        except Exception as e:
            with self._lock:
                self.state["running"] = False
                self.state["status"] = "STOPPED"
                self.state["finished_at"] = _now_ist_str()
                self.state["current_phase"] = f"Error: {str(e)[:120]}"
                self.state["errors"] += 1
            self._log(f"❌ Scanner error: {e}")


course_scanner = CourseMetadataScanner()
