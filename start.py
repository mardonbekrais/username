"""Render uchun bitta jarayonda Flask web + Telegram botni ishga tushiruvchi entrypoint."""
from __future__ import annotations

import os
import threading
import logging

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("start")


def run_web() -> None:
    from app import app
    port = int(os.getenv("PORT", "8080"))
    log.info("Web server starting on 0.0.0.0:%s", port)
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=port, threads=8)
    except Exception:
        log.exception("waitress mavjud emas, Flask dev server ishlatiladi")
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def run_bot() -> None:
    if not os.getenv("BOT_TOKEN", "").strip():
        log.warning("BOT_TOKEN topilmadi — bot ishga tushirilmaydi.")
        return
    try:
        from bot import main as bot_main
        bot_main()
    except Exception:
        log.exception("Bot xatolik bilan to'xtadi")


if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True, name="web").start()
    run_bot()
    threading.Event().wait()
