"""Matrix Supreme - Music Bot + Group Management Bot.  Run: python bot.py"""
import asyncio
import html
import io
import logging
import random
import time

import aiohttp
import yt_dlp
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pyrogram.errors import AuthKeyDuplicated, FloodWait, UserAlreadyParticipant
from pytgcalls import idle
from pytgcalls.types import MediaStream, StreamEnded, Update

from common import *  # noqa: F401,F403  (bot, assistant, call, style helpers, db)
from common import COOKIES_FILE, SUPPORT_URL, BOT_NAME  # noqa: F401
from manage import register_all, stop_filter

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO)

# ───────────────────────── now-playing card image ─────────────────────────

FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _font(size, bold=False):
    try:
        return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)
    except Exception:
        try:
            return ImageFont.load_default(size)
        except TypeError:
            return ImageFont.load_default()


def _fit(d, text, fnt, max_w):
    text = text or ""
    if d.textlength(text, font=fnt) <= max_w:
        return text
    while text and d.textlength(text + "…", font=fnt) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def make_card_image(art_bytes, title, artist, duration_text):
    """Now-playing card: blurred background, rounded cover, title, artist, bar."""
    W, H = 1280, 720
    art = None
    if art_bytes:
        try:
            art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
        except Exception:
            art = None
    if art is None:
        art = Image.new("RGB", (640, 360), (45, 45, 75))
    if art.size == (480, 360):            # strip YouTube's black bars
        art = art.crop((0, 45, 480, 315))

    bg = art.resize((W, H)).filter(ImageFilter.GaussianBlur(45)).convert("RGBA")
    bg = Image.alpha_composite(bg, Image.new("RGBA", (W, H), (70, 20, 140, 150)))

    side = min(art.size)
    left, top = (art.width - side) // 2, (art.height - side) // 2
    cover = art.crop((left, top, left + side, top + side)).resize((460, 460))
    mask = Image.new("L", (460, 460), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 459, 459), 44, fill=255)
    bg.paste(cover, (80, 130), mask)
    glow = ImageDraw.Draw(bg)
    glow.rounded_rectangle((78, 128, 542, 592), 46, outline=(196, 150, 255), width=5)

    d = ImageDraw.Draw(bg)
    x, right = 600, W - 70
    f_title, f_artist, f_time = _font(52, True), _font(36), _font(30)
    d.text((x, 215), _fit(d, title, f_title, right - x), font=f_title,
           fill=(255, 255, 255))
    d.text((x, 295), _fit(d, artist, f_artist, right - x), font=f_artist,
           fill=(225, 205, 255))

    y = 430
    d.rounded_rectangle((x, y, right, y + 10), 5, fill=(150, 110, 210))
    d.ellipse((x - 4, y - 9, x + 24, y + 19), fill=(214, 176, 255))
    d.text((x, y + 32), "00:00", font=f_time, fill=(235, 235, 240))
    d.text((right - d.textlength(duration_text, font=f_time), y + 32),
           duration_text, font=f_time, fill=(235, 235, 240))

    out = io.BytesIO()
    bg.convert("RGB").save(out, "JPEG", quality=90)
    out.seek(0)
    out.name = "card.jpg"
    return out


# ───────────────────────── music ─────────────────────────



queues = {}           # chat_id -> [track dicts]; queues[chat][0] is playing
paused = set()
autoplay_off = set()  # chats with autoplay disabled (default: ON)
history = {}          # chat_id -> recent video ids
progress_tasks = {}   # chat_id -> asyncio task

QUOTES = [
    "Where words fail, music speaks.",
    "Life is a song, sing it loud.",
    "Music is the shorthand of emotion.",
    "Turn up the volume, turn down the world.",
    "One good thing about music: when it hits you, you feel no pain.",
]


# ───────────────────────── helpers ─────────────────────────
def is_auto(chat_id):
    return chat_id not in autoplay_off


def fmt_time(sec):
    sec = int(sec or 0)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def dur_text(sec):
    sec = int(sec or 0)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s"


