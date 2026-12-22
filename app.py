import os
import re
import sys
import asyncio
import logging
import sqlite3
from urllib.parse import urlparse

from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
INTERVAL_SECONDS = max(15, int(os.getenv("INTERVAL_SECONDS", "60")))
DB_PATH = os.getenv("DB_PATH", "data/linksender.db")
PORT = int(os.getenv("PORT", "10000"))

if not BOT_TOKEN:
    print("ERROR: BOT_TOKEN environment variable is missing!")
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("GroupLinkSenderBot")

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS groups_table (
                chat_id INTEGER PRIMARY KEY,
                title TEXT,
                enabled INTEGER DEFAULT 1
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS links_table (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                caption TEXT DEFAULT '',
                cursor_index INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()


def is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def upsert_group(chat_id: int, title: str, enabled: int = 1):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO groups_table (chat_id, title, enabled)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = excluded.title,
                enabled = excluded.enabled
            """,
            (chat_id, title, enabled),
        )
        conn.commit()


def set_group_enabled(chat_id: int, enabled: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "UPDATE groups_table SET enabled = ? WHERE chat_id = ?",
            (enabled, chat_id),
        )
        conn.commit()
        return cur.rowcount > 0


def list_groups():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT chat_id, title, enabled FROM groups_table ORDER BY chat_id"
        ).fetchall()


def add_link(url: str, caption: str = "") -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO links_table (url, caption) VALUES (?, ?)",
            (url, caption),
        )
        conn.commit()
        return cur.lastrowid


def delete_link(link_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("DELETE FROM links_table WHERE id = ?", (link_id,))
        conn.commit()
        return cur.rowcount > 0


def list_links():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, url, caption FROM links_table ORDER BY id"
        ).fetchall()


def get_next_link():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, url, caption FROM links_table ORDER BY id"
        ).fetchall()
        if not rows:
            return None
        row = conn.execute(
            "SELECT cursor_index FROM links_table ORDER BY id LIMIT 1"
        ).fetchone()
        idx = (row[0] if row and row[0] is not None else 0) % len(rows)
        chosen = rows[idx]
        next_idx = (idx + 1) % len(rows)
        conn.execute("UPDATE links_table SET cursor_index = ?", (next_idx,))
        conn.commit()
        return chosen


@dp.my_chat_member()
async def on_my_chat_member(event: types.ChatMemberUpdated):
    chat = event.chat
    if chat.type not in ("group", "supergroup"):
        return
    status = event.new_chat_member.status
    title = chat.title or str(chat.id)
    if status in ("member", "administrator"):
        upsert_group(chat.id, title, enabled=1)
        logger.info(f"Bot added to group: {title} ({chat.id})")
    elif status in ("left", "kicked"):
        set_group_enabled(chat.id, 0)
        logger.info(f"Bot removed from group: {title} ({chat.id})")


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if message.chat.type != "private":
        return
    if not is_admin(message.from_user.id):
        await message.answer("👋 এই বটটি শুধু অ্যাডমিনের গ্রুপ লিংক অটো-সেন্ড করার জন্য।")
        return

    text = (
        "👋 <b>Group Link Sender Bot</b>\n\n"
        f"বটটি যেসব গ্রুপে যুক্ত থাকবে, সেখানে প্রতি <b>{INTERVAL_SECONDS} সেকেন্ড</b> পরপর "
        "একটি করে লিংক পাঠাবে।\n\n"
        "<b>Admin Commands:</b>\n"
        "• <code>/addlink https://example.com | টাইটেল</code> — লিংক যোগ করতে\n"
        "• <code>/links</code> — সব লিংক দেখতে\n"
        "• <code>/dellink &lt;id&gt;</code> — লিংক মুছতে\n"
        "• <code>/groups</code> — যুক্ত গ্রুপগুলো দেখতে\n"
        "• <code>/pausegroup &lt;chat_id&gt;</code> — গ্রুপে পাঠানো সাময়িক বন্ধ করতে\n"
        "• <code>/resumegroup &lt;chat_id&gt;</code> — গ্রুপে পাঠানো আবার চালু করতে\n"
        "• <code>/sendnow</code> — এখনই পরবর্তী লিংক পাঠিয়ে টেস্ট করতে"
    )
    await message.answer(text)


@dp.message(Command("addlink"))
async def cmd_addlink(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return

    raw = (message.text or "").replace("/addlink", "", 1).strip()
    if not raw:
        await message.reply("ব্যবহার: <code>/addlink https://example.com | ক্যাপশন</code>")
        return

    if "|" in raw:
        url_part, caption = [p.strip() for p in raw.split("|", 1)]
    else:
        url_part, caption = raw.strip(), ""

    match = URL_REGEX.search(url_part)
    url = match.group(0).rstrip(".,);]") if match else ""
    if not is_valid_http_url(url):
        await message.reply("❌ বৈধ http/https লিংক দাও।")
        return

    link_id = add_link(url, caption)
    await message.reply(f"✅ লিংক সেভ হয়েছে (ID: <code>#{link_id}</code>)")


@dp.message(Command("links"))
async def cmd_links(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    rows = list_links()
    if not rows:
        await message.reply("📭 এখনো কোনো লিংক যোগ করা হয়নি।")
        return
    lines = ["🔗 <b>Saved Links</b>"]
    for link_id, url, caption in rows:
        cap = f" — {caption}" if caption else ""
        lines.append(f"• <code>#{link_id}</code>: {url}{cap}")
    await message.reply("\n".join(lines), disable_web_page_preview=True)


@dp.message(Command("dellink"))
async def cmd_dellink(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.reply("ব্যবহার: <code>/dellink 1</code>")
        return
    if delete_link(int(parts[1])):
        await message.reply(f"🗑️ লিংক <code>#{parts[1]}</code> ডিলিট হয়েছে।")
    else:
        await message.reply("❌ ওই ID-এর লিংক পাওয়া যায়নি।")


@dp.message(Command("groups"))
async def cmd_groups(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    rows = list_groups()
    if not rows:
        await message.reply("👥 এখনো কোনো গ্রুপে বট যুক্ত হয়নি।")
        return
    lines = ["👥 <b>Tracked Groups</b>"]
    for chat_id, title, enabled in rows:
        state = "Active ✅" if enabled else "Paused ⏸️"
        lines.append(f"• <b>{title}</b> (<code>{chat_id}</code>) — {state}")
    await message.reply("\n".join(lines))


@dp.message(Command("pausegroup"))
async def cmd_pausegroup(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.reply("ব্যবহার: <code>/pausegroup -1001234567890</code>")
        return
    try:
        chat_id = int(parts[1])
    except ValueError:
        await message.reply("❌ সঠিক chat_id দাও।")
        return
    if set_group_enabled(chat_id, 0):
        await message.reply(f"⏸️ গ্রুপ <code>{chat_id}</code> পজ করা হয়েছে।")
    else:
        await message.reply("❌ গ্রুপটি লিস্টে পাওয়া যায়নি।")


@dp.message(Command("resumegroup"))
async def cmd_resumegroup(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.reply("ব্যবহার: <code>/resumegroup -1001234567890</code>")
        return
    try:
        chat_id = int(parts[1])
    except ValueError:
        await message.reply("❌ সঠিক chat_id দাও।")
        return
    if set_group_enabled(chat_id, 1):
        await message.reply(f"▶️ গ্রুপ <code>{chat_id}</code> আবার চালু হয়েছে।")
    else:
        await message.reply("❌ গ্রুপটি লিস্টে পাওয়া যায়নি।")


async def broadcast_next_link_once():
    groups = [g for g in list_groups() if g[2] == 1]
    if not groups:
        return
    chosen = get_next_link()
    if not chosen:
        return

    link_id, url, caption = chosen
    text = f"🔗 {caption}\n{url}" if caption else f"🔗 {url}"

    for chat_id, title, _ in groups:
        try:
            await bot.send_message(chat_id=chat_id, text=text, disable_web_page_preview=False)
            await asyncio.sleep(0.3)
        except TelegramForbiddenError:
            logger.warning(f"Bot kicked/blocked in {title} ({chat_id}), disabling.")
            set_group_enabled(chat_id, 0)
        except TelegramBadRequest as exc:
            logger.warning(f"Failed sending to {chat_id}: {exc}")
        except Exception as exc:
            logger.error(f"Unexpected error sending to {chat_id}: {exc}")


@dp.message(Command("sendnow"))
async def cmd_sendnow(message: types.Message):
    if message.chat.type != "private" or not is_admin(message.from_user.id):
        return
    await broadcast_next_link_once()
    await message.reply("✅ টেস্ট ব্রডকাস্ট সম্পন্ন হয়েছে (লিংক ও অ্যাক্টিভ গ্রুপ থাকলে)।")


async def scheduler_loop():
    logger.info(f"Link scheduler started (interval={INTERVAL_SECONDS}s)")
    while True:
        await asyncio.sleep(INTERVAL_SECONDS)
        try:
            await broadcast_next_link_once()
        except Exception as exc:
            logger.error(f"Scheduler error: {exc}")


# -------------------- Render Health Check Server --------------------
async def health_handler(request):
    return web.Response(text="Group Link Sender Bot is running!", status=200)


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Health server running on port {PORT}")


async def main():
    init_db()
    await start_web_server()
    asyncio.create_task(scheduler_loop())
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Starting Group Link Sender Bot polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
