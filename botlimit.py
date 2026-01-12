import os
import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional

from telegram import Update, Chat
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================
# НАСТРОЙКИ
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

ADMIN_IDS = {123456789}          # <-- Telegram ID админов
ADMIN_USERNAMES = {""}    # <-- без @

DB_PATH = "limits_bot.sqlite3"

# Неделя ПН–ВС считается в этом часовом поясе
TZ = ZoneInfo("Europe/Moscow")

CURRENCY = "₽"

# Подтверждение сброса действует N секунд
RESET_CONFIRM_TTL_SECONDS = 60


# =========================
# БАЗА ДАННЫХ
# =========================

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS user_limits (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            limit_amount REAL NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS weekly_spend (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            week_key TEXT NOT NULL,
            spend_amount REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id, week_key)
        )
        """)
        # username -> user_id в рамках конкретного чата
        conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_usernames (
            chat_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, username)
        )
        """)


# =========================
# УТИЛИТЫ
# =========================

def week_key_now() -> str:
    now = datetime.now(TZ)
    iso = now.isocalendar()  # ISO: понедельник = начало недели
    return f"{iso.year}-W{iso.week:02d}"

def is_group(chat: Chat) -> bool:
    return chat.type in ("group", "supergroup")

async def ensure_group(update: Update) -> bool:
    if not update.effective_chat or not update.message:
        return False
    if not is_group(update.effective_chat):
        await update.message.reply_text("Эта команда работает только в группе/супергруппе.")
        return False
    return True

def is_admin_user(update: Update) -> bool:
    u = update.effective_user
    if not u:
        return False
    if u.id in ADMIN_IDS:
        return True
    if u.username and u.username.lower() in {x.lower() for x in ADMIN_USERNAMES}:
        return True
    return False

def mention(user_id: int, name: str) -> str:
    safe_name = (name or "пользователь").replace("<", "").replace(">", "")
    return f'<a href="tg://user?id={user_id}">{safe_name}</a>'

def fmt_money(x: float) -> str:
    return f"{x:,.2f} {CURRENCY}".replace(",", " ")

def parse_signed_amount_text(s: str) -> Optional[float]:
    """
    +100 / -100 / + 100 / - 100 / +100,50 / -100.50
    Возвращает signed float.
    """
    s = (s or "").strip()
    m = re.fullmatch(r"([+-])\s*([0-9]+(?:[.,][0-9]+)?)", s)
    if not m:
        return None
    sign = -1.0 if m.group(1) == "-" else 1.0
    num = m.group(2).replace(",", ".")
    try:
        val = float(num)
        if val <= 0:
            return None
        return sign * val
    except ValueError:
        return None

def parse_amount_arg(arg: str) -> Optional[float]:
    arg = arg.replace(",", ".").strip()
    try:
        val = float(arg)
        if val <= 0:
            return None
        return val
    except ValueError:
        return None

def normalize_username(u: str) -> str:
    u = u.strip()
    if u.startswith("@"):
        u = u[1:]
    return u.lower()


# =========================
# DB операции
# =========================

def upsert_username(chat_id: int, user_id: int, username: Optional[str]):
    if not username:
        return
    username_n = normalize_username(username)
    now = datetime.now(TZ).isoformat()
    with db() as conn:
        conn.execute("""
        INSERT INTO chat_usernames(chat_id, username, user_id, last_seen_at)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(chat_id, username) DO UPDATE
        SET user_id=excluded.user_id, last_seen_at=excluded.last_seen_at
        """, (chat_id, username_n, user_id, now))

def resolve_username_to_id(chat_id: int, username: str) -> Optional[int]:
    username_n = normalize_username(username)
    with db() as conn:
        cur = conn.execute("""
        SELECT user_id FROM chat_usernames
        WHERE chat_id=? AND username=?
        """, (chat_id, username_n))
        row = cur.fetchone()
        return int(row[0]) if row else None