def is_current(chat_id, t):
    q = queues.get(chat_id)
    return bool(q) and q[0] is t


def elapsed(t, is_paused):
    if not t.get("started"):
        return 0
    end = t["paused_at"] if (is_paused and t.get("paused_at")) else time.time()
    el = end - t["started"] - t.get("paused_total", 0)
    return max(0, min(el, t["duration"] or el))


def progress_text(t, is_paused, n=10):
    el, dur = elapsed(t, is_paused), t["duration"] or 0
    pos = min(int(n * el / dur), n - 1) if dur else 0
    return f"{fmt_time(el)} " + "━" * pos + "●" + "━" * (n - 1 - pos) + f" {fmt_time(dur)}"


def mark_pause(chat_id, pause: bool):
    q = queues.get(chat_id)
    if not q:
        return
    t = q[0]
    if pause and chat_id not in paused:
        t["paused_at"] = time.time()
        paused.add(chat_id)
    elif not pause and chat_id in paused:
        t["paused_total"] = t.get("paused_total", 0) + time.time() - (t.get("paused_at") or time.time())
        paused.discard(chat_id)


def who(m):
    return mention(m.from_user.id, m.from_user.first_name) if m.from_user else "Anonymous"


# ───────────────────────── YouTube / audio ─────────────────────────
def get_track(query: str, requester: str):
    opts = {"format": "bestaudio/best", "quiet": True, "noplaylist": True,
            "socket_timeout": 15, "retries": 2, "extractor_retries": 1}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    targets = [query] if query.startswith("http") else [f"ytsearch:{query}", f"scsearch:{query}"]
    info, last_err = None, None
    for target in targets:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
            if "entries" in info:
                info = info["entries"][0]
            break
        except Exception as e:
            info, last_err = None, e
    if info is None:
        raise last_err

    is_yt = str(info.get("extractor_key", "")).lower().startswith("youtube")
    if is_yt:
        thumbs = [f"https://i.ytimg.com/vi/{info['id']}/maxresdefault.jpg",
                  f"https://i.ytimg.com/vi/{info['id']}/hqdefault.jpg"]
    else:
        thumbs = [info.get("thumbnail")]
    return {
        "id": info["id"],
        "title": info["title"],
        "url": info["url"],
        "page": info.get("webpage_url"),
        "thumbs": [u for u in thumbs if u],
        "duration": info.get("duration"),
        "channel": info.get("uploader") or info.get("channel") or "Unknown",
        "by": requester,
    }


def get_related(last, played):
    """Pick a related song using YouTube's Mix, falling back to a channel search."""
    opts = {"quiet": True, "extract_flat": True, "playlistend": 20, "socket_timeout": 15, "retries": 2}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    vid = last["id"]
    sources = [f"https://www.youtube.com/watch?v={vid}&list=RD{vid}",
               f"ytsearch10:{last['channel']} songs"]
    for src in sources:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(src, download=False)
            for e in info.get("entries") or []:
                if e.get("id") and e["id"] not in played:
                    return e["id"]
        except Exception:
            continue
    return None


def search_results(query: str, n: int = 5):
    """Top search results (title, singer/channel, duration) without resolving audio."""
    opts = {"quiet": True, "extract_flat": True, "skip_download": True,
            "socket_timeout": 15, "retries": 2, "extractor_retries": 1}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    for prefix in ("ytsearch", "scsearch"):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"{prefix}{n}:{query}", download=False)
        except Exception as e:
            print(f"[search] {prefix} failed: {e!r}")
            continue
        out = []
        for e in info.get("entries") or []:
            if not e.get("id"):
                continue
            url = e.get("url") or e.get("webpage_url") or f"https://www.youtube.com/watch?v={e['id']}"
            out.append({
                "url": url,
                "title": e.get("title") or "Unknown",
                "channel": e.get("uploader") or e.get("channel") or "Unknown",
                "duration": e.get("duration"),
            })
        if out:
            return out
    return []


