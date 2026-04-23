from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, session
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError, PhoneCodeExpiredError, PhoneCodeInvalidError,
    SessionPasswordNeededError, ChatWriteForbiddenError,
    UserBannedInChannelError, SlowModeWaitError, ChannelPrivateError,
    AuthKeyError, AuthKeyUnregisteredError, UserDeactivatedError,
    UserDeactivatedBanError, UnauthorizedError, SessionRevokedError,
    SessionExpiredError,
)
from telethon.errors.rpcerrorlist import AuthKeyDuplicatedError
import urllib.request as _urlreq
import urllib.parse as _urlparse
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()
logging.basicConfig(level=logging.WARNING)

app = Flask(__name__, static_folder="static", template_folder="templates")
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-key-change-me")

# Telegram Web App iframe ichida session cookie ishlashi uchun
app.config.update(
    SESSION_COOKIE_SAMESITE="None",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,  # 30 days
)


@app.before_request
def _make_session_permanent():
    session.permanent = True


@app.after_request
def _add_cors_headers(response):
    # Telegram Web App talablari: iframe uchun
    response.headers.pop("X-Frame-Options", None)
    response.headers["Content-Security-Policy"] = "frame-ancestors *"
    return response

_raw_api_id = os.getenv("API_ID", "0").strip()
_raw_api_hash = os.getenv("API_HASH", "").strip()
# Auto-swap if values got entered in the wrong fields
if not _raw_api_id.isdigit() and _raw_api_hash.isdigit():
    _raw_api_id, _raw_api_hash = _raw_api_hash, _raw_api_id
try:
    API_ID = int(_raw_api_id)
except ValueError:
    API_ID = 0
API_HASH = _raw_api_hash

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB  = os.getenv("MONGO_DB", "autoxabar")
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "change-me-internal-token").strip()

TRIAL_MINUTES = 60

_broadcasts: dict[str, dict] = {}
_bcast_lock = threading.Lock()
_pending: dict[str, dict] = {}
_pend_lock = threading.Lock()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

def _bot_send(chat_id: int, text: str):
    if not BOT_TOKEN or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        data = _urlparse.urlencode({"chat_id": int(chat_id), "text": text}).encode()
        _urlreq.urlopen(url, data=data, timeout=10).read()
    except Exception as e:
        print(f"Bot notify failed: {e}")


# ════════════════════════════════════════════
# MONGODB
# ════════════════════════════════════════════

try:
    mongo_client = MongoClient(
        MONGO_URI,
        serverSelectionTimeoutMS=10000,
        connectTimeoutMS=10000,
        tlsAllowInvalidCertificates=True,
        retryWrites=False,
        w="majority"
    )
    mongo_client.admin.command('ping')
    db = mongo_client[MONGO_DB]
    sessions_col = db["sessions"]
    groups_col = db["groups"]
    trial_col = db["trial_data"]
    admin_col = db["admin_data"]
    mongo_connected = True
    print("MongoDB connected!")
except Exception as e:
    print(f"MongoDB connection failed: {e}")
    # Fallback to file-based storage
    mongo_connected = False
    print("Switching to file-based storage mode")


# ── Helpers ──────────────────────────────────────────────────────────────────

def jload(p: Path, default):
    if p.exists():
        try: return json.loads(p.read_text("utf-8"))
        except: pass
    return default

def jsave(p: Path, d):
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")

def run_async(coro):
    loop = asyncio.new_event_loop()
    try: return loop.run_until_complete(coro)
    finally: loop.close()

DEVICE_MODEL    = os.getenv("TG_DEVICE_MODEL", "iPhone XR").strip() or "iPhone XR"
SYSTEM_VERSION  = os.getenv("TG_SYSTEM_VERSION", "iOS 16.7.2").strip() or "iOS 16.7.2"
APP_VERSION     = os.getenv("TG_APP_VERSION", "10.3.2").strip() or "10.3.2"

def make_client(ss=None):
    s = StringSession(ss) if ss else StringSession()
    return TelegramClient(
        s, API_ID, API_HASH,
        device_model=DEVICE_MODEL,
        system_version=SYSTEM_VERSION,
        app_version=APP_VERSION,
        lang_code="uz",
        system_lang_code="uz-UZ",
    )

def get_session(phone):
    if mongo_connected:
        doc = sessions_col.find_one({"phone": phone})
        return doc["session_string"] if doc else None
    # Fallback to file storage
    data = jload(Path("sessions.json"), {})
    return data.get(phone)

def get_saved_phones():
    if mongo_connected:
        return [doc["phone"] for doc in sessions_col.find({"session_string": {"$ne": None}})]
    # Fallback to file storage
    data = jload(Path("sessions.json"), {})
    return [phone for phone, ss in data.items() if ss]

def save_session(phone, ss):
    if mongo_connected:
        sessions_col.update_one({"phone": phone}, {"$set": {"session_string": ss}}, upsert=True)
    else:
        data = jload(Path("sessions.json"), {})
        data[phone] = ss
        jsave(Path("sessions.json"), data)

def del_session(phone):
    if mongo_connected:
        sessions_col.delete_one({"phone": phone})
    else:
        data = jload(Path("sessions.json"), {})
        data.pop(phone, None)
        jsave(Path("sessions.json"), data)

