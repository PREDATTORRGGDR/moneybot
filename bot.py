import asyncio
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from decimal import Decimal

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]
# Админы, которым не слать алерт о новом пользователе (покупки им приходят как всем)
NEW_USER_ALERTS_OFF = {int(x) for x in os.getenv("NEW_USER_ALERTS_OFF", "").replace(" ", "").split(",") if x}
GRAM_AMOUNT = os.getenv("GRAM_AMOUNT", "0.1")
TON_WALLET = os.getenv("TON_WALLET", "")        # пусто = оплата GRAM недоступна
TONCENTER_KEY = os.getenv("TONCENTER_API_KEY", "")
# Можно несколько через запятую: под каждым будет своя кнопка
SUPPORT = [u.strip().lstrip("@") for u in os.getenv("SUPPORT_USERNAME", "").split(",") if u.strip()]
REVIEWS_URL = os.getenv("REVIEWS_URL", "")
REVIEWS_CHAT_ID = os.getenv("REVIEWS_CHAT_ID", "")
# Канал, подписка на который нужна, чтобы пользоваться ботом (бот должен быть в нём админом). Пусто = без проверки
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "").strip()
if REQUIRED_CHANNEL and not REQUIRED_CHANNEL.startswith(("@", "-")):
    REQUIRED_CHANNEL = "@" + REQUIRED_CHANNEL

BANNER = os.path.join(os.path.dirname(__file__), "assets", "banner.png")

# Оплата переводом на карту: покупатель переводит рубли и присылает PDF-чек, админ подтверждает вручную.
# Пусто CARD_NUMBER = способ недоступен. Цену в ₽ можно поменять в /admin.
CARD_NUMBER = os.getenv("CARD_NUMBER", "").replace(" ", "")
CARD_BANK = os.getenv("CARD_BANK", "")
CARD_HOLDER = os.getenv("CARD_HOLDER", "")
RECEIPT_MAX_BYTES = 10 * 1024 * 1024

# ---------- база ----------

db = sqlite3.connect(os.path.join(os.path.dirname(__file__), "bot.db"))
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, username TEXT, recipient TEXT,
    method TEXT, code TEXT, status TEXT DEFAULT 'new',
    charge_id TEXT UNIQUE, reviewed INTEGER DEFAULT 0, created INTEGER)""")
db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, username TEXT, first_seen INTEGER)")
db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
# Начатые оплаты GRAM и картой. Заказ (с номером) появляется только когда пришёл платёж или чек.
db.execute("""CREATE TABLE IF NOT EXISTS pending (
    code TEXT PRIMARY KEY, user_id INTEGER, username TEXT, recipient TEXT,
    method TEXT, amount TEXT, created INTEGER)""")
# Скриншоты комментариев для бесплатной активации. order_id пуст, пока заявку не отправили на проверку.
# uniq = file_unique_id: один и тот же файл дважды не засчитывается.
db.execute("""CREATE TABLE IF NOT EXISTS comment_shots (
    user_id INTEGER, file_id TEXT, uniq TEXT, kind TEXT, order_id INTEGER, created INTEGER,
    UNIQUE (user_id, uniq))""")
# Какие сообщения о заказе получил каждый админ: нажал кнопку один, отметка появляется у всех
db.execute("""CREATE TABLE IF NOT EXISTS admin_msgs (
    order_id INTEGER, chat_id INTEGER, message_id INTEGER, html TEXT, is_caption INTEGER)""")
for _table, _new_cols in (("orders", ("amount REAL", "paid_at INTEGER", "done_at INTEGER", "admin_id INTEGER",
                                      # оплата звёздами админу: до какого времени ждём и где экран с таймером
                                      "pay_deadline INTEGER", "buyer_msg INTEGER", "buyer_caption INTEGER")),
                          ("users", ("ref_by INTEGER", "ref_spent INTEGER DEFAULT 0"))):
    _cols = {r[1] for r in db.execute(f"PRAGMA table_info({_table})")}
    for _col in _new_cols:
        if _col.split()[0] not in _cols:
            db.execute(f"ALTER TABLE {_table} ADD COLUMN {_col}")
# Неоплаченные заказы больше не храним. Свежие начатые оплаты картой/GRAM переносим в pending,
# чтобы человек, который уже перевёл деньги, смог прислать чек или нажать «Я оплатил».
db.execute("""INSERT OR IGNORE INTO pending (code, user_id, username, recipient, method, amount, created)
              SELECT code, user_id, username, recipient, method,
                     CASE method WHEN 'card' THEN ? ELSE ? END, created FROM orders
              WHERE status='new' AND method IN ('card','ton') AND code IS NOT NULL AND created > ?""",
           (os.getenv("PRICE_RUB", ""), os.getenv("PRICE_TON", ""), int(time.time()) - 86400))
db.execute("DELETE FROM orders WHERE status='new'")
db.execute("DELETE FROM pending WHERE created < ?", (int(time.time()) - 7 * 86400,))  # брошенные оплаты
db.execute("UPDATE sqlite_sequence SET seq=(SELECT COALESCE(MAX(id), 0) FROM orders) WHERE name='orders'")
db.commit()


# ---------- настройки (меняются в /admin → «Цены и способы оплаты») ----------

DEFAULTS = {
    "price_stars": "35",
    "price_ton": os.getenv("PRICE_TON", ""),
    "price_rub": os.getenv("PRICE_RUB", ""),
    "ref_need": os.getenv("REF_NEED", "5"),
    "cmt_need": "100",
    "price_gift": "50",
    "rr_next": "0",  # чей следующий заказ: индекс в ADMIN_IDS (по кругу, 50/50)
    "m_stars": "1", "m_ton": "1", "m_card": "1", "m_ref": "1", "m_comments": "1", "m_gift": "1",
}


def cfg(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else DEFAULTS[key]


def set_cfg(key, value):
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (key, str(value)))
    db.commit()


def price_stars():
    return int(cfg("price_stars"))


def ref_need():
    return int(cfg("ref_need"))


def cmt_need():
    return int(cfg("cmt_need"))


def price_gift():
    return int(cfg("price_gift"))


# 29.11.2026: оплату в боте заменили подарком админу в личку. Один раз выключаем Stars, карту и GRAM;
# включить обратно можно в /admin → «Цены и способы оплаты».
if db.execute("SELECT 1 FROM settings WHERE key='gift_switch_done'").fetchone() is None:
    for _key in ("m_stars", "m_card", "m_ton"):
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '0')", (_key,))
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('gift_switch_done', '1')")
    db.commit()


def next_admin():
    """Чья очередь: заказы делятся между админами по кругу, поровну."""
    return ADMIN_IDS[int(cfg("rr_next")) % len(ADMIN_IDS)] if ADMIN_IDS else None


def advance_admin():
    """Очередь сдвигается, только когда заказ правда создан (повторный платёж очередь не съедает)."""
    if ADMIN_IDS:
        set_cfg("rr_next", (int(cfg("rr_next")) + 1) % len(ADMIN_IDS))


def order_admins(o):
    """Кому слать сообщения о заказе: назначенному админу, а у старых заказов без назначения всем."""
    return [o["admin_id"]] if o and o["admin_id"] in ADMIN_IDS else ADMIN_IDS


ADMIN_NICKS = {}  # admin_id -> @username (берём из профиля, кешируем)


async def admin_nick(bot: Bot, admin_id):
    if admin_id not in ADMIN_NICKS:
        try:
            ADMIN_NICKS[admin_id] = (await bot.get_chat(admin_id)).username or ""
        except Exception:
            logging.warning("no username for admin %s", admin_id, exc_info=True)
            return ""
    return ADMIN_NICKS[admin_id]


def method_available(method):
    """Способ вообще можно включить: для GRAM и карты нужны реквизиты в .env и цена."""
    if method == "ton":
        return bool(TON_WALLET and cfg("price_ton"))
    if method == "card":
        return bool(CARD_NUMBER and cfg("price_rub"))
    return True


def method_on(method):
    return method_available(method) and cfg(f"m_{method}") == "1"


def ref_stats(user_id):
    """(приглашено всего, доступно для бесплатной активации)"""
    invited = db.execute("SELECT COUNT(*) FROM users WHERE ref_by=?", (user_id,)).fetchone()[0]
    row = db.execute("SELECT ref_spent FROM users WHERE id=?", (user_id,)).fetchone()
    spent = (row[0] or 0) if row else 0
    return invited, max(invited - spent, 0)


def order(order_id):
    return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def new_order(user_id, username, recipient, method, amount, status="paid", charge_id=None, code=None):
    """Заказ создаётся, когда оплата пришла (paid), прислан чек или скрины (review)
    или оформлена заявка на оплату звёздами админу (wait). Каждый заказ достаётся одному админу по кругу."""
    now = int(time.time())
    cur = db.execute(
        "INSERT INTO orders (user_id, username, recipient, method, code, status, charge_id, amount, created, paid_at, "
        "admin_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (user_id, username, recipient, method, code, status, charge_id, amount, now,
         now if status == "paid" else None, next_admin()))
    db.commit()
    advance_admin()
    return cur.lastrowid


def set_status(order_id, status, charge_id=None, amount=None):
    now = int(time.time())
    db.execute("""UPDATE orders SET status=?, charge_id=COALESCE(?, charge_id), amount=COALESCE(?, amount),
                  paid_at=CASE WHEN ?='paid' OR (?='done' AND paid_at IS NULL) THEN ? ELSE paid_at END,
                  done_at=CASE WHEN ?='done' THEN ? ELSE done_at END WHERE id=?""",
               (status, charge_id, amount, status, status, now, status, now, order_id))
    db.commit()


# ---------- клавиатуры ----------

def btn(text, data=None, url=None, style=None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url, style=style)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


HOME = btn("🏠 В главное меню", "home")

def main_kb():
    # «Отзывы» сразу открывают канал с отзывами; без REVIEWS_URL остаётся экран внутри бота
    reviews = btn("⭐ Отзывы", url=REVIEWS_URL, style="primary") if REVIEWS_URL \
        else btn("⭐ Отзывы", "rev", style="primary")
    return kb(
        [btn("💎 Активация", "act", style="success")],
        [reviews],
        [btn("🆘 Поддержка", "sup", style="danger")],
    )


def main_text(user):
    name = f"@{user.username}" if user.username else html.escape(user.first_name)
    prices = []
    if method_on("gift"):
        prices.append(f"Стоимость {GRAM_AMOUNT.replace('.', ',')} GRAM: <b>{price_gift()}</b> ⭐️ "
                      "(отправляешь звёзды админу по нику)")
    if method_on("stars"):
        prices.append(f"Стоимость {GRAM_AMOUNT.replace('.', ',')} GRAM: <b>{price_stars()}</b> ⭐️ <b>Stars</b>")
    if method_on("ton"):
        prices.append(f"🔷 <b>GRAM (TON)</b> — {cfg('price_ton')} GRAM")
    if method_on("card"):
        prices.append(f"💳 <b>Картой</b> — {cfg('price_rub')} ₽")
    if method_on("ref"):
        prices.append(f"🎁 <b>Бесплатно</b> — за {ref_need()} приглашённых друзей (/ref)")
    if method_on("comments"):
        prices.append(f"💬 <b>Бесплатно</b> — за {cmt_need()} комментариев в TikTok")
    return (
        "💎 <b>Gram Wallet («Деньги») | Активация кошелька</b>\n\n"
        f"Привет, {name} 🥹\n\n"
        "💰 <b>Бот поможет активировать кошелёк «Деньги» в Telegram</b>\n\n"
        f"🎁 <b>Активация</b> — получи первый перевод <b>{GRAM_AMOUNT} GRAM</b>, "
        "и кошелёк откроется. Открытие раздела зависит от условий Telegram.\n\n"
        "🪙 <b>Как это работает:</b>\n"
        "1. Нажми «Активация»\n"
        "2. Выбери способ оплаты и укажи @username\n"
        "3. Оплати заказ\n"
        f"4. После подтверждения бот отправит <b>{GRAM_AMOUNT} GRAM</b> 💎\n\n"
        + "\n".join(prices)
    )


# ---------- навигация ----------

router = Router()
# file_id баннера после первой загрузки. Лежит в файле, чтобы после рестарта не грузить картинку заново.
BANNER_ID_FILE = os.path.join(os.path.dirname(__file__), "banner_id.txt")
banner_id = open(BANNER_ID_FILE).read().strip() if os.path.exists(BANNER_ID_FILE) else None


class Order(StatesGroup):
    recipient = State()
    receipt = State()  # оплата картой: ждём PDF-чек
    shots = State()    # бесплатно за комментарии: собираем скриншоты


class Review(StatesGroup):
    text = State()


class AdminMsg(StatesGroup):
    text = State()


class AdminSet(StatesGroup):
    value = State()


class AdminBC(StatesGroup):
    message = State()  # рассылка: ждём сообщение


async def send_menu(bot: Bot, chat_id, user):
    global banner_id
    if os.path.exists(BANNER) or banner_id:
        msg = await bot.send_photo(chat_id, banner_id or FSInputFile(BANNER),
                                   caption=main_text(user), reply_markup=main_kb())
        if msg.photo[-1].file_id != banner_id:
            banner_id = msg.photo[-1].file_id
            with open(BANNER_ID_FILE, "w") as f:
                f.write(banner_id)
    else:
        await bot.send_message(chat_id, main_text(user), reply_markup=main_kb())


async def drop(msg: Message):
    try:
        await msg.delete()
    except Exception:
        pass


async def edit_screen(m: Message, text, markup):
    """Меняет экран в том же сообщении: у фото подпись, у текста текст. False, если править нельзя."""
    if not isinstance(m, Message):  # InaccessibleMessage: кнопку нажали в сообщении старше 48 ч
        return False
    try:
        if m.photo:
            await m.edit_caption(caption=text, reply_markup=markup)
        else:
            await m.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e):  # тот же экран нажали второй раз
            return True
        logging.warning("edit failed, sending new: %s", e)
        return False


async def replace(cb: CallbackQuery, text, markup):
    """Показывает новый экран на месте старого (одно сообщение, баннер остаётся).
    Часики на кнопке снимаем сразу, чтобы клик ощущался мгновенным."""
    await cb.answer()
    if not await edit_screen(cb.message, text, markup):
        await drop(cb.message)
        await cb.bot.send_message(cb.message.chat.id, text, reply_markup=markup, disable_web_page_preview=True)


async def notify_admins(bot: Bot, text, markup=None, skip=()):
    """Шлёт сообщение всем админам, кроме skip. Упавший админ (не писал боту, заблокировал) не мешает остальным."""
    for admin in ADMIN_IDS:
        if admin in skip:
            continue
        try:
            await bot.send_message(admin, text, reply_markup=markup)
        except Exception:
            logging.warning("admin notify %s failed", admin, exc_info=True)


async def send_order_to_admins(bot: Bot, oid, text, markup, document=None):
    """Сообщение о заказе назначенному админу (у старых заказов без назначения всем) с запоминанием,
    чтобы потом отметить решение во всех копиях."""
    for admin in order_admins(order(oid)):
        try:
            if document:
                msg = await bot.send_document(admin, document, caption=text, reply_markup=markup)
            else:
                msg = await bot.send_message(admin, text, reply_markup=markup)
            db.execute("INSERT INTO admin_msgs (order_id, chat_id, message_id, html, is_caption) VALUES (?,?,?,?,?)",
                       (oid, admin, msg.message_id, text, 1 if document else 0))
            db.commit()
        except Exception:
            logging.warning("order %s to admin %s failed", oid, admin, exc_info=True)


async def mark_order(bot: Bot, oid, mark, who):
    """Решение по заказу («✅ Выполнено (Имя)») дописывается во все сообщения о нём у всех админов, кнопки убираются."""
    rows = db.execute("SELECT * FROM admin_msgs WHERE order_id=?", (oid,)).fetchall()
    db.execute("DELETE FROM admin_msgs WHERE order_id=?", (oid,))
    db.commit()
    line = f"\n\n<b>{mark}</b> ({html.escape(who)})"
    marked = set()
    for r in rows:
        marked.add((r["chat_id"], r["message_id"]))
        try:
            if r["is_caption"]:
                await bot.edit_message_caption(chat_id=r["chat_id"], message_id=r["message_id"],
                                               caption=r["html"] + line, reply_markup=None)
            else:
                await bot.edit_message_text(r["html"] + line, chat_id=r["chat_id"], message_id=r["message_id"],
                                            reply_markup=None, disable_web_page_preview=True)
        except Exception:
            logging.warning("mark order %s in %s failed", oid, r["chat_id"], exc_info=True)
    return marked


def user_line(u):
    name = html.escape(u.full_name or "")
    nick = f"@{u.username}" if u.username else "без ника"
    return f"{name} ({nick}, <code>{u.id}</code>)"


# ---------- обязательная подписка на канал ----------

SUB_OK = {}  # user_id -> до какого времени считаем подписанным (кеш, чтобы не дёргать Telegram на каждый клик)
SUB_CACHE_SEC = 600


async def is_subscribed(bot: Bot, uid):
    if not REQUIRED_CHANNEL or uid in ADMIN_IDS:
        return True
    if SUB_OK.get(uid, 0) > time.time():
        return True
    try:
        member = await bot.get_chat_member(REQUIRED_CHANNEL, uid)
    except Exception as e:
        # бота убрали из админов канала или канал недоступен: не блокируем весь бот, только пишем в лог
        logging.warning("subscription check failed: %s", e)
        return True
    ok = member.status in ("creator", "administrator", "member") or getattr(member, "is_member", False)
    if ok:
        SUB_OK[uid] = time.time() + SUB_CACHE_SEC
    return ok


def sub_text():
    return (f"📢 <b>Подпишись на канал</b>\n\nЧтобы пользоваться ботом, подпишись на {REQUIRED_CHANNEL}: "
            "там новости и акции.\n\nПосле подписки нажми «Я подписался».")


def sub_kb():
    return kb([btn("📢 Подписаться", url=f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}", style="primary")],
              [btn("✅ Я подписался", "subcheck", style="success")])


class SubscriptionGate(BaseMiddleware):
    """Без подписки на канал бот показывает только экран «Подпишись».
    Пропускает всегда: /start (там регистрация и рефералы), оплату Stars и файлы (PDF-чеки), чтобы не потерять деньги."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not REQUIRED_CHANNEL or not user or user.id in ADMIN_IDS:
            return await handler(event, data)
        if isinstance(event, Message):
            if (event.chat.type != "private" or event.successful_payment or event.document
                    or (event.text or "").startswith("/start")):
                return await handler(event, data)
        elif isinstance(event, CallbackQuery) and event.data == "subcheck":
            return await handler(event, data)
        if await is_subscribed(data["bot"], user.id):
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            return await replace(event, sub_text(), sub_kb())
        await event.answer(sub_text(), reply_markup=sub_kb())


