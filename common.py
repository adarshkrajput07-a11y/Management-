"""Shared layer: clients, SQLite store, style (bold font / quoted panels / coloured buttons), helpers."""
import asyncio
import html
import inspect
import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, MessageEntityType, ParseMode
from pyrogram.errors import BadRequest, RPCError
from pyrogram.handlers import MessageHandler
from pyrogram.types import (ChatPermissions, ChatPrivileges, InlineKeyboardButton,
                            InlineKeyboardMarkup, Message)
try:  # only exists in newer pyrofork builds; older ones use reply_to_message_id instead
    from pyrogram.types import ReplyParameters
except ImportError:
    ReplyParameters = None
from pytgcalls import PyTgCalls

# ───────────────────────── clients ─────────────────────────

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
SESSION_STRING = os.getenv("SESSION_STRING", "").strip()  # optional: music only

# Optional: YouTube cookies (Netscape format) in a COOKIES variable
COOKIES_FILE = None
if os.getenv("COOKIES"):
    COOKIES_FILE = "/tmp/cookies.txt"
    with open(COOKIES_FILE, "w") as f:
        f.write(os.environ["COOKIES"])

bot = Client("bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             in_memory=True, parse_mode=ParseMode.HTML)
assistant = call = None  # music is off until SESSION_STRING is set
if SESSION_STRING:
    assistant = Client("assistant", api_id=API_ID, api_hash=API_HASH,
                       session_string=SESSION_STRING, parse_mode=ParseMode.HTML)
    call = PyTgCalls(assistant)

# ───────────────────────── database ─────────────────────────

MONGO_URI = os.getenv("MONGO_URI", "").strip()  # set this to keep data in MongoDB
DB_PATH = os.getenv("DB_PATH", "matrix.db")
_dblock = threading.RLock()
_cache = {}  # (chat_id, ns) -> {key: JSON string}; every read comes from here


def _sqlite_open():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS kv("
                "chat_id INTEGER, ns TEXT, key TEXT, value TEXT, PRIMARY KEY(chat_id, ns, key))")
    con.commit()
    return con


def _doc(chat, ns, key, value):
    return {"_id": f"{chat}|{ns}|{key}", "chat": chat, "ns": ns, "key": key, "value": value}


if MONGO_URI:
    from pymongo import MongoClient
    from pymongo.errors import ConnectionFailure

    _col = MongoClient(MONGO_URI)[os.getenv("MONGO_DB", "zyro")]["kv"]
    if _col.find_one() is None and os.path.exists(DB_PATH):  # first run: copy old SQLite data
        old = _sqlite_open()
        docs = [_doc(*row) for row in old.execute("SELECT chat_id, ns, key, value FROM kv")]
        old.close()
        if docs:
            _col.insert_many(docs)
            logging.warning("Copied %d rows from %s to MongoDB", len(docs), DB_PATH)
    skipped = 0
    for d in _col.find():
        if not {"chat", "ns", "key", "value"} <= d.keys():  # record in another format
            skipped += 1
            continue
        _cache.setdefault((d["chat"], d["ns"]), {})[d["key"]] = d["value"]
    if skipped:
        logging.warning("Skipped %d incomplete MongoDB records", skipped)
    _writer = ThreadPoolExecutor(max_workers=1)  # one thread keeps writes in order

    def _run(method, *args):
        while True:
            try:
                return getattr(_col, method)(*args)
            except ConnectionFailure:
                logging.warning("MongoDB unreachable, retrying")
                time.sleep(5)
            except Exception:
                return logging.exception("MongoDB write failed")

    def _save(chat, ns, key, value):
        d = _doc(chat, ns, key, value)
        _writer.submit(_run, "replace_one", {"_id": d["_id"]}, d, True)

    def _remove(chat, ns, key):
        _writer.submit(_run, "delete_one", {"_id": f"{chat}|{ns}|{key}"})
else:
    _dbc = _sqlite_open()
    for c, n, k, v in _dbc.execute("SELECT chat_id, ns, key, value FROM kv"):
        _cache.setdefault((c, n), {})[k] = v

    def _save(chat, ns, key, value):
        _dbc.execute("INSERT OR REPLACE INTO kv VALUES(?,?,?,?)", (chat, ns, key, value))
        _dbc.commit()

    def _remove(chat, ns, key):
        _dbc.execute("DELETE FROM kv WHERE chat_id=? AND ns=? AND key=?", (chat, ns, key))
        _dbc.commit()


def _db_get(chat, ns, key, default=None):
    with _dblock:
        v = _cache.get((chat, ns), {}).get(str(key))
    return default if v is None else json.loads(v)


def _db_put(chat, ns, key, value):
    key, value = str(key), json.dumps(value)
    with _dblock:
        _cache.setdefault((chat, ns), {})[key] = value
        _save(chat, ns, key, value)


def _db_delete(chat, ns, key):
    key = str(key)
    with _dblock:
        if _cache.get((chat, ns), {}).pop(key, None) is None:
            return False
        _remove(chat, ns, key)
        return True


def _db_items(chat, ns):
    with _dblock:
        return {k: json.loads(v) for k, v in _cache.get((chat, ns), {}).items()}


def _db_clear(chat, ns):
    with _dblock:
        keys = list(_cache.get((chat, ns), {}))
        for k in keys:
            _db_delete(chat, ns, k)
    return len(keys)


db = SimpleNamespace(get=_db_get, put=_db_put, delete=_db_delete, items=_db_items, clear=_db_clear)

# ───────────────────────── command pictures (/addfile) ─────────────────────────
_reply_text = Message.reply_text


async def _reply_with_pic(self, text, *args, **kw):
    """The first reply to a command carries the picture saved with /addfile <command>."""
    command = getattr(self, "command", None)
    item = db.get(0, "cmdpic", command[0].lower().split("@")[0]) if command else None
    if not item or args or str(text).startswith("❌") or getattr(self, "_pic_sent", False):
        return await _reply_text(self, text, *args, **kw)
    self._pic_sent = True
    send = getattr(self, "reply_" + item["type"])
    keep = {k: v for k, v in kw.items() if k in ("reply_markup", "quote", "parse_mode")}
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(text)))
    try:
        if len(plain.encode("utf-16-le")) // 2 <= 1024:  # Telegram's caption limit
            return await send(item["file_id"], caption=text, **keep)
        await send(item["file_id"])
    except Exception:
        logging.exception("command picture failed")
    return await _reply_text(self, text, **kw)


