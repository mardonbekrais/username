# AutoXabar — Render Deploy

Flask web app + Telegram bot bitta jarayonda ishlaydi (`start.py`).
UptimeRobot uchun `/` va `/health` HEAD/GET so'rovlariga 200 javob qaytaradi.

## Lokalda ishga tushirish

```bash
cp .env.example .env   # qiymatlarni to'ldiring
pip install -r requirements.txt
python start.py
```

## Render'ga deploy

1. Loyihani GitHub'ga yuklang.
2. Render dashboard → **New +** → **Blueprint** → repo'ni tanlang.
3. `render.yaml` avtomatik o'qiladi. Quyidagi maxfiy o'zgaruvchilarni qo'lda kiriting:
   - `API_ID`, `API_HASH` (my.telegram.org)
   - `BOT_TOKEN` (@BotFather)
   - `MONGO_URI` (MongoDB Atlas)
   - `WEB_APP_URL` — Render bergan HTTPS URL (masalan `https://autoxabar.onrender.com/`)
4. Deploy tugagach, UptimeRobot'da yangi monitor yarating:
   - **Type:** HTTP(s)
   - **URL:** `https://<sizning-app>.onrender.com/health` (yoki `/`)
   - **Method:** HEAD
   - **Interval:** 5 daqiqa

Render'ning health check ham `/health` ga o'rnatilgan — service uxlab qolmaydi.

## Tuzilma

```
.
├── app.py              # Flask web server (HEAD/GET / + /health => 200)
├── bot.py              # Telegram bot (polling)
├── start.py            # Web + bot bitta jarayonda
├── requirements.txt
├── Procfile
├── render.yaml
├── templates/
│   ├── index.html
│   └── admin_panel.html
└── .env.example
```

## Bot buyruqlari

- `/start` — Web App tugmasi
- `/admin` — Admin panel
- `/status` — Faol jarayonlar
- `/help` — Yordam
