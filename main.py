"""Telegram-бот: продажа бессрочного доступа в приватный канал за Telegram Stars.

Как это работает:
  1. Человек жмёт /start и покупает доступ за Stars (валюта XTR).
  2. Бот выдаёт ему общую ссылку-«заявку на вступление» в канал.
  3. Когда человек отправляет заявку, бот проверяет его Telegram ID в базе:
     оплатил -> заявка одобряется, не оплатил -> отклоняется.
Все секреты берутся из переменных окружения (настройки хостинга), не из кода.
"""
import asyncio
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatJoinRequest,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("accessbot")


# ----------------------------------------------------------------------------
# Настройки (из переменных окружения)
# ----------------------------------------------------------------------------
def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        sys.exit(f"Переменная {name} должна быть числом, а сейчас там: {value!r}")


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    sys.exit("Не задана переменная BOT_TOKEN (токен бота от @BotFather).")

CHANNEL_ID = env_int("CHANNEL_ID", 0)  # число вида -1001234567890
ADMIN_ID = env_int("ADMIN_ID", 0)  # ваш Telegram ID
PRICE_STARS = env_int("PRICE_STARS", 2000)
DB_PATH = os.getenv("DB_PATH", "/data/bot.db")
DESCRIPTION = os.getenv("DESCRIPTION", "").replace("\\n", "\n").strip() or (
    "💋Моя Приватка 18+\n\n"
    f"🔐 Приватный канал — {PRICE_STARS} ⭐\n\n"
    "Доступ к каналу оплачивается один раз и не имеет срока окончания. "
    "Чаевые не дают доступ к каналу."
)
SUPPORT_TEXT = os.getenv(
    "SUPPORT_TEXT",
    "По вопросам оплаты и возврата напишите администратору.",
)

# Режим настройки: пока не заданы CHANNEL_ID и ADMIN_ID, бот только
# отвечает вам вашим Telegram ID. Так можно проверить, что хостинг работает.
SETUP_MODE = CHANNEL_ID == 0 or ADMIN_ID == 0


# ----------------------------------------------------------------------------
# База данных SQLite
# ----------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def query_one(sql: str, params: tuple = ()):
    with closing(db()) as conn:
        return conn.execute(sql, params).fetchone()


def execute(sql: str, params: tuple = ()) -> int:
    with closing(db()) as conn:
        with conn:  # сохраняет изменения (commit)
            return conn.execute(sql, params).rowcount


def init_db() -> None:
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with closing(db()) as conn:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id    INTEGER PRIMARY KEY,
                    username   TEXT,
                    first_name TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS payments (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id            INTEGER NOT NULL,
                    charge_id          TEXT NOT NULL UNIQUE,  -- ID платежа от Telegram
                    provider_charge_id TEXT,
                    amount             INTEGER NOT NULL,
                    currency           TEXT NOT NULL,
                    payload            TEXT,
                    status             TEXT NOT NULL,
                    created_at         INTEGER NOT NULL
                );
                -- Защита на уровне базы: у одного человека не может быть
                -- двух действующих покупок.
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_access
                    ON payments(user_id) WHERE status IN ('paid', 'manual');
                CREATE TABLE IF NOT EXISTS settings (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )


def remember_user(user) -> None:
    execute(
        """
        INSERT INTO users(user_id, username, first_name, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username, first_name = excluded.first_name
        """,
        (user.id, user.username, user.first_name, int(time.time())),
    )


def has_access(user_id: int) -> bool:
    row = query_one(
        "SELECT 1 FROM payments WHERE user_id = ? AND status IN ('paid', 'manual')",
        (user_id,),
    )
    return row is not None