def get_groups(phone):
    if mongo_connected:
        return [{"id": g["group_id"], "title": g["title"], "type": g["type"], "selected": g.get("selected", True), "order": g.get("order", 0)} 
                for g in groups_col.find({"phone": phone}).sort("order", 1)]
    # Fallback to file storage
    data = jload(Path("groups.json"), {})
    return data.get(phone, [])

def save_groups(phone, groups):
    if mongo_connected:
        groups_col.delete_many({"phone": phone})
        for g in groups:
            groups_col.insert_one({
                "phone": phone,
                "group_id": g["id"],
                "title": g["title"],
                "type": g["type"],
                "selected": g.get("selected", True),
                "order": g.get("order", 0)
            })
    else:
        data = jload(Path("groups.json"), {})
        data[phone] = groups
        jsave(Path("groups.json"), data)

def get_trial_data(phone):
    if not mongo_connected: 
        # Fallback to file storage for new users
        data = jload(Path("trial_data.json"), {})
        return data.get(phone, {"start_time": None, "used_seconds": 0})
    
    doc = trial_col.find_one({"phone": phone})
    if doc:
        return {"start_time": doc.get("start_time"), "used_seconds": doc.get("used_seconds", 0)}
    
    # Yangi foydalanuvchi uchun 1 soat (3600 sekund) limit
    return {"start_time": time.time(), "used_seconds": 0}

def save_trial_data(phone, data):
    if not mongo_connected:
        # Fallback to file storage
        file_data = jload(Path("trial_data.json"), {})
        file_data[phone] = data
        jsave(Path("trial_data.json"), file_data)
        return
    
    trial_col.update_one({"phone": phone}, {"$set": data}, upsert=True)

def get_trial_remaining_minutes(phone):
    admin_data = get_admin_data()
    user = next((u for u in admin_data.get("users", []) if u.get("phone") == phone), None)
    
    if user and user.get("days", 0) > 0:
        # Foydalanuvchi to'lagan, qolgan kunlarni minutga aylantirish
        now = time.time() * 1000
        start = user.get("startDate", now)
        days_left = max(0, user["days"] - (now - start) / 86400000)
        return int(days_left * 24 * 60)
    
    data = get_trial_data(phone)
    if not data.get("start_time"):
        # Yangi foydalanuvchiga 1 soat limit
        return TRIAL_MINUTES
    
    elapsed = time.time() - data["start_time"]
    remaining = TRIAL_MINUTES * 60 - elapsed
    return max(0, int(remaining / 60))

def get_user_limit_info(phone):
    """Foydalanuvchi limit ma'lumotlarini olish"""
    try:
        admin_data = get_admin_data()
        user = next((u for u in admin_data.get("users", []) if u.get("phone") == phone), None)
        
        if user and user.get("days", 0) > 0:
            # To'lovli foydalanuvchi
            now = time.time() * 1000
            start = user.get("startDate", now)
            days_left = max(0, user["days"] - (now - start) / 86400000)
            hours_left = int(days_left * 24)
            
            return {
                "has_limit": True,
                "days_left": int(days_left),
                "hours_left": hours_left,
                "limit_type": "paid",
                "message": f"{int(days_left)} kun {hours_left % 24} soat qoldi"
            }
        
        # Trial foydalanuvchi
        remaining_minutes = get_trial_remaining_minutes(phone)
        hours_left = remaining_minutes // 60
        minutes_left = remaining_minutes % 60
        
        return {
            "has_limit": True,
            "days_left": 0,
            "hours_left": hours_left,
            "minutes_left": minutes_left,
            "limit_type": "trial",
            "message": f"{hours_left} soat {minutes_left} minut qoldi" if hours_left > 0 else f"{minutes_left} minut qoldi"
        }
    except Exception as e:
        print(f"Limit info error: {e}")
        # Xatolik bo'lsa default trial limit qaytarish
        return {
            "has_limit": True,
            "days_left": 0,
            "hours_left": 0,
            "minutes_left": 30,
            "limit_type": "trial",
            "message": "30 minut qoldi"
        }

def get_current_phone():
    # FIX: Har bir foydalanuvchi faqat o'z sessiyasiga kirgan telefon raqamini ko'radi.
    # Avval bu yerda agar bazada yagona raqam bo'lsa, yangi foydalanuvchiga
    # avtomatik biriktirilardi — natijada hamma birinchi foydalanuvchining
    # guruhlarini ko'rardi. Endi auto-assign olib tashlandi.
    phone = session.get("phone")
    if phone and get_session(phone):
        return phone
    session.pop("phone", None)
    return None


# ── Static ────────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET", "HEAD"])
def index():
    if request.method == "HEAD":
        return ("", 200)
    return send_from_directory("templates", "index.html")

@app.route("/health", methods=["GET", "HEAD"])
def health():
    if request.method == "HEAD":
        return ("", 200)
    return jsonify({"status": "ok"}), 200

@app.route("/admin")
def admin(): return send_from_directory("templates", "admin_panel.html")


# ── Auth ──────────────────────────────────────────────────────────────────────

@app.route("/api/me")
def api_me():
    phone = get_current_phone()
    if not phone:
        return jsonify({"logged_in": False})
    
    limit_info = get_user_limit_info(phone)
    return jsonify({
        "logged_in": True, 
        "phone": phone,
        "limit": limit_info
    })