Message.reply_text = Message.reply = _reply_with_pic


# ───────────────────────── style ─────────────────────────


BOT_NAME = os.getenv("BOT_NAME", "Zyro")
SUPPORT_URL = os.getenv("SUPPORT_URL", "")
OWNER_URL = os.getenv("OWNER_URL", "")


def esc(s):
    return html.escape("" if s is None else str(s), quote=False)


# ───────────────────────── bold font ─────────────────────────
_MAP = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _MAP[_c] = chr(0x1D5D4 + _i)          # 𝗔 𝗕 𝗖 ...
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _MAP[_c] = chr(0x1D5EE + _i)          # 𝗮 𝗯 𝗰 ...
for _i, _c in enumerate("0123456789"):
    _MAP[_c] = chr(0x1D7EC + _i)          # 𝟬 𝟭 𝟮 ...
_TR = str.maketrans(_MAP)

# things fx() must leave alone: HTML tags, entities, {placeholders}, links, /commands, @users, #notes
_KEEP = re.compile(r"(<[^>]*>|&#?\w+;|\{\w*\}|https?://\S+|(?<![\w/])[/@#]\w+)")


def bold(s):
    """Plain string -> Unicode bold (for button labels)."""
    return str(s).translate(_TR)


def fx(s):
    """Static HTML template -> same template with letters in Unicode bold."""
    out, depth = [], 0
    for part in _KEEP.split(s):
        if not part:
            continue
        if _KEEP.fullmatch(part):
            low = part.lower()
            if low.startswith(("<code", "<pre")):
                depth += 1
            elif low.startswith(("</code", "</pre")):
                depth = max(0, depth - 1)
            out.append(part)
        else:
            out.append(part if depth else part.translate(_TR))
    return "".join(out)


# ───────────────────────── quoted panels ─────────────────────────
def M(title, body="", icon="✨", *, foot=False, expand=False, **kw):
    """Bold title, thin divider, quoted body and optional brand footer."""
    out = f"{icon} <b>{fx(title)}</b>\n<code>━━━━━━━━━━━━━━</code>" if title else ""
    if body:
        tag = "blockquote expandable" if expand else "blockquote"
        out += ("\n" if out else "") + f"<{tag}>{body}</blockquote>"
    if foot:
        out += f"\n⚡ <i>Powered by</i> <b>{esc(BOT_NAME)}</b>"
    for k, v in kw.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def ok(body, title="Done", **kw):
    return M(title, body, "✅", **kw)