def set_limit(chat_id: int, user_id: int, limit_amount: float):
    with db() as conn:
        conn.execute("""
        INSERT INTO user_limits(chat_id, user_id, limit_amount)
        VALUES(?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET limit_amount=excluded.limit_amount
        """, (chat_id, user_id, limit_amount))

def get_limit(chat_id: int, user_id: int) -> Optional[float]:
    with db() as conn:
        cur = conn.execute("""
        SELECT limit_amount FROM user_limits
        WHERE chat_id=? AND user_id=?
        """, (chat_id, user_id))
        row = cur.fetchone()
        return float(row[0]) if row else None

def add_spend(chat_id: int, user_id: int, delta: float, wk: str) -> float:
    """
    delta может быть + или -
    итог не опускаем ниже 0
    """
    with db() as conn:
        conn.execute("""
        INSERT INTO weekly_spend(chat_id, user_id, week_key, spend_amount)
        VALUES(?, ?, ?, 0)
        ON CONFLICT(chat_id, user_id, week_key) DO NOTHING
        """, (chat_id, user_id, wk))

        cur = conn.execute("""
        SELECT spend_amount FROM weekly_spend
        WHERE chat_id=? AND user_id=? AND week_key=?
        """, (chat_id, user_id, wk))
        current = float(cur.fetchone()[0])

        new_val = current + delta
        if new_val < 0:
            new_val = 0.0

        conn.execute("""
        UPDATE weekly_spend
        SET spend_amount = ?
        WHERE chat_id=? AND user_id=? AND week_key=?
        """, (new_val, chat_id, user_id, wk))

        return new_val

def get_spend(chat_id: int, user_id: int, wk: str) -> float:
    with db() as conn:
        cur = conn.execute("""
        SELECT spend_amount FROM weekly_spend
        WHERE chat_id=? AND user_id=? AND week_key=?
        """, (chat_id, user_id, wk))
        row = cur.fetchone()
        return float(row[0]) if row else 0.0

def reset_all_limits_and_spend(chat_id: int, wk: str) -> tuple[int, int]:
    """
    Обнуляет:
    - все лимиты (limit_amount = 0)
    - все траты за текущую неделю (spend_amount = 0)
    Возвращает: (кол-во лимитов, кол-во строк трат)
    """
    with db() as conn:
        cur_limits = conn.execute("""
        UPDATE user_limits
        SET limit_amount = 0
        WHERE chat_id=?
        """, (chat_id,))

        cur_spend = conn.execute("""
        UPDATE weekly_spend
        SET spend_amount = 0
        WHERE chat_id=? AND week_key=?
        """, (chat_id, wk))

        return cur_limits.rowcount, cur_spend.rowcount


# =========================
# КОМАНДЫ
# =========================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Я бот недельных лимитов (ПН–ВС).\n\n"
        "Траты:\n"
        "• +100 — добавить\n"
        "• -100 — отменить ошибочную трату\n"
        "После каждого сообщения показываю остаток.\n\n"
        "Команды:\n"
        "• /myid — твой Telegram ID\n"
        "• /stats — твои траты/лимит\n\n"
        "Админ:\n"
        "• /setlimit (reply) <лимит>\n"
        "• /setlimit @username <лимит>\n"
        "• /stats @username — посмотреть любого\n"
        "• /resetall — обнулить всем лимиты и траты (с подтверждением)"
    )

async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not u:
        return
    await update.message.reply_text(
        f"Твой ID: {u.id}\nUsername: @{u.username}" if u.username else f"Твой ID: {u.id}"
    )