@app.route("/api/bot/start", methods=["POST"])
def api_bot_start():
    """Bot start buyrug'ini qabul qilish"""
    data = request.json or {}
    bot_token = data.get("bot_token")
    user_id = data.get("user_id")
    
    if not bot_token or not user_id:
        return jsonify({"ok": False, "error": "Bot token va user_id kerak"}), 400
    
    # Bot tokenni tekshirish (oddiy tekshirish)
    try:
        import requests
        bot_info = requests.get(f"https://api.telegram.org/bot{bot_token}/getMe").json()
        if not bot_info.get("ok"):
            return jsonify({"ok": False, "error": "Noto'g'ri bot token"}), 400
        
        bot_info_result = bot_info["result"]
        bot_username = bot_info_result.get("username")
        
        # Web app URL ni qaytarish
        web_app_url = f"http://localhost:8080?user_id={user_id}&bot_token={bot_token}"
        
        # Bot token ma'lumotlarini hash qilish
        import hashlib
        bot_token_hash = hashlib.sha256(bot_token.encode()).hexdigest()[:16]

        return jsonify({
            "ok": True,
            "web_app_url": web_app_url,
            "bot_username": bot_username,
            "bot_id": bot_info_result.get("id"),
            "bot_token_hash": bot_token_hash,
            "first_name": bot_info_result.get("first_name"),
            "can_join_groups": bot_info_result.get("can_join_groups", False),
            "can_read_all_group_messages": bot_info_result.get("can_read_all_group_messages", False),
            "supports_inline_queries": bot_info_result.get("supports_inline_queries", False),
            "message": "🤖 Botimizdan foydalanish uchun pastdagi tugmani bosing!"
        })
        
    except Exception as e:
        return jsonify({"ok": False, "error": f"Xatolik: {str(e)}"}), 500

@app.route("/api/send_code", methods=["POST"])
def api_send_code():
    phone = (request.json or {}).get("phone", "").strip()
    if not phone: return jsonify({"ok": False, "error": "Telefon kiriting"}), 400
    
    # FIX: Avvalgi pending sessionni tozalash
    with _pend_lock:
        _pending.pop(phone, None)
    
    async def _do():
        c = TelegramClient(
            StringSession(), API_ID, API_HASH,
            device_model="Samsung Galaxy S23",
            system_version="Android 13",
            app_version="10.3.2",
            lang_code="uz",
            system_lang_code="uz-UZ",
        )
        try:
            await c.connect()
            if not c.is_connected():
                raise Exception("Telegram serveriga ulanib bo'lmadi")
            result = await c.send_code_request(phone)
            ss = c.session.save()
            await c.disconnect()
            return result.phone_code_hash, ss
        except Exception as e:
            try: await c.disconnect()
            except: pass
            raise
    
    try:
        phone_code_hash, ss = run_async(_do())
    except Exception as e:
        error_msg = str(e)
        el = error_msg.lower()
        if "phone number" in el or "invalid" in el:
            error_msg = "Telefon raqami noto'g'ri formatda (+998XXXXXXXXX)"
        elif "flood" in el:
            import re as _re
            m = _re.search(r'(\d+)', error_msg)
            wait = m.group(1) if m else "?"
            error_msg = f"Ko'p urinish. {wait} soniya kuting"
        elif "api_id" in el or "api_hash" in el:
            error_msg = "API sozlamalari noto'g'ri"
        elif "network" in el or "connect" in el or "timeout" in el:
            error_msg = "Tarmoq xatosi. Internet aloqasini tekshiring"
        elif "auth" in el:
            error_msg = "Avtorizatsiya xatosi. Keyinroq urinib ko'ring"
        return jsonify({"ok": False, "error": error_msg}), 400

    with _pend_lock:
        _pending[phone] = {"h": phone_code_hash, "ss": ss}
    return jsonify({"ok": True})

@app.route("/api/verify_code", methods=["POST"])
def api_verify_code():
    d = request.json or {}
    phone, code = d.get("phone","").strip(), d.get("code","").strip()
    with _pend_lock: p = _pending.get(phone)
    if not p: return jsonify({"ok": False, "error": "Avval kod yuborish kerak"}), 400
    
    async def _do():
        # FIX: Avvalgi session stringdan davom etish (telefon raqamini saqlaydi)
        c = make_client(p["ss"])
        await c.connect()
        try:
            await c.sign_in(phone, code, phone_code_hash=p["h"])
        except SessionPasswordNeededError:
            ss = c.session.save()
            await c.disconnect()
            return "2fa", ss
        ss = c.session.save()
        await c.disconnect()
        return "ok", ss
    
    try: status, ss = run_async(_do())
    except PhoneCodeInvalidError: return jsonify({"ok": False, "error": "Kod noto'g'ri"}), 400
    except PhoneCodeExpiredError: return jsonify({"ok": False, "error": "Kod muddati o'tgan"}), 400
    except Exception as e: return jsonify({"ok": False, "error": str(e)}), 400
    
    if status == "2fa":
        with _pend_lock: _pending[phone]["ss"] = ss
        return jsonify({"ok": True, "need_2fa": True})
    save_session(phone, ss)
    with _pend_lock: _pending.pop(phone, None)
    session["phone"] = phone
    # Auto-link Telegram user_id agar yuborilgan bo'lsa
    try:
        tg_uid = int(d.get("tg_user_id") or 0)
        if tg_uid:
            _set_tg_user_id(phone, tg_uid)
    except (TypeError, ValueError):
        pass
    return jsonify({"ok": True, "need_2fa": False})