def record_payment(
    user_id: int,
    charge_id: str,
    provider_charge_id: Optional[str],
    amount: int,
    currency: str,
    payload: str,
    suspicious: bool = False,
) -> str:
    """Записывает платёж. Возвращает: 'new', 'already_recorded',
    'duplicate' (человек уже покупал) или 'review' (платёж не сошёлся)."""
    with closing(db()) as conn:
        with conn:
            if conn.execute(
                "SELECT 1 FROM payments WHERE charge_id = ?", (charge_id,)
            ).fetchone():
                return "already_recorded"  # этот платёж уже обработан
            if suspicious:
                status, result = "review", "review"
            elif conn.execute(
                "SELECT 1 FROM payments WHERE user_id = ? AND status IN ('paid', 'manual')",
                (user_id,),
            ).fetchone():
                status, result = "duplicate", "duplicate"
            else:
                status, result = "paid", "new"
            conn.execute(
                """
                INSERT INTO payments(user_id, charge_id, provider_charge_id,
                                     amount, currency, payload, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, charge_id, provider_charge_id, amount, currency,
                 payload, status, int(time.time())),
            )
            return result


def make_payload(user_id: int) -> str:
    # Служебная метка счёта. Бот сам её создаёт и потом сверяет.
    return f"access:{user_id}"


# ----------------------------------------------------------------------------
# Ссылка-приглашение (с одобрением заявок)
# ----------------------------------------------------------------------------
async def create_new_link(bot: Bot) -> str:
    link = await bot.create_chat_invite_link(
        chat_id=CHANNEL_ID, name="Paid access", creates_join_request=True
    )
    old = query_one("SELECT value FROM settings WHERE key = 'invite_link'")
    execute(
        "INSERT INTO settings(key, value) VALUES ('invite_link', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (link.invite_link,),
    )
    if old and old["value"] != link.invite_link:
        try:
            await bot.revoke_chat_invite_link(CHANNEL_ID, old["value"])
        except Exception:
            log.warning("Не удалось отозвать старую ссылку", exc_info=True)
    return link.invite_link


async def get_invite_link(bot: Bot) -> str:
    row = query_one("SELECT value FROM settings WHERE key = 'invite_link'")
    if row:
        return row["value"]
    return await create_new_link(bot)


async def notify_admin(bot: Bot, text: str) -> None:
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(ADMIN_ID, text)
    except Exception:
        log.warning("Не удалось написать администратору", exc_info=True)


async def send_access(bot: Bot, chat_id: int) -> bool:
    """Отправляет оплатившему человеку ссылку. Бесплатно и сколько угодно раз."""
    try:
        link = await get_invite_link(bot)
    except Exception as exc:
        log.exception("Не удалось получить ссылку")
        await bot.send_message(
            chat_id,
            "Доступ у вас есть, но ссылку сейчас получить не удалось. "
            "Попробуйте позже или напишите в поддержку: /paysupport",
        )
        await notify_admin(bot, f"⚠️ Не удалось выдать ссылку пользователю {chat_id}: {exc}")
        return False
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Вступить в канал", url=link)]]
    )
    await bot.send_message(
        chat_id,
        "✅ Доступ у вас есть.\n\n"
        "Нажмите кнопку ниже и отправьте заявку на вступление. "
        "Бот одобрит её автоматически.\n\n"
        "Если потеряете ссылку, нажмите /start, и она придёт снова бесплатно.",
        reply_markup=keyboard,
    )
    return True


# ----------------------------------------------------------------------------
# Резервные копии базы
# ----------------------------------------------------------------------------
def make_backup_file() -> str:
    path = os.path.join(tempfile.gettempdir(), f"backup-{time.strftime('%Y%m%d-%H%M%S')}.db")
    with closing(sqlite3.connect(DB_PATH)) as src, closing(sqlite3.connect(path)) as dst:
        src.backup(dst)  # безопасная копия работающей базы
    return path


async def send_backup(bot: Bot, reason: str) -> None:
    if not ADMIN_ID:
        return
    path = await asyncio.to_thread(make_backup_file)
    try:
        await bot.send_document(
            ADMIN_ID,
            FSInputFile(path),
            caption=(
                f"💾 Резервная копия базы ({reason}).\n"
                "Сохраните файл. Чтобы восстановить, отправьте его боту "
                "с подписью /restore"
            ),
        )
    finally:
        os.remove(path)


async def backup_loop(bot: Bot) -> None:
    await asyncio.sleep(60)
    while True:
        try:
            await send_backup(bot, "ежедневная")
        except Exception:
            log.exception("Ошибка резервной копии")
        await asyncio.sleep(24 * 3600)


# ----------------------------------------------------------------------------
# Режим настройки
# ----------------------------------------------------------------------------
setup_router = Router()


@setup_router.message()
async def setup_reply(message: Message) -> None:
    await message.answer(
        "Бот на связи ✅\n\n"
        f"Ваш Telegram ID: {message.from_user.id}\n\n"
        "Бот пока в режиме настройки. Впишите этот ID в переменную ADMIN_ID "
        "на хостинге, добавьте CHANNEL_ID и перезапустите бота."
    )


# ----------------------------------------------------------------------------
# Обычные пользователи
# ----------------------------------------------------------------------------
user_router = Router()
user_router.message.filter(F.chat.type == "private")


@user_router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot) -> None:
    user = message.from_user
    remember_user(user)
    if has_access(user.id):
        await send_access(bot, message.chat.id)
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"Купить за {PRICE_STARS} ⭐", callback_data="buy")]]
    )
    await message.answer(DESCRIPTION, reply_markup=keyboard)


@user_router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}")


@user_router.message(Command("paysupport"))
async def cmd_paysupport(message: Message) -> None:
    await message.answer(SUPPORT_TEXT)


@user_router.callback_query(F.data == "buy")
async def on_buy(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    await callback.answer()
    remember_user(user)
    if has_access(user.id):  # уже купил: счёт не выставляем
        await send_access(bot, user.id)
        return
    await bot.send_invoice(
        chat_id=user.id,
        title="Доступ в приватный канал",
        description="Разовая оплата. Доступ навсегда.",
        payload=make_payload(user.id),
        currency="XTR",
        prices=[LabeledPrice(label="Доступ", amount=PRICE_STARS)],
    )


@user_router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    """Telegram спрашивает: «принимать платёж?» Ответить нужно за 10 секунд."""
    uid = query.from_user.id
    if (
        query.currency != "XTR"
        or query.total_amount != PRICE_STARS
        or query.invoice_payload != make_payload(uid)
    ):
        log.warning("Подозрительный pre_checkout от %s", uid)
        await query.answer(ok=False, error_message="Счёт недействителен. Нажмите /start и попробуйте снова.")
        return
    if has_access(uid):
        await query.answer(ok=False, error_message="Вы уже купили доступ. Нажмите /start, чтобы получить ссылку.")
        return
    await query.answer(ok=True)


@user_router.message(F.successful_payment)
async def on_successful_payment(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    user = message.from_user
    uid = user.id
    remember_user(user)

    mismatch = (
        payment.currency != "XTR"
        or payment.total_amount != PRICE_STARS
        or payment.invoice_payload != make_payload(uid)
    )
    result = record_payment(
        user_id=uid,
        charge_id=payment.telegram_payment_charge_id,
        provider_charge_id=payment.provider_payment_charge_id,
        amount=payment.total_amount,
        currency=payment.currency,
        payload=payment.invoice_payload,
        suspicious=mismatch,
    )
    who = f"{user.first_name} (@{user.username}, id {uid})"

    if result == "review":
        await message.answer("Платёж получен, но его нужно проверить вручную. Напишите в поддержку: /paysupport")
        await notify_admin(
            bot,
            f"⚠️ Платёж не сошёлся с ожидаемым: {who}, "
            f"{payment.total_amount} {payment.currency}, метка {payment.invoice_payload}. "
            f"Доступ НЕ выдан. Если всё в порядке: /grant {uid}",
        )
    elif result == "duplicate":
        # Человек уже купил, а второй платёж прошёл (например, два открытых счёта).
        try:
            await bot.refund_star_payment(
                user_id=uid, telegram_payment_charge_id=payment.telegram_payment_charge_id
            )
            execute(
                "UPDATE payments SET status = 'duplicate_refunded' WHERE charge_id = ?",
                (payment.telegram_payment_charge_id,),
            )
            await message.answer("Вы уже покупали доступ, поэтому повторный платёж возвращён. Ссылка ниже.")
            await notify_admin(bot, f"ℹ️ Повторный платёж от {who} автоматически возвращён.")
        except Exception as exc:
            log.exception("Не удалось вернуть дубль")
            await message.answer("Вы уже покупали доступ. Повторный платёж мы вернём, напишите в поддержку: /paysupport")
            await notify_admin(
                bot, f"⚠️ Повторный платёж от {who}. Автовозврат не удался ({exc}). "
                f"Верните вручную: /refund {uid}"
            )
        await send_access(bot, message.chat.id)
    else:  # 'new' или 'already_recorded'
        await send_access(bot, message.chat.id)
        if result == "new":
            await notify_admin(bot, f"💰 Новая покупка: {who}, {payment.total_amount} ⭐")
            try:
                await send_backup(bot, "после покупки")
            except Exception:
                log.exception("Не удалось отправить копию после покупки")


@user_router.chat_join_request(F.chat.id == CHANNEL_ID)
async def on_join_request(request: ChatJoinRequest, bot: Bot) -> None:
    """Главная проверка: одобряем только оплативших (и вас, администратора)."""
    uid = request.from_user.id
    if uid == ADMIN_ID or has_access(uid):
        await request.approve()
        log.info("Заявка одобрена: %s", uid)
        return
    await request.decline()
    log.info("Заявка отклонена (нет оплаты): %s", uid)
    try:
        await bot.send_message(
            request.user_chat_id,
            "Доступ в канал платный. Нажмите /start, чтобы купить его, "
            "и после оплаты отправьте заявку снова.",
        )
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Команды администратора
# ----------------------------------------------------------------------------
admin_router = Router()
admin_router.message.filter(F.from_user.id == ADMIN_ID, F.chat.type == "private")


def parse_user_id(command: CommandObject) -> Optional[int]:
    try:
        return int((command.args or "").strip())
    except ValueError:
        return None


@admin_router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    def count(status: str):
        row = query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM payments WHERE status = ?",
            (status,),
        )
        return row["n"], row["s"]

    paid_n, paid_sum = count("paid")
    manual_n, _ = count("manual")
    refunded_n, _ = count("refunded")
    review_n, _ = count("review")
    users_n = query_one("SELECT COUNT(*) AS n FROM users")["n"]
    await message.answer(
        f"Покупателей (оплата): {paid_n}, на {paid_sum} ⭐\n"
        f"Выдано вручную: {manual_n}\n"
        f"Возвратов: {refunded_n}\n"
        f"Ждут проверки: {review_n}\n"
        f"Всего людей писало боту: {users_n}"
    )


@admin_router.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject, bot: Bot) -> None:
    uid = parse_user_id(command)
    if uid is None:
        await message.answer("Формат: /grant 123456789")
        return
    if has_access(uid):
        await message.answer("У этого человека доступ уже есть.")
        return
    execute(
        "INSERT INTO payments(user_id, charge_id, provider_charge_id, amount, currency, payload, status, created_at) "
        "VALUES (?, ?, NULL, 0, 'XTR', 'manual', 'manual', ?)",
        (uid, f"manual-{uid}-{int(time.time())}", int(time.time())),
    )
    await message.answer(f"Доступ выдан: {uid}")
    try:
        await send_access(bot, uid)
    except Exception:
        await message.answer("Человеку сообщение отправить не удалось (он не запускал бота). Доступ в базе есть.")


@admin_router.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject, bot: Bot) -> None:
    uid = parse_user_id(command)
    if uid is None:
        await message.answer("Формат: /refund 123456789")
        return
    row = query_one(
        "SELECT id, charge_id FROM payments WHERE user_id = ? AND status = 'paid' ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    if not row:
        await message.answer("Оплаченного платежа у этого человека нет.")
        return
    try:
        await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=row["charge_id"])
    except Exception as exc:
        await message.answer(f"Telegram не вернул платёж: {exc}")
        return
    execute("UPDATE payments SET status = 'refunded' WHERE id = ?", (row["id"],))
    try:  # убираем из канала (бан и сразу разбан, чтобы мог купить снова)
        await bot.ban_chat_member(CHANNEL_ID, uid)
        await bot.unban_chat_member(CHANNEL_ID, uid, only_if_banned=True)
    except Exception:
        await message.answer("Платёж возвращён, но убрать человека из канала не удалось. Сделайте это вручную.")
        return
    await message.answer("Платёж возвращён, доступ закрыт.")


@admin_router.message(Command("newlink"))
async def cmd_newlink(message: Message, bot: Bot) -> None:
    link = await create_new_link(bot)
    await message.answer(f"Новая ссылка создана, старая отозвана:\n{link}")


@admin_router.message(Command("backup"))
async def cmd_backup(message: Message, bot: Bot) -> None:
    await send_backup(bot, "по запросу")


@admin_router.message(F.document, F.caption == "/restore")
async def cmd_restore(message: Message, bot: Bot) -> None:
    tmp = os.path.join(tempfile.gettempdir(), "restore.db")
    await bot.download(message.document, destination=tmp)
    try:
        with closing(sqlite3.connect(tmp)) as conn:
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not ok or not {"users", "payments", "settings"} <= tables:
            raise ValueError("это не наша база")
    except Exception:
        await message.answer("Файл не похож на резервную копию этого бота. Ничего не изменено.")
        return
    shutil.copyfile(tmp, DB_PATH + ".new")
    os.replace(DB_PATH + ".new", DB_PATH)
    init_db()
    await message.answer("✅ База восстановлена из копии.")


# ----------------------------------------------------------------------------
# Запуск
# ----------------------------------------------------------------------------
async def startup_report(bot: Bot) -> None:
    me = await bot.get_me()
    lines = [f"Бот @{me.username} запущен ✅", f"Цена: {PRICE_STARS} ⭐", f"База: {DB_PATH}"]
    try:
        member = await bot.get_chat_member(CHANNEL_ID, me.id)
        if member.status != "administrator":
            lines.append("⚠️ Бот не администратор канала!")
        elif not getattr(member, "can_invite_users", False):
            lines.append("⚠️ У бота нет права «Приглашать пользователей по ссылке»!")
        else:
            lines.append("Права в канале: ОК")
    except Exception as exc:
        lines.append(f"⚠️ Не удалось проверить канал (неверный CHANNEL_ID?): {exc}")
    await notify_admin(bot, "\n".join(lines))


async def main() -> None:
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    background = []
    try:
        if SETUP_MODE:
            log.warning("РЕЖИМ НАСТРОЙКИ: не заданы CHANNEL_ID и/или ADMIN_ID")
            dp.include_router(setup_router)
        else:
            init_db()
            dp.include_router(admin_router)
            dp.include_router(user_router)
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Купить доступ / получить ссылку"),
                    BotCommand(command="paysupport", description="Вопросы по оплате"),
                ]
            )
            await startup_report(bot)
            background.append(asyncio.create_task(backup_loop(bot)))
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for task in background:
            task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
