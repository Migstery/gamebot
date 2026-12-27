"""Бот-воронка: Instagram -> бот -> проверка подписки на канал -> пост с картинкой.

Переменные окружения:
  BOT_TOKEN     токен от @BotFather
  CHANNEL_ID    числовой id канала (-100...), бот должен быть АДМИНОМ канала
  CHANNEL_LINK  ссылка-приглашение на канал (https://t.me/+...)
  ADMIN_IDS     твой Telegram id (несколько через запятую)
  DATA_DIR      куда писать базу (по умолчанию ./data)
"""
import asyncio
import difflib
import logging
import os
import re
import sqlite3

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    MessageOriginChannel,
)
from aiogram.utils.text_decorations import html_decoration

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ.get("CHANNEL_ID", "0") or 0)
CHANNEL_LINK = os.environ.get("CHANNEL_LINK", "https://t.me/+C_5F0i5IvNpiZDUx")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
NOTIFY_ID = int(os.environ.get("NOTIFY_ID", "0") or 0)  # кому слать уведомления о переходах с сайта
DATA_DIR = os.environ.get("DATA_DIR", "data")

os.makedirs(DATA_DIR, exist_ok=True)
db = sqlite3.connect(os.path.join(DATA_DIR, "games.db"))
db.row_factory = sqlite3.Row
db.execute(
    "CREATE TABLE IF NOT EXISTS games("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, aliases TEXT, photo TEXT, caption TEXT)"
)
db.execute("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, first_seen TEXT DEFAULT CURRENT_TIMESTAMP)")
db.execute(
    "CREATE TABLE IF NOT EXISTS visits("
    "date TEXT DEFAULT CURRENT_TIMESTAMP, user_id INTEGER, username TEXT, param TEXT)"
)
if "html" not in [r["name"] for r in db.execute("PRAGMA table_info(games)")]:
    db.execute("ALTER TABLE games ADD COLUMN html INTEGER DEFAULT 0")
db.commit()

dp = Dispatcher()


def norm(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", s.lower().replace("ё", "е"))


def all_games():
    return db.execute("SELECT * FROM games ORDER BY id").fetchall()


def find_game(query: str):
    q = norm(query)
    if not q:
        return None
    best, best_score = None, 0.0
    for g in all_games():
        names = [g["title"]] + [a for a in (g["aliases"] or "").split("|") if a]
        for name in names:
            n = norm(name)
            if not n:
                continue
            if q == n:
                return g
            score = difflib.SequenceMatcher(None, q, n).ratio()
            if len(q) >= 4 and (q in n or n in q):
                score = max(score, 0.85)
            if score > best_score:
                best, best_score = g, score
    return best if best_score >= 0.7 else None


def games_keyboard():
    rows = [[InlineKeyboardButton(text=g["title"], callback_data=f"g:{g['id']}")] for g in all_games()[:30]]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not CHANNEL_ID:
        return True  # канал ещё не настроен — не блокируем (для теста)
    try:
        m = await bot.get_chat_member(CHANNEL_ID, user_id)
    except Exception:
        logging.exception("get_chat_member failed (бот админ в канале? верный CHANNEL_ID?)")
        return False
    if m.status in ("member", "administrator", "creator"):
        return True
    return m.status == "restricted" and bool(getattr(m, "is_member", False))


def sub_keyboard(game_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_LINK)],
            [InlineKeyboardButton(text="✅ Я подписался, проверить", callback_data=f"chk:{game_id}")],
        ]
    )


async def deliver(bot: Bot, chat_id: int, user_id: int, game, via: Message | None = None):
    """Проверить подписку и выдать пост либо попросить подписаться."""
    if await is_subscribed(bot, user_id):
        photos = game["photo"].split("|")  # в базе file_id через |
        mode = "HTML" if game["html"] else None
        if len(photos) == 1:
            await bot.send_photo(chat_id, photos[0], caption=game["caption"] or None, parse_mode=mode)
        else:  # альбом: текст ставится к первой картинке
            media = [
                InputMediaPhoto(media=p, caption=(game["caption"] or None) if i == 0 else None, parse_mode=mode)
                for i, p in enumerate(photos)
            ]
            await bot.send_media_group(chat_id, media)
        return True
    await bot.send_message(
        chat_id,
        f"Чтобы получить «{game['title']}», подпишись на наш канал, "
        "потом нажми «Я подписался».",
        reply_markup=sub_keyboard(game["id"]),
    )
    return False


WELCOME = (
    "Привет! 👋 Выбери игру, которую ищешь, кнопкой ниже:"
)