@app.route("/api/verify_2fa", methods=["POST"])
def api_verify_2fa():
    d = request.json or {}
    phone, pw = d.get("phone","").strip(), d.get("password","").strip()
    with _pend_lock: p = _pending.get(phone)
    if not p: return jsonify({"ok": False, "error": "Sessiya topilmadi"}), 400
    
    async def _do():
        c = make_client(p["ss"])
        await c.connect()
        await c.sign_in(password=pw)
        ss = c.session.save()
        await c.disconnect()
        return ss
    
    try: ss = run_async(_do())
    except Exception as e: return jsonify({"ok": False, "error": str(e)}), 400
    save_session(phone, ss)
    with _pend_lock: _pending.pop(phone, None)
    session["phone"] = phone
    return jsonify({"ok": True})

@app.route("/api/logout", methods=["POST"])
def api_logout():
    phone = session.pop("phone", None)
    if phone: del_session(phone)
    return jsonify({"ok": True})


# ── Telegram user_id <-> phone linkage (for bot notifications) ───────────────

def _set_tg_user_id(phone: str, tg_user_id: int):
    if mongo_connected:
        sessions_col.update_one({"phone": phone}, {"$set": {"tg_user_id": int(tg_user_id)}}, upsert=True)
    else:
        data = jload(Path("tg_links.json"), {})
        data[phone] = int(tg_user_id)
        jsave(Path("tg_links.json"), data)

def _get_tg_user_id(phone: str):
    if mongo_connected:
        doc = sessions_col.find_one({"phone": phone})
        return doc.get("tg_user_id") if doc else None
    data = jload(Path("tg_links.json"), {})
    return data.get(phone)

@app.route("/api/link_tg", methods=["POST"])
def api_link_tg():
    """Web app o'zining Telegram user_id sini biriktiradi (bot xabar yuborishi uchun)."""
    phone = get_current_phone()
    if not phone:
        return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    d = request.json or {}
    try:
        tg_user_id = int(d.get("tg_user_id") or 0)
    except (TypeError, ValueError):
        tg_user_id = 0
    if not tg_user_id:
        return jsonify({"ok": False, "error": "tg_user_id kerak"}), 400
    _set_tg_user_id(phone, tg_user_id)
    return jsonify({"ok": True})


# ── Bot uchun ichki API ───────────────────────────────────────────────────────

def _check_internal_token():
    tok = request.headers.get("X-Internal-Token", "")
    return INTERNAL_TOKEN and tok == INTERNAL_TOKEN

@app.route("/api/internal/active")
def api_internal_active():
    """Faol jarayonlar ro'yxati (bot uchun)."""
    if not _check_internal_token():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    out = []
    with _bcast_lock:
        for phone, st in _broadcasts.items():
            if not st.get("running"):
                continue
            tg_uid = _get_tg_user_id(phone)
            if not tg_uid:
                continue
            out.append({
                "phone": phone,
                "tg_user_id": tg_uid,
                "done": st.get("done", 0),
                "failed": st.get("failed", 0),
                "total": st.get("total", 0),
                "cycles": st.get("cycles", 0),
                "cur": st.get("cur", ""),
            })
    return jsonify({"ok": True, "active": out})

@app.route("/api/internal/stop", methods=["POST"])
def api_internal_stop():
    """Bot tugmasi orqali to'xtatish."""
    if not _check_internal_token():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    d = request.json or {}
    phone = (d.get("phone") or "").strip()
    if not phone:
        return jsonify({"ok": False, "error": "phone kerak"}), 400
    with _bcast_lock:
        if phone in _broadcasts:
            _broadcasts[phone]["stop"] = True
            return jsonify({"ok": True, "stopped": True})
    return jsonify({"ok": True, "stopped": False})


@app.route("/api/internal/view_ack", methods=["POST"])
def api_internal_view_ack():
    """Bot 'Ko'rdim' tugmasini bosganda chaqiradi."""
    if not _check_internal_token():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    d = request.json or {}
    bid = (d.get("broadcast_id") or "").strip()
    tg_uid = int(d.get("tg_user_id") or 0)
    if not bid or not tg_uid:
        return jsonify({"ok": False, "error": "params"}), 400
    if mongo_connected:
        broadcasts_col = db["admin_broadcasts"]
        broadcasts_col.update_one(
            {"_id": bid},
            {"$addToSet": {"viewed": tg_uid}, "$set": {"updated_at": time.time()}},
        )
    else:
        path = Path("admin_broadcasts.json")
        data = jload(path, {"items": []})
        for it in data.get("items", []):
            if it.get("id") == bid:
                v = set(it.get("viewed", []))
                v.add(tg_uid)
                it["viewed"] = list(v)
                break
        jsave(path, data)
    return jsonify({"ok": True})


# ── Admin broadcast (xabar yuborish) ──────────────────────────────────────────

def _all_linked_users():
    """Returns list of {phone, tg_user_id, name}."""
    out = []
    if mongo_connected:
        for doc in sessions_col.find({"tg_user_id": {"$exists": True, "$ne": None}}):
            tg = doc.get("tg_user_id")
            if not tg: continue
            out.append({"phone": doc.get("phone"), "tg_user_id": int(tg)})
    else:
        data = jload(Path("tg_links.json"), {})
        for ph, tg in data.items():
            if tg: out.append({"phone": ph, "tg_user_id": int(tg)})
    return out


