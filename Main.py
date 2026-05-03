"""
╔══════════════════════════════════════════════════════════╗
║         ADVANCED TELEGRAM SEARCH BOT                     ║
║         Full-featured internal Telegram search system    ║
╚══════════════════════════════════════════════════════════╝

Features:
  - Full-text message indexing (FTS5)
  - Search by keyword, user, date range, media type
  - Search across all groups/chats
  - Fuzzy search with ranking
  - Search history & saved searches
  - Inline search mode
  - Pagination with navigation buttons
  - Export search results
  - Admin dashboard
"""

import os
import re
import logging
import sqlite3
import asyncio
from datetime import datetime, timedelta
from typing import Optional

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    BotCommand,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    InlineQueryHandler,
    filters,
    ContextTypes,
)

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────
TOKEN = os.getenv("BOT_TOKEN", "YOUR_NEW_TOKEN_HERE")  # Use env var!
DB_PATH = "search_index.db"
PAGE_SIZE = 5   # results per page
MAX_EXPORT = 50 # max results to export

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler("bot.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# DATABASE — SQLite with FTS5 (Full Text Search)
# ─────────────────────────────────────────────────────────────

def get_conn():
    return sqlite3.connect(DB_PATH)

def init_db():
    conn = get_conn()
    c = conn.cursor()

    # Main messages table
    c.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id   INTEGER NOT NULL,
            chat_id      INTEGER NOT NULL,
            chat_title   TEXT DEFAULT '',
            chat_type    TEXT DEFAULT '',
            user_id      INTEGER,
            username     TEXT DEFAULT '',
            first_name   TEXT DEFAULT '',
            last_name    TEXT DEFAULT '',
            text         TEXT NOT NULL,
            media_type   TEXT DEFAULT 'text',
            has_photo    INTEGER DEFAULT 0,
            has_video    INTEGER DEFAULT 0,
            has_document INTEGER DEFAULT 0,
            has_audio    INTEGER DEFAULT 0,
            date         TEXT NOT NULL,
            indexed_at   TEXT DEFAULT (datetime('now'))
        )
    ''')

    # FTS5 virtual table for blazing fast full-text search
    c.execute('''
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
        USING fts5(
            text,
            username,
            first_name,
            chat_title,
            content='messages',
            content_rowid='id',
            tokenize='porter unicode61'
        )
    ''')

    # Triggers to keep FTS in sync
    c.execute('''
        CREATE TRIGGER IF NOT EXISTS messages_ai
        AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, text, username, first_name, chat_title)
            VALUES (new.id, new.text, new.username, new.first_name, new.chat_title);
        END
    ''')
    c.execute('''
        CREATE TRIGGER IF NOT EXISTS messages_ad
        AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, text, username, first_name, chat_title)
            VALUES ('delete', old.id, old.text, old.username, old.first_name, old.chat_title);
        END
    ''')

    # Search history table
    c.execute('''
        CREATE TABLE IF NOT EXISTS search_history (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            query      TEXT NOT NULL,
            results    INTEGER DEFAULT 0,
            searched_at TEXT DEFAULT (datetime('now'))
        )
    ''')

    # Saved searches
    c.execute('''
        CREATE TABLE IF NOT EXISTS saved_searches (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER NOT NULL,
            name     TEXT NOT NULL,
            query    TEXT NOT NULL,
            filters  TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        )
    ''')

    # Indexes for speed
    c.execute('CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_messages_media ON messages(media_type)')

    conn.commit()
    conn.close()
    log.info("✅ Database initialized with FTS5")

# ─────────────────────────────────────────────────────────────
# INDEXING
# ─────────────────────────────────────────────────────────────

def index_message(message) -> bool:
    """Index any message the bot can see."""
    text = message.text or message.caption or ""
    if not text.strip():
        return False

    user = message.from_user
    chat = message.chat

    media_type = "text"
    has_photo = has_video = has_document = has_audio = 0
    if message.photo:
        media_type = "photo"; has_photo = 1
    elif message.video:
        media_type = "video"; has_video = 1
    elif message.document:
        media_type = "document"; has_document = 1
    elif message.audio or message.voice:
        media_type = "audio"; has_audio = 1

    try:
        conn = get_conn()
        c = conn.cursor()
        # Avoid duplicates
        c.execute(
            "SELECT id FROM messages WHERE message_id=? AND chat_id=?",
            (message.message_id, chat.id)
        )
        if c.fetchone():
            conn.close()
            return False

        c.execute('''
            INSERT INTO messages
            (message_id, chat_id, chat_title, chat_type, user_id, username,
             first_name, last_name, text, media_type,
             has_photo, has_video, has_document, has_audio, date)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ''', (
            message.message_id,
            chat.id,
            chat.title or chat.full_name or "Private",
            chat.type,
            user.id if user else 0,
            user.username or "" if user else "",
            user.first_name or "" if user else "",
            user.last_name or "" if user else "",
            text,
            media_type,
            has_photo, has_video, has_document, has_audio,
            str(message.date)
        ))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        log.error(f"Index error: {e}")
        return False

# ─────────────────────────────────────────────────────────────
# SEARCH ENGINE
# ─────────────────────────────────────────────────────────────

def build_search_query(
    keyword: str,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    media_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = PAGE_SIZE
):
    """
    Advanced search with FTS5 ranking + optional filters.
    Returns (results, total_count)
    """
    conn = get_conn()
    c = conn.cursor()

    # Use FTS5 for keyword matching with BM25 ranking
    base_select = '''
        SELECT m.message_id, m.chat_id, m.chat_title, m.chat_type,
               m.username, m.first_name, m.last_name,
               m.text, m.media_type, m.date,
               bm25(messages_fts) AS rank
        FROM messages_fts
        JOIN messages m ON messages_fts.rowid = m.id
        WHERE messages_fts MATCH ?
    '''
    params = [keyword]

    if chat_id:
        base_select += " AND m.chat_id = ?"
        params.append(chat_id)
    if username:
        base_select += " AND m.username = ?"
        params.append(username)
    if media_type and media_type != "all":
        base_select += " AND m.media_type = ?"
        params.append(media_type)
    if date_from:
        base_select += " AND m.date >= ?"
        params.append(date_from)
    if date_to:
        base_select += " AND m.date <= ?"
        params.append(date_to)

    count_query = f"SELECT COUNT(*) FROM ({base_select})"
    c.execute(count_query, params)
    total = c.fetchone()[0]

    base_select += " ORDER BY rank LIMIT ? OFFSET ?"
    params += [limit, offset]
    c.execute(base_select, params)
    rows = c.fetchall()
    conn.close()
    return rows, total


def fallback_search(keyword: str, chat_id=None, username=None,
                    media_type=None, date_from=None, date_to=None,
                    offset=0, limit=PAGE_SIZE):
    """LIKE-based fallback when FTS query is malformed."""
    conn = get_conn()
    c = conn.cursor()
    q = '''
        SELECT message_id, chat_id, chat_title, chat_type,
               username, first_name, last_name,
               text, media_type, date, 0 as rank
        FROM messages
        WHERE text LIKE ?
    '''
    params = [f"%{keyword}%"]
    if chat_id:
        q += " AND chat_id = ?"
        params.append(chat_id)
    if username:
        q += " AND username = ?"
        params.append(username)
    if media_type and media_type != "all":
        q += " AND media_type = ?"
        params.append(media_type)
    if date_from:
        q += " AND date >= ?"
        params.append(date_from)
    if date_to:
        q += " AND date <= ?"
        params.append(date_to)

    count_q = f"SELECT COUNT(*) FROM ({q})"
    c.execute(count_q, params)
    total = c.fetchone()[0]

    q += " ORDER BY date DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    c.execute(q, params)
    rows = c.fetchall()
    conn.close()
    return rows, total


def do_search(keyword, chat_id=None, username=None, media_type=None,
              date_from=None, date_to=None, offset=0, limit=PAGE_SIZE):
    """Smart search: FTS5 with LIKE fallback."""
    try:
        results, total = build_search_query(
            keyword, chat_id, username, media_type, date_from, date_to, offset, limit
        )
        if total == 0:
            results, total = fallback_search(
                keyword, chat_id, username, media_type, date_from, date_to, offset, limit
            )
        return results, total
    except Exception as e:
        log.warning(f"FTS failed ({e}), using LIKE fallback")
        return fallback_search(
            keyword, chat_id, username, media_type, date_from, date_to, offset, limit
        )

# ─────────────────────────────────────────────────────────────
# FORMATTERS
# ─────────────────────────────────────────────────────────────

MEDIA_ICONS = {
    "text": "💬", "photo": "🖼️", "video": "🎬",
    "document": "📄", "audio": "🎵"
}

def format_result(row, index: int) -> str:
    msg_id, chat_id, chat_title, chat_type, username, first_name, last_name, text, media_type, date, *_ = row
    name = f"@{username}" if username else f"{first_name} {last_name}".strip() or "Unknown"
    icon = MEDIA_ICONS.get(media_type, "💬")
    short_text = text[:150] + ("..." if len(text) > 150 else "")
    date_str = date[:10] if date else "?"
    return (
        f"{index}. {icon} *{chat_title}*\n"
        f"   👤 {name}\n"
        f"   💬 {short_text}\n"
        f"   🕐 {date_str}\n"
    )

def build_nav_keyboard(keyword, page, total_pages, extra=""):
    buttons = []
    row = []
    if page > 0:
        row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page|{keyword}|{page-1}|{extra}"))
    row.append(InlineKeyboardButton(f"📄 {page+1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        row.append(InlineKeyboardButton("Next ➡️", callback_data=f"page|{keyword}|{page+1}|{extra}"))
    buttons.append(row)
    buttons.append([
        InlineKeyboardButton("💾 Save Search", callback_data=f"save|{keyword}"),
        InlineKeyboardButton("📤 Export", callback_data=f"export|{keyword}|{extra}")
    ])
    buttons.append([InlineKeyboardButton("🔙 New Search", callback_data="new_search")])
    return InlineKeyboardMarkup(buttons)

# ─────────────────────────────────────────────────────────────
# HISTORY
# ─────────────────────────────────────────────────────────────

def log_search(user_id, query, results_count):
    try:
        conn = get_conn()
        conn.execute(
            "INSERT INTO search_history (user_id, query, results) VALUES (?,?,?)",
            (user_id, query, results_count)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.error(f"History log error: {e}")

def get_history(user_id, limit=10):
    conn = get_conn()
    c = conn.cursor()
    c.execute('''
        SELECT query, results, searched_at
        FROM search_history WHERE user_id=?
        ORDER BY searched_at DESC LIMIT ?
    ''', (user_id, limit))
    rows = c.fetchall()
    conn.close()
    return rows

# ─────────────────────────────────────────────────────────────
# COMMAND HANDLERS
# ─────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("🔍 Quick Search", callback_data="new_search"),
         InlineKeyboardButton("📊 Stats", callback_data="stats")],
        [InlineKeyboardButton("🕐 History", callback_data="history"),
         InlineKeyboardButton("💾 Saved", callback_data="saved")],
        [InlineKeyboardButton("❓ Help", callback_data="help")],
    ]
    await update.message.reply_text(
        "🔎 *Advanced Telegram Search Bot*\n\n"
        "I index *all messages* in groups I'm added to,\n"
        "then let you search them with powerful filters.\n\n"
        "📌 *Commands:*\n"
        "`/s <keyword>` — Search messages\n"
        "`/su @user <kw>` — Search by user\n"
        "`/sc <keyword>` — Search this chat\n"
        "`/sf <kw> [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--type photo|video|doc|audio]`\n"
        "   — Full advanced filter search\n"
        "`/history` — Your recent searches\n"
        "`/saved` — Your saved searches\n"
        "`/stats` — Index statistics\n"
        "`/top` — Most active chats\n\n"
        "💡 Add me to any group to start indexing!",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 *Advanced Search Bot — Help*\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "*Basic Search*\n"
        "`/s python` — find all messages about python\n\n"
        "*User Search*\n"
        "`/su @john python` — messages by @john about python\n\n"
        "*Chat-only Search*\n"
        "`/sc meeting` — search only in THIS chat\n\n"
        "*Advanced Filtered Search*\n"
        "`/sf python --from 2024-01-01 --to 2024-12-31`\n"
        "`/sf invoice --type document`\n"
        "`/sf photo --type photo --from 2025-01-01`\n\n"
        "*Inline Search (any chat)*\n"
        "Type `@YourBotUsername <keyword>` in any chat\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "*Media Types:* `text`, `photo`, `video`, `document`, `audio`\n"
        "*Date format:* `YYYY-MM-DD`",
        parse_mode="Markdown"
    )

async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main search command: /s <keyword>"""
    if not context.args:
        await update.message.reply_text("Usage: `/s <keyword>`\nExample: `/s hello world`", parse_mode="Markdown")
        return
    keyword = " ".join(context.args)
    await _do_search_reply(update, context, keyword)

async def cmd_search_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/su @username keyword"""
    if len(context.args) < 2:
        await update.message.reply_text("Usage: `/su @username keyword`", parse_mode="Markdown")
        return
    raw = context.args[0].lstrip("@")
    keyword = " ".join(context.args[1:])
    await _do_search_reply(update, context, keyword, username=raw)

async def cmd_search_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/sc keyword — search only in this chat"""
    if not context.args:
        await update.message.reply_text("Usage: `/sc <keyword>`", parse_mode="Markdown")
        return
    keyword = " ".join(context.args)
    chat_id = update.effective_chat.id
    await _do_search_reply(update, context, keyword, chat_id=chat_id)

async def cmd_search_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/sf keyword [--from DATE] [--to DATE] [--type TYPE]"""
    if not context.args:
        await update.message.reply_text(
            "Usage: `/sf <keyword> [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--type TYPE]`",
            parse_mode="Markdown"
        )
        return
    text = " ".join(context.args)

    # Parse flags
    date_from = date_to = media_type = None
    if "--from" in text:
        m = re.search(r'--from\s+(\d{4}-\d{2}-\d{2})', text)
        if m:
            date_from = m.group(1)
            text = text.replace(m.group(0), "")
    if "--to" in text:
        m = re.search(r'--to\s+(\d{4}-\d{2}-\d{2})', text)
        if m:
            date_to = m.group(1)
            text = text.replace(m.group(0), "")
    if "--type" in text:
        m = re.search(r'--type\s+(\w+)', text)
        if m:
            media_type = m.group(1)
            text = text.replace(m.group(0), "")

    keyword = text.strip()
    if not keyword:
        await update.message.reply_text("Please provide a keyword.")
        return

    await _do_search_reply(
        update, context, keyword,
        media_type=media_type,
        date_from=date_from, date_to=date_to
    )

async def _do_search_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    keyword: str,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    media_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    page: int = 0
):
    results, total = do_search(
        keyword, chat_id=chat_id, username=username,
        media_type=media_type, date_from=date_from, date_to=date_to,
        offset=page * PAGE_SIZE
    )

    user_id = update.effective_user.id
    log_search(user_id, keyword, total)

    if not results:
        await update.message.reply_text(
            f"🔍 No results found for `{keyword}`\n\n"
            "Tips:\n• Try fewer or different keywords\n"
            "• Make sure I'm in the group where the message was sent",
            parse_mode="Markdown"
        )
        return

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    header = f"🔍 *Results for:* `{keyword}`\n📊 Found *{total}* message(s) — Page {page+1}/{total_pages}\n\n"
    body = ""
    for i, row in enumerate(results, start=page * PAGE_SIZE + 1):
        body += format_result(row, i) + "\n"

    extra = f"{chat_id or ''}|{username or ''}|{media_type or ''}|{date_from or ''}|{date_to or ''}"
    kb = build_nav_keyboard(keyword, page, total_pages, extra)

    await update.message.reply_text(header + body, parse_mode="Markdown", reply_markup=kb)

async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM messages")
    total_msgs = c.fetchone()[0]
    c.execute("SELECT COUNT(DISTINCT chat_id) FROM messages")
    total_chats = c.fetchone()[0]
    c.execute("SELECT COUNT(DISTINCT user_id) FROM messages")
    total_users = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM messages WHERE media_type != 'text'")
    total_media = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM search_history")
    total_searches = c.fetchone()[0]
    c.execute("SELECT date FROM messages ORDER BY date ASC LIMIT 1")
    first = c.fetchone()
    conn.close()

    since = first[0][:10] if first else "N/A"
    await update.message.reply_text(
        f"📊 *Index Statistics*\n\n"
        f"💬 Messages indexed: `{total_msgs:,}`\n"
        f"📁 Chats tracked: `{total_chats}`\n"
        f"👥 Unique users: `{total_users}`\n"
        f"🖼️ Media messages: `{total_media:,}`\n"
        f"🔍 Total searches: `{total_searches:,}`\n"
        f"📅 Indexing since: `{since}`",
        parse_mode="Markdown"
    )

async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_conn()
    c = conn.cursor()
    c.execute('''
        SELECT chat_title, COUNT(*) as cnt
        FROM messages
        GROUP BY chat_id
        ORDER BY cnt DESC LIMIT 10
    ''')
    rows = c.fetchall()
    conn.close()
    msg = "🏆 *Most Active Indexed Chats*\n\n"
    for i, (title, cnt) in enumerate(rows, 1):
        msg += f"{i}. *{title}* — `{cnt}` messages\n"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    rows = get_history(user_id)
    if not rows:
        await update.message.reply_text("You have no search history yet.")
        return
    msg = "🕐 *Your Recent Searches*\n\n"
    for query, results, searched_at in rows:
        msg += f"• `{query}` — {results} results — {searched_at[:10]}\n"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def cmd_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT name, query, created_at FROM saved_searches WHERE user_id=?", (user_id,))
    rows = c.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("You have no saved searches yet.")
        return
    keyboard = []
    for name, query, _ in rows:
        keyboard.append([InlineKeyboardButton(f"🔍 {name}", callback_data=f"runsaved|{query}")])
    await update.message.reply_text(
        "💾 *Saved Searches*\nTap to run:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

# ─────────────────────────────────────────────────────────────
# MESSAGE INDEXER
# ─────────────────────────────────────────────────────────────

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Index every message the bot receives in groups."""
    if update.message:
        indexed = index_message(update.message)
        if indexed:
            log.debug(f"Indexed: [{update.effective_chat.title}] {update.message.text[:40]}")

# ─────────────────────────────────────────────────────────────
# INLINE SEARCH
# ─────────────────────────────────────────────────────────────

import uuid as _uuid

async def handle_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query.query.strip()
    if not query or len(query) < 2:
        return
    results, total = do_search(query, limit=8)
    items = []
    for row in results:
        msg_id, chat_id, chat_title, _, username, first_name, _, text, media_type, date, *_ = row
        icon = MEDIA_ICONS.get(media_type, "💬")
        name = f"@{username}" if username else first_name or "Unknown"
        short = text[:200]
        items.append(InlineQueryResultArticle(
            id=str(_uuid.uuid4()),
            title=f"{icon} {chat_title} — {name}",
            description=short[:100],
            input_message_content=InputTextMessageContent(
                f"{icon} *{chat_title}* | 👤 {name}\n\n{short}\n\n🕐 {date[:10]}",
                parse_mode="Markdown"
            )
        ))
    await update.inline_query.answer(items, cache_time=10)

# ─────────────────────────────────────────────────────────────
# CALLBACK HANDLERS
# ─────────────────────────────────────────────────────────────

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "noop":
        return

    elif data == "new_search":
        await q.edit_message_text(
            "🔍 Send a search command:\n\n"
            "`/s <keyword>` — search all\n"
            "`/sc <keyword>` — search this chat\n"
            "`/su @user <keyword>` — search by user\n"
            "`/sf <keyword> --type photo --from 2025-01-01` — advanced",
            parse_mode="Markdown"
        )

    elif data == "stats":
        conn = get_conn()
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM messages")
        total = c.fetchone()[0]
        c.execute("SELECT COUNT(DISTINCT chat_id) FROM messages")
        chats = c.fetchone()[0]
        conn.close()
        await q.edit_message_text(
            f"📊 *Stats*\n\n💬 `{total:,}` messages indexed across `{chats}` chats.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_home")]])
        )

    elif data == "history":
        user_id = q.from_user.id
        rows = get_history(user_id, 8)
        if not rows:
            await q.edit_message_text("No search history yet. Run `/s <keyword>` to start!", parse_mode="Markdown")
            return
        msg = "🕐 *Recent Searches*\n\n"
        for query_text, results, searched_at in rows:
            msg += f"• `{query_text}` → {results} results\n"
        await q.edit_message_text(msg, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_home")]]))

    elif data == "help":
        await q.edit_message_text(
            "📖 *How to use*\n\n"
            "1. Add me to any group\n"
            "2. I silently index all messages\n"
            "3. Search with `/s`, `/sc`, `/su`, `/sf`\n"
            "4. Use inline mode: `@botname <query>` in any chat\n\n"
            "See `/help` for full command list.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_home")]]))

    elif data.startswith("page|"):
        _, keyword, page_str, extra = data.split("|", 3)
        page = int(page_str)
        parts = extra.split("|")
        chat_id   = int(parts[0]) if parts[0] else None
        username  = parts[1] or None
        media_type = parts[2] or None
        date_from  = parts[3] or None
        date_to    = parts[4] if len(parts) > 4 else None

        results, total = do_search(
            keyword, chat_id=chat_id, username=username,
            media_type=media_type, date_from=date_from, date_to=date_to,
            offset=page * PAGE_SIZE
        )
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        header = f"🔍 *Results for:* `{keyword}`\n📊 Found *{total}* — Page {page+1}/{total_pages}\n\n"
        body = ""
        for i, row in enumerate(results, start=page * PAGE_SIZE + 1):
            body += format_result(row, i) + "\n"
        kb = build_nav_keyboard(keyword, page, total_pages, extra)
        await q.edit_message_text(header + body, parse_mode="Markdown", reply_markup=kb)

    elif data.startswith("save|"):
        keyword = data.split("|", 1)[1]
        user_id = q.from_user.id
        conn = get_conn()
        conn.execute(
            "INSERT INTO saved_searches (user_id, name, query) VALUES (?,?,?)",
            (user_id, keyword, keyword)
        )
        conn.commit()
        conn.close()
        await q.answer(f"✅ Search '{keyword}' saved!", show_alert=True)

    elif data.startswith("export|"):
        _, keyword, extra = data.split("|", 2)
        parts = extra.split("|")
        chat_id    = int(parts[0]) if parts[0] else None
        username   = parts[1] or None
        media_type = parts[2] or None
        date_from  = parts[3] or None
        date_to    = parts[4] if len(parts) > 4 else None

        results, total = do_search(
            keyword, chat_id=chat_id, username=username,
            media_type=media_type, date_from=date_from, date_to=date_to,
            limit=MAX_EXPORT
        )
        if not results:
            await q.answer("No results to export.", show_alert=True)
            return
        lines = [f"Search Export: {keyword}\nTotal: {total}\n{'='*50}"]
        for i, row in enumerate(results, 1):
            msg_id, cid, chat_title, _, username_, first_name, last_name, text, media_type_, date, *_ = row
            name = f"@{username_}" if username_ else first_name or "Unknown"
            lines.append(f"\n[{i}] {chat_title} | {name} | {date[:10]}\n{text}\n{'-'*40}")
        export_text = "\n".join(lines)
        # Send as a text file
        import io
        file_bytes = io.BytesIO(export_text.encode("utf-8"))
        file_bytes.name = f"search_{keyword[:20]}.txt"
        await context.bot.send_document(
            chat_id=q.from_user.id,
            document=file_bytes,
            filename=file_bytes.name,
            caption=f"📤 Export: `{keyword}` — {min(total, MAX_EXPORT)} results",
            parse_mode="Markdown"
        )

    elif data.startswith("runsaved|"):
        keyword = data.split("|", 1)[1]
        results, total = do_search(keyword)
        if not results:
            await q.edit_message_text(f"No results found for `{keyword}`.", parse_mode="Markdown")
            return
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        header = f"🔍 *Saved Search:* `{keyword}`\n📊 *{total}* result(s)\n\n"
        body = "".join(format_result(r, i+1) + "\n" for i, r in enumerate(results))
        kb = build_nav_keyboard(keyword, 0, total_pages)
        await q.edit_message_text(header + body, parse_mode="Markdown", reply_markup=kb)

    elif data == "back_home":
        keyboard = [
            [InlineKeyboardButton("🔍 Quick Search", callback_data="new_search"),
             InlineKeyboardButton("📊 Stats", callback_data="stats")],
            [InlineKeyboardButton("🕐 History", callback_data="history"),
             InlineKeyboardButton("💾 Saved", callback_data="saved")],
            [InlineKeyboardButton("❓ Help", callback_data="help")],
        ]
        await q.edit_message_text(
            "🔎 *Advanced Telegram Search Bot*\n\nChoose an option:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────

def main():
    init_db()

    app = ApplicationBuilder().token(TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("help",    cmd_help))
    app.add_handler(CommandHandler("s",       cmd_search))
    app.add_handler(CommandHandler("search",  cmd_search))
    app.add_handler(CommandHandler("su",      cmd_search_user))
    app.add_handler(CommandHandler("sc",      cmd_search_chat))
    app.add_handler(CommandHandler("sf",      cmd_search_filter))
    app.add_handler(CommandHandler("stats",   cmd_stats))
    app.add_handler(CommandHandler("top",     cmd_top))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("saved",   cmd_saved))

    # Indexer (all group messages)
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.PHOTO | filters.VIDEO |
         filters.Document.ALL | filters.AUDIO | filters.VOICE)
        & ~filters.COMMAND,
        handle_message
    ))

    # Inline search
    app.add_handler(InlineQueryHandler(handle_inline))

    # Button callbacks
    app.add_handler(CallbackQueryHandler(handle_callback))

    log.info("🚀 Advanced Search Bot is running!")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