async def fetch_bytes(url):
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=12)) as r:
                if r.status == 200:
                    return await r.read()
    except Exception:
        pass
    return None


async def get_art(t):
    for url in t["thumbs"]:
        data = await fetch_bytes(url)
        if data:
            return data
    return None


# ───────────────────────── card / buttons ─────────────────────────
def card(t, status="Started Streaming On VC", icon="💜"):
    title = html.escape(t["title"])
    if t.get("page"):
        title = f'<a href="{t["page"]}">{title}</a>'
    head = M(status, "🎧 Title: {t}\n⏱ Duration: {d}\n👤 Requested By: {b}", icon,
             t=title, d=dur_text(t["duration"]), b=t["by"])
    quote = f"<blockquote expandable><b><i>❝ {random.choice(QUOTES)} ❞</i></b></blockquote>"
    return f"{head}\n\n{quote}\n\n<b>💜 {esc(BOT_NAME)}</b>"


def controls(chat_id, t, is_paused=None):
    if is_paused is None:
        is_paused = chat_id in paused
    rows = []
    if is_current(chat_id, t):
        rows.append([B(progress_text(t, is_paused), "noop", style="primary")])
    pr = B("▶️ Resume", "resume", style="success") if is_paused else B("⏸ Pause", "pause", style="primary")
    rows.append([B("🔁 Replay", "replay", style="primary"), pr, B("⏭ Skip", "skip", style="primary")])
    n = max(len(queues.get(chat_id, [])) - 1, 0)
    rows.append([B(f"📜 Queue · {n}", "queue", style="primary")])
    rows.append([B("⏹ Stop", "stop", style="danger"),
                 B(f"🔁 Autoplay: {'ON' if is_auto(chat_id) else 'OFF'}", "autoplay",
                   style="success" if is_auto(chat_id) else "danger")])
    if SUPPORT_URL:
        rows.append([B("💬 Support", url=SUPPORT_URL, style="success")])
    return KB(rows)


def stop_progress(chat_id):
    task = progress_tasks.pop(chat_id, None)
    if task:
        task.cancel()


async def progress_loop(chat_id, t):
    """Refresh the progress button of the current card every 10 seconds."""
    try:
        while is_current(chat_id, t) and t.get("msg_id"):
            await asyncio.sleep(10)
            if chat_id in paused or not is_current(chat_id, t):
                continue
            try:
                await bot.edit_message_reply_markup(chat_id, t["msg_id"], controls(chat_id, t))
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception:
                pass
    except asyncio.CancelledError:
        pass


async def send_card(chat_id, t, status="Started Streaming On VC", icon="💜"):
    kb, cap = controls(chat_id, t), card(t, status, icon)
    try:
        art = await get_art(t)
        img = await asyncio.to_thread(make_card_image, art, t["title"], t["channel"], fmt_time(t["duration"]))
        msg = await bot.send_photo(chat_id, img, caption=cap, reply_markup=kb)
    except Exception:
        msg = await bot.send_message(chat_id, cap, reply_markup=kb)
    t["msg_id"] = msg.id
    if is_current(chat_id, t):
        stop_progress(chat_id)
        progress_tasks[chat_id] = asyncio.create_task(progress_loop(chat_id, t))
    return msg


async def leave_vc(chat_id):
    """Leave the voice chat (retries once and logs failures instead of hiding them)."""
    for attempt in range(2):
        try:
            await call.leave_call(chat_id)
            return True
        except Exception as e:
            msg = str(e).lower()
            if "not in" in msg or "no active" in msg or "not found" in msg:
                return True  # already out of the call
            print(f"[leave_vc] attempt {attempt + 1} failed for {chat_id}: {e!r}")
            await asyncio.sleep(1)
    return False