def _save_broadcast(rec: dict):
    if mongo_connected:
        broadcasts_col = db["admin_broadcasts"]
        broadcasts_col.replace_one({"_id": rec["id"]}, {**rec, "_id": rec["id"]}, upsert=True)
    else:
        path = Path("admin_broadcasts.json")
        data = jload(path, {"items": []})
        items = [x for x in data.get("items", []) if x.get("id") != rec["id"]]
        items.insert(0, rec)
        jsave(path, {"items": items[:200]})


def _list_broadcasts():
    if mongo_connected:
        broadcasts_col = db["admin_broadcasts"]
        out = []
        for doc in broadcasts_col.find().sort("created_at", -1).limit(100):
            doc["id"] = doc.pop("_id", doc.get("id"))
            out.append(doc)
        return out
    return jload(Path("admin_broadcasts.json"), {"items": []}).get("items", [])


@app.route("/api/admin/broadcast", methods=["POST"])
def api_admin_broadcast():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "auth"}), 401
    if not BOT_TOKEN:
        return jsonify({"ok": False, "error": "BOT_TOKEN sozlanmagan"}), 400
    d = request.json or {}
    text = (d.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "Matn bo'sh"}), 400

    bid = f"b_{int(time.time()*1000)}"
    users = _all_linked_users()
    sent, failed, fail_details = 0, 0, []

    for u in users:
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
            payload = {
                "chat_id": int(u["tg_user_id"]),
                "text": text,
                "reply_markup": json.dumps({
                    "inline_keyboard": [[{"text": "✅ Ko'rdim", "callback_data": f"view:{bid}"}]]
                }),
            }
            data_enc = _urlparse.urlencode(payload).encode()
            r = _urlreq.urlopen(url, data=data_enc, timeout=10)
            r.read()
            sent += 1
        except Exception as e:
            failed += 1
            fail_details.append({"phone": u.get("phone"), "error": str(e)[:120]})

    rec = {
        "id": bid,
        "text": text,
        "created_at": time.time(),
        "sent": sent,
        "failed": failed,
        "total_users": len(users),
        "viewed": [],
        "fail_details": fail_details[:30],
        "author": session.get("admin_login", "admin"),
    }
    _save_broadcast(rec)
    return jsonify({"ok": True, "id": bid, "sent": sent, "failed": failed, "total": len(users)})


@app.route("/api/admin/broadcasts")
def api_admin_broadcasts():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "auth"}), 401
    items = _list_broadcasts()
    out = []
    for it in items:
        out.append({
            "id": it.get("id"),
            "text": it.get("text", ""),
            "created_at": it.get("created_at", 0),
            "sent": it.get("sent", 0),
            "failed": it.get("failed", 0),
            "total_users": it.get("total_users", 0),
            "viewed_count": len(it.get("viewed", [])),
            "author": it.get("author", "admin"),
        })
    return jsonify({"ok": True, "items": out})


# ── Groups ────────────────────────────────────────────────────────────────────

@app.route("/api/groups")
def api_groups():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    cached = get_groups(phone)
    if cached: return jsonify({"ok": True, "groups": cached, "cached": True})
    ss = get_session(phone)
    if not ss: return jsonify({"ok": False, "error": "Sessiya yo'q"}), 401
    async def _do():
        c = make_client(ss)
        await c.start()
        groups = []
        async for dlg in c.iter_dialogs():
            e = dlg.entity
            if isinstance(e, Channel) and not e.broadcast:
                groups.append({"id": e.id, "title": dlg.name, "type": "super", "selected": True, "order": len(groups)})
            elif isinstance(e, Chat) and not getattr(e,"deactivated",False) and not getattr(e,"left",False):
                groups.append({"id": e.id, "title": dlg.name, "type": "group", "selected": True, "order": len(groups)})
        await c.disconnect()
        return groups
    try: groups = run_async(_do())
    except Exception as e: return jsonify({"ok": False, "error": str(e)}), 500
    save_groups(phone, groups)
    return jsonify({"ok": True, "groups": groups, "cached": False})

@app.route("/api/groups/refresh", methods=["POST"])
def api_groups_refresh():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    if mongo_connected:
        groups_col.delete_many({"phone": phone})
    return jsonify({"ok": True})

@app.route("/api/groups/save", methods=["POST"])
def api_groups_save():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    data = request.json or {}
    groups = data.get("groups", [])
    save_groups(phone, groups)
    return jsonify({"ok": True})


# ── Broadcast ─────────────────────────────────────────────────────────────────