router.message.outer_middleware(SubscriptionGate())
router.callback_query.outer_middleware(SubscriptionGate())


@router.callback_query(F.data == "subcheck")
async def sub_check(cb: CallbackQuery, bot: Bot):
    SUB_OK.pop(cb.from_user.id, None)
    if not await is_subscribed(bot, cb.from_user.id):
        return await cb.answer("Подписки пока не видно. Подпишись на канал и нажми ещё раз.", show_alert=True)
    await cb.answer("Спасибо за подписку!")
    await asyncio.gather(drop(cb.message), send_menu(bot, cb.message.chat.id, cb.from_user))


@router.message(CommandStart())
async def start(m: Message, state: FSMContext, bot: Bot, command: CommandObject):
    await state.clear()
    cur = db.execute("INSERT OR IGNORE INTO users (id, username, first_seen) VALUES (?,?,?)",
                     (m.from_user.id, m.from_user.username, int(time.time())))
    db.commit()
    is_new = cur.rowcount == 1
    # реферал засчитывается только новому человеку, пришедшему по чужой ссылке
    ref = re.fullmatch(r"ref_(\d+)", command.args or "")
    inviter = int(ref.group(1)) if ref else None
    if is_new and inviter and inviter != m.from_user.id \
            and db.execute("SELECT 1 FROM users WHERE id=?", (inviter,)).fetchone():
        db.execute("UPDATE users SET ref_by=? WHERE id=?", (inviter, m.from_user.id))
        db.commit()
        invited, avail = ref_stats(inviter)
        try:
            await bot.send_message(inviter, "👥 По твоей ссылке пришёл новый человек!\n"
                                            f"Приглашено: <b>{invited}</b>, доступно: <b>{avail}</b> "
                                            f"из {ref_need()} для бесплатной активации.")
        except Exception:
            pass
    else:
        inviter = None
    if await is_subscribed(bot, m.from_user.id):
        await send_menu(bot, m.chat.id, m.from_user)
    else:
        await m.answer(sub_text(), reply_markup=sub_kb())
    if is_new and m.from_user.id not in ADMIN_IDS:
        total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        source = f"\nИсточник: <code>{html.escape(command.args)}</code>" if command.args else ""
        if inviter:
            source = f"\nПригласил: <code>{inviter}</code>"
        await notify_admins(bot, f"👤 <b>Новый пользователь</b>\n{user_line(m.from_user)}{source}\n"
                                 f"Всего пользователей: <b>{total}</b>", skip=NEW_USER_ALERTS_OFF)


# ---------- рефералы ----------

async def ref_text(bot: Bot, user_id):
    me = await bot.me()
    invited, avail = ref_stats(user_id)
    need = ref_need()
    text = ("👥 <b>Приглашай друзей</b>\n\n"
            f"За <b>{need}</b> приглашённых — «Активация кошелька» бесплатно.\n\n"
            f"Твоя ссылка:\n<code>https://t.me/{me.username}?start=ref_{user_id}</code>\n\n"
            f"Приглашено: <b>{invited}</b>\nДоступно для активации: <b>{avail}</b> из {need}")
    if not method_on("ref"):
        text += "\n\n<i>Бесплатная активация за приглашения сейчас выключена.</i>"
    return text


def refs_short_text(user_id):
    _, avail = ref_stats(user_id)
    return ("👥 <b>Рефералов пока не хватает</b>\n\n"
            f"«Активацию кошелька» делаем за {ref_need()} приглашённых, у тебя {avail}.\n\n"
            "Приглашай людей по своей ссылке — отправь /ref, и бот покажет её вместе со счётчиком.")


def refs_short_kb():
    return kb([btn("👥 Моя ссылка", "ref", style="success")], [btn("Назад", "act", style="danger")])


@router.message(Command("ref"))
async def ref_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await m.answer(await ref_text(bot, m.from_user.id), reply_markup=kb([HOME]))