# ───────────────────────── streaming ─────────────────────────
async def start_stream(chat_id):
    q = queues.get(chat_id, [])
    if not q:
        paused.discard(chat_id)
        stop_progress(chat_id)
        await leave_vc(chat_id)
        return None
    t = q[0]
    await call.play(chat_id, MediaStream(t["url"], video_flags=MediaStream.Flags.IGNORE))
    paused.discard(chat_id)
    t["started"], t["paused_total"], t["paused_at"] = time.time(), 0, None
    h = history.setdefault(chat_id, [])
    if not h or h[-1] != t["id"]:
        h.append(t["id"])
    del h[:-50]
    return t


async def strip_buttons(chat_id, t):
    if t and t.get("msg_id"):
        try:
            await bot.edit_message_reply_markup(chat_id, t["msg_id"], None)
        except Exception:
            pass


async def delete_card(chat_id, t):
    """Remove the old now-playing card (falls back to just removing its buttons)."""
    if t and t.get("msg_id"):
        try:
            await bot.delete_messages(chat_id, t["msg_id"])
        except Exception:
            await strip_buttons(chat_id, t)


async def do_skip(chat_id):
    q = queues.get(chat_id, [])
    last = q.pop(0) if q else None
    stop_progress(chat_id)
    await delete_card(chat_id, last)
    status, icon = "Started Streaming On VC", "💜"
    if not q and last and is_auto(chat_id):
        vid = await asyncio.to_thread(get_related, last, set(history.get(chat_id, [])))
        if vid:
            try:
                t = await asyncio.to_thread(get_track, f"https://www.youtube.com/watch?v={vid}", "🤖 Autoplay")
                q.append(t)
                status, icon = "Autoplay", "🔁"
            except Exception:
                pass
    t = await start_stream(chat_id)
    if t:
        await send_card(chat_id, t, status, icon)
    else:
        await bot.send_message(chat_id, ok("Queue finished. Add more with /play.", title="Queue Finished"))


async def ensure_assistant(chat_id, username=None):
    """Get the assistant into the group. Returns (ok, error_text)."""
    errs = []
    try:
        me = assistant.me or await assistant.get_me()
        errs.append(f"assistant account: @{me.username} id={me.id}")
        try:
            mem = await bot.get_chat_member(chat_id, me.id)
            errs.append(f"group says assistant status: {mem.status.name}")
        except Exception as e:
            errs.append(f"group says assistant: {e}")
    except Exception as e:
        errs.append(f"assistant me: {e}")

    async def known():
        try:
            await assistant.get_chat(chat_id)
            return True
        except Exception as e:
            errs.append(f"get_chat: {e}")
            return False

    if await known():
        return True, ""
    # A fresh session doesn't know its chats yet: load them so an assistant that is
    # already a member can be resolved by id.
    try:
        async for _ in assistant.get_dialogs(limit=500):
            pass
    except Exception as e:
        errs.append(f"dialogs: {e}")
    if await known():
        return True, ""
    if username:
        try:
            await assistant.join_chat(username)
        except UserAlreadyParticipant:
            pass
        except Exception as e:
            errs.append(f"join @{username}: {e}")
        if await known():
            return True, ""
    try:
        link = await bot.export_chat_invite_link(chat_id)
    except Exception as e:
        errs.append(f"invite link: {e}")
        return False, "\n".join(errs[-8:])
    try:
        await assistant.join_chat(link)
    except UserAlreadyParticipant:
        try:
            await assistant.get_chat(link)
        except Exception as e:
            errs.append(f"resolve: {e}")
    except Exception as e:
        errs.append(f"join link: {e}")
    if await known():
        return True, ""
    return False, "\n".join(errs[-8:])


# ───────────────────────── commands ─────────────────────────
pending = {}   # (chat_id, message_id) -> search list waiting for a choice