async def track_source(m: Message, param: str):
    """Записать переход по ссылке ?start=param и один раз уведомить о новом человеке."""
    user = m.from_user
    first = not db.execute(
        "SELECT 1 FROM visits WHERE user_id=? AND param=?", (user.id, param)
    ).fetchone()
    db.execute(
        "INSERT INTO visits(user_id, username, param) VALUES(?,?,?)",
        (user.id, user.username, param),
    )
    db.commit()
    logging.info("start param=%s user_id=%s username=%s", param, user.id, user.username)
    if first and NOTIFY_ID:
        who = f"@{user.username}" if user.username else f"{user.full_name} (id {user.id}, без username)"
        try:
            await m.bot.send_message(NOTIFY_ID, f"Новый пользователь с сайта: {who}")
        except Exception:
            logging.exception("не удалось отправить уведомление")


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (m.from_user.id,))
    db.commit()
    arg = (command.args or "").strip()
    if arg and not (arg.startswith("g") and arg[1:].isdigit()):
        await track_source(m, arg)
    if arg.startswith("g") and arg[1:].isdigit():  # ссылка вида t.me/бот?start=g3
        g = db.execute("SELECT * FROM games WHERE id=?", (int(arg[1:]),)).fetchone()
        if g:
            await deliver(m.bot, m.chat.id, m.from_user.id, g)
            return
    await m.answer(WELCOME, reply_markup=games_keyboard())


@dp.callback_query(F.data.startswith("g:"))
async def pick(c: CallbackQuery):
    g = db.execute("SELECT * FROM games WHERE id=?", (int(c.data[2:]),)).fetchone()
    await c.answer()
    if g:
        await deliver(c.bot, c.message.chat.id, c.from_user.id, g)


@dp.callback_query(F.data.startswith("chk:"))
async def check(c: CallbackQuery):
    g = db.execute("SELECT * FROM games WHERE id=?", (int(c.data[4:]),)).fetchone()
    if not g:
        await c.answer("Игра не найдена", show_alert=True)
        return
    if await is_subscribed(c.bot, c.from_user.id):
        await c.answer("Подписка есть ✅")
        await deliver(c.bot, c.message.chat.id, c.from_user.id, g)
    else:
        await c.answer("Подписки пока не вижу. Подпишись и нажми ещё раз.", show_alert=True)


# ---------- админ ----------

def is_admin(m: Message) -> bool:
    return m.from_user and m.from_user.id in ADMIN_IDS


albums: dict[str, list[Message]] = {}  # media_group_id -> сообщения альбома


def formatted_text(m: Message) -> str:
    """Текст после | вместе с форматированием (скрытый, цитата, жирный, ссылки)."""
    caption = m.caption
    start = caption.index("|") + 1
    start += len(caption[start:]) - len(caption[start:].lstrip())
    text = caption[start:].rstrip()

    def units(x: str) -> int:  # Telegram считает позиции в UTF-16
        return len(x.encode("utf-16-le")) // 2

    begin, size = units(caption[:start]), units(text)
    entities = []
    for e in m.caption_entities or []:
        left = max(e.offset - begin, 0)
        right = min(e.offset + e.length - begin, size)
        if right > left:
            entities.append(e.model_copy(update={"offset": left, "length": right - left}))
    return html_decoration.unparse(text, entities)


def photo_ids(m: Message, album: list[Message] | None) -> str:
    return "|".join(x.photo[-1].file_id for x in (album or [m]))


# Альбом приходит отдельными сообщениями, подпись есть только у одного: собираем их вместе.
# Этот обработчик должен стоять ВЫШЕ /add и /edit.
@dp.message(F.photo, F.media_group_id, is_admin)
async def collect_album(m: Message):
    group = m.media_group_id
    if group in albums:
        albums[group].append(m)
        return
    albums[group] = [m]
    await asyncio.sleep(2)  # ждём остальные фото
    album = sorted(albums.pop(group), key=lambda x: x.message_id)
    for x in album:
        caption = x.caption or ""
        if caption.startswith("/add"):
            await add_game(x, album)
        elif caption.startswith("/edit"):
            await edit_game(x, album)


@dp.message(F.photo, F.caption.startswith("/add"), is_admin)
async def add_game(m: Message, album: list[Message] | None = None):
    body = m.caption[len("/add"):].strip()
    if "|" not in body:
        await m.answer("Формат подписи к фото:\n/add Название, синоним, синоним | Текст поста")
        return
    names, text = body.split("|", 1)
    parts = [p.strip() for p in names.split(",") if p.strip()]
    if not parts:
        await m.answer("Название пустое.")
        return
    text = text.strip()
    if len(text) > 1024:
        await m.answer(f"Текст {len(text)} символов, у подписи к фото лимит 1024. Сократи.")
        return
    cur = db.execute(
        "INSERT INTO games(title, aliases, photo, caption, html) VALUES(?,?,?,?,1)",
        (parts[0], "|".join(parts[1:]), photo_ids(m, album), formatted_text(m)),
    )
    db.commit()
    await m.answer(f"Добавил #{cur.lastrowid}: {parts[0]} (фото: {len(album or [m])})\nПрямая ссылка для инсты: t.me/{(await m.bot.me()).username}?start=g{cur.lastrowid}")