@app.route("/api/send", methods=["POST"])
def api_send():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    ss = get_session(phone)
    if not ss: return jsonify({"ok": False, "error": "Sessiya yo'q"}), 401
    with _bcast_lock:
        if _broadcasts.get(phone, {}).get("running"):
            return jsonify({"ok": False, "error": "Yuborish ketmoqda"}), 400
    d = request.json or {}
    text      = (d.get("text") or "").strip()
    group_ids = [int(x) for x in (d.get("group_ids") or [])]
    delay_sec = max(0, int(d.get("delay_sec", 3)))
    interval_min = max(0, int(d.get("interval_min", 0)))
    if not text: return jsonify({"ok": False, "error": "Xabar yozing"}), 400
    if not group_ids: return jsonify({"ok": False, "error": "Guruh tanlanmagan"}), 400

    trial_data = get_trial_data(phone)
    if not trial_data.get("start_time"):
        trial_data["start_time"] = time.time()
        trial_data["used_seconds"] = 0
        save_trial_data(phone, trial_data)

    remaining_minutes = get_trial_remaining_minutes(phone)
    if remaining_minutes <= 0:
        return jsonify({"ok": False, "error": "Muddat tugadi. Admin bilan bog'laning"}), 400

    state = {"running": True, "stop": False, "total": len(group_ids),
             "done": 0, "failed": 0, "cur": "", "errors": [], "cycles": 0,
             "trial_start": trial_data["start_time"], "last_msg_time": 0}
    with _bcast_lock: _broadcasts[phone] = state

    PAUSE_MINUTES = 25

    def _notify_pause(reason: str):
        tg_uid = _get_tg_user_id(phone)
        msg = (
            f"⏸ Telegram seansi vaqtincha ishlamayapti ({reason}).\n\n"
            f"Yuborish {PAUSE_MINUTES} daqiqaga to'xtatib turildi. "
            f"Shu vaqtdan keyin avtomatik qayta urinib ko'raman."
        )
        if tg_uid:
            _bot_send(tg_uid, msg)
        with _bcast_lock:
            state["paused"] = True
            state["pause_reason"] = reason
            state["pause_until"] = time.time() + PAUSE_MINUTES * 60
            state["errors"].append(f"Pauza ({PAUSE_MINUTES} daq): {reason}")

    def _notify_resume():
        tg_uid = _get_tg_user_id(phone)
        if tg_uid:
            _bot_send(tg_uid, "▶️ Yuborish qayta yoqildi.")
        with _bcast_lock:
            state["paused"] = False
            state.pop("pause_until", None)
            state.pop("pause_reason", None)

    AUTH_INVALID_ERRORS = (
        AuthKeyError, AuthKeyUnregisteredError, AuthKeyDuplicatedError,
        SessionRevokedError, SessionExpiredError,
        UserDeactivatedError, UserDeactivatedBanError, UnauthorizedError,
    )

    async def _pause_and_wait():
        deadline = time.time() + PAUSE_MINUTES * 60
        while time.time() < deadline:
            with _bcast_lock:
                if state["stop"]: return False
            await asyncio.sleep(2)
        return True

    def worker():
        async def _do():
            ANTISPAM_DELAY = max(0, delay_sec)
            MIN_MSG_INTERVAL = 0
            cycle = 0
            last_cycle_time = time.time()
            auth_pause_reason = None

            while True:
                with _bcast_lock:
                    if state["stop"]: break

                c = make_client(ss)
                try:
                    await c.start()
                    await c.get_dialogs()
                except AUTH_INVALID_ERRORS as e:
                    try: await c.disconnect()
                    except: pass
                    _notify_pause(type(e).__name__)
                    ok = await _pause_and_wait()
                    if not ok: break
                    _notify_resume()
                    continue
                except Exception as e:
                    print(f"Failed to start client: {e}")
                    break

                auth_pause_reason = None
                while True:
                    cycle += 1
                    with _bcast_lock: state["cycles"] = cycle

                    for gid in group_ids:
                        with _bcast_lock:
                            if state["stop"]: break
                            state["cur"] = str(gid)

                        current_time = time.time()
                        time_since_last = current_time - state.get("last_msg_time", 0)
                        if time_since_last < MIN_MSG_INTERVAL:
                            wait_time = MIN_MSG_INTERVAL - time_since_last
                            await asyncio.sleep(wait_time)

                        try:
                            await c.send_message(gid, text)
                            with _bcast_lock:
                                state["done"] += 1
                                state["last_msg_time"] = time.time()
                            await asyncio.sleep(ANTISPAM_DELAY)
                        except FloodWaitError as e:
                            wait_seconds = e.seconds + 5
                            if wait_seconds > 3600:
                                with _bcast_lock:
                                    state["running"] = False
                                    state["stop"] = True
                                    state["errors"].append(f"Spam holati aniqlandi! {wait_seconds//3600} soat kutish kerak. Avtomatik to'xtatildi.")
                                print(f"Spam protection: Auto-stopped due to {wait_seconds} seconds wait time for user {phone}")
                                break
                            deadline = time.time() + wait_seconds
                            while time.time() < deadline:
                                with _bcast_lock:
                                    if state["stop"]: break
                                await asyncio.sleep(1)
                            try:
                                await c.send_message(gid, text)
                                with _bcast_lock:
                                    state["done"] += 1
                                    state["last_msg_time"] = time.time()
                            except AUTH_INVALID_ERRORS as e2:
                                auth_pause_reason = type(e2).__name__
                                break
                            except Exception as e2:
                                with _bcast_lock:
                                    state["failed"] += 1
                                    state["errors"].append(f"{gid}: {e2}")
                        except (ChatWriteForbiddenError, UserBannedInChannelError, ChannelPrivateError, ValueError) as e:
                            with _bcast_lock:
                                state["failed"] += 1
                                state["errors"].append(f"{gid}: ruxsat yo'q")
                        except SlowModeWaitError as e:
                            wait_seconds = e.seconds + 2
                            deadline = time.time() + wait_seconds
                            while time.time() < deadline:
                                with _bcast_lock:
                                    if state["stop"]: break
                                await asyncio.sleep(1)
                            try:
                                await c.send_message(gid, text)
                                with _bcast_lock:
                                    state["done"] += 1
                                    state["last_msg_time"] = time.time()
                            except AUTH_INVALID_ERRORS as e2:
                                auth_pause_reason = type(e2).__name__
                                break
                            except Exception as e2:
                                with _bcast_lock:
                                    state["failed"] += 1
                                    state["errors"].append(f"{gid}: slowmode xato")
                        except AUTH_INVALID_ERRORS as e:
                            auth_pause_reason = type(e).__name__
                            break
                        except Exception as e:
                            if isinstance(e, AUTH_INVALID_ERRORS):
                                auth_pause_reason = type(e).__name__
                                break
                            with _bcast_lock:
                                state["failed"] += 1
                                state["errors"].append(f"{gid}: {e}")

                    if auth_pause_reason: break
                    with _bcast_lock:
                        if state["stop"] or interval_min == 0: break

                    if interval_min > 0:
                        cycle_time = time.time() - last_cycle_time
                        if cycle_time < interval_min * 60:
                            wait_time = (interval_min * 60) - cycle_time
                            deadline = time.time() + wait_time
                            while time.time() < deadline:
                                with _bcast_lock:
                                    if state["stop"]: break
                                await asyncio.sleep(1)
                        last_cycle_time = time.time()

                try: await c.disconnect()
                except: pass

                if auth_pause_reason:
                    _notify_pause(auth_pause_reason)
                    ok = await _pause_and_wait()
                    if not ok: break
                    _notify_resume()
                    continue
                else:
                    break

            with _bcast_lock: state["running"] = False
        
        loop = asyncio.new_event_loop()
        loop.run_until_complete(_do())
        loop.close()

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/send/status")
def api_send_status():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    with _bcast_lock: s = dict(_broadcasts.get(phone, {}))
    if not s: return jsonify({"ok": True, "running": False})
    return jsonify({"ok": True, **s})