def bad(body, title="Oops", **kw):
    return M(title, body, "❌", **kw)


def note(body, title="Info", **kw):
    return M(title, body, "💫", **kw)


def usage(text):
    return M("Usage", "{u}", "📌", u=f"<code>{esc(text)}</code>")


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{esc(name or "user")}</a>'


# ───────────────────────── buttons ─────────────────────────
_STYLE_OK = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters


def B(label, data=None, *, url=None, style=None, raw=False):
    """Inline button with bold label.  style: primary (blue) / success (green) / danger (red).

    `style` needs a pyrofork build that supports Bot API 9.4+; older builds show a normal button.
    """
    text = label if raw else bold(label)
    kw = {"url": url} if url else {"callback_data": data}
    if style and _STYLE_OK:
        kw["style"] = style
    return InlineKeyboardButton(text, **kw)


def KB(rows):
    return InlineKeyboardMarkup(rows)


def grid(buttons, per_row=2):
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]

# ───────────────────────── helpers ─────────────────────────



OWNERS = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_ID", ""))} - {0}
ADMIN_STATUS = (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)


# ───────────────────────── version-proof helpers ─────────────────────────
def _params(fn):
    return inspect.signature(fn).parameters


_SEND = _params(Client.send_message)
if "disable_web_page_preview" in _SEND:
    NOPREVIEW = {"disable_web_page_preview": True}
elif "link_preview_options" in _SEND:
    try:
        from pyrogram.types import LinkPreviewOptions
        NOPREVIEW = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
    except ImportError:
        NOPREVIEW = {}
else:
    NOPREVIEW = {}


def reply_kw(msg_id=None, thread_id=None):
    kw = {}
    if thread_id:
        kw["message_thread_id"] = thread_id
    if msg_id:
        if "reply_to_message_id" in _SEND or ReplyParameters is None:
            kw["reply_to_message_id"] = msg_id
        else:
            kw["reply_parameters"] = ReplyParameters(message_id=msg_id)
    return kw


def all_perms():
    return ChatPermissions(**{k: True for k in _params(ChatPermissions.__init__) if k.startswith("can_")})


def priv(**on):
    """ChatPrivileges with everything off except the named rights."""
    names = [k for k in _params(ChatPrivileges.__init__) if k.startswith("can_") or k == "is_anonymous"]
    return ChatPrivileges(**{k: bool(on.get(k, False)) for k in names})


def emsg(e):
    return (getattr(e, "MESSAGE", None) or str(e))[:200]


def full_name(u):
    return " ".join(x for x in (u.first_name, u.last_name) if x) or "user"


def thread(m):
    return getattr(m, "message_thread_id", None) if getattr(m, "is_topic_message", False) else None


def is_group(m):
    return m.chat.type in GROUP_TYPES


# ───────────────────────── registration ─────────────────────────
def cmd(app, names, fn, group=0):
    names = [names] if isinstance(names, str) else names
    app.add_handler(MessageHandler(fn, filters.command(names)), group)


# ───────────────────────── admin checks ─────────────────────────
_admin_cache = {}


async def get_member(bot, chat_id, user_id):
    k = (chat_id, user_id)
    hit = _admin_cache.get(k)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        mem = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        mem = None
    _admin_cache[k] = (time.time(), mem)
    return mem


def clear_admin_cache(chat_id):
    for k in [k for k in _admin_cache if k[0] == chat_id]:
        _admin_cache.pop(k, None)


async def is_admin(bot, chat_id, user_id):
    mem = await get_member(bot, chat_id, user_id)
    return bool(mem) and mem.status in ADMIN_STATUS


async def msg_is_admin(bot, m):
    """Is the sender of this message an admin (anonymous admins included)?"""
    if not m.from_user:
        return bool(m.sender_chat and m.sender_chat.id == m.chat.id)
    return m.from_user.id in OWNERS or await is_admin(bot, m.chat.id, m.from_user.id)


