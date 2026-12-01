import asyncio, hashlib, hmac, json, os, re, sqlite3, time
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

TOKEN = os.environ["BOT_TOKEN"]                    # токен от BotFather
BASE_URL = os.environ["WEBAPP_URL"].rstrip("/")    # публичный https-адрес этого сервера
PORT = int(os.environ.get("PORT", 8080))
DB_PATH = os.environ.get("DB_PATH", "music.db")    # путь к базе (нужен постоянный диск)
ROOT = os.path.dirname(os.path.abspath(__file__))

YT = re.compile(r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|embed/|live/))([\w-]{11})")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS tracks(user_id INTEGER, yt_id TEXT, title TEXT, added INTEGER, PRIMARY KEY(user_id, yt_id));
CREATE TABLE IF NOT EXISTS playlists(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT);
CREATE TABLE IF NOT EXISTS pl_tracks(playlist_id INTEGER, yt_id TEXT, pos INTEGER, PRIMARY KEY(playlist_id, yt_id));
""")
try:
    db.execute("ALTER TABLE tracks ADD COLUMN author TEXT")  # для баз, созданных до этого обновления
except sqlite3.OperationalError:
    pass


# ---------- проверка подписи Telegram (без неё данные пользователя можно подделать) ----------
def user_from_init_data(init_data: str):
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    got = data.pop("hash", None)
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        return None
    try:
        return int(json.loads(data["user"])["id"])
    except Exception:
        return None


def auth(request) -> int:
    uid = user_from_init_data(request.headers.get("X-Init-Data", ""))
    if uid is None:
        raise web.HTTPUnauthorized()
    return uid


def owns(uid, pl) -> bool:
    return isinstance(pl, int) and db.execute(
        "SELECT 1 FROM playlists WHERE id=? AND user_id=?", (pl, uid)).fetchone() is not None


def has_track(uid, yt) -> bool:
    return isinstance(yt, str) and db.execute(
        "SELECT 1 FROM tracks WHERE user_id=? AND yt_id=?", (uid, yt)).fetchone() is not None


# ---------- API для Mini App ----------
async def api_state(request):
    uid = auth(request)
    tracks = [{"id": r[0], "title": r[1] or "", "added": r[2], "author": r[3] or ""} for r in db.execute(
        "SELECT yt_id, title, added, author FROM tracks WHERE user_id=? ORDER BY added DESC", (uid,))]
    pls = []
    for pid, name in db.execute("SELECT id, name FROM playlists WHERE user_id=? ORDER BY id", (uid,)).fetchall():
        ids = [r[0] for r in db.execute("SELECT yt_id FROM pl_tracks WHERE playlist_id=? ORDER BY pos", (pid,))]
        pls.append({"id": pid, "name": name, "tracks": ids})
    return web.json_response({"tracks": tracks, "pls": pls})


async def api_action(request):
    uid = auth(request)
    d = await request.json()
    op, pl, tr = d.get("op"), d.get("pl"), d.get("track")
    if op == "new_pl":
        name = str(d.get("name", "")).strip()[:60]
        if name:
            db.execute("INSERT INTO playlists(user_id, name) VALUES(?, ?)", (uid, name))
    elif op == "del_pl" and owns(uid, pl):
        db.execute("DELETE FROM pl_tracks WHERE playlist_id=?", (pl,))
        db.execute("DELETE FROM playlists WHERE id=?", (pl,))
    elif op == "pl_add" and owns(uid, pl) and has_track(uid, tr):
        db.execute("INSERT OR IGNORE INTO pl_tracks(playlist_id, yt_id, pos) VALUES(?, ?, "
                   "(SELECT COALESCE(MAX(pos), 0) + 1 FROM pl_tracks WHERE playlist_id=?))", (pl, tr, pl))
    elif op == "pl_remove" and owns(uid, pl) and isinstance(tr, str):
        db.execute("DELETE FROM pl_tracks WHERE playlist_id=? AND yt_id=?", (pl, tr))
    elif op == "del_track" and isinstance(tr, str):
        db.execute("DELETE FROM pl_tracks WHERE yt_id=? AND playlist_id IN "
                   "(SELECT id FROM playlists WHERE user_id=?)", (tr, uid))
        db.execute("DELETE FROM tracks WHERE user_id=? AND yt_id=?", (uid, tr))
    else:
        raise web.HTTPBadRequest()
    db.commit()
    return web.json_response({"ok": True})


async def index(request):
    return web.FileResponse(os.path.join(ROOT, "index.html"))


# ---------- бот ----------
bot = Bot(TOKEN)
dp = Dispatcher()


def open_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть плеер", web_app=WebAppInfo(url=BASE_URL))]])


async def get_info(yt_id: str):
    """Название и автор через официальный oEmbed YouTube. Если видео закрыто или встраивание запрещено, вернёт None."""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get("https://www.youtube.com/oembed",
                             params={"url": f"https://www.youtube.com/watch?v={yt_id}", "format": "json"},
                             timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    j = await r.json()
                    return j["title"], j.get("author_name") or ""
    except Exception:
        pass
    return None


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer("Отправьте мне ссылку на трек из YouTube, и он появится в вашем плеере.", reply_markup=open_kb())


@dp.message(F.text)
async def links(m: Message):
    ids = list(dict.fromkeys(YT.findall(m.text)))[:10]
    if not ids:
        await m.answer("Пришлите ссылку на видео из YouTube.")
        return
    added, failed = [], 0
    for yt in ids:
        info = await get_info(yt)
        if not info:
            failed += 1
            continue
        title, author = info
        db.execute("INSERT INTO tracks(user_id, yt_id, title, added, author) VALUES(?, ?, ?, ?, ?) "
                   "ON CONFLICT(user_id, yt_id) DO UPDATE SET title=excluded.title, author=excluded.author",
                   (m.from_user.id, yt, title, int(time.time()), author))
        added.append(title)
    db.commit()
    text = ""
    if added:
        text += "Добавлено:\n" + "\n".join("• " + t for t in added)
    if failed:
        text += ("\n\n" if text else "") + f"Не получилось добавить: {failed}. Видео закрыто, удалено или запрещает встраивание."
    await m.answer(text, reply_markup=open_kb() if added else None)


async def backfill():
    """Один раз добирает авторов для треков, добавленных до обновления."""
    for (yt,) in db.execute("SELECT DISTINCT yt_id FROM tracks WHERE author IS NULL").fetchall():
        info = await get_info(yt)
        if info:
            db.execute("UPDATE tracks SET author=? WHERE yt_id=?", (info[1], yt))
            db.commit()


async def main():
    asyncio.create_task(backfill())
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/state", api_state), web.post("/api/action", api_action)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