async def add_song(chat_id, target, by, msg):
    """Load a song (URL or search text), queue it and start playing if idle."""
    try:
        t = await asyncio.to_thread(get_track, target, by)
    except Exception as e:
        return await msg.edit(M("Couldn't Load That Song", "{e}", "❌", expand=True,
                                e=f"<code>{html.escape(str(e)[:350])}</code>"))
    q = queues.setdefault(chat_id, [])
    q.append(t)
    try:
        await msg.delete()
    except Exception:
        pass
    if len(q) == 1:
        try:
            await start_stream(chat_id)
        except Exception as e:
            q.clear()
            return await bot.send_message(chat_id, M("Can't Join Voice Chat", "{e}", "❌",
                                                     e=f"<code>{html.escape(str(e))}</code>"))
        await send_card(chat_id, t)
    else:
        await send_card(chat_id, t, f"Added To Queue (#{len(q) - 1})", "🟣")


async def expire_pending(key, msg, seconds=120):
    await asyncio.sleep(seconds)
    if pending.pop(key, None):
        try:
            await msg.delete()
        except Exception:
            pass


@bot.on_message(filters.command(["play", "p", "fplay", "fp"]) & filters.group)
async def play(_, m):
    if len(m.command) < 2:
        return await m.reply(M("Usage", "{u}", "📌", u="<code>/play &lt;song name or link&gt;</code>"))
    query = " ".join(m.command[1:])
    by = who(m)
    force = m.command[0].lower() in ("fplay", "fp") or query.startswith("http")
    msg = await m.reply(M("Searching...", "", "🔎"))
    try:
        try:
            ok_, err = await asyncio.wait_for(ensure_assistant(m.chat.id, m.chat.username), 40)
        except asyncio.TimeoutError:
            ok_, err = False, "Timed out while adding the assistant."
        if not ok_:
            return await msg.edit(M(
                "Assistant Can't Join This Group",
                "Make me admin with Invite users permission, or add the assistant account manually.\n\n{e}",
                "❌", e=f"<code>{html.escape(err)}</code>"))
        if force:   # /fplay or a direct link: play the top result straight away
            return await asyncio.wait_for(add_song(m.chat.id, query, by, msg), 90)

        try:
            results = await asyncio.wait_for(asyncio.to_thread(search_results, query), 45)
        except asyncio.TimeoutError:
            results = []
        if not results:
            return await msg.edit(bad("No results found (or YouTube blocked the search). Try /fplay <name>, "
                                      "a different name, or add YouTube cookies.", title="Nothing Found"))
        text = M("Results", "Search: {q}\n\n👇 Tap the correct song", "🔎", q=f"<i>{html.escape(query[:50])}</i>")
        rows = []
        for i, r in enumerate(results):
            dur = fmt_time(r["duration"]) if r["duration"] else "LIVE"
            label = f"{r['title'][:34]} • {r['channel'][:14]} • {dur}"
            rows.append([B(label, f"pick:{i}", style="primary")])
        rows.append([B("✖️ Cancel", "pickcancel", style="danger")])
        await msg.edit(text, reply_markup=KB(rows))
        key = (m.chat.id, msg.id)
        pending[key] = {"results": results, "user": m.from_user.id if m.from_user else 0, "by": by}
        asyncio.create_task(expire_pending(key, msg))
    except Exception as e:
        logging.exception("play failed")
        try:
            await msg.edit(M("Something Went Wrong", "{e}", "❌", expand=True,
                             e=f"<code>{html.escape(repr(e)[:350])}</code>"))
        except Exception:
            pass


async def handle_pick(cb):
    key = (cb.message.chat.id, cb.message.id)
    p = pending.get(key)
    if not p:
        return await cb.answer("This list expired. Use /play again.", show_alert=True)
    if cb.from_user.id != p["user"]:
        return await cb.answer("Only the person who used /play can choose.", show_alert=True)
    pending.pop(key, None)
    if cb.data == "pickcancel":
        await cb.answer("Cancelled")
        return await cb.message.delete()
    r = p["results"][int(cb.data.split(":")[1])]
    await cb.answer("▶️ Loading...")
    await cb.message.edit(M("Loading", "{t}", "⏳", t=html.escape(r["title"][:60])))
    await add_song(cb.message.chat.id, r["url"], p["by"], cb.message)