async def cmd_setlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_group(update):
        return
    if not is_admin_user(update):
        await update.message.reply_text("Нет прав: только админ может ставить лимиты.")
        return

    msg = update.message
    chat_id = update.effective_chat.id

    # Вариант 1: reply /setlimit 5000
    if msg.reply_to_message and msg.reply_to_message.from_user:
        if len(context.args) != 1:
            await msg.reply_text("Пример: /setlimit 5000 (ответом на сообщение пользователя)")
            return
        amount = parse_amount_arg(context.args[0])
        if amount is None:
            await msg.reply_text("Лимит должен быть числом > 0. Пример: /setlimit 5000")
            return
        target = msg.reply_to_message.from_user
        upsert_username(chat_id, target.id, target.username)
        set_limit(chat_id, target.id, amount)
        await msg.reply_text(
            f"✅ Лимит установлен: {mention(target.id, target.full_name)} — <b>{fmt_money(amount)}</b>",
            parse_mode=ParseMode.HTML
        )
        return

    # Вариант 2: /setlimit @username 5000
    if len(context.args) != 2:
        await msg.reply_text(
            "Использование:\n"
            "• ответом: /setlimit <лимит>\n"
            "• напрямую: /setlimit @username <лимит>"
        )
        return

    username = context.args[0]
    amount = parse_amount_arg(context.args[1])
    if amount is None:
        await msg.reply_text("Лимит должен быть числом > 0. Пример: /setlimit @user 5000")
        return

    user_id = resolve_username_to_id(chat_id, username)
    if not user_id:
        await msg.reply_text(
            "Не знаю этого @username в этой группе.\n"
            "Пусть человек напишет любое сообщение (или +1), и попробуй ещё раз."
        )
        return

    set_limit(chat_id, user_id, amount)
    await msg.reply_text(
        f"✅ Лимит установлен для <b>@{normalize_username(username)}</b>: <b>{fmt_money(amount)}</b>",
        parse_mode=ParseMode.HTML
    )