@router.callback_query(F.data == "ref")
async def ref_cb(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await replace(cb, await ref_text(bot, cb.from_user.id), kb([btn("Назад", "act", style="danger")]))


# ---------- админка ----------

STATUS_NAMES = {"wait": "⭐ ждёт звёзды", "sent": "📨 покупатель отправил, проверь",
                "expired": "⌛ не оплачено за 10 мин", "review": "🧾 на проверке",
                "paid": "⏳ ждёт отправки", "done": "✅ выполнен", "refunded": "↩️ возврат", "cancelled": "❌ отменён"}
METHOD_NAMES = {"gift": "⭐ звёзды админу", "stars": "⭐ Stars", "ton": "🔷 GRAM", "card": "💳 карта",
                "ref": "🎁 за рефов", "comments": "💬 за комменты"}
IN_WORK = "('paid','wait','sent')"  # заказы, по которым админу ещё надо что-то сделать


def stats_text():
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    paid_sql = "status IN ('paid','done') AND COALESCE(paid_at, created) >= ?"

    lines = ["📊 <b>Статистика</b>\n"]
    for name, since in (("Сегодня", midnight), ("7 дней", now - 7 * 86400),
                        ("30 дней", now - 30 * 86400), ("Всё время", 0)):
        cnt = q(f"SELECT COUNT(*) FROM orders WHERE {paid_sql}", since)
        stars = q(f"SELECT COALESCE(SUM(COALESCE(amount, ?)), 0) FROM orders WHERE method='stars' AND {paid_sql}",
                  price_stars(), since)
        gram = q(f"SELECT COALESCE(SUM(COALESCE(amount, 0)), 0) FROM orders WHERE method='ton' AND {paid_sql}",
                 since)
        rub = q(f"SELECT COALESCE(SUM(COALESCE(amount, 0)), 0) FROM orders WHERE method='card' AND {paid_sql}",
                since)
        free = q(f"SELECT COUNT(*) FROM orders WHERE method='ref' AND {paid_sql}", since)
        free_cmt = q(f"SELECT COUNT(*) FROM orders WHERE method='comments' AND {paid_sql}", since)
        gifts = q(f"SELECT COALESCE(SUM(COALESCE(amount, 0)), 0) FROM orders WHERE method='gift' AND {paid_sql}", since)
        users = q("SELECT COUNT(*) FROM users WHERE first_seen >= ?", since)
        money = ((f"{gifts:g} ⭐ админам + " if gifts else "") + f"{stars:g} ⭐"
                 + (f" + {gram:g} GRAM" if gram else "") + (f" + {rub:g} ₽" if rub else "")
                 + (f" + {free} за рефов" if free else "") + (f" + {free_cmt} за комменты" if free_cmt else ""))
        lines.append(f"<b>{name}:</b> продаж {cnt} · {money} · новых {users}")

    users_total = q("SELECT COUNT(*) FROM users")
    referred = q("SELECT COUNT(*) FROM users WHERE ref_by IS NOT NULL")
    buyers = q("SELECT COUNT(DISTINCT user_id) FROM orders WHERE status IN ('paid','done')")
    done = q("SELECT COUNT(*) FROM orders WHERE status='done'")
    conv = f"{buyers / users_total * 100:.1f}%" if users_total else "—"
    lines += [
        "",
        f"👥 Пользователей: <b>{users_total}</b> (по реф. ссылкам {referred})",
        f"🛒 Покупателей: <b>{buyers}</b> (конверсия {conv})",
        f"💎 Отправлено GRAM: <b>{done * float(GRAM_AMOUNT):g}</b>",
        "",
        "<b>Заказы по статусам:</b>",
    ]
    for status, label in STATUS_NAMES.items():
        lines.append(f"{label}: {q('SELECT COUNT(*) FROM orders WHERE status=?', status)}")
    lines.append("\n<b>По админам</b> (выполнено сегодня / всего · в работе):")
    for a in ADMIN_IDS:
        done_today = q("SELECT COUNT(*) FROM orders WHERE admin_id=? AND status='done' AND done_at >= ?", a, midnight)
        done_all = q("SELECT COUNT(*) FROM orders WHERE admin_id=? AND status='done'", a)
        work = q(f"SELECT COUNT(*) FROM orders WHERE admin_id=? AND status IN {IN_WORK}", a)
        lines.append(f"@{ADMIN_NICKS.get(a) or a}: {done_today} / {done_all} · {work}")
    lines.append(f"\n<i>Обновлено {time.strftime('%d.%m %H:%M')}</i>")
    return "\n".join(lines)


def my_work(uid):
    """Заказы в работе у этого админа (и старые, ни на кого не назначенные)."""
    return db.execute(f"SELECT * FROM orders WHERE status IN {IN_WORK} AND (admin_id=? OR admin_id IS NULL) "
                      "ORDER BY id LIMIT 20", (uid,)).fetchall()


def admin_kb(uid=None):
    pending = len(my_work(uid)) if uid else db.execute(
        f"SELECT COUNT(*) FROM orders WHERE status IN {IN_WORK}").fetchone()[0]
    return kb(
        [btn("🔄 Обновить", "adm:stats", style="primary")],
        [btn(f"⏳ Мои заказы в работе ({pending})", "adm:pending", style="success" if pending else None)],
        [btn("📋 Все заказы", "adm:orders:0")],
        [btn("⚙️ Цены и способы оплаты", "adm:set")],
        [btn("📢 Рассылка всем", "adm:bc", style="primary")],
    )


@router.message(Command("admin"), F.from_user.id.in_(ADMIN_IDS))
async def admin_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    for a in ADMIN_IDS:  # ники для строки «По админам»
        await admin_nick(bot, a)
    await m.answer(stats_text(), reply_markup=admin_kb(m.from_user.id))


@router.callback_query(F.data == "adm:stats", F.from_user.id.in_(ADMIN_IDS))
async def admin_refresh(cb: CallbackQuery):
    try:
        await cb.message.edit_text(stats_text(), reply_markup=admin_kb(cb.from_user.id))
    except TelegramBadRequest:
        pass  # ничего не изменилось
    await cb.answer("Обновлено")


@router.callback_query(F.data == "adm:pending", F.from_user.id.in_(ADMIN_IDS))
async def admin_pending(cb: CallbackQuery):
    rows = my_work(cb.from_user.id)
    if not rows:
        return await cb.answer("У тебя нет заказов в работе 👌", show_alert=True)
    await cb.answer()
    for o in rows:
        text, markup = admin_card(o)
        await cb.message.answer(text, reply_markup=markup)


ORDERS_PAGE = 15


@router.callback_query(F.data.regexp(r"^adm:orders:\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def admin_orders(cb: CallbackQuery):
    page = int(cb.data.split(":")[2])
    total = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    if not total:
        return await cb.answer("Заказов пока нет", show_alert=True)
    pages = (total + ORDERS_PAGE - 1) // ORDERS_PAGE
    page = min(page, pages - 1)
    rows = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ? OFFSET ?",
                      (ORDERS_PAGE, page * ORDERS_PAGE)).fetchall()
    lines = [f"📋 <b>Все заказы</b> ({total}) · стр. {page + 1}/{pages}\n"]
    for o in rows:
        who = f"@{o['username']}" if o["username"] else str(o["user_id"])
        when = time.strftime("%d.%m %H:%M", time.localtime(o["paid_at"] or o["created"]))
        lines.append(f"#{o['id']} · {when} · {html.escape(who)} → {html.escape(o['recipient'])} · "
                     f"{METHOD_NAMES.get(o['method'], o['method'])} · {STATUS_NAMES.get(o['status'], o['status'])}")
    nav = []
    if page > 0:
        nav.append(btn("◀️ Новее", f"adm:orders:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("Старее ▶️", f"adm:orders:{page + 1}"))
    await cb.answer()
    await edit_screen(cb.message, "\n".join(lines), kb(*([nav] if nav else []), [btn("Назад", "adm:back", style="danger")]))


@router.callback_query(F.data == "adm:back", F.from_user.id.in_(ADMIN_IDS))
async def admin_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    await edit_screen(cb.message, stats_text(), admin_kb(cb.from_user.id))


# ---------- админка: цены и способы оплаты ----------

def settings_text():
    lines = ["⚙️ <b>Цены и способы оплаты</b>\n",
             f"⭐ Звёздами админу: <b>{price_gift()} ⭐</b>",
             f"⭐ Цена в Stars: <b>{price_stars()}</b>",
             f"🔷 Цена в GRAM: <b>{cfg('price_ton') or 'не задана'}</b>",
             f"💳 Цена картой: <b>{(cfg('price_rub') + ' ₽') if cfg('price_rub') else 'не задана'}</b>",
             f"🎁 Приглашённых для бесплатной активации: <b>{ref_need()}</b>",
             f"💬 Комментариев (скриншотов) для бесплатной активации: <b>{cmt_need()}</b>\n",
             "<b>Способы оплаты</b> (нажми, чтобы включить или выключить):"]
    if not TON_WALLET:
        lines.append("<i>GRAM не включится, пока в .env не указан TON_WALLET.</i>")
    if not CARD_NUMBER:
        lines.append("<i>Карта не включится, пока в .env не указан CARD_NUMBER.</i>")
    return "\n".join(lines)


def settings_kb():
    def toggle(method, name):
        on = method_on(method)
        return btn(f"{'✅' if on else '❌'} {name}", f"set:t:{method}", style="success" if on else None)

    rows = [[toggle("gift", "Звёздами админу"), toggle("stars", "Stars в боте")], [toggle("ton", "GRAM"), toggle("card", "Карта")],
            [toggle("ref", "За рефов"), toggle("comments", "За комменты")],
            [btn("✏️ Сколько звёзд админу", "set:e:price_gift", style="primary")],
            [btn("✏️ Цена Stars", "set:e:price_stars", style="primary")]]
    if TON_WALLET:
        rows.append([btn("✏️ Цена GRAM", "set:e:price_ton", style="primary")])
    if CARD_NUMBER:
        rows.append([btn("✏️ Цена картой", "set:e:price_rub", style="primary")])
    rows += [[btn("✏️ Сколько рефов нужно", "set:e:ref_need", style="primary")],
             [btn("✏️ Сколько комментариев нужно", "set:e:cmt_need", style="primary")],
             [btn("Назад", "adm:back", style="danger")]]
    return kb(*rows)


SETTING_PROMPTS = {
    "price_gift": "Пришли, сколько звёзд покупатель отправляет админу (целое число), например <code>50</code>",
    "price_stars": "Пришли новую цену в Stars (целое число), например <code>35</code>",
    "price_ton": "Пришли новую цену в GRAM, например <code>0.2</code>",
    "price_rub": "Пришли новую цену в рублях, например <code>150</code>",
    "ref_need": "Пришли, сколько приглашённых нужно для бесплатной активации, например <code>5</code>",
    "cmt_need": "Пришли, сколько комментариев (скриншотов) нужно для бесплатной активации, например <code>100</code>",
}


@router.callback_query(F.data == "adm:set", F.from_user.id.in_(ADMIN_IDS))
async def admin_settings(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    await edit_screen(cb.message, settings_text(), settings_kb())


@router.callback_query(F.data.regexp(r"^set:t:(gift|stars|ton|card|ref|comments)$"), F.from_user.id.in_(ADMIN_IDS))
async def admin_toggle(cb: CallbackQuery):
    method = cb.data.split(":")[2]
    if not method_available(method):
        return await cb.answer("Сначала укажи реквизиты в .env и цену", show_alert=True)
    set_cfg(f"m_{method}", "0" if cfg(f"m_{method}") == "1" else "1")
    await cb.answer("Включено" if method_on(method) else "Выключено")
    await edit_screen(cb.message, settings_text(), settings_kb())


@router.callback_query(F.data.regexp(r"^set:e:(price_gift|price_stars|price_ton|price_rub|ref_need|cmt_need)$"),
                       F.from_user.id.in_(ADMIN_IDS))
async def admin_edit(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[2]
    await state.set_state(AdminSet.value)
    await state.update_data(key=key)
    await cb.answer()
    await edit_screen(cb.message, f"✏️ {SETTING_PROMPTS[key]}\n\nСейчас: <b>{cfg(key) or 'не задано'}</b>",
                      kb([btn("Отмена", "adm:set", style="danger")]))


@router.message(StateFilter(AdminSet.value), F.from_user.id.in_(ADMIN_IDS), F.text)
async def admin_edit_value(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    t = m.text.strip().replace(",", ".")
    try:
        if key in ("price_ton", "price_rub"):
            ok = Decimal(t) > 0
            value = format(Decimal(t).normalize(), "f")
        else:
            value = int(t)
            ok = 1 <= value <= (100000 if key in ("price_stars", "price_gift") else 1000)
    except Exception:
        ok = False
    if not ok:
        return await m.answer("Не похоже на правильное число, попробуй ещё раз")
    set_cfg(key, value)
    await state.clear()
    await m.answer("✅ Сохранено\n\n" + settings_text(), reply_markup=settings_kb())


# ---------- премиум-иконки ----------
# icons.json: {"💎": "<custom_emoji_id>", "Назад": "<id>", ...}
# Ключ-эмодзи заменяется на премиум-эмодзи в текстах и на иконку в кнопках,
# ключ-слово (например «Назад») добавляет иконку кнопке, начинающейся с этого слова.

ICONS_FILE = os.path.join(os.path.dirname(__file__), "icons.json")
ICONS = json.load(open(ICONS_FILE, encoding="utf-8")) if os.path.exists(ICONS_FILE) else {}
BUTTON_EMOJI = ["💎", "🔷", "⭐", "🆘", "🏠", "✉️", "👤", "✅", "✏️", "👀", "✍️", "↩️", "❌", "Назад", "Отмена"]


def norm(s):
    return s.replace("️", "")


def save_icons():
    with open(ICONS_FILE, "w", encoding="utf-8") as f:
        json.dump(ICONS, f, ensure_ascii=False, indent=1)


def with_tg_emoji(text):
    emojis = [k for k in ICONS if not k[0].isalnum()]
    if not text or not emojis:
        return text
    pattern = "|".join(re.escape(norm(k)) + "️?" for k in sorted(emojis, key=len, reverse=True))
    return re.sub(pattern, lambda m: f'<tg-emoji emoji-id="{ICONS[norm(m.group())]}">{m.group()}</tg-emoji>', text)


class IconsMiddleware(BaseRequestMiddleware):
    """Подставляет премиум-эмодзи в исходящие сообщения. Если Telegram их не принял — шлёт как было."""

    async def __call__(self, make_request, bot, method):
        if not ICONS:
            return await make_request(bot, method)
        # Не deep: в методе, вызванном через m.answer(), лежит ссылка на Bot (сессия, loop),
        # deepcopy её не переживает. Глубоко копируем только клавиатуру, которую меняем.
        new = method.model_copy()
        changed = False
        for field in ("text", "caption"):
            old = getattr(new, field, None)
            if isinstance(old, str) and (val := with_tg_emoji(old)) != old:
                setattr(new, field, val)
                changed = True
        markup = getattr(new, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup):
            markup = markup.model_copy(deep=True)
            new.reply_markup = markup
            for row in markup.inline_keyboard:
                for b in row:
                    first, _, rest = b.text.partition(" ")
                    icon = ICONS.get(norm(first))
                    if icon and not b.icon_custom_emoji_id:
                        b.icon_custom_emoji_id = icon
                        if not first[0].isalnum() and rest:
                            b.text = rest
                        changed = True
        if not changed:
            return await make_request(bot, method)
        try:
            return await make_request(bot, new)
        except TelegramBadRequest as e:
            logging.warning("премиум-эмодзи не приняты: %s", e)
            return await make_request(bot, method)


@router.message(Command("seticon"), F.from_user.id.in_(ADMIN_IDS))
async def set_icon(m: Message):
    rest = m.text.split(maxsplit=1)[1].strip() if " " in m.text.strip() else ""
    custom = [e for e in (m.entities or []) if e.type == "custom_emoji"]
    if not rest:
        return await icons_list(m)
    key = rest
    if custom:  # всё до премиум-эмодзи — ключ; если ключа нет, берём обычный вариант эмодзи
        alt = custom[-1].extract_from(m.text)
        key = rest[:rest.rfind(alt)].strip() or alt
    key = norm(key)
    if custom:
        ICONS[key] = custom[-1].custom_emoji_id
        save_icons()
        await m.answer(f"✅ Иконка для «{html.escape(key)}» сохранена")
    else:
        ICONS.pop(key, None)
        save_icons()
        await m.answer(f"🗑 Иконка для «{html.escape(key)}» убрана")


@router.message(Command("icons"), F.from_user.id.in_(ADMIN_IDS))
async def icons_list(m: Message):
    lines = [f"{'✅' if norm(k) in ICONS else '▫️'} {html.escape(k)}" for k in BUTTON_EMOJI]
    extra = [k for k in ICONS if k not in map(norm, BUTTON_EMOJI)]
    lines += [f"✅ {html.escape(k)}" for k in extra]
    await m.answer(
        "🎨 <b>Премиум-иконки</b>\n\n"
        "Отправь: /seticon 💎 и через пробел свой премиум-эмодзи.\n"
        "Обычный эмодзи 💎 везде заменится на премиум, а в кнопках станет иконкой.\n"
        "Для кнопок без эмодзи: /seticon Назад + премиум-эмодзи.\n"
        "Убрать: /seticon 💎 без премиум-эмодзи.\n\n" + "\n".join(lines))


@router.callback_query(F.data == "home")
async def home(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await cb.answer()
    # Сообщение с баннером просто возвращаем к меню. Текстовое (экран после ввода ника) в фото
    # не превратить, его меняем на новое меню с баннером.
    if getattr(cb.message, "photo", None) and await edit_screen(cb.message, main_text(cb.from_user), main_kb()):
        return
    await asyncio.gather(drop(cb.message), send_menu(bot, cb.message.chat.id, cb.from_user))


# ---------- поддержка ----------

SUPPORT_TEXT = ("🆘 <b>Поддержка</b>\n\nЕсли возникла проблема, напиши одному из владельцев: "
                + ", ".join(f"@{u}" for u in SUPPORT)
                + ".\n\nУкажи получателя и время оплаты, так ответим быстрее.")

TERMS_TEXT = (
    "📄 <b>Условия перевода</b>\n\n"
    f"1. После оплаты мы отправляем <b>{GRAM_AMOUNT} GRAM</b> на указанный @username или адрес кошелька.\n"
    "2. Перевод выполняется вручную, обычно в течение нескольких минут, максимум — 24 часа.\n"
    "3. За ошибку в @username или адресе получателя мы не отвечаем.\n"
    "4. Если мы не смогли выполнить заказ — вернём оплату полностью.\n"
    "5. После отправки GRAM возврат невозможен.\n"
    "6. Сервис не связан с Telegram. Открытие кошелька зависит от условий Telegram.\n\n"
    "Оплачивая заказ, ты соглашаешься с этими условиями. Вопросы по оплате — /paysupport"
)


def support_kb():
    rows = [[btn(f"✉️ Написать @{u}", url=f"https://t.me/{u}", style="primary")] for u in SUPPORT]
    return kb(*rows, [HOME])


@router.callback_query(F.data == "sup")
async def support(cb: CallbackQuery):
    await replace(cb, SUPPORT_TEXT, support_kb())


@router.message(Command("paysupport"))
async def paysupport_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(SUPPORT_TEXT, reply_markup=support_kb())


@router.message(Command("terms"))
async def terms_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(TERMS_TEXT, reply_markup=kb([HOME]))


# ---------- активация ----------

@router.callback_query(F.data == "act")
async def activation(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = []
    if method_on("gift"):
        rows.append([btn(f"⭐ Оплатить звёздами — {price_gift()} ⭐", "pay:gift", style="success")])
    if method_on("stars"):
        rows.append([btn(f"⭐ Оплата Stars — {price_stars()} ⭐", "pay:stars", style="success")])
    if method_on("ton"):
        rows.append([btn(f"🔷 Оплата GRAM — {cfg('price_ton')}", "pay:ton", style="primary")])
    if method_on("card"):
        rows.append([btn(f"💳 Оплата картой — {cfg('price_rub')} ₽", "pay:card", style="primary")])
    if method_on("ref"):
        rows.append([btn("🎁 Получить бесплатно (за рефов)", "pay:ref", style="primary")])
    if method_on("comments"):
        rows.append([btn(f"💬 Бесплатно за {cmt_need()} комментариев", "pay:comments", style="primary")])
    text = (f"🪙 <b>Выбери способ оплаты</b>\n\nТы получишь <b>{GRAM_AMOUNT} GRAM</b> на свой кошелёк «Деньги»."
            if rows else "🪙 Оплата временно недоступна, загляни чуть позже.")
    rows.append([btn("Назад", "home", style="danger")])
    await replace(cb, text, kb(*rows))


@router.callback_query(F.data.regexp(r"^pay:(gift|stars|ton|card|ref|comments)$"))
async def ask_recipient(cb: CallbackQuery, state: FSMContext):
    method = cb.data.split(":")[1]
    if not method_on(method):
        return await cb.answer("Этот способ оплаты сейчас недоступен", show_alert=True)
    if method == "ref" and ref_stats(cb.from_user.id)[1] < ref_need():
        await state.clear()
        return await replace(cb, refs_short_text(cb.from_user.id), refs_short_kb())
    if method == "comments" and (used := comments_used(cb.from_user.id)):
        await state.clear()
        return await replace(cb, comments_used_text(used), kb([btn("Назад", "act", style="danger")]))
    await state.set_state(Order.recipient)
    await state.update_data(method=method)
    rows = []
    if cb.from_user.username:
        rows.append([btn(f"👤 Себе (@{cb.from_user.username})", "me", style="success")])
    rows.append([btn("Назад", "act", style="danger")])
    await replace(cb, "✍️ <b>Кому отправить GRAM?</b>\n\nПришли <b>@username</b> получателя "
                      "или <b>адрес кошелька</b>.", kb(*rows))


USERNAME_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{4,31})$")
ADDRESS_RE = re.compile(r"^(?:[EUk0][Qf][A-Za-z0-9_-]{46}|-?\d:[0-9a-fA-F]{64})$")


async def confirm_screen(state: FSMContext, recipient):
    await state.update_data(recipient=recipient)
    data = await state.get_data()
    price = {"gift": f"{price_gift()} ⭐ (отправишь звёзды админу, его ник покажу дальше)",
             "stars": f"{price_stars()} ⭐", "card": f"{cfg('price_rub')} ₽", "ton": f"{cfg('price_ton')} GRAM",
             "ref": f"бесплатно (спишется {ref_need()} приглашённых)",
             "comments": f"бесплатно (за {cmt_need()} комментариев, дальше пришлёшь скриншоты)"}[data["method"]]
    text = ("📋 <b>Проверь заказ</b>\n\n"
            f"Получатель: <code>{html.escape(recipient)}</code>\n"
            f"Получит: <b>{GRAM_AMOUNT} GRAM</b>\n"
            f"К оплате: <b>{price}</b>")
    return text, kb(
        [btn("✅ Всё верно, оплатить", "confirm", style="success")],
        [btn("✏️ Изменить получателя", f"pay:{data['method']}", style="primary")],
        [btn("Отмена", "home", style="danger")],
    )


@router.callback_query(F.data == "me", StateFilter(Order.recipient))
async def recipient_me(cb: CallbackQuery, state: FSMContext):
    await replace(cb, *await confirm_screen(state, f"@{cb.from_user.username}"))


@router.message(StateFilter(Order.recipient), F.text)
async def recipient_text(m: Message, state: FSMContext):
    t = m.text.strip()
    if u := USERNAME_RE.match(t):
        text, markup = await confirm_screen(state, "@" + u.group(1))
        await m.answer(text, reply_markup=markup)
    elif ADDRESS_RE.match(t):
        text, markup = await confirm_screen(state, t)
        await m.answer(text, reply_markup=markup)
    else:
        await m.answer("Не похоже на @username или адрес кошелька. Попробуй ещё раз 🙂")


@router.callback_query(F.data == "confirm", StateFilter(Order.recipient))
async def create_order(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    if "recipient" not in data:
        return await cb.answer("Сначала укажи получателя", show_alert=True)
    method, recipient = data["method"], data["recipient"]
    if not method_on(method):
        return await cb.answer("Этот способ оплаты сейчас недоступен", show_alert=True)
    if method == "ref" and ref_stats(cb.from_user.id)[1] < ref_need():
        await state.clear()
        return await replace(cb, refs_short_text(cb.from_user.id), refs_short_kb())
    await state.clear()
    if method == "comments":  # заказ появится, когда пришлёт скриншоты и отправит на проверку
        if used := comments_used(cb.from_user.id):
            return await replace(cb, comments_used_text(used), kb([HOME]))
        await state.set_state(Order.shots)
        await state.update_data(recipient=recipient)
        return await replace(cb, *await shots_screen(bot, cb.from_user.id, recipient))
    code = "MA" + secrets.token_hex(3).upper()

    def remember(amount):  # заказ с номером появится, когда придёт платёж или чек
        db.execute("INSERT INTO pending (code, user_id, username, recipient, method, amount, created) "
                   "VALUES (?,?,?,?,?,?,?)",
                   (code, cb.from_user.id, cb.from_user.username, recipient, method, amount, int(time.time())))
        db.commit()

    if method == "gift":
        # Заявка сразу становится заказом «ждёт звёзды», достаётся одному админу, и пошёл таймер на оплату.
        oid = new_order(cb.from_user.id, cb.from_user.username, recipient, "gift", price_gift(),
                        status="wait", code=code)
        db.execute("UPDATE orders SET pay_deadline=? WHERE id=?", (int(time.time()) + GIFT_TIMEOUT, oid))
        db.commit()
        o = order(oid)
        text, markup = await gift_buyer_screen(bot, o)
        await cb.answer()
        if await edit_screen(cb.message, text, markup):  # экран с таймером: запоминаем, чтобы обновлять
            msg_id, is_caption = cb.message.message_id, bool(cb.message.photo)
        else:
            await drop(cb.message)
            msg_id, is_caption = (await bot.send_message(cb.message.chat.id, text, reply_markup=markup)).message_id, False
        db.execute("UPDATE orders SET buyer_msg=?, buyer_caption=? WHERE id=?", (msg_id, int(is_caption), oid))
        db.commit()
        start_gift_timer(bot, oid)
        return await send_order_to_admins(bot, oid, *admin_card(o))
    if method == "stars":
        # Счёт это отдельный тип сообщения, в него экран не превратить: экран становится шапкой заказа.
        # Получатель едет в payload, заказ создаётся только после оплаты.
        await replace(cb, f"🧾 <b>Активация кошелька</b>\n\nПолучатель: <code>{html.escape(recipient)}</code>\n"
                          f"Получит: <b>{GRAM_AMOUNT} GRAM</b>\n\nОплати счёт ниже 👇", kb([HOME]))
        await bot.send_invoice(
            cb.message.chat.id,
            title="Активация кошелька",
            description=f"Получатель: {recipient}",
            payload=f"s:{recipient}",
            currency="XTR",
            prices=[LabeledPrice(label=f"{GRAM_AMOUNT} GRAM", amount=price_stars())],
        )
    elif method == "card":
        remember(cfg("price_rub"))
        await state.set_state(Order.receipt)
        holder = " · ".join(x for x in (CARD_BANK, CARD_HOLDER) if x)
        await replace(
            cb,
            "💳 <b>Активация кошелька, оплата картой</b>\n\n"
            f"1. Переведи <b>{cfg('price_rub')} ₽</b> на карту:\n<code>{CARD_NUMBER}</code>\n{html.escape(holder)}\n\n"
            "2. Сохрани чек в приложении банка в <b>PDF</b> (операция → «Чек» → «Поделиться» → PDF) "
            "и пришли его сюда файлом.\n\n"
            "⚠️ Скриншот не подойдёт, нужен именно PDF-чек. После проверки бот пришлёт уведомление.",
            kb([HOME]))
    elif method == "ton":
        remember(cfg("price_ton"))
        await replace(
            cb,
            "💎 <b>Активация кошелька</b>\n\n"
            f"Отправь <b>{cfg('price_ton')} GRAM</b> на адрес:\n<code>{TON_WALLET}</code>\n\n"
            f"С комментарием (обязательно!):\n<code>{code}</code>\n\n"
            "После перевода нажми «Я оплатил».",
            kb([btn("✅ Я оплатил", f"check:{code}", style="success")], [HOME]))
    else:  # бесплатно за приглашённых
        need = ref_need()
        db.execute("UPDATE users SET ref_spent = COALESCE(ref_spent, 0) + ? WHERE id=?", (need, cb.from_user.id))
        oid = new_order(cb.from_user.id, cb.from_user.username, recipient, "ref", need)
        await replace(cb, f"🎁 <b>Заявка принята!</b>\n\nАктивация кошелька: {GRAM_AMOUNT} GRAM → "
                          f"<code>{html.escape(recipient)}</code>\nСписано приглашённых: {need}.\n"
                          "Отправим в ближайшее время, бот пришлёт уведомление.", kb([HOME]))
        await on_paid(bot, oid, notify_buyer=False)


# ---------- оплата звёздами админу (метод 'gift') ----------
# Бот деньги не принимает: покупатель отправляет звёзды назначенному админу по нику
# (если звёздами не выходит, дарит подарок на ту же сумму). Админ получил, отправил GRAM,
# жмёт «Звёзды получены, GRAM отправил».

GIFT_TIMEOUT = 10 * 60  # сколько минут у покупателя на оплату
GIFT_TASKS = set()       # живые таймеры (ссылки держим, чтобы задачи не собрал сборщик мусора)


def timer_line(o):
    left = (o["pay_deadline"] or 0) - time.time()
    if o["status"] != "wait" or left <= 0:
        return ""
    return f"\n\n⏳ <b>Осталось {max(1, round(left / 60))} мин</b>, успей отправить звёзды!"


async def gift_buyer_screen(bot: Bot, o):
    nick = await admin_nick(bot, o["admin_id"]) if o["admin_id"] else ""
    who = f"@{nick}" if nick else "админу"
    if o["status"] == "expired":
        text = ("⌛ <b>Время на оплату вышло, заявка удалена</b>\n\n"
                "Оформи заявку заново, когда будешь готов оплатить.\n"
                f"Если ты уже отправил звёзды, напиши {who}.")
        rows = [[btn(f"✉️ Написать {who}", url=f"https://t.me/{nick}", style="primary")]] if nick else []
        rows += [[btn("💎 Оформить заново", "act", style="success")], [HOME]]
        return text, kb(*rows)
    if o["status"] in ("done", "cancelled"):
        return ("✅ Заявка выполнена." if o["status"] == "done" else "❌ Заявка отменена."), kb([HOME])
    if o["status"] == "sent":
        text = ("📨 <b>Отлично, заявка не пропадёт!</b>\n\n"
                f"{'@' + nick if nick else 'Админ'} проверит звёзды и отправит "
                f"<b>{GRAM_AMOUNT} GRAM</b> на <code>{html.escape(o['recipient'])}</code>, бот пришлёт уведомление.\n"
                "Обычно это до часа, ночью (с 00:00 до 08:00) может быть дольше.")
        rows = [[btn(f"✉️ Написать {who}", url=f"https://t.me/{nick}", style="primary")]] if nick else []
        rows.append([HOME])
        return text, kb(*rows)
    text = ("🎁 <b>Заявка принята!</b>\n\n"
            f"Чтобы оплатить, отправь {who} <b>{int(o['amount'] or price_gift())} звёзд</b> "
            "(в профиле: «Подарок» → «Звёзды»).\n"
            f"Если звёздами не получается, просто подари {who} любой подарок "
            f"на {int(o['amount'] or price_gift())} ⭐.\n\n"
            f"Получатель: <code>{html.escape(o['recipient'])}</code>\n"
            f"Получит: <b>{GRAM_AMOUNT} GRAM</b>\n\n"
            "Отправил звёзды? Нажми «✅ Я отправил звёзды», и заявка не пропадёт, даже если админ ответит позже."
            + timer_line(o))
    rows = [[btn("✅ Я отправил звёзды", f"sent:{o['id']}", style="success")]]
    if nick:
        rows.append([btn(f"✉️ Написать {who}", url=f"https://t.me/{nick}", style="primary")])
    rows.append([HOME])
    return text, kb(*rows)


@router.callback_query(F.data.regexp(r"^sent:\d+$"))
async def gift_sent(cb: CallbackQuery, bot: Bot):
    """Покупатель говорит, что отправил звёзды: таймер больше не удалит заявку, ждём проверки админа."""
    o = order(int(cb.data.split(":")[1]))
    if not o or o["user_id"] != cb.from_user.id:
        return await cb.answer("Заявка не найдена", show_alert=True)
    if o["status"] == "sent":
        return await cb.answer("Уже передали админу, жди уведомления 🙂", show_alert=True)
    if db.execute("UPDATE orders SET status='sent' WHERE id=? AND status='wait'", (o["id"],)).rowcount != 1:
        db.commit()
        return await cb.answer("Время на оплату вышло. Если звёзды уже ушли, напиши админу.", show_alert=True)
    db.commit()
    o = order(o["id"])
    await cb.answer("Передали админу")
    await refresh_buyer_screen(bot, o)
    text, markup = admin_card(o)
    await send_order_to_admins(bot, o["id"], "📨 <b>Покупатель нажал «Я отправил звёзды»</b>\n"
                                             "Проверь, пришли ли они, и жми кнопку.\n\n" + text, markup)


async def refresh_buyer_screen(bot: Bot, o):
    """Перерисовывает экран заявки у покупателя (таймер, новый ник админа, итог)."""
    if not o["buyer_msg"]:
        return
    text, markup = await gift_buyer_screen(bot, o)
    try:
        if o["buyer_caption"]:
            await bot.edit_message_caption(chat_id=o["user_id"], message_id=o["buyer_msg"], caption=text,
                                           reply_markup=markup)
        else:
            await bot.edit_message_text(text, chat_id=o["user_id"], message_id=o["buyer_msg"], reply_markup=markup,
                                        disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):  # экран удалили или ушли в меню: просто перестаём его трогать
            db.execute("UPDATE orders SET buyer_msg=NULL WHERE id=?", (o["id"],))
            db.commit()
    except Exception:
        logging.warning("buyer screen %s failed", o["id"], exc_info=True)


def start_gift_timer(bot: Bot, oid):
    task = asyncio.create_task(gift_timer(bot, oid))
    GIFT_TASKS.add(task)
    task.add_done_callback(GIFT_TASKS.discard)


async def gift_timer(bot: Bot, oid):
    """Раз в минуту обновляет «Осталось N мин». Админ не подтвердил за 10 минут: заявка удаляется
    (статус 'expired', у админа карточка закрывается), новая заявка пойдёт следующему админу по кругу."""
    while True:
        o = order(oid)
        if not o or o["status"] != "wait" or not o["pay_deadline"]:
            if o and o["status"] in ("done", "cancelled", "sent"):
                await refresh_buyer_screen(bot, o)  # убрать таймер с экрана
            return
        left = o["pay_deadline"] - time.time()
        if left <= 0:
            return await expire_gift(bot, o)
        await asyncio.sleep(min(60, left))
        o = order(oid)
        if o and o["status"] == "wait" and o["pay_deadline"] > time.time():
            await refresh_buyer_screen(bot, o)


async def expire_gift(bot: Bot, o):
    if db.execute("UPDATE orders SET status='expired' WHERE id=? AND status='wait'", (o["id"],)).rowcount != 1:
        return
    db.commit()
    o = order(o["id"])
    await refresh_buyer_screen(bot, o)
    await mark_order(bot, o["id"], "⌛ Не оплачено за 10 минут, заявка удалена", "таймер")


@router.callback_query(F.data.regexp(r"^pass:\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def pass_order(cb: CallbackQuery, bot: Bot):
    """Назначенный админ занят: заказ уходит другому, покупателю приходит новый ник для лички."""
    o = order(int(cb.data.split(":")[1]))
    if not o or o["status"] not in ("wait", "sent", "paid", "review"):
        return await cb.answer("Заказ уже обработан", show_alert=True)
    others = [a for a in ADMIN_IDS if a != o["admin_id"]]
    if not others:
        return await cb.answer("Передать некому: админ один", show_alert=True)
    to = others[0]
    db.execute("UPDATE orders SET admin_id=? WHERE id=?", (to, o["id"]))
    db.commit()
    await cb.answer("Передано")
    nick = await admin_nick(bot, to)
    marked = await mark_order(bot, o["id"], f"🔁 Передано @{nick or to}", cb.from_user.first_name)
    if (cb.message.chat.id, cb.message.message_id) not in marked:
        try:
            await cb.message.edit_text(cb.message.html_text + f"\n\n<b>🔁 Передано @{html.escape(nick or str(to))}</b>")
        except TelegramBadRequest:
            pass
    o = order(o["id"])
    text, markup = admin_card(o)
    await send_order_to_admins(bot, o["id"], f"🔁 <b>Тебе передали заказ</b> от {html.escape(cb.from_user.first_name)}\n\n"
                                             + text, markup)
    if o["method"] == "gift" and o["status"] in ("wait", "sent"):  # писать и слать звёзды уже другому админу
        await refresh_buyer_screen(bot, o)  # на экране с таймером сразу новый ник
        try:
            await bot.send_message(o["user_id"], f"🔁 Твою заявку передали @{nick}. "
                                                 "Звёзды отправляй ему, ник на экране заявки уже поменялся.")
        except Exception:
            logging.warning("buyer notify %s failed", o["user_id"], exc_info=True)


# ---------- бесплатно за комментарии в TikTok ----------
# Человек оставляет N комментариев с рекламой бота под видео про Telegram-карты и присылает
# скриншот каждого. Набрал N: отправляет на проверку, админы смотрят скрины и засчитывают.
# Один раз на человека; после отказа можно собрать новые скриншоты и подать снова.

def comments_used(uid):
    """Заявка уже на проверке или уже засчитана: второй раз нельзя."""
    row = db.execute("SELECT status FROM orders WHERE user_id=? AND method='comments' "
                     "AND status IN ('review','paid','done') ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    return row["status"] if row else None


def comments_used_text(status):
    if status == "review":
        return "💬 Твоя заявка за комментарии уже на проверке. Бот пришлёт уведомление."
    return "💬 Бесплатную активацию за комментарии ты уже получил. Она даётся один раз."


def shots_count(uid):
    return db.execute("SELECT COUNT(*) FROM comment_shots WHERE user_id=? AND order_id IS NULL",
                      (uid,)).fetchone()[0]


async def shots_screen(bot: Bot, uid, recipient):
    me = await bot.me()
    n, need = shots_count(uid), cmt_need()
    text = ("💬 <b>Бесплатная активация за комментарии</b>\n\n"
            "1. Найди в TikTok видео про <b>Telegram-карты</b> (активация, кошелёк «Деньги»).\n"
            f"2. Оставь под ними <b>{need} комментариев</b> с рекламой бота @{me.username}.\n"
            "3. Сделай скриншот <b>каждого</b> комментария, чтобы были видны видео и твой комментарий, "
            "и пришли скриншоты сюда (можно альбомами по 10).\n\n"
            "⚠️ Комментарии под видео на другие темы не засчитаем. Один и тот же скриншот дважды не считается.\n\n"
            f"Получатель: <code>{html.escape(recipient)}</code>\n"
            f"Принято скриншотов: <b>{n} из {need}</b>")
    rows = []
    if n >= need:
        rows.append([btn("📤 Отправить на проверку", "cmt:send", style="success")])
    rows.append([HOME])
    return text, kb(*rows)


SHOT_TASKS = {}  # user_id -> отложенный ответ «принято N из M» (альбом приходит пачкой сообщений)


async def shots_progress(bot: Bot, chat_id, uid, recipient):
    await asyncio.sleep(2)
    SHOT_TASKS.pop(uid, None)
    text, markup = await shots_screen(bot, uid, recipient)
    await bot.send_message(chat_id, text, reply_markup=markup)


@router.message(StateFilter(Order.shots), F.photo | F.document)
async def comment_shot(m: Message, state: FSMContext, bot: Bot):
    if m.photo:
        f, kind = m.photo[-1], "photo"
    elif (m.document.mime_type or "").startswith("image/"):
        f, kind = m.document, "document"
    else:
        return await m.answer("Пришли скриншот картинкой 🙂")
    db.execute("INSERT OR IGNORE INTO comment_shots (user_id, file_id, uniq, kind, created) VALUES (?,?,?,?,?)",
               (m.from_user.id, f.file_id, f.file_unique_id, kind, int(time.time())))
    db.commit()
    recipient = (await state.get_data()).get("recipient", "")
    if old := SHOT_TASKS.pop(m.from_user.id, None):
        old.cancel()
    SHOT_TASKS[m.from_user.id] = asyncio.create_task(shots_progress(bot, m.chat.id, m.from_user.id, recipient))


@router.message(StateFilter(Order.shots))
async def comment_not_shot(m: Message, state: FSMContext, bot: Bot):
    text, markup = await shots_screen(bot, m.from_user.id, (await state.get_data()).get("recipient", ""))
    await m.answer("Сюда нужны скриншоты комментариев.\n\n" + text, reply_markup=markup)


async def tg_call(make):
    """Вызов Telegram с повтором, если упёрлись в лимит (RetryAfter)."""
    for _ in range(3):
        try:
            return await make()
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    return await make()


@router.callback_query(F.data == "cmt:send")
async def comments_submit(cb: CallbackQuery, state: FSMContext, bot: Bot):
    uid = cb.from_user.id
    recipient = (await state.get_data()).get("recipient")
    if await state.get_state() != Order.shots.state or not recipient:
        return await cb.answer("Начни заново: «Активация» → «Бесплатно за комментарии». "
                               "Присланные скриншоты сохранены.", show_alert=True)
    if used := comments_used(uid):
        return await cb.answer(comments_used_text(used), show_alert=True)
    n, need = shots_count(uid), cmt_need()
    if n < need:
        return await cb.answer(f"Пока {n} из {need} скриншотов", show_alert=True)
    await state.clear()
    oid = new_order(uid, cb.from_user.username, recipient, "comments", n, status="review")
    db.execute("UPDATE comment_shots SET order_id=? WHERE user_id=? AND order_id IS NULL", (oid, uid))
    db.commit()
    await replace(cb, f"📤 <b>Заявка отправлена на проверку</b>\n\nСкриншотов: {n}. "
                      "Проверим и пришлём уведомление.", kb([HOME]))
    asyncio.create_task(send_shots_to_admins(bot, oid, cb.from_user, recipient))


async def send_shots_to_admins(bot: Bot, oid, user, recipient):
    shots = db.execute("SELECT file_id, kind FROM comment_shots WHERE order_id=? ORDER BY rowid", (oid,)).fetchall()
    head = (f"💬 <b>Заявка за комментарии, заказ #{oid}</b>\n"
            f"Покупатель: {user_line(user)}\n"
            f"Получатель: <code>{html.escape(recipient)}</code>\n"
            f"Скриншотов: <b>{len(shots)}</b> (нужно {cmt_need()})\n\n"
            "Проверь: комментарии в TikTok под видео про Telegram-карты, с рекламой бота. "
            "Скриншоты ниже, кнопки в конце.")
    markup = kb([btn("✅ Засчитать", f"cmt_ok:{oid}", style="success")],
                [btn("❌ Отклонить", f"cmt_no:{oid}", style="danger")],
                [btn("🔁 Передать другому админу", f"pass:{oid}")],
                [btn("🔍 Найти покупателя", f"who:{user.id}", style="primary")])
    for admin in order_admins(order(oid)):  # только назначенному админу
        try:
            await tg_call(lambda: bot.send_message(admin, head))
            for kind, media_cls, single in (("photo", InputMediaPhoto, bot.send_photo),
                                            ("document", InputMediaDocument, bot.send_document)):
                items = [s["file_id"] for s in shots if s["kind"] == kind]
                for i in range(0, len(items), 10):
                    chunk = items[i:i + 10]
                    if len(chunk) == 1:  # альбом бывает только от 2 штук
                        await tg_call(lambda: single(admin, chunk[0]))
                    else:
                        await tg_call(lambda: bot.send_media_group(admin, [media_cls(media=x) for x in chunk]))
                    await asyncio.sleep(1)
            ask = f"💬 Заявка #{oid}: засчитать комментарии?"
            msg = await tg_call(lambda: bot.send_message(admin, ask, reply_markup=markup))
            db.execute("INSERT INTO admin_msgs (order_id, chat_id, message_id, html, is_caption) VALUES (?,?,?,?,0)",
                       (oid, admin, msg.message_id, ask))
            db.commit()
        except Exception:
            logging.warning("comment shots to admin %s failed", admin, exc_info=True)


@router.callback_query(F.data.regexp(r"^cmt_(ok|no):\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def comments_decision(cb: CallbackQuery, bot: Bot):
    action, oid = cb.data.removeprefix("cmt_").split(":")
    o = order(int(oid))
    if not o or o["status"] != "review":  # второй админ уже нажал
        return await cb.answer(f"Уже обработан: {STATUS_NAMES.get(o['status'], o['status']) if o else '?'}",
                               show_alert=True)
    await cb.answer()
    set_status(o["id"], "paid" if action == "ok" else "cancelled")
    await mark_order(bot, o["id"], "✅ Засчитано" if action == "ok" else "❌ Отклонено", cb.from_user.first_name)
    try:
        if action == "ok":
            await bot.send_message(o["user_id"], f"🎉 <b>Комментарии засчитаны!</b>\n\nАктивация кошелька: {GRAM_AMOUNT} "
                                                 f"GRAM → <code>{html.escape(o['recipient'])}</code>\n"
                                                 "Отправим в ближайшее время, бот пришлёт уведомление.")
        else:
            await bot.send_message(o["user_id"], "❌ <b>Комментарии не засчитаны.</b>\n\nПроверь условия: комментарии "
                                                 "в TikTok под видео про Telegram-карты, скриншот каждого комментария. "
                                                 "Можно собрать новые скриншоты и подать заявку снова.",
                                   reply_markup=kb([btn("💎 Активация", "act", style="success")]))
    except Exception:
        logging.warning("buyer notify %s failed", o["user_id"], exc_info=True)
    if action == "ok":
        await on_paid(bot, o["id"], notify_buyer=False)  # админам карточка с «Отправил»


# ---------- оплата картой: PDF-чек ----------

def pending_card_order(uid):
    return db.execute("SELECT * FROM pending WHERE user_id=? AND method='card' "
                      "ORDER BY created DESC LIMIT 1", (uid,)).fetchone()


RECEIPT_HELP = ("Нужен <b>PDF-чек</b> из приложения банка: открой перевод → «Чек» → «Поделиться» → PDF "
                "и пришли файл сюда. Скриншот не подойдёт.")


@router.message(F.document)
async def receipt_doc(m: Message, state: FSMContext, bot: Bot):
    """PDF от человека с неоплаченным заказом картой = чек. Работает и если он уходил в меню."""
    o = pending_card_order(m.from_user.id)
    if not o:
        raise SkipHandler()  # обычный файл: дальше по хендлерам (уйдёт админам как сообщение)
    doc = m.document
    if doc.mime_type != "application/pdf" and not (doc.file_name or "").lower().endswith(".pdf"):
        return await m.answer("❌ Это не PDF. " + RECEIPT_HELP)
    if doc.file_size and doc.file_size > RECEIPT_MAX_BYTES:
        return await m.answer("❌ Файл слишком большой. " + RECEIPT_HELP)
    rub = float(o["amount"] or 0)
    oid = new_order(o["user_id"], o["username"], o["recipient"], "card", rub, status="review", code=o["code"])
    db.execute("DELETE FROM pending WHERE code=?", (o["code"],))
    db.commit()
    await state.clear()
    await m.answer("🧾 Чек получен, проверяем. "
                   "Обычно это до 15 минут, бот пришлёт уведомление.", reply_markup=kb([HOME]))
    caption = (f"🧾 <b>Чек на проверке, заказ #{oid}</b>\n"
               f"Покупатель: {user_line(m.from_user)}\n"
               f"Получатель: <code>{html.escape(o['recipient'])}</code>\n"
               f"Сумма: <b>{rub:g} ₽</b> на карту *{CARD_NUMBER[-4:]}\n\n"
               "Сверь поступление в банке и нажми кнопку.")
    markup = kb([btn("✅ Оплата пришла", f"rcpt_ok:{oid}", style="success")],
                [btn("❌ Чек не подходит", f"rcpt_no:{oid}", style="danger")],
                [btn("🔍 Найти покупателя", f"who:{m.from_user.id}", style="primary")])
    await send_order_to_admins(bot, oid, caption, markup, document=doc.file_id)


@router.message(StateFilter(Order.receipt))
async def receipt_wrong(m: Message):
    await m.answer(("❌ Скриншот не подойдёт. " if m.photo else "") + RECEIPT_HELP)


@router.callback_query(F.data.regexp(r"^rcpt_(ok|no):\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def receipt_decision(cb: CallbackQuery, bot: Bot):
    action, oid = cb.data.removeprefix("rcpt_").split(":")
    o = order(int(oid))
    if not o or o["status"] != "review":  # второй админ уже нажал
        return await cb.answer(f"Уже обработан: {STATUS_NAMES.get(o['status'], o['status']) if o else '?'}",
                               show_alert=True)
    await cb.answer()
    if action == "ok":
        set_status(o["id"], "paid", amount=o["amount"] if o["amount"] is not None else float(cfg("price_rub") or 0))
        mark = "✅ Оплата подтверждена"
    else:
        set_status(o["id"], "cancelled")
        mark = "❌ Чек отклонён"
    await mark_order(bot, o["id"], mark, cb.from_user.first_name)
    if action == "ok":
        await on_paid(bot, o["id"])  # покупателю «оплата получена», админам карточка с «Отправил»
    else:
        try:
            await bot.send_message(o["user_id"], "❌ Чек не подтвердился. "
                                                 "Если деньги списались, напиши в поддержку и приложи чек.",
                                   reply_markup=support_kb())
        except Exception:
            logging.warning("buyer notify %s failed", o["user_id"], exc_info=True)


# ---------- оплата Stars ----------

@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    if not q.invoice_payload.startswith("s:"):  # счета старого формата (с номером заказа)
        return await q.answer(ok=False, error_message="Счёт устарел. Создай новый через /start")
    if not method_on("stars") or q.total_amount != price_stars():
        return await q.answer(ok=False, error_message="Цена изменилась. Создай новый заказ через /start")
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def paid_stars(m: Message, bot: Bot):
    p = m.successful_payment
    try:
        oid = new_order(m.from_user.id, m.from_user.username, p.invoice_payload[2:], "stars",
                        p.total_amount, charge_id=p.telegram_payment_charge_id)
    except sqlite3.IntegrityError:
        return  # этот платёж уже записан
    await on_paid(bot, oid)


# ---------- оплата GRAM (TON) ----------

async def find_ton_payment(code, amount):
    """Ищет входящий перевод с нужным комментарием и суммой. Возвращает хеш транзакции."""
    need = int(Decimal(amount) * 10**9)
    headers = {"X-API-Key": TONCENTER_KEY} if TONCENTER_KEY else {}
    async with aiohttp.ClientSession(trust_env=True) as s:
        async with s.get("https://toncenter.com/api/v2/getTransactions",
                         params={"address": TON_WALLET, "limit": 100}, headers=headers) as r:
            res = await r.json()
    for tx in res.get("result", []):
        msg = tx.get("in_msg") or {}
        if (msg.get("message") or "").strip() == code and int(msg.get("value", 0)) >= need:
            return tx["transaction_id"]["hash"]
    return None


@router.callback_query(F.data.startswith("check:"))
async def check_ton(cb: CallbackQuery, bot: Bot):
    arg = cb.data.split(":")[1]
    if arg.isdigit():  # кнопка из старой версии бота, где был номер заказа
        p = db.execute("SELECT * FROM pending WHERE user_id=? AND method='ton' ORDER BY created DESC LIMIT 1",
                       (cb.from_user.id,)).fetchone()
    else:
        p = db.execute("SELECT * FROM pending WHERE code=? AND method='ton'", (arg,)).fetchone()
    if not p or p["user_id"] != cb.from_user.id:
        if db.execute("SELECT 1 FROM orders WHERE code=? AND user_id=?", (arg, cb.from_user.id)).fetchone():
            return await cb.answer("Оплата уже получена ✅", show_alert=True)
        return await cb.answer("Заказ не найден, создай новый через /start", show_alert=True)
    try:
        tx = await find_ton_payment(p["code"], p["amount"])
    except Exception:
        logging.exception("toncenter")
        return await cb.answer("Не удалось проверить, попробуй через минуту", show_alert=True)
    if not tx:
        return await cb.answer("Платёж пока не найден. Если уже отправил — подожди 1–2 минуты "
                               "и нажми ещё раз.", show_alert=True)
    try:
        oid = new_order(p["user_id"], p["username"], p["recipient"], "ton", float(p["amount"]),
                        charge_id="ton:" + tx, code=p["code"])
    except sqlite3.IntegrityError:
        return await cb.answer("Эта транзакция уже использована", show_alert=True)
    db.execute("DELETE FROM pending WHERE code=?", (p["code"],))
    db.commit()
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer()
    await on_paid(bot, oid)


# ---------- после оплаты / админ ----------

async def on_paid(bot: Bot, oid, notify_buyer=True):
    o = order(oid)
    try:  # даже если покупатель заблокировал бота, админы должны узнать об оплате
        if notify_buyer:
            await bot.send_message(o["user_id"],
                                   f"✅ <b>Оплата получена!</b>\n\nАктивация кошелька: {GRAM_AMOUNT} GRAM → "
                                   f"<code>{html.escape(o['recipient'])}</code>\n"
                                   "Отправим в ближайшее время, бот пришлёт уведомление.")
    except Exception:
        logging.warning("buyer notify %s failed", o["user_id"], exc_info=True)
    text, markup = admin_card(o)
    paid_today = db.execute("SELECT COUNT(*) FROM orders WHERE status IN ('paid','done') AND paid_at >= ?",
                            (int(time.time()) - 86400,)).fetchone()[0]
    await send_order_to_admins(bot, oid, f"💰 <b>Новая покупка!</b> (за 24 ч: {paid_today})\n\n{text}", markup)


def admin_card(o):
    """Карточка заказа для назначенного админа с кнопками."""
    oid = o["id"]
    who = f"@{o['username']}" if o["username"] else f"id {o['user_id']}"
    unit = {"stars": "⭐", "card": "₽ картой", "ref": "приглашённых (бесплатно)",
            "comments": "скриншотов комментариев (бесплатно)"}.get(o["method"], "GRAM")
    fallback = {"stars": price_stars(), "card": cfg("price_rub") or 0}.get(o["method"], cfg("price_ton") or 0)
    amount = float(o["amount"] if o["amount"] is not None else fallback)
    second = btn("↩️ Вернуть Stars", f"refund:{oid}", style="danger") if o["method"] == "stars" \
        else btn("❌ Отменить", f"cancel:{oid}", style="danger")
    if o["method"] == "gift":
        text = (f"⭐ <b>Заказ #{oid}, оплата звёздами тебе</b>\n"
                f"Покупатель: {html.escape(who)} (<code>{o['user_id']}</code>)\n"
                f"Получатель: <code>{html.escape(o['recipient'])}</code>\n"
                f"Ждём <b>{amount:g} ⭐</b> звёздами (или подарок на эту сумму), "
                f"потом отправь <b>{GRAM_AMOUNT} GRAM</b>.\n"
                "Звёзды придут с аккаунта покупателя, сверяй по нику и ID выше.\n"
                f"⏳ Если покупатель за {GIFT_TIMEOUT // 60} минут не нажмёт «Я отправил звёзды» "
                "и ты не подтвердишь, заявка удалится сама.")
        first = btn("✅ Звёзды получены, GRAM отправил", f"done:{oid}", style="success")
    else:
        text = (f"🆕 <b>Заказ #{oid}</b>\n"
                f"Покупатель: {html.escape(who)} (<code>{o['user_id']}</code>)\n"
                f"Получатель: <code>{html.escape(o['recipient'])}</code>\n"
                f"Отправить: <b>{GRAM_AMOUNT} GRAM</b>\nОплачено: {amount:g} {unit}")
        first = btn("✅ Отправил", f"done:{oid}", style="success")
    rows = [[first], [second]]
    if len(ADMIN_IDS) > 1:
        rows.append([btn("🔁 Передать другому админу", f"pass:{oid}")])
    rows.append([btn("🔍 Найти покупателя", f"who:{o['user_id']}", style="primary")])
    return text, kb(*rows)


@router.callback_query(F.data.regexp(r"^(done|refund|cancel):\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def admin_action(cb: CallbackQuery, bot: Bot):
    action, oid = cb.data.split(":")
    o = order(int(oid))
    # оплаченный заказ или заявка «ждёт подарок» (её можно выполнить или отменить, вернуть Stars нельзя)
    if not (o["status"] == "paid" or (o["status"] in ("wait", "sent") and action != "refund")):
        return await cb.answer(f"Заказ уже обработан: {STATUS_NAMES.get(o['status'], o['status'])}", show_alert=True)

    if action == "done":
        set_status(o["id"], "done")
        buyer = (f"🎉 <b>Активация выполнена!</b>\n\n{GRAM_AMOUNT} GRAM отправлен на "
                 f"<code>{html.escape(o['recipient'])}</code>. Проверь кошелёк «Деньги».\n\nБудем рады отзыву 🙏",
                 kb([btn("✍️ Оставить отзыв", "rev:new", style="success")], [HOME]))
        mark = "✅ Выполнено"
    elif action == "refund":
        await bot.refund_star_payment(o["user_id"], o["charge_id"])
        set_status(o["id"], "refunded")
        buyer = ("↩️ Заказ отменён, Stars возвращены.", None)
        mark = "↩️ Возврат"
    else:
        set_status(o["id"], "cancelled")
        extra = ""
        if o["method"] == "ref":  # возвращаем потраченные приглашения
            db.execute("UPDATE users SET ref_spent = MAX(COALESCE(ref_spent, 0) - ?, 0) WHERE id=?",
                       (int(o["amount"] or 0), o["user_id"]))
            db.commit()
            extra = " Приглашения вернулись на счётчик."
        buyer = (f"❌ Заказ отменён.{extra} Вопросы — в поддержку.", None)
        mark = "❌ Отменён"

    await cb.answer()
    # отметка у всех админов; карточка из «Ждут отправки» нигде не запомнена, её правим здесь же
    marked = await mark_order(bot, o["id"], mark, cb.from_user.first_name)
    if (cb.message.chat.id, cb.message.message_id) not in marked:
        try:
            await cb.message.edit_text(cb.message.html_text + f"\n\n<b>{mark}</b> ({html.escape(cb.from_user.first_name)})")
        except TelegramBadRequest:
            pass
    try:
        await bot.send_message(o["user_id"], buyer[0], reply_markup=buyer[1])
    except Exception:  # покупатель заблокировал бота: заказ всё равно отмечен
        logging.warning("buyer notify %s failed", o["user_id"], exc_info=True)
    if o["method"] == "gift":  # таймер на экране заявки больше не нужен
        await refresh_buyer_screen(bot, order(o["id"]))


# ---------- отзывы ----------

@router.callback_query(F.data == "rev")
async def reviews(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = []
    if REVIEWS_URL:
        rows.append([btn("👀 Посмотреть отзывы", url=REVIEWS_URL, style="primary")])
    rows += [[btn("✍️ Оставить отзыв", "rev:new", style="success")], [HOME]]
    await replace(cb, "⭐ <b>Отзывы</b>\n\nПосмотри отзывы или поделись впечатлением "
                      "о завершённом заказе.", kb(*rows))


@router.callback_query(F.data == "rev:new")
async def review_new(cb: CallbackQuery, state: FSMContext):
    o = db.execute("SELECT id FROM orders WHERE user_id=? AND status='done' AND reviewed=0 "
                   "ORDER BY id DESC", (cb.from_user.id,)).fetchone()
    if not o:
        return await cb.answer("Отзыв можно оставить после выполненного заказа 🙂", show_alert=True)
    await state.set_state(Review.text)
    await state.update_data(order_id=o["id"])
    await replace(cb, "✍️ <b>Отзыв о заказе</b>\n\nНапиши пару слов одним сообщением.",
                  kb([btn("Отмена", "rev", style="danger")]))


@router.message(StateFilter(Review.text), F.text)
async def review_text(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    db.execute("UPDATE orders SET reviewed=1 WHERE id=?", (data["order_id"],))
    db.commit()
    who = f"@{m.from_user.username}" if m.from_user.username else html.escape(m.from_user.first_name)
    text = f"⭐ <b>Отзыв</b> от {who}\n\n{html.escape(m.text[:1000])}"
    targets = [REVIEWS_CHAT_ID] if REVIEWS_CHAT_ID else ADMIN_IDS
    for chat in targets:
        try:
            await bot.send_message(chat, text)
        except Exception:
            logging.exception("review post %s", chat)
    await m.answer("Спасибо за отзыв! 💙", reply_markup=kb([HOME]))


# ---------- поиск человека по ID ----------
# Ник покупатель может сменить после заказа, ID не меняется никогда.
# get_chat отдаёт актуальный профиль любого, кто хоть раз писал боту.

def known_usernames(uid):
    rows = db.execute("SELECT username FROM users WHERE id=? UNION SELECT username FROM orders WHERE user_id=?",
                      (uid, uid)).fetchall()
    return {r[0] for r in rows if r[0]}


async def lookup_user(bot: Bot, uid: int):
    old_names = known_usernames(uid)
    lines = [f"🔍 <b>Пользователь</b> <code>{uid}</code>\n"]
    username = None
    try:
        chat = await bot.get_chat(uid)
        username = chat.username
        lines.append(f'Имя: <a href="tg://user?id={uid}">{html.escape(chat.full_name or "без имени")}</a>')
        lines.append(f"Ник сейчас: <b>@{username}</b>" if username else "Ник сейчас: <b>нет ника</b>")
        db.execute("UPDATE users SET username=? WHERE id=?", (username, uid))
        db.commit()
    except Exception as e:
        lines.append(f"Профиль не получен: {html.escape(str(e))[:150]}")
    old_names.discard(username)
    if old_names:
        lines.append("Прежний ник: " + ", ".join(f"@{html.escape(n)}" for n in sorted(old_names)))

    old_lower = {n.lower() for n in old_names}
    orders = db.execute("SELECT id, recipient, status FROM orders WHERE user_id=? AND status != 'new' "
                        "ORDER BY id DESC LIMIT 10", (uid,)).fetchall()
    if orders:
        lines.append("\n<b>Заказы:</b>")
        for o in orders:
            warn = " ⚠️ старый ник, уточни получателя" if o["recipient"].lstrip("@").lower() in old_lower else ""
            lines.append(f"#{o['id']} → <code>{html.escape(o['recipient'])}</code> · "
                         f"{STATUS_NAMES.get(o['status'], o['status'])}{warn}")

    rows = []
    if username:
        rows.append([btn(f"👤 Открыть @{username}", url=f"https://t.me/{username}", style="primary")])
    rows.append([btn("✉️ Написать через бота", f"msg:{uid}", style="success")])
    return "\n".join(lines), kb(*rows)


async def send_lookup(bot: Bot, chat_id, uid):
    text, markup = await lookup_user(bot, uid)
    try:
        await bot.send_message(chat_id, text, reply_markup=markup)
    except TelegramBadRequest:  # ссылку на профиль по ID запрещают настройки приватности
        await bot.send_message(chat_id, re.sub(r'<a href="tg://user[^"]*">(.*?)</a>', r"\1", text),
                               reply_markup=markup)


@router.message(Command("user"), F.from_user.id.in_(ADMIN_IDS))
async def user_cmd(m: Message, state: FSMContext, bot: Bot, command: CommandObject):
    await state.clear()
    arg = (command.args or "").strip().lstrip("@")
    if arg.isdigit():
        return await send_lookup(bot, m.chat.id, int(arg))
    if arg:  # по нику, в том числе старому: ищем в своей базе
        row = db.execute("SELECT id FROM users WHERE lower(username)=lower(?) "
                         "UNION SELECT user_id FROM orders WHERE lower(username)=lower(?) LIMIT 1",
                         (arg, arg)).fetchone()
        if row:
            return await send_lookup(bot, m.chat.id, row[0])
        return await m.answer(f"В базе нет @{html.escape(arg)}. Попробуй по ID.")
    await m.answer("🔍 Поиск человека: <code>/user 8409289830</code> или <code>/user @ник</code> "
                   "(подходит и старый ник). Ещё можно нажать «Найти покупателя» под заказом.")


@router.callback_query(F.data.regexp(r"^who:\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def who_cb(cb: CallbackQuery, bot: Bot):
    await cb.answer()
    await send_lookup(bot, cb.message.chat.id, int(cb.data.split(":")[1]))


@router.callback_query(F.data.regexp(r"^msg:\d+$"), F.from_user.id.in_(ADMIN_IDS))
async def admin_msg_start(cb: CallbackQuery, state: FSMContext):
    uid = int(cb.data.split(":")[1])
    await state.set_state(AdminMsg.text)
    await state.update_data(to=uid)
    await cb.message.answer(f"✉️ Пришли сообщение для <code>{uid}</code>: текст, фото или голос. "
                            "Бот отправит его от своего имени.", reply_markup=kb([btn("Отмена", "home", style="danger")]))
    await cb.answer()


@router.message(StateFilter(AdminMsg.text), F.from_user.id.in_(ADMIN_IDS))
async def admin_msg_send(m: Message, state: FSMContext, bot: Bot):
    uid = (await state.get_data())["to"]
    await state.clear()
    try:
        await bot.copy_message(uid, m.chat.id, m.message_id)
        await m.answer(f"✅ Доставлено <code>{uid}</code>. Ответ человека придёт сюда.")
    except Exception as e:
        await m.answer(f"❌ Не доставлено: {html.escape(str(e))[:200]}")


# ---------- рассылка всем пользователям ----------
# Админ присылает любое сообщение (текст, фото, видео, файл, кружок), бот показывает превью
# и после подтверждения копирует его каждому пользователю от своего имени.

BC_RUNNING = False


def users_total():
    return db.execute("SELECT COUNT(*) FROM users").fetchone()[0]


@router.callback_query(F.data == "adm:bc", F.from_user.id.in_(ADMIN_IDS))
async def bc_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminBC.message)
    await cb.answer()
    await cb.message.answer(f"📢 <b>Рассылка всем</b> ({users_total()} пользователей)\n\n"
                            "Пришли сообщение, которое получат все: текст, фото, видео, файл, что угодно. "
                            "Перед отправкой покажу, как оно выглядит.",
                            reply_markup=kb([btn("Отмена", "bc:cancel", style="danger")]))


@router.message(StateFilter(AdminBC.message), F.from_user.id.in_(ADMIN_IDS))
async def bc_preview(m: Message, state: FSMContext, bot: Bot):
    await state.update_data(chat=m.chat.id, mid=m.message_id)
    await m.answer("👇 Так его увидят пользователи:")
    try:
        await bot.copy_message(m.chat.id, m.chat.id, m.message_id)
    except TelegramBadRequest as e:
        return await m.answer(f"❌ Такое сообщение не переслать: {html.escape(str(e))[:150]}")
    await m.answer(f"Отправить всем <b>{users_total()}</b> пользователям? Можно прислать другое сообщение вместо этого.",
                   reply_markup=kb([btn("✅ Отправить всем", "bc:go", style="success")],
                                   [btn("Отмена", "bc:cancel", style="danger")]))


@router.callback_query(F.data == "bc:cancel", F.from_user.id.in_(ADMIN_IDS))
async def bc_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    await edit_screen(cb.message, "Рассылка отменена.", None)


@router.callback_query(F.data == "bc:go", F.from_user.id.in_(ADMIN_IDS))
async def bc_go(cb: CallbackQuery, state: FSMContext, bot: Bot):
    global BC_RUNNING
    data = await state.get_data()
    if await state.get_state() != AdminBC.message.state or "mid" not in data:
        return await cb.answer("Сначала пришли сообщение для рассылки", show_alert=True)
    if BC_RUNNING:
        return await cb.answer("Предыдущая рассылка ещё идёт", show_alert=True)
    await state.clear()
    BC_RUNNING = True
    await cb.answer()
    await edit_screen(cb.message, f"📢 Рассылка началась ({users_total()} пользователей), пришлю итог.", None)
    asyncio.create_task(run_broadcast(bot, data["chat"], data["mid"], cb.from_user.id))


async def run_broadcast(bot: Bot, from_chat, mid, admin_id):
    global BC_RUNNING
    ok = blocked = failed = 0
    try:
        for (uid,) in db.execute("SELECT id FROM users").fetchall():
            if uid == admin_id:
                continue
            try:
                await tg_call(lambda: bot.copy_message(uid, from_chat, mid))
                ok += 1
            except TelegramForbiddenError:
                blocked += 1  # заблокировал бота или удалил аккаунт
            except Exception:
                failed += 1
                logging.warning("broadcast to %s failed", uid, exc_info=True)
            await asyncio.sleep(0.05)  # ~20 сообщений в секунду, лимит Telegram 30
    finally:
        BC_RUNNING = False
    await notify_admins(bot, f"📢 <b>Рассылка завершена</b>\n\nДоставлено: <b>{ok}</b>\n"
                             f"Заблокировали бота: {blocked}\nОшибок: {failed}")


# ---------- админ прислал набор премиум-эмодзи ----------

@router.message(F.from_user.id.in_(ADMIN_IDS), F.entities)
async def emoji_inbox(m: Message):
    custom = [e for e in m.entities if e.type == "custom_emoji"]
    if not custom:
        return
    items = [{"n": i + 1, "alt": e.extract_from(m.text), "id": e.custom_emoji_id} for i, e in enumerate(custom)]
    with open(os.path.join(os.path.dirname(__file__), "emoji_inbox.json"), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    lines = [f'{x["n"]}. <tg-emoji emoji-id="{x["id"]}">{x["alt"]}</tg-emoji>' for x in items]
    await m.answer(f"📥 Получил {len(items)} премиум-эмодзи:\n\n" + "\n".join(lines))


# ---------- сообщение покупателя боту -> админам ----------
# Последний хендлер: сюда попадает только то, что не поймали меню, заказ и отзыв.

@router.message(StateFilter(None), F.chat.type == "private", ~F.from_user.id.in_(ADMIN_IDS))
async def user_to_admins(m: Message, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    head = f"💬 <b>Сообщение от</b> {user_line(m.from_user)}"
    markup = kb([btn("✉️ Ответить", f"msg:{m.from_user.id}", style="success")],
                [btn("🔍 Найти покупателя", f"who:{m.from_user.id}", style="primary")])
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, head, reply_markup=markup)
            await bot.copy_message(admin, m.chat.id, m.message_id)
        except Exception:
            logging.warning("forward to admin %s failed", admin, exc_info=True)


# ---------- запуск ----------

async def main():
    logging.basicConfig(level=logging.INFO)
    proxy = os.getenv("BOT_PROXY") or os.getenv("HTTPS_PROXY")
    bot = Bot(BOT_TOKEN, session=AiohttpSession(proxy=proxy) if proxy else None,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(IconsMiddleware())
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="ref", description="Пригласить друзей"),
    ])
    for admin in ADMIN_IDS:  # админам в меню ещё и /admin
        try:
            await bot.set_my_commands([
                BotCommand(command="start", description="Главное меню"),
                BotCommand(command="ref", description="Пригласить друзей"),
                BotCommand(command="admin", description="Админка и статистика"),
            ], scope=BotCommandScopeChat(chat_id=admin))
        except Exception:
            logging.warning("не удалось задать меню админу %s (он ещё не писал боту?)", admin)
    # таймеры оплаты звёздами живут в памяти: после рестарта запускаем их заново (просроченные сразу удалятся)
    for (oid,) in db.execute("SELECT id FROM orders WHERE status='wait' AND pay_deadline IS NOT NULL").fetchall():
        start_gift_timer(bot, oid)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