async def queue_text(chat_id):
    q = queues.get(chat_id, [])
    if not q:
        return note("Queue is empty.\nAdd songs with /play.", title="Queue")
    lines = [f"▶️ Now: {html.escape(q[0]['title'])}"]
    lines += [f"{i}. {html.escape(t['title'])}" for i, t in enumerate(q[1:11], 1)]
    return M("Queue", "{l}", "📜", l="\n".join(lines), expand=len(lines) > 6)


@bot.on_message(filters.command("queue") & filters.group)
async def queue_cmd(_, m):
    await m.reply(await queue_text(m.chat.id))


@bot.on_message(filters.command("autoplay") & filters.group)
async def autoplay_cmd(_, m):
    arg = m.command[1].lower() if len(m.command) > 1 else ""
    if arg == "on":
        autoplay_off.discard(m.chat.id)
    elif arg == "off":
        autoplay_off.add(m.chat.id)
    else:
        autoplay_off.symmetric_difference_update({m.chat.id})
    await m.reply(M("Autoplay", "{s}", "🔁", s="ON ✅" if is_auto(m.chat.id) else "OFF ❌"))


@bot.on_message(filters.command("skip") & filters.group)
async def skip_cmd(_, m):
    await do_skip(m.chat.id)


async def do_stop(chat_id):
    q = queues.get(chat_id, [])
    if q:
        stop_progress(chat_id)
        await delete_card(chat_id, q[0])
    queues[chat_id] = []
    await start_stream(chat_id)


@bot.on_message(filters.command(["stop", "end"]) & filters.group)
async def stop_cmd(c, m):
    # Rose-style "/stop <filter>" still removes a filter; a bare /stop stops the music.
    if m.command[0].lower() == "stop" and len(m.command) > 1:
        return await stop_filter(c, m)
    await do_stop(m.chat.id)
    await m.reply(M("Stopped", "Playback ended and the queue was cleared.", "⏹"))


@bot.on_message(filters.command("pause") & filters.group)
async def pause_cmd(_, m):
    await call.pause(m.chat.id)
    mark_pause(m.chat.id, True)
    await m.reply(M("Paused", "Use /resume to continue.", "⏸"))


@bot.on_message(filters.command("resume") & filters.group)
async def resume_cmd(_, m):
    await call.resume(m.chat.id)
    mark_pause(m.chat.id, False)
    await m.reply(M("Resumed", "Back to the music 🎶", "▶️"))


# ───────────────────────── /tagall ─────────────────────────
tag_running = set()


async def collect_members(client, chat_id):
    users = []
    async for mem in client.get_chat_members(chat_id):
        u = mem.user
        if u and not u.is_bot and not u.is_deleted:
            users.append(u)
    return users


@bot.on_message(filters.command(["tagall", "all"]) & filters.group)
async def tagall(c, m):
    cid = m.chat.id
    if not await msg_is_admin(c, m):
        return await m.reply(bad("Only group admins can use /tagall."))
    if cid in tag_running:
        return await m.reply(note("Already tagging. Send /cancel to stop."))
    text = f"<b>{html.escape(' '.join(m.command[1:]))}</b>" if len(m.command) > 1 else M("Attention Everyone!", "", "📢")
    note_msg = await m.reply(M("Collecting Members...", "", "👥"))

    # The bot can only mention people it has "seen". It lists members first;
    # if it sees too few (large groups), the assistant account lists and tags.
    sender, users, total = bot, [], 0
    try:
        users = await collect_members(bot, cid)
        total = await bot.get_chat_members_count(cid)
    except Exception:
        pass
    if not users or len(users) < total * 0.7:
        ok_, _err = await ensure_assistant(cid, m.chat.username)
        if ok_:
            try:
                alt = await collect_members(assistant, cid)
                if len(alt) > len(users):
                    users, sender = alt, assistant
            except Exception:
                pass
    if not users:
        return await note_msg.edit(bad("Couldn't get the member list."))

    await note_msg.edit(M("Tagging {n} Members...", "Send /cancel to stop.", "📢", n=len(users)))
    tag_running.add(cid)
    sent, completed = 0, False
    try:
        for i in range(0, len(users), 5):
            if cid not in tag_running:
                break
            chunk = users[i:i + 5]
            names = " ".join(f'<a href="tg://user?id={u.id}">{html.escape((u.first_name or "User")[:12])}</a>'
                             for u in chunk)
            for _attempt in range(2):
                try:
                    await sender.send_message(cid, f"{text}\n\n<blockquote><b>{names}</b></blockquote>")
                    sent += len(chunk)
                    break
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                except Exception:
                    break
            await asyncio.sleep(3)
        else:
            completed = True
    finally:
        tag_running.discard(cid)
    await bot.send_message(cid, ok("Tagged {n} members.", title="Done", n=sent) if completed
                           else M("Tagging Stopped", "Stopped after {n} members.", "⏹", n=sent))