def admin_only(perm=None):
    """Only (anonymous) admins, optionally holding a specific right, may run the command."""
    def deco(fn):
        @wraps(fn)
        async def w(c, m):
            chat, user = m.chat, m.from_user
            if chat.type == ChatType.PRIVATE:
                return await m.reply_text(bad("This command only works in groups."))
            if m.sender_chat and m.sender_chat.id == chat.id:   # anonymous admin
                return await fn(c, m)
            if not user:
                return
            if user.id in OWNERS:
                return await fn(c, m)
            mem = await get_member(c, chat.id, user.id)
            allowed = bool(mem) and mem.status in ADMIN_STATUS
            if allowed and perm and mem.status != ChatMemberStatus.OWNER:
                allowed = bool(mem.privileges and getattr(mem.privileges, perm, False))
            if not allowed:
                if db.get(chat.id, "set", "adminerror", True):
                    await m.reply_text(bad("You don't have the rights to use this command."))
                return
            return await fn(c, m)
        return w
    return deco


def owner_only(fn):
    @wraps(fn)
    async def w(c, m):
        if m.chat.type == ChatType.PRIVATE:
            return await m.reply_text(bad("This command only works in groups."))
        user = m.from_user
        mem = await get_member(c, m.chat.id, user.id) if user else None
        if user and (user.id in OWNERS or (mem and mem.status == ChatMemberStatus.OWNER)):
            return await fn(c, m)
        await m.reply_text(bad("Only the chat owner can do this."))
    return w


# ───────────────────────── parsing ─────────────────────────
def get_args(m):
    return str(m.text or m.caption or "").split()[1:]


def raw_after_command(m):
    return re.sub(r"^/\w+(@\w+)?\s*", "", str(m.text or m.caption or ""), count=1)


def html_after_command(m):
    h = (m.text.html if m.text else m.caption.html if m.caption else "") or ""
    return re.sub(r"^/\w+(@\w+)?\s*", "", h, count=1)


def split_trigger(h):
    """'"two words" reply...' or 'word reply...' -> (trigger, rest). Works on plain text or HTML."""
    mm = re.match(r'^(?:"|&quot;)(.+?)(?:"|&quot;)\s*', h, re.S)
    if mm:
        return html.unescape(mm[1]).strip().lower(), h[mm.end():]
    mm = re.match(r"^(\S+)\s*", h)
    if mm:
        return html.unescape(mm[1]).lower(), h[mm.end():]
    return None, h


def parse_bool(s):
    s = (s or "").lower()
    if s in ("yes", "on", "true", "1"):
        return True
    if s in ("no", "off", "false", "0"):
        return False
    return None


def parse_time(s):
    mm = re.fullmatch(r"(\d+)([smhdw])", (s or "").lower())
    if not mm:
        return None
    unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[mm[2]]
    return timedelta(**{unit: int(mm[1])})


async def extract_user(c, m):
    """-> (user_id, display_name, remaining_args). Reply > text_mention > numeric id > @username."""
    args = get_args(m)
    r = m.reply_to_message
    rid = getattr(m, "reply_to_message_id", None) or (r.id if r else None)
    if rid and not (r and r.from_user):   # sender missing: fetch the replied message again
        try:
            r = await c.get_messages(m.chat.id, rid)
        except Exception:
            pass
    if r and not getattr(r, "empty", False):
        u = r.from_user or next(iter(r.new_chat_members or []), None) or r.left_chat_member
        if u:
            return u.id, full_name(u), args
    for e in (m.entities or m.caption_entities or []):
        if e.type == MessageEntityType.TEXT_MENTION and e.user:
            return e.user.id, full_name(e.user), args[1:]
    if args:
        a = args[0]
        if re.fullmatch(r"-?\d+", a):
            return int(a), a, args[1:]
        if a.startswith("@"):
            uid = db.get(0, "uname", a[1:].lower())
            if not uid:
                try:
                    uid = (await c.get_users(a)).id
                except Exception:
                    uid = None
            if uid:
                return uid, a, args[1:]
    return None, None, args


# ───────────────────────── actions ─────────────────────────
async def apply_action(bot, chat_id, uid, action, td=None):
    kw = {"until_date": datetime.now(timezone.utc) + td} if td else {}
    if action == "ban":
        await bot.ban_chat_member(chat_id, uid, **kw)
    elif action == "mute":
        await bot.restrict_chat_member(chat_id, uid, ChatPermissions(), **kw)
    elif action == "kick":
        await bot.ban_chat_member(chat_id, uid)
        await bot.unban_chat_member(chat_id, uid)
    elif action == "unban":
        await bot.unban_chat_member(chat_id, uid)
    elif action == "unmute":
        perms = (await bot.get_chat(chat_id)).permissions or all_perms()
        await bot.restrict_chat_member(chat_id, uid, perms)


async def safe_delete(m):
    try:
        await m.delete()
    except Exception:
        pass


_tasks = set()