@app.route("/api/trial")
def api_trial():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False, "error": "Login qilinmagan"}), 401
    data = get_trial_data(phone)
    remaining_minutes = get_trial_remaining_minutes(phone)
    return jsonify({
        "ok": True,
        "has_trial": data.get("start_time") is not None,
        "remaining_minutes": remaining_minutes,
        "used_one_time": data.get("used_one_time", False)
    })

@app.route("/api/send/stop", methods=["POST"])
def api_send_stop():
    phone = get_current_phone()
    if not phone: return jsonify({"ok": False}), 401
    with _bcast_lock:
        if phone in _broadcasts: _broadcasts[phone]["stop"] = True
    return jsonify({"ok": True})


# ── Admin Data ────────────────────────────────────────────────────────────────

ADMIN_FILE    = Path("admin_data.json")
ADMIN_DEFAULT = {"login": "admin", "pass": "admin123", "pricePerDay": 500}

def get_admin_data():
    return jload(ADMIN_FILE, {
        "creds": {"login": ADMIN_DEFAULT["login"], "pass": ADMIN_DEFAULT["pass"]},
        "pricePerDay": ADMIN_DEFAULT["pricePerDay"],
        "users": [],
        "payments": []
    })

def save_admin_data(d):
    jsave(ADMIN_FILE, d)

def check_admin_auth():
    return session.get("admin_logged_in", False)

# ── Admin Auth ────────────────────────────────────────────────────────────────

@app.route("/api/admin/login", methods=["POST"])
def api_admin_login():
    d = request.json or {}
    login = d.get("login", "").strip()
    pw    = d.get("pass", "")
    data  = get_admin_data()
    creds = data.get("creds", ADMIN_DEFAULT)
    if login == creds["login"] and pw == creds["pass"]:
        session["admin_logged_in"] = True
        session["admin_login"] = login
        return jsonify({"ok": True, "login": login})
    return jsonify({"ok": False, "error": "Login yoki parol noto'g'ri"}), 401

@app.route("/api/admin/logout", methods=["POST"])
def api_admin_logout():
    session.pop("admin_logged_in", None)
    session.pop("admin_login", None)
    return jsonify({"ok": True})

@app.route("/api/admin/me")
def api_admin_me():
    if not check_admin_auth():
        return jsonify({"ok": False, "logged_in": False})
    return jsonify({"ok": True, "logged_in": True, "login": session.get("admin_login", "admin")})

# ── Admin Stats ───────────────────────────────────────────────────────────────

@app.route("/api/admin/stats")
def api_admin_stats():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401

    data = get_admin_data()
    users = data.get("users", [])
    payments = data.get("payments", [])

    telegram_users = get_saved_phones()

    now = time.time() * 1000
    active = 0
    blocked = 0
    expiring_soon = []
    for u in users:
        days_left = max(0, u["days"] - (now - u["startDate"]) / 86400000)
        if days_left <= 0:
            blocked += 1
        else:
            active += 1
            if days_left <= 3:
                expiring_soon.append({**u, "daysLeft": round(days_left, 1)})

    total_income = sum(p["amount"] for p in payments)
    import datetime
    now_dt = datetime.datetime.now()
    month_income = sum(
        p["amount"] for p in payments
        if datetime.datetime.fromtimestamp(p["date"]/1000).month == now_dt.month
        and datetime.datetime.fromtimestamp(p["date"]/1000).year == now_dt.year
    )

    total_groups = groups_col.count_documents({}) if mongo_connected else 0

    return jsonify({
        "ok": True,
        "total_users": len(users),
        "active_users": active,
        "blocked_users": blocked,
        "total_income": total_income,
        "month_income": month_income,
        "expiring_soon": expiring_soon[:5],
        "telegram_sessions": len(telegram_users),
        "telegram_phones": telegram_users,
        "total_groups": total_groups,
        "pricePerDay": data.get("pricePerDay", 500),
        "recent_payments": sorted(payments, key=lambda x: x["date"], reverse=True)[:5]
    })