@bot.on_message(filters.command("cancel") & filters.group)
async def cancel_tag(c, m):
    if await msg_is_admin(c, m):
        tag_running.discard(m.chat.id)


# ───────────────────────── buttons ─────────────────────────
MUSIC_CB = r"^(noop|pause|resume|replay|skip|stop|autoplay|queue|pickcancel|pick:\d+)$"


@bot.on_callback_query(filters.regex(MUSIC_CB))
async def buttons(_, cb):
    chat_id, data = cb.message.chat.id, cb.data
    if data.startswith("pick:") or data == "pickcancel":
        return await handle_pick(cb)
    q = queues.get(chat_id, [])
    if data == "noop":
        return await cb.answer(progress_text(q[0], chat_id in paused) if q else "Nothing playing")
    if data == "pause":
        await call.pause(chat_id)
        mark_pause(chat_id, True)
    elif data == "resume":
        await call.resume(chat_id)
        mark_pause(chat_id, False)
    elif data == "replay":
        if not q:
            return await cb.answer("Nothing playing", show_alert=True)
        await start_stream(chat_id)
        await cb.answer("↺ Replaying")
    elif data == "skip":
        await cb.answer("⏭ Skipped")
        return await do_skip(chat_id)
    elif data == "stop":
        await cb.answer("⏹ Stopped")
        return await do_stop(chat_id)
    elif data == "autoplay":
        autoplay_off.symmetric_difference_update({chat_id})
        await cb.answer("Autoplay " + ("ON" if is_auto(chat_id) else "OFF"))
    elif data == "queue":
        return await cb.answer("\n".join(f"{i}. {t['title'][:40]}" for i, t in enumerate(q[:6]))
                               or "Queue is empty", show_alert=True)
    # refresh the buttons of the card that was tapped
    if q and cb.message.id == q[0].get("msg_id"):
        try:
            await cb.message.edit_reply_markup(controls(chat_id, q[0]))
        except Exception:
            pass
    try:
        await cb.answer()
    except Exception:
        pass


@call.on_update()
async def on_update(_, update: Update):
    if isinstance(update, StreamEnded):
        await do_skip(update.chat_id)


# ───────────────────────── start ─────────────────────────
register_all(bot)


async def start_client(client, name):
    """Start a client; wait out FloodWait instead of crashing (crash loops make the flood worse)."""
    while True:
        try:
            await client.start()
            return
        except FloodWait as e:
            wait = int(e.value) + 5
            print(f"[start] {name}: Telegram says wait {wait}s, sleeping (not crashing)...", flush=True)
            await asyncio.sleep(wait)
        except AuthKeyDuplicated:
            print(f"[start] {name}: AUTH_KEY_DUPLICATED - this SESSION_STRING was used in two places at once "
                  "and is now dead. Stop every other copy of the bot, generate a NEW SESSION_STRING, "
                  "update the Railway variable and redeploy. Sleeping so Railway does not crash-loop.", flush=True)
            while True:
                await asyncio.sleep(3600)


async def main():
    await start_client(bot, "bot")
    await start_client(assistant, "assistant")
    await call.start()
    print(f"✅ Started as @{bot.me.username}", flush=True)
    await idle()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
