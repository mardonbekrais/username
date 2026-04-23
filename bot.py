"""Telegram bot: /start tugmasi + 30 daqiqada faol jarayonlar haqida xabar va To'xtatish tugmasi."""
from __future__ import annotations

import logging
import os

import requests
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DEV_DOMAIN = os.getenv("REPLIT_DEV_DOMAIN", "").strip()
PROD_DOMAINS = os.getenv("REPLIT_DOMAINS", "").strip()
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "change-me-internal-token").strip()
INTERNAL_BASE = os.getenv("INTERNAL_BASE", "http://localhost:8080").rstrip("/")
STATUS_INTERVAL_SEC = int(os.getenv("STATUS_INTERVAL_SEC", "1800"))  # 30 daqiqa

if PROD_DOMAINS:
    WEB_APP_URL = f"https://{PROD_DOMAINS.split(',')[0].strip()}/"
elif DEV_DOMAIN:
    WEB_APP_URL = f"https://{DEV_DOMAIN}/"
else:
    WEB_APP_URL = os.getenv("WEB_APP_URL", "https://example.com/")


# ── Buyruqlar ────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    first_name = user.first_name if user else "do'st"
    # Web app login paytida tg_user_id ni biriktirish uchun URL ga qo'shamiz
    url = f"{WEB_APP_URL}?tg_user_id={user.id}" if user else WEB_APP_URL

    text = (
        f"Salom, {first_name}! 👋\n\n"
        "🤖 *AutoXabar* — Telegram guruhlarga avtomatik xabar yuborish tizimi.\n\n"
        "Pastdagi tugmani bosib ilovani oching 👇"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Ilovani ochish", web_app=WebAppInfo(url=url))],
        [InlineKeyboardButton("🛠 Admin panel", web_app=WebAppInfo(url=WEB_APP_URL + "admin"))],
        [InlineKeyboardButton("📊 Holatni ko'rish", callback_data="status")],
    ])

    await update.message.reply_text(text, reply_markup=keyboard, parse_mode="Markdown")
    logger.info("Sent /start response to user %s (%s)", user.id if user else "?", first_name)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛠 Admin panelni ochish", web_app=WebAppInfo(url=WEB_APP_URL + "admin"))]]
    )
    await update.message.reply_text(
        "🛠 *Admin panel*\n\nPastdagi tugmani bosing 👇",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "ℹ️ Yordam:\n\n"
        "/start — Ilovani ochish\n"
        "/admin — Admin panelni ochish\n"
        "/status — Faol jarayonlarni ko'rish\n"
        "/help — Ushbu yordam xabari\n\n"
        f"Web App: {WEB_APP_URL}"
    )


# ── Ichki API bilan ishlash ──────────────────────────────────────────────────

def _fetch_active() -> list[dict]:
    try:
        r = requests.get(
            f"{INTERNAL_BASE}/api/internal/active",
            headers={"X-Internal-Token": INTERNAL_TOKEN},
            timeout=10,
        )
        if r.ok:
            return (r.json() or {}).get("active", []) or []
    except Exception as e:
        logger.warning("active fetch failed: %s", e)
    return []


def _stop_phone(phone: str) -> bool:
    try:
        r = requests.post(
            f"{INTERNAL_BASE}/api/internal/stop",
            headers={"X-Internal-Token": INTERNAL_TOKEN},
            json={"phone": phone},
            timeout=10,
        )
        return r.ok and (r.json() or {}).get("ok", False)
    except Exception as e:
        logger.warning("stop call failed: %s", e)
        return False


def _format_status(item: dict) -> str:
    return (
        "📊 *Faol jarayon*\n\n"
        f"📱 Telefon: `{item.get('phone')}`\n"
        f"✅ Yuborildi: *{item.get('done', 0)}*\n"
        f"❌ Xatolik: *{item.get('failed', 0)}*\n"
        f"🔁 Sikl: *{item.get('cycles', 0)}*\n"
        f"📨 Guruhlar soni: *{item.get('total', 0)}*\n"
    )


def _stop_keyboard(phone: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⛔️ Yuborishni to'xtatish", callback_data=f"stop:{phone}")],
        [InlineKeyboardButton("🔄 Yangilash", callback_data="status")],
    ])


# ── 30 daqiqalik holat xabari ────────────────────────────────────────────────

async def status_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    items = _fetch_active()
    if not items:
        return
    for it in items:
        tg_uid = it.get("tg_user_id")
        phone = it.get("phone")
        if not tg_uid or not phone:
            continue
        try:
            await context.bot.send_message(
                chat_id=int(tg_uid),
                text=_format_status(it),
                reply_markup=_stop_keyboard(phone),
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.warning("status send failed for %s: %s", tg_uid, e)


# ── /status va inline tugma ──────────────────────────────────────────────────

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    items = [it for it in _fetch_active() if int(it.get("tg_user_id") or 0) == user.id]
    if not items:
        await update.message.reply_text("Hozir hech qanday faol jarayon yo'q.")
        return
    for it in items:
        await update.message.reply_text(
            _format_status(it),
            reply_markup=_stop_keyboard(it.get("phone")),
            parse_mode="Markdown",
        )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q:
        return
    await q.answer()
    data = q.data or ""

    if data == "status":
        user = q.from_user
        items = [it for it in _fetch_active() if int(it.get("tg_user_id") or 0) == user.id]
        if not items:
            await q.message.reply_text("Hozir hech qanday faol jarayon yo'q.")
            return
        for it in items:
            await q.message.reply_text(
                _format_status(it),
                reply_markup=_stop_keyboard(it.get("phone")),
                parse_mode="Markdown",
            )
        return

    if data.startswith("stop:"):
        phone = data.split(":", 1)[1]
        ok = _stop_phone(phone)
        if ok:
            await q.message.reply_text(f"⛔️ `{phone}` uchun yuborish to'xtatildi.", parse_mode="Markdown")
        else:
            await q.message.reply_text("To'xtatib bo'lmadi yoki jarayon allaqachon tugagan.")
        return

    if data.startswith("view:"):
        bid = data.split(":", 1)[1]
        try:
            requests.post(
                f"{INTERNAL_BASE}/api/internal/view_ack",
                headers={"X-Internal-Token": INTERNAL_TOKEN},
                json={"broadcast_id": bid, "tg_user_id": q.from_user.id},
                timeout=10,
            )
        except Exception as e:
            logger.warning("view_ack failed: %s", e)
        try:
            await q.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Ko'rdingiz", callback_data="noop")]
                ])
            )
        except Exception:
            pass
        return


# ── Ishga tushirish ──────────────────────────────────────────────────────────

def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi. Uni Secrets ga qo'shing.")

    logger.info("Bot ishga tushmoqda. Web App URL: %s", WEB_APP_URL)
    logger.info("Status interval: %s sek (~%s daqiqa)", STATUS_INTERVAL_SEC, STATUS_INTERVAL_SEC // 60)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))

    # 30 daqiqalik holat xabari
    if app.job_queue is not None:
        app.job_queue.run_repeating(
            status_job,
            interval=STATUS_INTERVAL_SEC,
            first=STATUS_INTERVAL_SEC,
            name="status_job",
        )
    else:
        logger.warning("JobQueue mavjud emas. `pip install \"python-telegram-bot[job-queue]\"` qiling.")

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