# ── Admin Users ────────────────────────────────────────────────────────────────

@app.route("/api/admin/users")
def api_admin_users():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    data = get_admin_data()
    users = data.get("users", [])
    now = time.time() * 1000
    for u in users:
        u["daysLeft"] = max(0, round(u["days"] - (now - u["startDate"]) / 86400000, 1))
        u["computedStatus"] = "blocked" if u["daysLeft"] <= 0 else "active"
    return jsonify({"ok": True, "users": users})

@app.route("/api/admin/users/add", methods=["POST"])
def api_admin_users_add():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    d = request.json or {}
    name  = d.get("name", "").strip()
    phone = d.get("phone", "").strip()
    limit = int(d.get("limit", 100))
    days  = int(d.get("days", 1))
    if not name or not phone:
        return jsonify({"ok": False, "error": "Ism va telefon majburiy"}), 400
    if days < 1:
        return jsonify({"ok": False, "error": "Muddat tanlang"}), 400

    data = get_admin_data()
    price_per_day = data.get("pricePerDay", 500)
    new_id = int(time.time() * 1000)
    user = {
        "id": new_id, "name": name, "phone": phone,
        "limit": limit, "days": days,
        "startDate": int(time.time() * 1000), "status": "active"
    }
    payment = {
        "id": new_id + 1, "userId": new_id, "name": name, "phone": phone,
        "days": days, "amount": days * price_per_day,
        "date": int(time.time() * 1000)
    }
    data["users"].append(user)
    data["payments"].append(payment)
    save_admin_data(data)
    return jsonify({"ok": True, "user": user, "payment": payment})

@app.route("/api/admin/users/edit", methods=["POST"])
def api_admin_users_edit():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    d = request.json or {}
    uid   = int(d.get("id", 0))
    name  = d.get("name", "").strip()
    phone = d.get("phone", "").strip()
    limit = int(d.get("limit", 100))
    days  = int(d.get("days", 1))
    if not uid:
        return jsonify({"ok": False, "error": "ID topilmadi"}), 400

    data = get_admin_data()
    user = next((u for u in data["users"] if u["id"] == uid), None)
    if not user:
        return jsonify({"ok": False, "error": "Foydalanuvchi topilmadi"}), 404
    user.update({"name": name, "phone": phone, "limit": limit,
                 "days": days, "startDate": int(time.time() * 1000), "status": "active"})
    save_admin_data(data)
    return jsonify({"ok": True, "user": user})

@app.route("/api/admin/users/delete", methods=["POST"])
def api_admin_users_delete():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    uid = int((request.json or {}).get("id", 0))
    data = get_admin_data()
    before = len(data["users"])
    data["users"] = [u for u in data["users"] if u["id"] != uid]
    if len(data["users"]) == before:
        return jsonify({"ok": False, "error": "Topilmadi"}), 404
    save_admin_data(data)
    return jsonify({"ok": True})

# ── Admin Payments ────────────────────────────────────────────────────────────

@app.route("/api/admin/payments")
def api_admin_payments():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    data = get_admin_data()
    payments = sorted(data.get("payments", []), key=lambda x: x["date"], reverse=True)
    return jsonify({"ok": True, "payments": payments})

# ── Admin Settings ────────────────────────────────────────────────────────────

@app.route("/api/admin/settings", methods=["GET"])
def api_admin_settings_get():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    data = get_admin_data()
    return jsonify({
        "ok": True,
        "pricePerDay": data.get("pricePerDay", 500),
        "login": data.get("creds", {}).get("login", "admin")
    })

@app.route("/api/admin/settings", methods=["POST"])
def api_admin_settings_save():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    d = request.json or {}
    data = get_admin_data()
    if "pricePerDay" in d:
        data["pricePerDay"] = max(1, int(d["pricePerDay"]))
    if "login" in d and d["login"].strip():
        data.setdefault("creds", {})["login"] = d["login"].strip()
    if "pass" in d and d["pass"]:
        data.setdefault("creds", {})["pass"] = d["pass"]
    save_admin_data(data)
    return jsonify({"ok": True})

# ── Admin Telegram Sessions ───────────────────────────────────────────────────

@app.route("/api/admin/sessions")
def api_admin_sessions():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    
    phones = get_saved_phones()
    result = []
    for phone in phones:
        grps = get_groups(phone)
        result.append({
            "phone": phone,
            "groups_count": len(grps),
            "selected_count": sum(1 for g in grps if g.get("selected"))
        })
    return jsonify({"ok": True, "sessions": result})

@app.route("/api/admin/sessions/delete", methods=["POST"])
def api_admin_sessions_delete():
    if not check_admin_auth():
        return jsonify({"ok": False, "error": "Kirish talab etiladi"}), 401
    phone = (request.json or {}).get("phone", "")
    del_session(phone)
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)