async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_group(update):
        return

    chat_id = update.effective_chat.id
    wk = week_key_now()

    requester = update.effective_user
    if not requester:
        return

    # /stats -> для себя
    # /stats @user -> только админ
    target_id = requester.id
    target_label = mention(requester.id, requester.full_name)

    if len(context.args) == 1:
        if not is_admin_user(update):
            await update.message.reply_text("Смотреть /stats @username может только админ.")
            return
        username = context.args[0]
        rid = resolve_username_to_id(chat_id, username)
        if not rid:
            await update.message.reply_text(
                "Не знаю этого @username в этой группе.\n"
                "Пусть человек напишет любое сообщение, чтобы я его запомнил."
            )
            return
        target_id = rid
        target_label = f"<b>@{normalize_username(username)}</b>"
    elif len(context.args) > 1:
        await update.message.reply_text("Использование: /stats или /stats @username")
        return

    total = get_spend(chat_id, target_id, wk)
    lim = get_limit(chat_id, target_id)

    if lim is None:
        await update.message.reply_text(
            f"{target_label}\nНеделя: <b>{wk}</b> (ПН–ВС)\n"
            f"Траты: <b>{fmt_money(total)}</b>\n"
            f"Лимит: <b>не задан</b>",
            parse_mode=ParseMode.HTML
        )
        return

    remaining = lim - total
    text = (
        f"{target_label}\nНеделя: <b>{wk}</b> (ПН–ВС)\n"
        f"Траты: <b>{fmt_money(total)}</b>\n"
        f"Лимит: <b>{fmt_money(lim)}</b>\n"
        f"Остаток: <b>{fmt_money(remaining)}</b>"
    )

    if total >= lim:
        over = max(0.0, total - lim)
        if over <= 0.000001:
            text += "\n\n⚠️ Лимит на этой неделе достигнут."
        else:
            text += f"\n\n⚠️ Лимит превышен на <b>{fmt_money(over)}</b>."

    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def cmd_resetall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /resetall            -> запрос подтверждения
    /resetall confirm    -> выполнить сброс (если подтверждение ещё активно)
    """
    if not await ensure_group(update):
        return
    if not is_admin_user(update):
        await update.message.reply_text("❌ Нет прав: только админ.")
        return

    chat_id = update.effective_chat.id
    admin_id = update.effective_user.id
    wk = week_key_now()

    args = context.args

    # ключ подтверждения: отдельно для каждого чата и админа
    key = f"resetall:{chat_id}:{admin_id}"

    # confirm
    if len(args) == 1 and args[0].lower() == "confirm":
        expires_at = context.chat_data.get(key)
        now_ts = datetime.now(TZ).timestamp()

        if not expires_at:
            await update.message.reply_text(
                "Подтверждение не найдено или уже истекло.\n"
                "Сначала введи: /resetall"
            )
            return
        if now_ts > float(expires_at):
            context.chat_data.pop(key, None)
            await update.message.reply_text(
                "⏳ Подтверждение истекло.\n"
                "Сначала введи: /resetall"
            )
            return

        # выполняем
        context.chat_data.pop(key, None)
        limits_cnt, spend_cnt = reset_all_limits_and_spend(chat_id, wk)

        await update.message.reply_text(
            "♻️ <b>Полный сброс выполнен</b>\n\n"
            f"Неделя: <b>{wk}</b>\n"
            f"Сброшено лимитов: <b>{limits_cnt}</b>\n"
            f"Сброшено трат: <b>{spend_cnt}</b>\n\n"
            "⚠️ Все лимиты и траты обнулены.",
            parse_mode=ParseMode.HTML
        )
        return

    # запрос подтверждения
    now_ts = datetime.now(TZ).timestamp()
    expires_at = now_ts + RESET_CONFIRM_TTL_SECONDS
    context.chat_data[key] = expires_at

    await update.message.reply_text(
        "⚠️ <b>Внимание!</b>\n"
        "Это обнулит <b>всем</b> участникам в этом чате:\n"
        "• лимиты → 0\n"
        "• траты текущей недели → 0\n\n"
        f"Подтвердите в течение <b>{RESET_CONFIRM_TTL_SECONDS} сек</b> командой:\n"
        "<code>/resetall confirm</code>",
        parse_mode=ParseMode.HTML
    )


# =========================
# ТЕКСТ: +сумма и -сумма
# =========================

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_group(update):
        return

    msg = update.message
    u = update.effective_user
    if not msg or not u:
        return

    chat_id = update.effective_chat.id

    # запоминаем username->id
    upsert_username(chat_id, u.id, u.username)

    delta = parse_signed_amount_text(msg.text or "")
    if delta is None:
        return

    wk = week_key_now()
    total = add_spend(chat_id, u.id, delta, wk)
    lim = get_limit(chat_id, u.id)

    if delta >= 0:
        action_line = f"➕ {mention(u.id, u.full_name)}: <b>{fmt_money(delta)}</b>"
    else:
        action_line = f"➖ {mention(u.id, u.full_name)}: <b>{fmt_money(abs(delta))}</b>"

    if lim is None:
        await msg.reply_text(
            f"{action_line}\n"
            f"Итого за неделю: <b>{fmt_money(total)}</b>\n"
            f"Лимит не задан — попроси админа.",
            parse_mode=ParseMode.HTML
        )
        return

    remaining = lim - total
    text = (
        f"{action_line}\n"
        f"Итого за неделю: <b>{fmt_money(total)}</b>\n"
        f"Лимит: <b>{fmt_money(lim)}</b>\n"
        f"Остаток: <b>{fmt_money(remaining)}</b>"
    )

    if total >= lim:
        over = max(0.0, total - lim)
        if over <= 0.000001:
            text += "\n\n⚠️ Лимит на этой неделе достигнут."
        else:
            text += f"\n\n⚠️ Лимит превышен на <b>{fmt_money(over)}</b>."

    await msg.reply_text(text, parse_mode=ParseMode.HTML)


# =========================
# ЗАПУСК
# =========================

def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Задай переменную окружения BOT_TOKEN или впиши токен в код.")

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("setlimit", cmd_setlimit))
    app.add_handler(CommandHandler("stats", cmd_stats))

    # Новый админ-сброс
    app.add_handler(CommandHandler("resetall", cmd_resetall))

    # +сумма / -сумма
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
