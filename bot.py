import asyncio
import logging
import os
import sqlite3
import time

from telegram import Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN environment variable is required.")

# DB_PATH defaults to /data/bot.db (Railway volume mount) if available,
# otherwise ./bot.db (local development).
DB_PATH = os.environ.get("DB_PATH")
if not DB_PATH:
    DB_PATH = "/data/bot.db" if os.path.isdir("/data") else "bot.db"
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

FOLLOWUP_DELAY = 3 * 60          # 3 minutes
REMINDER_DELAY = 3 * 60 * 60     # 3 hours
SCHEDULER_INTERVAL = 15          # seconds
SEND_GAP = 0.05                  # small pause between sends (rate-limit friendly)

# ---------------------------------------------------------------------------
# Message texts
# ---------------------------------------------------------------------------
WELCOME_TEXT = (
    "Welcome to Solana Trojan Updates! 🚀\n\n"
    "We share timely, factual updates from the Solana ecosystem — "
    "network developments, project news, and general blockchain education. "
    "Our goal is to keep you informed with clear, neutral information.\n\n"
    "Explore the updates we've shared and stay tuned for regular coverage.\n\n"
    "Thanks for joining us!"
)

FOLLOWUP_TEXT = (
    "Hey, you are online! Nice having you here. Hope you have checked our "
    "updates today? If not, do well to check them out and stay informed. "
    "We appreciate having you with us!"
)

REMINDER_TEXT = (
    "Hey again 👋 Just a quick reminder — we've shared some fresh Solana "
    "ecosystem updates recently. If you haven't had a chance, take a look "
    "when you're free. Stay informed at your own pace."
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("solana_bot")

# ---------------------------------------------------------------------------
# Database (SQLite, WAL mode for safe concurrent reads/writes)
# ---------------------------------------------------------------------------
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = _connect()
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id       INTEGER PRIMARY KEY,
            username      TEXT,
            first_name    TEXT,
            created_at    INTEGER NOT NULL,
            followup_due  INTEGER NOT NULL,
            reminder_due  INTEGER NOT NULL,
            followup_sent INTEGER NOT NULL DEFAULT 0,
            reminder_sent INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_followup ON users(followup_sent, followup_due)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reminder ON users(reminder_sent, reminder_due)"
    )
    conn.commit()
    conn.close()


def get_user(user_id: int):
    conn = _connect()
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return row


def create_user(user_id: int, username, first_name, now: int) -> None:
    conn = _connect()
    conn.execute(
        "INSERT INTO users (user_id, username, first_name, created_at, "
        "followup_due, reminder_due) VALUES (?, ?, ?, ?, ?, ?)",
        (
            user_id,
            username,
            first_name,
            now,
            now + FOLLOWUP_DELAY,
            now + REMINDER_DELAY,
        ),
    )
    conn.commit()
    conn.close()


def reset_schedule(user_id: int, now: int) -> None:
    conn = _connect()
    conn.execute(
        "UPDATE users SET created_at=?, followup_due=?, reminder_due=?, "
        "followup_sent=0, reminder_sent=0 WHERE user_id=?",
        (now, now + FOLLOWUP_DELAY, now + REMINDER_DELAY, user_id),
    )
    conn.commit()
    conn.close()


def mark_followup_sent(user_id: int) -> None:
    conn = _connect()
    conn.execute("UPDATE users SET followup_sent=1 WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def mark_reminder_sent(user_id: int) -> None:
    conn = _connect()
    conn.execute("UPDATE users SET reminder_sent=1 WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def get_due_followups(now: int):
    conn = _connect()
    rows = conn.execute(
        "SELECT user_id FROM users WHERE followup_sent=0 AND followup_due<=?",
        (now,),
    ).fetchall()
    conn.close()
    return [r["user_id"] for r in rows]


def get_due_reminders(now: int):
    conn = _connect()
    rows = conn.execute(
        "SELECT user_id FROM users WHERE reminder_sent=0 AND reminder_due<=?",
        (now,),
    ).fetchall()
    conn.close()
    return [r["user_id"] for r in rows]


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    user = update.effective_user
    now = int(time.time())

    row = get_user(user.id)
    if row is None:
        create_user(user.id, user.username, user.first_name, now)
    else:
        # Only reset the schedule if the previous session fully completed.
        # Otherwise keep the pending schedule so we never duplicate messages.
        if row["followup_sent"] and row["reminder_sent"]:
            reset_schedule(user.id, now)

    try:
        await update.message.reply_text(WELCOME_TEXT)
    except TelegramError as exc:
        logger.warning("Failed to send welcome to %s: %s", user.id, exc)


async def send_scheduled(bot, user_id: int, text: str, mark_fn) -> None:
    try:
        await bot.send_message(chat_id=user_id, text=text)
        mark_fn(user_id)
    except Forbidden:
        # User blocked the bot — stop retrying.
        logger.info("User %s blocked the bot; giving up on this message.", user_id)
        mark_fn(user_id)
    except TelegramError as exc:
        # Transient API error — leave unmarked; will retry next cycle.
        logger.warning("Telegram error sending to %s: %s", user_id, exc)
    except Exception as exc:  # never let one user crash the loop
        logger.warning("Unexpected error sending to %s: %s", user_id, exc)


async def scheduler(bot) -> None:
    logger.info("Scheduler started.")
    while True:
        try:
            now = int(time.time())
            for uid in get_due_followups(now):
                await send_scheduled(bot, uid, FOLLOWUP_TEXT, mark_followup_sent)
                await asyncio.sleep(SEND_GAP)
            for uid in get_due_reminders(now):
                await send_scheduled(bot, uid, REMINDER_TEXT, mark_reminder_sent)
                await asyncio.sleep(SEND_GAP)
        except Exception as exc:
            logger.exception("Scheduler loop error: %s", exc)
        await asyncio.sleep(SCHEDULER_INTERVAL)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
async def post_init(application: Application) -> None:
    asyncio.create_task(scheduler(application.bot))


def main() -> None:
    init_db()
    logger.info("Using database at %s", DB_PATH)

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )
    application.add_handler(CommandHandler("start", start))

    logger.info("Bot is starting...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