def del_later(msg, secs=8):
    async def go():
        await asyncio.sleep(secs)
        await safe_delete(msg)
    t = asyncio.create_task(go())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# ───────────────────────── media-aware content ─────────────────────────
# A "content" dict is what filters, notes, welcome, goodbye and rules store:
#   {"text": <HTML>, "type": photo|video|animation|document|audio|voice|sticker|video_note|None,
#    "file_id": str|None, "buttons": [[[label, url], ...], ...]}
SENDERS = {
    "photo": ("send_photo", "photo"), "video": ("send_video", "video"),
    "animation": ("send_animation", "animation"), "document": ("send_document", "document"),
    "audio": ("send_audio", "audio"), "voice": ("send_voice", "voice"),
    "sticker": ("send_sticker", "sticker"), "video_note": ("send_video_note", "video_note"),
}
BTN = re.compile(r"\[(.+?)\]\(buttonurl://([^)\s]+?)\)", re.S)


def media_of(m):
    for t in ("photo", "video", "animation", "document", "audio", "voice", "sticker", "video_note"):
        o = getattr(m, t, None)
        if o:
            return t, o.file_id
    return None, None


def parse_buttons(h):
    """Rose syntax: [Label](buttonurl://example.com) and [Label](buttonurl://example.com:same)."""
    rows = []

    def rep(mm):
        url = html.unescape(mm[2])
        same = url.endswith(":same")
        if same:
            url = url[:-5]
        if not url.startswith(("http://", "https://", "tg://")):
            url = "https://" + url
        label = html.unescape(re.sub(r"<[^>]+>", "", mm[1]))
        if same and rows:
            rows[-1].append([label, url])
        else:
            rows.append([[label, url]])
        return ""

    return BTN.sub(rep, h).strip(), rows


def build_markup(rows):
    """Saved buttons -> coloured keyboard (alternating blue / green so greetings look premium too)."""
    if not rows:
        return None
    styles = ("primary", "success")
    out, n = [], 0
    for row in rows:
        out.append([B(t, url=u, style=styles[(n := n + 1) % 2]) for t, u in row])
    return KB(out)


def build_content(m, h):
    """Build content from the command message (caption media) or from the replied-to message."""
    t, f = media_of(m)
    if not h.strip() and m.reply_to_message:
        r = m.reply_to_message
        h = (r.caption.html if r.caption else r.text.html if r.text else "") or ""
        t, f = media_of(r)
    text, rows = parse_buttons(h)
    return {"text": text, "type": t, "file_id": f, "buttons": rows}


async def make_fills(user, chat, bot):
    try:
        count = await bot.get_chat_members_count(chat.id)
    except Exception:
        count = "?"
    return {
        "first": esc(user.first_name), "last": esc(user.last_name or ""),
        "fullname": esc(full_name(user)),
        "username": f"@{user.username}" if user.username else mention(user.id, user.first_name),
        "mention": mention(user.id, user.first_name), "id": str(user.id),
        "chatname": esc(chat.title or ""), "count": str(count),
    }


async def _send(bot, chat_id, c, text, markup, common, pm):
    t = c.get("type")
    if not t:
        return await bot.send_message(chat_id, text or "…", parse_mode=pm, reply_markup=markup,
                                      **({} if "t.me/" in text else NOPREVIEW), **common)
    meth, param = SENDERS[t]
    kw = {param: c["file_id"], **common}
    if t not in ("sticker", "video_note") and len(text) <= 1024:
        if text:
            kw.update(caption=text, parse_mode=pm)
        return await getattr(bot, meth)(chat_id, reply_markup=markup, **kw)
    msg = await getattr(bot, meth)(chat_id, **kw)
    if text or markup:
        await bot.send_message(chat_id, text or "👇", parse_mode=pm, reply_markup=markup,
                               **NOPREVIEW, **{k: v for k, v in common.items() if k.startswith("message_thread")})
    return msg


async def send_content(bot, chat_id, c, fills=None, reply_to=None, thread_id=None):
    text = c.get("text") or ""
    for k, v in (fills or {}).items():
        text = text.replace("{" + k + "}", v)
    markup = build_markup(c.get("buttons"))
    common = reply_kw(reply_to, thread_id)
    for pm in (ParseMode.HTML, ParseMode.DISABLED):   # plain text if the saved HTML is malformed
        try:
            return await _send(bot, chat_id, c, text, markup, common, pm)
        except BadRequest:
            if pm is ParseMode.DISABLED:
                raise