@dp.message(F.photo, F.caption.startswith("/edit"), is_admin)
async def edit_game(m: Message, album: list[Message] | None = None):
    body = m.caption[len("/edit"):].strip()
    head, _, rest = body.partition(" ")
    if not head.isdigit() or "|" not in rest:
        await m.answer("Формат подписи к фото:\n/edit НОМЕР Название, синоним | Новый текст поста")
        return
    names, text = rest.split("|", 1)
    parts = [p.strip() for p in names.split(",") if p.strip()]
    text = text.strip()
    if not parts or len(text) > 1024:
        await m.answer("Название пустое или текст длиннее 1024 символов.")
        return
    cur = db.execute(
        "UPDATE games SET title=?, aliases=?, photo=?, caption=?, html=1 WHERE id=?",
        (parts[0], "|".join(parts[1:]), photo_ids(m, album), formatted_text(m), int(head)),
    )
    db.commit()
    await m.answer(f"Обновил #{head}. Фото: {len(album or [m])}." if cur.rowcount else f"Игры #{head} нет. Номера смотри в /list.")


pending_broadcast: dict[int, tuple[int, int]] = {}  # admin_id -> (chat_id, message_id)


@dp.message(Command("broadcast"), is_admin)
async def broadcast_ask(m: Message):
    src = m.reply_to_message
    if not src:
        await m.answer(
            "Как разослать: отправь мне пост (фото с подписью или текст), "
            "потом ответь на него (Reply) командой /broadcast."
        )
        return
    n = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    pending_broadcast[m.from_user.id] = (src.chat.id, src.message_id)
    await m.answer(
        f"Разослать этот пост {n} пользователям, которые нажимали Старт?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Разослать", callback_data="bc:yes"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="bc:no"),
        ]]),
    )


@dp.callback_query(F.data.startswith("bc:"))
async def broadcast_go(c: CallbackQuery):
    if c.from_user.id not in ADMIN_IDS:
        await c.answer()
        return
    job = pending_broadcast.pop(c.from_user.id, None)
    await c.answer()
    if c.data == "bc:no" or not job:
        await c.message.edit_text("Рассылка отменена.")
        return
    await c.message.edit_text("Рассылаю…")
    ok = fail = 0
    for (uid,) in db.execute("SELECT id FROM users").fetchall():
        try:
            try:
                await c.bot.copy_message(uid, job[0], job[1])
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                await c.bot.copy_message(uid, job[0], job[1])
            ok += 1
        except Exception:
            fail += 1  # заблокировал бота или удалил аккаунт
        await asyncio.sleep(0.05)
    await c.message.answer(f"Готово. Доставлено: {ok}. Не доставлено (заблокировали бота): {fail}.")


@dp.message(Command("list"), is_admin)
async def list_games(m: Message):
    rows = all_games()
    uname = (await m.bot.me()).username
    n_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    text = "\n".join(f"#{g['id']} {g['title']} — t.me/{uname}?start=g{g['id']}" for g in rows) or "Игр пока нет."
    await m.answer(f"{text}\n\nПользователей: {n_users}")


@dp.message(Command("del"), is_admin)
async def del_game(m: Message, command: CommandObject):
    if not (command.args or "").strip().isdigit():
        await m.answer("Напиши: /del 3")
        return
    db.execute("DELETE FROM games WHERE id=?", (int(command.args),))
    db.commit()
    await m.answer("Удалил.")


@dp.message(Command("help"), is_admin)
async def admin_help(m: Message):
    await m.answer(
        "Админ-команды:\n"
        "• Отправь ФОТО с подписью: /add Название, синоним | Текст поста — добавить игру\n"
        "• Можно отправить до 10 фото одним альбомом, команду пиши в подписи\n"
        "• Фото с подписью: /edit НОМЕР Название | Текст — заменить игру (ссылка та же)\n"
        "• /broadcast — ответом на свой пост: разослать всем, кто нажал Старт\n"
        "• /list — игры и ссылки для инсты\n"
        "• /del N — удалить игру\n"
        "• Перешли сюда любой пост из канала — покажу CHANNEL_ID\n"
        "• /test — проверить, видит ли бот твою подписку"
    )


@dp.message(Command("test"), is_admin)
async def test_sub(m: Message):
    ok = await is_subscribed(m.bot, m.from_user.id)
    await m.answer(f"CHANNEL_ID={CHANNEL_ID}\nПодписка: {'да' if ok else 'нет / бот не админ / неверный id'}")


@dp.message(F.forward_origin.func(lambda o: isinstance(o, MessageOriginChannel)), is_admin)
async def channel_id(m: Message):
    await m.answer(f"CHANNEL_ID = {m.forward_origin.chat.id}")


@dp.message(F.text.regexp(r"^/(add|edit)\b"), is_admin)
async def need_photo(m: Message):
    await m.answer("Эта команда работает только с ФОТО: прикрепи картинку (как фото, не файлом) и напиши команду в подписи под ней.")


@dp.message(F.document, F.caption.regexp(r"^/(add|edit)\b"), is_admin)
async def need_photo_not_file(m: Message):
    await m.answer("Ты отправил картинку файлом. Отправь её как ФОТО (сними галочку «Сжать» / выбери «Фото»).")


# ---------- любой другой текст: снова показать кнопки ----------

@dp.message(F.text, ~F.text.startswith("/"))
async def any_text(m: Message):
    await m.answer("Выбери игру кнопкой 👇", reply_markup=games_keyboard())


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN)
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
