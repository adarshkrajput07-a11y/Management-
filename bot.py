"""Zyro - Music Bot + Group Management Bot.  Run: python bot.py"""
import asyncio
import html
import io
import math
import os
import re
from collections import Counter, deque
import logging
import random
import time

import aiohttp
import yt_dlp
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import colorsys
from pyrogram.enums import ChatAction
from pyrogram.handlers import CallbackQueryHandler, ChatJoinRequestHandler, MessageHandler
from pyrogram.types import InputMediaPhoto
from pyrogram.errors import AuthKeyDuplicated, FloodWait, UserAlreadyParticipant, UserNotParticipant
from pytgcalls import idle
from pytgcalls.types import ChatUpdate, MediaStream, StreamEnded, Update

from common import *  # noqa: F401,F403  (bot, assistant, call, style helpers, db)
from common import COOKIES_FILE, SUPPORT_URL, BOT_NAME  # noqa: F401
from manage import register_all, stop_filter
from auction import prefetch_photos, register_auction

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO)

# ───────────────────────── music ─────────────────────────



queues = {}           # chat_id -> [track dicts]; queues[chat][0] is playing
paused = set()
autoplay_off = set()  # chats with autoplay disabled (default: ON)
history = {}          # chat_id -> recent video ids
progress_tasks = {}   # chat_id -> asyncio task
loop_on = set()       # chats repeating the current song
effects = {}          # chat_id -> filter key
locks = {}            # chat_id -> lock, so two skips can't overlap
URL_LIFE = 3 * 3600   # stream links expire, so re-resolve old ones

# key: (label, ffmpeg audio filter, playback speed)
FX = {
    "off": ("Original", "", 1.0),
    "bass": ("Bass Boost", "bass=g=10", 1.0),
    "night": ("Nightcore", "aresample=48000,asetrate=57600,aresample=48000", 1.2),
    "slow": ("Slowed", "atempo=0.85", 0.85),
    "8d": ("8D", "apulsator=hz=0.09", 1.0),
    "echo": ("Echo", "aecho=0.8:0.88:60:0.4", 1.0),
    "vocal": ("Vocal Boost", "equalizer=f=1500:t=q:w=1:g=6", 1.0),
    "fast": ("Speed 1.25x", "atempo=1.25", 1.25),
}


def lock_for(chat_id):
    return locks.setdefault(chat_id, asyncio.Lock())


async def can_control(chat_id, user_id):
    if not db.get(chat_id, "set", "djonly", False):
        return True
    return bool(user_id) and (user_id in OWNERS or await is_admin(bot, chat_id, user_id))

QUOTES = [
    "Good songs make long days shorter.",
    "Press play and let the worries wait.",
    "Every mood has its own melody.",
    "Some feelings only a chorus can explain.",
    "Volume up, stress down.",
    "One song can change the whole evening.",
    "Your vibe, your playlist, your moment.",
    "Late nights sound better with music.",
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
    el = t.get("offset", 0) + (end - t["started"] - t.get("paused_total", 0)) * t.get("rate", 1.0)
    return max(0, min(el, t["duration"] or el))


def progress_text(t, is_paused, n=10):
    el, dur = elapsed(t, is_paused), t["duration"] or 0
    pos = min(int(n * el / dur), n - 1) if dur else 0
    return f"{fmt_time(el)} " + "▰" * (pos + 1) + "▱" * (n - 1 - pos) + f" {fmt_time(dur)}"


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
_FILLER = {"song", "official", "video", "audio", "lyrics", "lyrical", "full", "music", "hd", "4k"}


def _words(text):
    """Lowercase words with doubled letters merged, so Alfaaz matches Alfaz."""
    return [re.sub(r"(.)\1+", r"\1", w) for w in re.findall(r"\w+", str(text).lower()) if w not in _FILLER]


_CHANGED = ("remix remixed lofi slowed reverb sped nightcore cover mashup karaoke instrumental reprise "
            "unplugged live dj bass boosted 8d status ringtone jukebox parody female male version flip")


def _match_score(query, entry, rank):
    """Higher when the song's own name (the first part of the title) is what was asked for."""
    want = set(_words(query))
    title = entry.get("title") or ""
    found = set(_words(title + " " + (entry.get("channel") or entry.get("uploader") or "")))
    score = 3 * len(want & found) / max(len(want), 1)
    parts = [w for w in map(_words, re.split(r"[|\-–:(\[•]", title)) if w]
    score += max((len(want & set(w)) / len(w) * (1 if i == 0 else 0.5) for i, w in enumerate(parts)), default=0)
    if (entry.get("duration") or 0) > 600:  # jukeboxes and mixes
        score -= 1
    # prefer the original upload over edited versions, unless the person asked for one
    changed = set(_words(_CHANGED))
    if not want & changed:
        score -= 2 * len(set(_words(title)) & changed)
    else:  # an edited version was asked for by name
        score += 2 * len(set(_words(title)) & want & changed)
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    if channel.endswith("- Topic") or "official" in (title + " " + channel).lower():
        score += 0.6
    score += 0.15 * len(str(int(entry.get("view_count") or 0)))  # originals usually have far more views
    return score - 0.05 * rank


def best_youtube(query, opts):
    """Link of the closest of the top 10 results, or None to use a plain search."""
    try:
        with yt_dlp.YoutubeDL(dict(opts, extract_flat=True)) as ydl:
            found = ydl.extract_info(f"ytsearch10:{query}", download=False).get("entries") or []
        found = [(e, i) for i, e in enumerate(found) if e and e.get("id")]
        if found:
            best = max(found, key=lambda x: _match_score(query, *x))[0]
            return f"https://www.youtube.com/watch?v={best['id']}"
    except Exception as e:  # noqa: BLE001
        logging.warning("search ranking failed: %s", e)
    return None


def get_track(query: str, requester: str):
    opts = {"format": "bestaudio/best", "quiet": True, "noplaylist": True,
            "socket_timeout": 15, "retries": 2, "extractor_retries": 1}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    targets = [query] if query.startswith("http") else [f"ytsearch:{query}", f"scsearch:{query}"]
    if not query.startswith("http"):
        best = best_youtube(query, opts)
        if best:
            targets.insert(0, best)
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
            logging.warning("could not load %s: %s", target, e)
    if info is None:
        raise last_err

    # Download first: ffmpeg then plays a local file instead of a link the site may refuse.
    # Live streams have no duration, so they are still played from the link.
    source = info["url"]
    if info.get("duration") and info["duration"] <= 1200:
        os.makedirs("downloads", exist_ok=True)
        for old in os.scandir("downloads"):  # keep the disk from filling up
            if time.time() - old.stat().st_mtime > 6 * 3600:
                os.remove(old.path)
        dl = dict(opts, outtmpl="downloads/%(extractor_key)s-%(id)s.%(ext)s", updatetime=False)
        with yt_dlp.YoutubeDL(dl) as ydl:
            done = ydl.process_ie_result(info, download=True)
            files = done.get("requested_downloads") or []
            source = files[0]["filepath"] if files else ydl.prepare_filename(done)
        size = os.path.getsize(source)
        logging.warning("downloaded %s (%d bytes)", source, size)

    is_yt = str(info.get("extractor_key", "")).lower().startswith("youtube")
    if is_yt:
        thumbs = [f"https://i.ytimg.com/vi/{info['id']}/maxresdefault.jpg",
                  f"https://i.ytimg.com/vi/{info['id']}/hqdefault.jpg"]
    else:
        thumbs = [info.get("thumbnail")]
    return {
        "id": info["id"],
        "title": info["title"],
        "url": source,
        "page": info.get("webpage_url"),
        "thumbs": [u for u in thumbs if u],
        "duration": info.get("duration"),
        "channel": info.get("uploader") or info.get("channel") or "Unknown",
        "by": requester,
        "fetched": time.time(),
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
def card(t, status="Started Streaming On VC", icon="🎶"):
    title = html.escape(t["title"][:150])
    if t.get("page"):
        title = f'<a href="{t["page"]}">{title}</a>'
    return (f"{icon} <b>{fx(status)}</b>\n<code>━━━━━━━━━━━━━━</code>\n"
            f"<blockquote>🎧 <b>{title}</b>\n"
            f"🎤 <i>{html.escape(t['channel'][:60])}</i></blockquote>\n"
            f"⏱ <b>Duration:</b> <code>{dur_text(t['duration']) if t['duration'] else 'LIVE'}</code>\n"
            f"👤 <b>Requested by:</b> {t['by']}\n\n"
            f"<blockquote><i>❝ {random.choice(QUOTES)} ❞</i></blockquote>\n"
            f"⚡ <i>Powered by</i> <b>{esc(BOT_NAME)}</b>")


def controls(chat_id, t, is_paused=None):
    if is_paused is None:
        is_paused = chat_id in paused
    def onoff(flag):
        return "success" if flag else "danger"
    back = [B("◀️ Back", "mmain", style="primary")]
    if t.get("menu") == "fx":
        cur = effects.get(chat_id, "off")
        btns = [B(v[0], f"fx:{k}", style="success" if k == cur else "primary") for k, v in FX.items()]
        return KB(grid(btns, 2) + [back])
    if t.get("menu") == "set":
        dj = db.get(chat_id, "set", "djonly", False)
        talk = db.get(chat_id, "set", "chatbot", True)
        return KB([[B(f"Autoplay: {'ON' if is_auto(chat_id) else 'OFF'}", "autoplay", style=onoff(is_auto(chat_id)))],
                   [B(f"Loop: {'ON' if chat_id in loop_on else 'OFF'}", "loop", style=onoff(chat_id in loop_on))],
                   [B(f"Controls: {'Admins' if dj else 'Everyone'}", "djonly", style="primary")],
                   [B(f"Chat mode: {'ON' if talk else 'OFF'}", "talk", style=onoff(talk))], back])
    rows = []
    if is_current(chat_id, t):
        rows.append([B(progress_text(t, is_paused), "noop", style="primary")])
    pr = B("▶️ Play", "resume", style="success") if is_paused else B("⏸ Pause", "pause", style="primary")
    n = max(len(queues.get(chat_id, [])) - 1, 0)
    rows += [
        [B("⏪ 30s", "back30", style="primary"), pr, B("30s ⏩", "fwd30", style="primary")],
        [B("🔁 Replay", "replay", style="primary"), B("⏭ Next", "skip", style="success"),
         B("⏹ Stop", "stop", style="danger")],
        [B("🔂 Loop", "loop", style=onoff(chat_id in loop_on)), B("🔀 Shuffle", "shuffle", style="primary"),
         B(f"📜 Queue {n}", "queue", style="primary")],
        [B("🎛 Filters", "mfx", style="success"), B("⚙️ Settings", "mset", style="primary")],
    ]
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


async def send_card(chat_id, t, status="Started Streaming On VC", icon="🎶"):
    kb, cap = controls(chat_id, t), card(t, status, icon)
    try:
        art = await get_art(t)
        img = await asyncio.to_thread(make_card_image, art, t["title"], t["channel"], fmt_time(t["duration"]),
                                      BOT_NAME, FX[effects.get(chat_id, "off")][0])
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
async def start_stream(chat_id, at=0):
    q = queues.get(chat_id, [])
    if not q:
        paused.discard(chat_id)
        stop_progress(chat_id)
        await leave_vc(chat_id)
        return None
    t = q[0]
    if t.get("page") and time.time() - t["fetched"] > URL_LIFE:
        fresh = await asyncio.to_thread(get_track, t["page"], t["by"])
        t.update(url=fresh["url"], fetched=fresh["fetched"])
    _, af, rate = FX[effects.get(chat_id, "off")]
    params = []
    if at > 0:
        params.append(f"-ss {int(at)}")
    if af:
        params.append(f"---mid -af {af}")
    await call.play(chat_id, MediaStream(t["url"], video_flags=MediaStream.Flags.IGNORE,
                                         ffmpeg_parameters=" ".join(params) or None))
    paused.discard(chat_id)
    t.update(started=time.time(), paused_total=0, paused_at=None, offset=at, rate=rate)
    h = history.setdefault(chat_id, [])
    if not h or h[-1] != t["id"]:
        h.append(t["id"])
    del h[:-50]
    return t


async def seek(chat_id, delta=0):
    """Restart the current song delta seconds away (0 = same spot, used for filters)."""
    async with lock_for(chat_id):
        q = queues.get(chat_id)
        if not q or not q[0].get("duration"):
            return False
        pos = elapsed(q[0], chat_id in paused) + delta
        await start_stream(chat_id, max(0, min(pos, q[0]["duration"] - 5)))
        return True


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
    current = q[0] if q else None
    async with lock_for(chat_id):
        q = queues.get(chat_id, [])
        if (q[0] if q else None) is not current:
            return  # someone else already skipped this song
        last = q.pop(0) if q else None
        stop_progress(chat_id)
        await delete_card(chat_id, last)
        status, icon = "Started Streaming On VC", "🎶"
        if not q and last and is_auto(chat_id):
            vid = await asyncio.to_thread(get_related, last, set(history.get(chat_id, [])))
            if vid:
                try:
                    q.append(await asyncio.to_thread(
                        get_track, f"https://www.youtube.com/watch?v={vid}", "🤖 Autoplay"))
                    status, icon = "Autoplay", "🔁"
                except Exception:
                    logging.exception("autoplay failed")
        while True:
            try:
                t = await start_stream(chat_id)
                break
            except Exception:  # a broken song must not stall the queue
                logging.exception("could not play")
                bad_track = q.pop(0)
                await bot.send_message(chat_id, bad(f"Couldn't play {html.escape(bad_track['title'][:60])}, skipping."))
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

    # A cached chat does not mean the assistant is still a member: ask the group itself.
    member = None  # None = unknown
    try:
        mem = await bot.get_chat_member(chat_id, me.id)
        status = mem.status.name
        if status == "BANNED":
            await bot.unban_chat_member(chat_id, me.id)
        member = status not in ("BANNED", "LEFT") and not (
            status == "RESTRICTED" and getattr(mem, "is_member", True) is False)
    except UserNotParticipant:
        member = False
    except Exception as e:
        errs.append(f"membership: {e}")

    async def known():
        try:
            await assistant.get_chat(chat_id)
            return True
        except Exception as e:
            errs.append(f"get_chat: {e}")
            return False

    if member is not False and await known():
        return True, ""
    # A fresh session doesn't know its chats yet: load them so an assistant that is
    # already a member can be resolved by id.
    try:
        async for _ in assistant.get_dialogs(limit=500):
            pass
    except Exception as e:
        errs.append(f"dialogs: {e}")
    if member is not False and await known():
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


async def add_song(chat_id, target, by, msg):
    """Load a song (URL or search text), queue it and start playing if idle."""
    try:
        t = await asyncio.to_thread(get_track, target, by)
    except Exception as e:
        return await msg.edit(M("Couldn't Load That Song", "{e}", "❌", expand=True,
                                e=f"<code>{html.escape(str(e)[:350])}</code>"))
    q = queues.setdefault(chat_id, [])
    # Drop a dead queue (the song ended or the call closed without telling us).
    if q and chat_id not in paused and q[0].get("duration"):
        head = q[0]
        left = (head["duration"] - head.get("offset", 0)) / head.get("rate", 1.0)
        if time.time() - head.get("started", 0) - head.get("paused_total", 0) > left + 20:
            stop_progress(chat_id)
            q.clear()
    q.append(t)
    try:
        await msg.delete()
    except Exception:
        pass
    if len(q) == 1:
        try:
            await start_stream(chat_id)
        except asyncio.CancelledError:
            q.clear()  # timed out: don't leave this group stuck on "Added To Queue"
            raise
        except Exception as e:
            q.clear()
            return await bot.send_message(chat_id, M(
                "Can't Join Voice Chat",
                "Start the group's voice chat, make the assistant admin with "
                "Manage video chats, then send /play again.\n\n{e}", "❌",
                e=f"<code>{html.escape(repr(e)[:300])}</code>"))
        await send_card(chat_id, t)
    else:
        # only a short note now; the card is sent when this song starts playing
        await bot.send_message(chat_id, M(f"Added To Queue (#{len(q) - 1})", "{s}", "🎶",
                                          s=f"<b>{html.escape(t['title'][:80])}</b>\nBy {by}"))


@bot.on_message(filters.command(["play", "p", "fplay", "fp"]) & filters.group)
async def play(_, m):
    if len(m.command) < 2:
        return await m.reply(M("Usage", "{u}", "📌", u="<code>/play &lt;song name or link&gt;</code>"))
    query = " ".join(m.command[1:])
    by = who(m)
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
        await asyncio.wait_for(add_song(m.chat.id, query, by, msg), 90)
    except Exception as e:
        logging.exception("play failed")
        try:
            await msg.edit(M("Something Went Wrong", "{e}", "❌", expand=True,
                             e=f"<code>{html.escape(repr(e)[:350])}</code>"))
        except Exception:
            pass


async def queue_text(chat_id):
    q = queues.get(chat_id, [])
    if not q:
        return note("Queue is empty.\nAdd songs with /play.", title="Queue")
    lines = [f"▶️ <b>{html.escape(q[0]['title'][:60])}</b>"]
    lines += [f"<code>{i:02d}</code>  {html.escape(t['title'][:50])}" for i, t in enumerate(q[1:11], 1)]
    return M(f"Queue ({len(q) - 1} waiting)", "{l}", "📜", l="\n".join(lines), expand=len(lines) > 6)


@bot.on_message(filters.command("queue") & filters.group)
async def queue_cmd(_, m):
    await m.reply(await queue_text(m.chat.id))


@bot.on_message(filters.command("autoplay") & filters.group)
async def autoplay_cmd(_, m):
    if not await can_control(m.chat.id, m.from_user.id if m.from_user else 0):
        return await m.reply(bad("Only admins can control music here."))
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
    if not await can_control(m.chat.id, m.from_user.id if m.from_user else 0):
        return await m.reply(bad("Only admins can control music here."))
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
    if not await can_control(m.chat.id, m.from_user.id if m.from_user else 0):
        return await m.reply(bad("Only admins can control music here."))
    await do_stop(m.chat.id)
    await m.reply(M("Stopped", "Playback ended and the queue was cleared.", "⏹"))


@bot.on_message(filters.command("pause") & filters.group)
async def pause_cmd(_, m):
    if not await can_control(m.chat.id, m.from_user.id if m.from_user else 0):
        return await m.reply(bad("Only admins can control music here."))
    await call.pause(m.chat.id)
    mark_pause(m.chat.id, True)
    await m.reply(M("Paused", "Use /resume to continue.", "⏸"))


@bot.on_message(filters.command("resume") & filters.group)
async def resume_cmd(_, m):
    if not await can_control(m.chat.id, m.from_user.id if m.from_user else 0):
        return await m.reply(bad("Only admins can control music here."))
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

    # The assistant account lists and mentions everyone, including people the bot never saw.
    sender, users = bot, []
    ok_, _err = await ensure_assistant(cid, m.chat.username)
    if ok_:
        try:
            users, sender = await collect_members(assistant, cid), assistant
        except Exception:
            logging.exception("assistant could not list members")
    if not users:
        sender = bot
        try:
            users = await collect_members(bot, cid)
        except Exception:
            logging.exception("bot could not list members")
    if not users:
        return await note_msg.edit(bad("Couldn't get the member list. Make the assistant account an admin."))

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
                    if sender is bot:
                        break
                    sender = bot  # assistant can't post here: retry this batch with the bot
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
MUSIC_CB = (r"^(noop|pause|resume|replay|skip|stop|autoplay|queue|back30|fwd30|loop|shuffle|mfx|mset|mmain"
            r"|djonly|talk|fx:\w+)$")


@bot.on_callback_query(filters.regex(MUSIC_CB))
async def buttons(_, cb):
    chat_id, data, uid = cb.message.chat.id, cb.data, cb.from_user.id
    q = queues.get(chat_id, [])
    if data == "noop":
        return await cb.answer(progress_text(q[0], chat_id in paused) if q else "Nothing playing")
    if data == "queue":
        return await cb.answer("\n".join(f"{i}. {t['title'][:30]}" for i, t in enumerate(q[:6]))[:200]
                               or "Queue is empty", show_alert=True)
    if not q or cb.message.id != q[0].get("msg_id"):
        return await cb.answer("This card is old.", show_alert=True)
    if data in ("djonly", "talk"):
        if not (uid in OWNERS or await is_admin(bot, chat_id, uid)):
            return await cb.answer("Admins only.", show_alert=True)
    elif data not in ("mfx", "mset", "mmain") and not await can_control(chat_id, uid):
        return await cb.answer("Only admins can control music here.", show_alert=True)
    t, toast = q[0], None
    if data == "skip":
        await cb.answer("⏭ Next")
        return await do_skip(chat_id)
    if data == "stop":
        await cb.answer("⏹ Stopped")
        return await do_stop(chat_id)
    try:
        await cb.answer()
    except Exception:
        pass
    if data == "pause":
        await call.pause(chat_id)
        mark_pause(chat_id, True)
    elif data == "resume":
        await call.resume(chat_id)
        mark_pause(chat_id, False)
    elif data == "replay":
        async with lock_for(chat_id):
            await start_stream(chat_id)
    elif data in ("back30", "fwd30"):
        await seek(chat_id, -30 if data == "back30" else 30)
    elif data.startswith("fx:") and data[3:] in FX:
        pos = elapsed(t, chat_id in paused)  # measure before the speed changes
        effects[chat_id] = data[3:]
        if t.get("duration"):
            async with lock_for(chat_id):
                if is_current(chat_id, t):
                    await start_stream(chat_id, pos)
    elif data == "loop":
        loop_on.symmetric_difference_update({chat_id})
    elif data == "autoplay":
        autoplay_off.symmetric_difference_update({chat_id})
    elif data == "shuffle":
        rest = q[1:]
        random.shuffle(rest)
        q[1:] = rest
    elif data in ("djonly", "talk"):
        key, default = ("djonly", False) if data == "djonly" else ("chatbot", True)
        db.put(chat_id, "set", key, not db.get(chat_id, "set", key, default))
    elif data in ("mfx", "mset", "mmain"):
        t["menu"] = {"mfx": "fx", "mset": "set", "mmain": None}[data]
    if is_current(chat_id, t):
        try:
            await cb.message.edit_reply_markup(controls(chat_id, t))
        except Exception:
            pass


@call.on_update()
async def on_update(_, update: Update):
    if isinstance(update, ChatUpdate):
        if update.status & ChatUpdate.Status.LEFT_CALL:  # kicked, left or voice chat closed
            stop_progress(update.chat_id)
            queues.pop(update.chat_id, None)
            paused.discard(update.chat_id)
        return
    if not isinstance(update, StreamEnded):
        return
    chat_id = update.chat_id
    q = queues.get(chat_id)
    if q and time.time() - q[0].get("started", 0) < 3:
        return  # late or duplicate event from the stream we just replaced
    if q and chat_id in loop_on:
        async with lock_for(chat_id):
            try:
                await start_stream(chat_id)
                return
            except Exception:
                logging.exception("loop failed")
    await do_skip(chat_id)


# ═════════════════ card ═════════════════
_DIR = "/usr/share/fonts/truetype/dejavu/"


def font(size, bold=False):
    try:
        return ImageFont.truetype(_DIR + ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"), size)
    except OSError:
        return ImageFont.load_default(size)


def accent_of(art):
    """Bright accent colour taken from the cover (purple hues are shifted to blue)."""
    small = art.resize((40, 40))
    best = max((colorsys.rgb_to_hsv(*(c / 255 for c in px)) for px in small.getdata()),
               key=lambda h: h[1] * h[2])
    hue = best[0] if best[1] > 0.25 else 0.52
    if 0.68 <= hue <= 0.94:
        hue = 0.58
    return tuple(int(c * 255) for c in colorsys.hsv_to_rgb(hue, 0.65, 1.0))


def wrap(d, text, fnt, width, lines=2):
    words, out, cur = (text or "").split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if d.textlength(trial, font=fnt) <= width or not cur:
            cur = trial
        else:
            out.append(cur)
            cur = w
    out.append(cur)
    cut = len(out) > lines
    out = out[:lines]
    for i, line in enumerate(out):
        tail = "…" if cut and i == lines - 1 else ""
        while line and d.textlength(line + tail, font=fnt) > width:
            line, tail = line[:-1], "…"
        out[i] = line + tail
    return out


def make_card_image(art_bytes, title, artist, duration_text, brand="Zyro", effect="Original"):
    W, H = 1280, 720
    try:
        art = Image.open(io.BytesIO(art_bytes)).convert("RGB")
    except Exception:
        art = Image.new("RGB", (640, 640), (25, 60, 80))
    if art.size == (480, 360):  # YouTube black bars
        art = art.crop((0, 45, 480, 315))
    accent = accent_of(art)

    bg = art.resize((W, H)).filter(ImageFilter.GaussianBlur(40)).convert("RGBA")
    bg = Image.alpha_composite(bg, Image.new("RGBA", (W, H), (8, 14, 24, 165)))
    panel = Image.new("RGBA", (W, H))
    ImageDraw.Draw(panel).rounded_rectangle((45, 90, W - 45, H - 90), 48, fill=(10, 16, 28, 190),
                                            outline=(255, 255, 255, 45), width=2)
    bg = Image.alpha_composite(bg, panel)

    side = min(art.size)
    left, top = (art.width - side) // 2, (art.height - side) // 2
    cover = art.crop((left, top, left + side, top + side)).resize((440, 440))
    mask = Image.new("L", cover.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 439, 439), 36, fill=255)
    bg.paste(cover, (95, 140), mask)

    d = ImageDraw.Draw(bg)
    x, right = 590, W - 95
    d.text((x, 150), "NOW PLAYING", font=font(28, True), fill=accent)
    y = 205
    for line in wrap(d, title, font(50, True), right - x):
        d.text((x, y), line, font=font(50, True), fill="white")
        y += 64
    d.text((x, y + 12), wrap(d, artist, font(32), right - x, 1)[0], font=font(32), fill=(190, 200, 215))

    d.rounded_rectangle((x, 445, right, 455), 5, fill=(70, 80, 100))
    d.rounded_rectangle((x, 445, x + 40, 455), 5, fill=accent)
    d.ellipse((x + 28, 438, x + 52, 462), fill="white")
    d.text((x, 475), "00:00", font=font(26), fill=(210, 215, 225))
    d.text((right - d.textlength(duration_text, font=font(26)), 475), duration_text,
           font=font(26), fill=(210, 215, 225))
    d.text((x, 535), f"FX: {effect}", font=font(26), fill=(190, 200, 215))
    d.text((right - d.textlength(brand, font=font(34, True)), 530), brand, font=font(34, True), fill=accent)

    out = io.BytesIO()
    bg.convert("RGB").save(out, "JPEG", quality=92)
    out.seek(0)
    out.name = "card.jpg"
    return out


# ═════════════════ fun ═════════════════
COLORS = {"R": (222, 50, 55), "G": (35, 160, 85), "B": (35, 105, 215), "Y": (238, 180, 20), "W": (28, 30, 40)}
LABEL = {"Skip": "SKIP", "Rev": "⇄", "Wild": "WILD", "+4": "+4", "+2": "+2"}
_tasks = set()


def _file(img, name, fmt, **kw):
    out = io.BytesIO()
    img.save(out, fmt, **kw)
    out.seek(0)
    out.name = name
    return out


def card_sticker(card, color=None):
    """One UNO-style card as a sticker. `color` is the colour chosen for a wild card."""
    img = Image.new("RGBA", (360, 512))
    d = ImageDraw.Draw(img)
    base, value = COLORS[card[0]], LABEL.get(card[1:], card[1:])
    d.rounded_rectangle((4, 4, 355, 507), 44, fill="white")
    d.rounded_rectangle((22, 22, 337, 489), 30, fill=base)
    d.polygon([(180, 90), (310, 256), (180, 422), (50, 256)], fill="white")
    if card[0] == "W":
        for i, c in enumerate("RGBY"):
            x = 66 + i * 62
            d.ellipse((x, 434, x + 44, 478), fill=COLORS[c], outline="white", width=4)
    d.text((180, 256), value, font=font(160 if len(value) == 1 else 100 if len(value) == 2 else 60, True),
           fill=COLORS[color or card[0]], anchor="mm")
    d.text((44, 66), value, font=font(38, True), fill="white", anchor="lm")
    return _file(img, "card.webp", "WEBP")


async def _later(msg, secs):
    await asyncio.sleep(secs)
    try:
        await msg.delete()
    except Exception:
        pass


SLOTS = (["uno_start", "ludo_start", "ttt_start", "uno_win", "ludo_win", "ttt_win", "ttt_draw",
          "ludo_capture", "word_win"] + [f"dice{i}" for i in range(1, 7)])


async def gif(bot, chat, slot, secs=15):
    """Send the owner's file for this event, if one was added. Removed again after `secs`."""
    item = db.get(0, "gif", slot)
    if not item:
        return
    try:
        method, param = SENDERS[item["type"]]
        msg = await getattr(bot, method)(chat, **{param: item["file_id"]})
        task = asyncio.create_task(_later(msg, secs))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception as e:
        print(f"[gif] {slot}: {e!r}")


async def file_cmd(_, m):
    if not m.from_user or m.from_user.id not in OWNERS:
        return await m.reply(bad("Only the bot owner can manage files. Check OWNER_ID."))
    command = m.command[0].lower().split("@")[0]
    if command == "files":
        added = db.items(0, "gif")
        lines = "\n".join(f"{'✅' if s in added else '▫️'} <code>{s}</code>" for s in SLOTS)
        pics = ", ".join(f"/{n}" for n in sorted(db.items(0, "cmdpic"))) or "none"
        return await m.reply(M("Game Files", "{l}\n\nCommand pictures: {p}", "📁", l=lines, p=pics))
    slot = m.command[1].lower().lstrip("/") if len(m.command) > 1 else ""
    if not re.fullmatch(r"[a-z0-9_]+", slot):
        return await m.reply(M("Usage", "Reply to a photo with /{c} name\n\nUse a command name "
                               "(auction, uno, ludo) or an event: {s}", "📌",
                               c=command, s=", ".join(SLOTS)))
    ns = "gif" if slot in SLOTS else "cmdpic"
    if command == "delfile":
        removed = db.delete(0, ns, slot)
        return await m.reply(ok("Removed." if removed else "Nothing was added there."))
    kind, file_id = media_of(m)
    if not kind and m.reply_to_message:
        kind, file_id = media_of(m.reply_to_message)
    allowed = ("animation", "video", "photo") + (("sticker",) if ns == "gif" else ())
    if kind not in allowed:
        return await m.reply(bad("Reply to a photo, GIF or video."))
    db.put(0, ns, slot, {"type": kind, "file_id": file_id})
    await m.reply(ok("Saved for {s}", s=slot))


# ───────── auto-approve join requests ─────────
@admin_only("can_invite_users")
async def autoapprove_cmd(_, m):
    on = parse_bool(m.command[1]) if len(m.command) > 1 else None
    if on is None:
        state = "on" if db.get(m.chat.id, "set", "autoapprove", False) else "off"
        return await m.reply(note(f"Auto-approve is {state}. Use /autoapprove on or off."))
    db.put(m.chat.id, "set", "autoapprove", on)
    await m.reply(ok(f"Auto-approve turned {'on' if on else 'off'}."))


async def join_request(c, req):
    chat = req.chat.id
    if not db.get(chat, "set", "autoapprove", False):
        return
    if db.get(chat, "set", "raid_until", 0) > time.time():  # leave requests pending during a raid
        return
    try:
        await c.approve_chat_join_request(chat, req.from_user.id)
    except Exception as e:  # noqa: BLE001
        print(f"[autoapprove] {e!r}")


def register_files(app):
    app.add_handler(MessageHandler(autoapprove_cmd, filters.command("autoapprove")))
    app.add_handler(ChatJoinRequestHandler(join_request))
    app.add_handler(MessageHandler(file_cmd, filters.command(["addfile", "delfile", "files"])))


async def sticker(bot, chat, g, card, color=None):
    """Show the card on the table, replacing the previous one."""
    try:
        msg = await bot.send_sticker(chat, card_sticker(card, color))
        if g.get("sticker"):
            await bot.delete_messages(chat, g["sticker"])
        g["sticker"] = msg.id
    except Exception as e:
        print(f"[fun] sticker: {e!r}")


# ═════════════════ games ═════════════════
games = {}   # (chat, kind) -> game
MAX = {"uno": 8, "ludo": 4, "ttt": 2}
NAMES = {"uno": "UNO", "ludo": "Ludo", "ttt": "Tic-Tac-Toe"}
DOT = {"R": "🔴", "G": "🟢", "B": "🔵", "Y": "🟡", "W": "⚫"}

# ───────── UNO rules ─────────
def uno_deck():
    d = []
    for c in "RGBY":
        d.append(c + "0")
        d += [c + v for v in ["1", "2", "3", "4", "5", "6", "7", "8", "9", "Skip", "Rev", "+2"]] * 2
    d += ["WWild", "W+4"] * 4
    random.shuffle(d)
    return d


def uno_new(players):
    deck = uno_deck()
    hands = {p: [deck.pop() for _ in range(7)] for p in players}
    i = next(i for i, c in enumerate(deck) if c[1:].isdigit())
    top = deck.pop(i)
    return {"deck": deck, "hands": hands, "top": top, "color": top[0], "turn": 0, "dir": 1}


def uno_can(g, card):
    return card[0] == "W" or card[0] == g["color"] or card[1:] == g["top"][1:]


def uno_draw(g, p, n):
    for _ in range(n):
        if not g["deck"]:
            g["deck"] = uno_deck()
        g["hands"][p].append(g["deck"].pop())


def uno_next(g, order, steps=1):
    g["turn"] = (g["turn"] + g["dir"] * steps) % len(order)


def uno_play(g, order, idx, color=None):
    p = order[g["turn"]]
    card = g["hands"][p].pop(idx)
    g["top"], g["color"] = card, color or card[0]
    if not g["hands"][p]:
        return True
    v, steps = card[1:], 1
    if v == "Rev":
        g["dir"] *= -1
        steps = 2 if len(order) == 2 else 1
    elif v == "Skip":
        steps = 2
    elif v in ("+2", "+4"):
        uno_draw(g, order[(g["turn"] + g["dir"]) % len(order)], int(v[1]))
        steps = 2
    uno_next(g, order, steps)
    return False

# ───────── Ludo rules and board ─────────
PATH = ([(x, 6) for x in range(1, 6)] + [(6, y) for y in range(5, -1, -1)] + [(7, 0)]
        + [(8, y) for y in range(6)] + [(x, 6) for x in range(9, 15)] + [(14, 7)]
        + [(x, 8) for x in range(14, 8, -1)] + [(8, y) for y in range(9, 15)] + [(7, 14)]
        + [(6, y) for y in range(14, 8, -1)] + [(x, 8) for x in range(5, -1, -1)] + [(0, 7), (0, 6)])
HOME = [[(x, 7) for x in range(1, 7)], [(7, y) for y in range(1, 7)],
        [(x, 7) for x in range(13, 7, -1)], [(7, y) for y in range(13, 7, -1)]]
BASE = [(0, 0), (9, 0), (9, 9), (0, 9)]
SAFE = {0, 8, 13, 21, 26, 34, 39, 47}
RGB = [(220, 55, 55), (40, 160, 80), (235, 180, 30), (45, 110, 220)]
ICON = ["🔴", "🟢", "🟡", "🔵"]


def ludo_movable(tokens, dice):
    return [i for i, p in enumerate(tokens) if (p < 0 and dice == 6) or (0 <= p and p + dice <= 56)]


def ludo_move(g, seat, i, dice):
    """Move a token; returns True if it captured."""
    t = g["tokens"][seat]
    t[i] = 0 if t[i] < 0 else t[i] + dice
    if t[i] > 50:
        return False
    cell, hit = (seat * 13 + t[i]) % 52, False
    if cell not in SAFE:
        for other, toks in g["tokens"].items():
            for j, p in enumerate(toks):
                if other != seat and 0 <= p <= 50 and (other * 13 + p) % 52 == cell:
                    toks[j], hit = -1, True
    return hit


def ludo_image(g):
    S = 60
    img = Image.new("RGB", (15 * S, 15 * S), "white")
    d = ImageDraw.Draw(img)

    def box(c, fill):
        d.rectangle((c[0] * S, c[1] * S, (c[0] + 1) * S, (c[1] + 1) * S), fill=fill, outline=(120, 120, 120), width=2)

    for i, c in enumerate(PATH):
        box(c, RGB[i // 13] if i % 13 == 0 else (205, 205, 205) if i in SAFE else "white")
    for seat in range(4):
        for c in HOME[seat]:
            box(c, RGB[seat])
        x, y = BASE[seat]
        d.rounded_rectangle((x * S, y * S, (x + 6) * S, (y + 6) * S), 30, fill=RGB[seat])
        d.rounded_rectangle(((x + 1) * S, (y + 1) * S, (x + 5) * S, (y + 5) * S), 20, fill="white")
    d.rectangle((6 * S + 60, 6 * S + 60, 9 * S - 60, 9 * S - 60), fill=(40, 40, 50))
    used = {}
    for seat, toks in g["tokens"].items():
        for i, p in enumerate(toks):
            if p < 0:
                x, y = BASE[seat]
                cx, cy = (x + 2 + 2 * (i % 2)) * S, (y + 2 + 2 * (i // 2)) * S
            else:
                col, row = PATH[(seat * 13 + p) % 52] if p <= 50 else HOME[seat][p - 51]
                n = used.get((col, row), 0)
                used[(col, row)] = n + 1
                cx, cy = col * S + 30 + (n % 3) * 8, row * S + 30 + (n // 3) * 8
            d.ellipse((cx - 23, cy - 23, cx + 23, cy + 23), fill=RGB[seat], outline=(20, 20, 20), width=4)
            d.text((cx, cy), str(i + 1), font=font(24, True), fill="white", anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG")
    out.seek(0)
    out.name = "ludo.png"
    return out

# ───────── shared lobby ─────────
def names(g):
    return ", ".join(esc(g["names"][p]) for p in g["players"])


def lobby(chat, kind, g):
    return (M(f"{NAMES[kind]} Lobby", "Players: {p}\nTap Join, then Start (2 or more players).", "🎮", p=names(g)),
            KB([[B("Join", f"g|{kind}|join", style="success"), B("Start", f"g|{kind}|start", style="primary")],
                [B("Cancel", f"g|{kind}|end", style="danger")]]))


async def new_game(c, m):
    kind, chat, u = m.command[0].lower(), m.chat.id, m.from_user
    if not u:
        return
    if (chat, kind) in games:
        return await m.reply_text(bad(f"{NAMES[kind]} is already running. /endgame to stop it."))
    g = games[(chat, kind)] = {"players": [u.id], "names": {u.id: u.first_name or "Player"},
                               "host": u.id, "on": False, "lock": asyncio.Lock()}
    text, kb = lobby(chat, kind, g)
    await m.reply_text(text, reply_markup=kb)


async def end_game(c, m):
    admin = await msg_is_admin(c, m)
    mine = [k for k, g in games.items()
            if k[0] == m.chat.id and (admin or (m.from_user and g["host"] == m.from_user.id))]
    for k in mine:
        games.pop(k)
    await m.reply_text(M("Games", "Stopped {n} game(s).", "🛑", n=len(mine)))

# ───────── views ─────────
def uno_public(g):
    u = g["u"]
    counts = "\n".join(f"{esc(g['names'][p])}: {len(u['hands'][p])} cards" for p in g["players"])
    return M("UNO", "Top card: {c}\nColour: {col}\nTurn: {t}\n\n{n}\n\nPlay your cards in my DM.", "🃏",
             c=f"{DOT[u['top'][0]]} {u['top'][1:]}", col=DOT[u["color"]],
             t=esc(g["names"][g["players"][u["turn"]]]), n=counts)


def uno_kb(c, chat):
    return KB([[B("🃏 Play in my DM", url=f"https://t.me/{c.me.username}", style="success")],
               [B("👀 My cards", f"g|uno|see|{chat}", style="primary"),
                B("➕ Draw", f"g|uno|d|{chat}", style="danger")]])


async def uno_hand(c, chat, g, p, fresh=False):
    u = g["u"]
    mine = g["players"][u["turn"]] == p
    btns = [B(f"{DOT[x[0]]} {x[1:]}", f"g|uno|p|{chat}|{i}", raw=True) for i, x in enumerate(u["hands"][p])]
    rows = grid(btns, 3) + [[B("➕ Draw a card", f"g|uno|d|{chat}", style="primary")]]
    text = M("Your Turn! Tap a card" if mine else "Your Cards", "Top: {c}  Colour: {col}", "🃏",
             c=f"{DOT[u['top'][0]]} {u['top'][1:]}", col=DOT[u["color"]])
    try:
        old = g["dm"].get(p)
        if old and not fresh:
            await c.edit_message_text(p, old, text, reply_markup=KB(rows))
            return
        if old:  # a new message notifies the player; editing does not
            await safe_delete_id(c, p, old)
        g["dm"][p] = (await c.send_message(p, text, reply_markup=KB(rows))).id
    except Exception as e:
        print(f"[uno] hand for {p}: {e!r}")


async def safe_delete_id(c, chat, msg_id):
    try:
        await c.delete_messages(chat, msg_id)
    except Exception:
        pass


async def uno_announce(c, chat, g):
    """Tell the group whose turn it is and refresh every hand."""
    current = g["players"][g["u"]["turn"]]
    for p in g["players"]:
        await uno_hand(c, chat, g, p, fresh=p == current)
    if g.get("turn_msg"):
        await safe_delete_id(c, chat, g["turn_msg"])
    msg = await c.send_message(chat, M("Your Turn", "{u}, it's your turn!\nOpen my DM and tap a card to play.", "👉",
                                       u=mention(current, g["names"][current])), reply_markup=uno_kb(c, chat))
    g["turn_msg"] = msg.id


async def uno_refresh(c, chat, g):
    try:
        await c.edit_message_text(chat, g["msg"], uno_public(g), reply_markup=uno_kb(c, chat))
    except Exception as e:
        print(f"[uno] table: {e!r}")
    await uno_announce(c, chat, g)


def ludo_view(g, note=""):
    seat = g["seats"][g["turn"]]
    who = g["names"][g["players"][g["turn"]]]
    cap = M("Ludo", "{note}\nTurn: {i} {w}{d}", "🎲", note=esc(note), i=ICON[seat], w=esc(who),
            d=f"\nDice: {g['dice']}. Pick a token." if g["dice"] else "")
    if g["dice"]:
        row = [B(f"Token {i + 1}", f"g|ludo|m|{i}", style="success")
               for i in ludo_movable(g["tokens"][seat], g["dice"])]
        return cap, KB(grid(row, 2))
    return cap, KB([[B("🎲 Roll dice", "g|ludo|roll", style="primary")]])


def ttt_view(g, note=None):
    cells = [B(x or "·", f"g|ttt|{i}", raw=True, style={"❌": "danger", "⭕": "primary"}.get(x))
             for i, x in enumerate(g["board"])]
    turn = esc(g["names"][g["players"][g["turn"]]])
    return (M("Tic-Tac-Toe", "{n}", "⭕", n=note or f"Turn: {turn} {'❌⭕'[g['turn']]}"), KB(grid(cells, 3)))


def ttt_winner(b):
    for a, x, y in ((0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6)):
        if b[a] and b[a] == b[x] == b[y]:
            return b[a]
    return None

# ───────── callbacks ─────────
async def start_game(c, cb, kind, g):
    chat = cb.message.chat.id
    await gif(c, chat, f"{kind}_start", secs=10)
    if kind == "uno":
        g["dm"] = {}
        g["u"] = uno_new(g["players"])
        g["msg"] = cb.message.id
        await cb.message.edit_text(uno_public(g), reply_markup=uno_kb(c, chat))
        await sticker(c, chat, g, g["u"]["top"])
        await uno_announce(c, chat, g)
    elif kind == "ludo":
        g["seats"] = [0, 2] if len(g["players"]) == 2 else list(range(len(g["players"])))
        g.update(tokens={s: [-1] * 4 for s in g["seats"]}, turn=0, dice=None)
        cap, kb = ludo_view(g, "Roll a 6 to leave base.")
        await c.send_photo(chat, ludo_image(g), caption=cap, reply_markup=kb)
        await cb.message.delete()
    else:
        g.update(board=[""] * 9, turn=0)
        text, kb = ttt_view(g)
        await cb.message.edit_text(text, reply_markup=kb)


async def on_button(c, cb):
    parts = cb.data.split("|")
    kind, act, uid = parts[1], parts[2], cb.from_user.id
    # UNO hand buttons live in private chat and carry the group id
    chat = int(parts[3]) if kind == "uno" and act in ("p", "d", "w", "see") else cb.message.chat.id
    g = games.get((chat, kind))
    if not g:
        return await cb.answer("This game has ended.", show_alert=True)
    async with g["lock"]:
        if games.get((chat, kind)) is not g:
            return await cb.answer("This game has ended.")
        if act == "end":
            if uid != g["host"] and not await is_admin(c, chat, uid):
                return await cb.answer("Only the host or an admin can cancel.", show_alert=True)
            games.pop((chat, kind))
            return await cb.message.edit_text(M("Game Cancelled", "", "🛑"))
        if act == "join":
            if g["on"] or uid in g["players"] or len(g["players"]) >= MAX[kind]:
                return await cb.answer("You can't join this one.", show_alert=True)
            if kind == "uno":
                try:
                    await c.send_message(uid, "You joined UNO. Your cards will arrive here.")
                except Exception:
                    return await cb.answer("Open my private chat, press Start, then Join again.", show_alert=True)
            g["players"].append(uid)
            g["names"][uid] = cb.from_user.first_name or "Player"
            text, kb = lobby(chat, kind, g)
            await cb.message.edit_text(text, reply_markup=kb)
            return await cb.answer("Joined")
        if act == "start":
            if g["on"] or uid != g["host"] or len(g["players"]) < 2:
                return await cb.answer("The host starts once 2+ players joined.", show_alert=True)
            try:
                await start_game(c, cb, kind, g)
            except Exception as e:
                games.pop((chat, kind))
                print(f"[games] start {kind}: {e!r}")
                return await cb.answer("Couldn't start. Everyone must press Start in my private chat.", show_alert=True)
            g["on"] = True
            return await cb.answer()
        if not g["on"]:
            return await cb.answer("Not started yet.")
        if kind == "uno" and act == "see":
            hand = g["u"]["hands"].get(uid)
            cards = ", ".join(f"{DOT[x[0]]}{x[1:]}" for x in hand or [])
            return await cb.answer(cards[:200] if hand else "You're not in this game.", show_alert=True)
        turn = g["u"]["turn"] if kind == "uno" else g["turn"]
        if uid != g["players"][turn]:
            return await cb.answer("Not your turn.")
        if kind == "uno":
            await uno_action(c, cb, chat, g, act, parts)
        elif kind == "ludo":
            await ludo_action(c, cb, chat, g, act, parts)
        else:
            await ttt_action(c, cb, chat, g, int(act))


async def uno_action(c, cb, chat, g, act, parts):
    u, order = g["u"], g["players"]
    p = order[u["turn"]]
    if act == "d":
        uno_draw(u, p, 1)
        uno_next(u, order)
    else:
        idx, hand = int(parts[4]), u["hands"][p]
        if idx >= len(hand) or not uno_can(u, hand[idx]):
            return await cb.answer("You can't play that card.", show_alert=True)
        if act == "p" and hand[idx][0] == "W":
            row = [B(DOT[x], f"g|uno|w|{chat}|{idx}|{x}", raw=True) for x in "RGBY"]
            await cb.message.edit_reply_markup(KB([row]))
            return await cb.answer("Choose a colour")
        won = uno_play(u, order, idx, parts[5] if act == "w" else None)
        await sticker(c, chat, g, u["top"], u["color"])
        if won:
            games.pop((chat, "uno"))
            if g.get("turn_msg"):
                await safe_delete_id(c, chat, g["turn_msg"])
            win = M("UNO Winner", "{w} played their last card!", "🏆", w=esc(g["names"][p]))
            await c.edit_message_text(chat, g["msg"], win)
            await c.send_message(chat, win)
            await gif(c, chat, "uno_win", secs=60)
            return await cb.message.edit_text(M("You Won", "", "🏆"))
    await cb.answer()
    await uno_refresh(c, chat, g)


async def ludo_action(c, cb, chat, g, act, parts):
    seat = g["seats"][g["turn"]]
    name = g["names"][g["players"][g["turn"]]]
    note, token = "", None
    if act == "roll" and not g["dice"]:
        g["dice"] = random.randint(1, 6)
        await gif(c, cb.message.chat.id, f"dice{g['dice']}", secs=6)
        can = ludo_movable(g["tokens"][seat], g["dice"])
        if not can:
            note = f"{name} rolled {g['dice']}. No move."
            g["dice"] = None
            g["turn"] = (g["turn"] + 1) % len(g["players"])
        elif len(can) == 1:
            token = can[0]
    elif act == "m" and g["dice"]:
        token = int(parts[3])
        if token not in ludo_movable(g["tokens"][seat], g["dice"]):
            return await cb.answer("That token can't move.")
    else:
        return await cb.answer()
    if token is not None:
        dice, g["dice"] = g["dice"], None
        hit = ludo_move(g, seat, token, dice)
        note = f"{name} rolled {dice}." + (" Captured a token!" if hit else "")
        if hit:
            await gif(c, chat, "ludo_capture")
        if all(p == 56 for p in g["tokens"][seat]):
            games.pop((chat, "ludo"))
            await cb.message.edit_media(InputMediaPhoto(ludo_image(g), caption=M(
                "Ludo Winner", "{w} wins!", "🏆", w=esc(name))))
            await gif(c, chat, "ludo_win", secs=60)
            return await cb.answer("You won!")
        if dice != 6 and not hit:
            g["turn"] = (g["turn"] + 1) % len(g["players"])
    cap, kb = ludo_view(g, note)
    await cb.answer()
    await cb.message.edit_media(InputMediaPhoto(ludo_image(g), caption=cap), reply_markup=kb)


async def ttt_action(c, cb, chat, g, i):
    if g["board"][i]:
        return await cb.answer("Taken")
    g["board"][i] = "❌⭕"[g["turn"]]
    note = None
    if ttt_winner(g["board"]):
        note = f"{esc(g['names'][g['players'][g['turn']]])} wins! 🏆"
    elif all(g["board"]):
        note = "Draw!"
    if note:
        games.pop((chat, "ttt"))
    else:
        g["turn"] ^= 1
    text, kb = ttt_view(g, note)
    await cb.answer()
    await cb.message.edit_text(text, reply_markup=kb)
    if note:
        await gif(c, chat, "ttt_draw" if note == "Draw!" else "ttt_win")


async def menu(c, m):
    await m.reply_text(M("Games", "/uno – card game (2-8)\n/ludo – board game (2-4)\n/ttt – Tic-Tac-Toe\n/new4 /new5 /new6 – word seek (/endword)\n/c4 – Connect Four\n/rps – Rock Paper Scissors\n/hangman, /math, /guess\n/dice /dart /basket /football /bowling /slot\n"
                         "/word – guess the word\n/top – diamond leaders\n/endgame – stop games", "🎮"))


def register_games(app):
    app.add_handler(MessageHandler(new_game, filters.command(["uno", "ludo", "ttt"]) & filters.group))
    app.add_handler(MessageHandler(end_game, filters.command("endgame") & filters.group))
    app.add_handler(MessageHandler(menu, filters.command("games")))
    app.add_handler(CallbackQueryHandler(on_button, filters.regex(r"^g\|")))


# ═════════════════ wordgame ═════════════════
ROUND, GAP, PRIZE = 600, 7200, 10
WORDS = """action augmented propriety journey harmony lantern whisper blossom captain diamond
eclipse fortune galaxy horizon island jungle kingdom library monsoon nectar orchestra pyramid
quantum rainbow sapphire thunder umbrella victory wizard zenith adventure balance courage
dolphin emerald festival glacier harvest imagine jasmine kettle leopard miracle nostalgia
opinion penguin quarrel reflect sincere triumph unique voyage warrior champion stadium""".split()
rounds = {}   # chat -> {word, msg_id, timer}
_loops = {}


def picture(text):
    img = Image.new("RGB", (1000, 560), (14, 18, 28))
    d = ImageDraw.Draw(img)
    for base, flip in ((70, 1), (930, -1)):
        for off, col in ((0, (20, 120, 140)), (22 * flip, (80, 200, 200)), (44 * flip, (225, 245, 240))):
            pts = [(base - off + 30 * math.sin(y / 60), y) for y in range(-20, 581, 10)]
            d.line(pts, fill=col, width=26, joint="curve")
    size = 90
    while d.textlength(text, font=font(size, True)) > 680:
        size -= 4
    d.text((500, 280), text, font=font(size, True), fill="white", anchor="mm")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=92)
    out.seek(0)
    out.name = "word.jpg"
    return out


async def finish(bot, chat, r, caption):
    try:
        await bot.edit_message_media(chat, r["msg_id"], InputMediaPhoto(picture(r["word"]), caption=caption))
    except Exception:
        await bot.send_message(chat, caption)


async def expire(bot, chat, r):
    await asyncio.sleep(ROUND)
    if rounds.get(chat) is r:
        del rounds[chat]
        await finish(bot, chat, r, M("Time's up!", "Nobody found the word in time.\n🔑 The word was {w}\n"
                                     "💎 A new word drops in about 2 hours.", "⌛", w=r["word"]))


async def start_round(bot, chat):
    if chat in rounds:
        return False
    word = random.choice(WORDS).upper()
    mixed = word
    while mixed == word:
        mixed = "".join(random.sample(word, len(word)))
    r = rounds[chat] = {"word": word, "msg_id": None}
    try:
        msg = await bot.send_photo(chat, picture(" ".join(mixed)), caption=M(
            "Guess the word!", "Unscramble it. First correct answer in 10 minutes wins {p} 💎", "🧠", p=PRIZE))
    except Exception:
        rounds.pop(chat, None)
        raise
    r["msg_id"] = msg.id
    r["timer"] = asyncio.create_task(expire(bot, chat, r))
    return True


async def guess(c, m):
    r = rounds.get(m.chat.id)
    if not r or not r["msg_id"] or not m.from_user or m.text.strip().upper() != r["word"]:
        return
    rounds.pop(m.chat.id)
    r["timer"].cancel()
    u = m.from_user
    score = db.get(m.chat.id, "diamonds", str(u.id), {"pts": 0})
    score = {"name": u.first_name or "user", "pts": score["pts"] + PRIZE}
    db.put(m.chat.id, "diamonds", str(u.id), score)
    await finish(c, m.chat.id, r, M("We have a winner!", "{u} guessed {w} and won {p} 💎\nTotal: {t} 💎", "🏆",
                                    u=mention(u.id, u.first_name), w=r["word"], p=PRIZE, t=score["pts"]))
    await gif(c, m.chat.id, "word_win")
    m.stop_propagation()


async def _loop(bot, chat):
    while True:
        try:
            await start_round(bot, chat)
        except Exception as e:
            print(f"[word] {chat}: {e!r}")
        await asyncio.sleep(GAP)


def _schedule(bot, chat, on):
    task = _loops.pop(chat, None)
    if task:
        task.cancel()
    if on:
        _loops[chat] = asyncio.create_task(_loop(bot, chat))
    chats = set(db.get(0, "wordgame", "chats", []))
    chats = chats | {chat} if on else chats - {chat}
    db.put(0, "wordgame", "chats", list(chats))


def start_schedules(bot):
    for chat in db.get(0, "wordgame", "chats", []):
        _loops[chat] = asyncio.create_task(_loop(bot, chat))


@admin_only()
async def wordgame_cmd(c, m):
    arg = m.command[1].lower() if len(m.command) > 1 else ""
    if arg not in ("on", "off"):
        return await m.reply_text(bad("Use /wordgame on or /wordgame off"))
    _schedule(c, m.chat.id, arg == "on")
    await m.reply_text(ok(f"Word drops are {arg.upper()}"))


@admin_only()
async def word_cmd(c, m):
    if not await start_round(c, m.chat.id):
        await m.reply_text(bad("A round is already running."))


async def top(c, m):
    items = sorted(db.items(m.chat.id, "diamonds").values(), key=lambda x: -x["pts"])[:10]
    body = "\n".join(f"{i}. {esc(x['name'])} – {x['pts']} 💎" for i, x in enumerate(items, 1))
    await m.reply_text(M("Top Players", "{b}", "🏆", b=body or "No diamonds yet."))


def register_wordgame(app):
    app.add_handler(MessageHandler(wordgame_cmd, filters.command("wordgame") & filters.group))
    app.add_handler(MessageHandler(word_cmd, filters.command("word") & filters.group))
    app.add_handler(MessageHandler(top, filters.command(["top", "diamonds"]) & filters.group))
    app.add_handler(MessageHandler(guess, filters.group & filters.text), group=10)


# ═════════════════ chat ═════════════════
API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
MODEL = os.getenv("CHAT_MODEL", "claude-haiku-5-5")
PERSONA = (
    f"You are {BOT_NAME}, a Telegram bot with a girl persona: warm, cheerful, a bit teasing, like a good friend. "
    "Chat casually in 1-3 short sentences and reply in the user's language and style (English, Tamil, "
    "Tanglish, Hinglish...). Groups include people of all ages, so keep it clean: no sexual or romantic "
    "roleplay. If someone sincerely asks whether you are a real person, say you are a bot. "
    "You can mention /play for music and /uno, /ludo, /ttt for games. Never use heart emojis."
)
_history = {}  # (chat, user) -> recent turns
_last = {}
_NAME = re.compile(rf"\b{re.escape(BOT_NAME)}\b", re.I)


# Free replies used when there is no API key. First matching pattern wins.
FREE_REPLIES = [
    (r"(are|r) (you|u) (a )?(bot|real|human)|real ho|bot ho|nee bot", ["I'm a bot, Zyro. Still good company though 😄"]),
    (r"good ?night|gn|shubh ratri|iravu vanakkam", ["Good night! Sleep well 🌙", "GN! Sweet dreams ✨"]),
    (r"good ?morning|gm|kaalai vanakkam|suprabhat", ["Good morning! Have a great day ☀️", "GM! Chai or coffee first? ☕"]),
    (r"how (are|r) (you|u)|kaise ho|kaisi ho|kya haal|epdi iruk\w*|eppadi iruk\w*", ["I'm great! How about you? 😊", "All good here. Tum batao / nee sollu? 😄"]),
    (r"what.*(doing|up)|wassup|sup|kya kar\w*|enna pan\w*", ["Just waiting for someone fun to chat with 😎", "Playing DJ and referee. You? 🎧"]),
    (r"(your|ur) name|who (are|r) (you|u)|tum kaun|nee yaar", ["I'm Zyro, your group's friendly bot ✨"]),
    (r"saaptiya|sapt\w*|khana kha\w*|had (your )?(food|lunch|dinner)", ["Bots run on electricity 😄 Did you eat?"]),
    (r"bored|boring|bore", ["Let's fix that! Try /ludo, /uno or /new5 🎮"]),
    (r"song|music|gaana|paatu", ["Send /play with a song name and I'll put it on 🎵"]),
    (r"game|play|khel\w*|vilaiyad\w*", ["I'm in! Send /games to see them all 🎲"]),
    (r"thank\w*|thx|ty|nandri|shukriya|dhanyavad", ["Anytime! 😊", "You're welcome ✨"]),
    (r"sorry|sry", ["No worries at all 🙂"]),
    (r"bye|see (you|ya)|tata|poren|chalta hu\w*", ["Bye! Come back soon 👋"]),
    (r"sad|upset|feeling low|dukhi|kashtam", ["Sorry you're feeling that way. Want to talk to someone close, or listen to a song? 🌿"]),
    (r"joke", ["Why did the computer get cold? It left its Windows open 😄", "What do you call a fish with no eyes? A fsh 🐟"]),
    (r"h+i+|he+y+|hell?o+|namaste|vanakkam|yo", ["Hey! 👋 What's up?", "Hii! How's your day going? 😊", "Hello hello! ✨"]),
]
FREE_FALLBACK = ["Hmm, tell me more 🤔", "Accha! Then what? 👀", "I only know simple chat for now. Try /games or /play 😄"]


def free_reply(text):
    low = text.lower()
    for pattern, answers in FREE_REPLIES:
        if re.search(rf"\b(?:{pattern})\b", low):
            return random.choice(answers)
    return random.choice(FREE_FALLBACK)


async def ask(key, text):
    h = _history.setdefault(key, deque(maxlen=8))
    messages = list(h) + [{"role": "user", "content": text[:1000]}]
    while messages[0]["role"] != "user":
        messages.pop(0)
    headers = {"x-api-key": API_KEY, "anthropic-version": "2023-06-01"}
    body = {"model": MODEL, "max_tokens": 300, "system": PERSONA, "messages": messages}
    async with aiohttp.ClientSession() as s:
        async with s.post("https://api.anthropic.com/v1/messages", json=body, headers=headers,
                          timeout=aiohttp.ClientTimeout(total=30)) as r:
            data = await r.json()
            if r.status != 200:
                raise RuntimeError(data)
    reply = "".join(b.get("text", "") for b in data["content"] if b["type"] == "text").strip()
    if reply:
        h.extend([messages[-1], {"role": "assistant", "content": reply}])
    return reply


async def on_text(c, m):
    if not m.from_user or m.from_user.is_bot or m.text.startswith(("/", "#")):
        return
    if m.chat.type.name != "PRIVATE":
        if not db.get(m.chat.id, "set", "chatbot", True):
            return
        r = m.reply_to_message
        replied = r and r.from_user and r.from_user.id == c.me.id
        if not (replied or _NAME.search(m.text)):
            return
    key = (m.chat.id, m.from_user.id)
    if time.time() - _last.get(key, 0) < 3:
        return
    _last[key] = time.time()
    try:
        await c.send_chat_action(m.chat.id, ChatAction.TYPING)
        reply = await ask(key, m.text) if API_KEY else free_reply(m.text)
        if reply:
            await m.reply_text(esc(reply))
    except Exception as e:
        print(f"[chat] {e!r}")
        await m.reply_text(f"I couldn't reply: <code>{esc(str(e)[:250])}</code>")


@admin_only()
async def chatbot_cmd(c, m):
    arg = m.command[1].lower() if len(m.command) > 1 else ""
    on = arg == "on" if arg in ("on", "off") else not db.get(m.chat.id, "set", "chatbot", True)
    db.put(m.chat.id, "set", "chatbot", on)
    await m.reply_text(ok("Chat mode is " + ("ON" if on else "OFF")))


def register_chat(app):
    app.add_handler(MessageHandler(chatbot_cmd, filters.command("chatbot")))
    app.add_handler(MessageHandler(on_text, filters.text), group=11)


# ═════════════════ more games ═════════════════
mini = {}      # (chat, message_id) -> Connect Four / RPS state
typing = {}    # chat -> running typed game (hangman, math, number)
RPS = {"r": "🪨 Rock", "p": "📄 Paper", "s": "✂️ Scissors"}
HANG_WORDS = "elephant guitar pyramid volcano diamond rainbow captain library penguin chocolate".split()
DICE_GAMES = {"dice": "🎲", "dart": "🎯", "basket": "🏀", "football": "⚽", "bowling": "🎳", "slot": "🎰"}


def reward(chat, user, pts):
    score = db.get(chat, "diamonds", str(user.id), {"pts": 0})
    db.put(chat, "diamonds", str(user.id), {"name": user.first_name or "user", "pts": score["pts"] + pts})


def c4_wins(board, mark):
    for r in range(6):
        for col in range(7):
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                if all(0 <= r + dr * i < 6 and 0 <= col + dc * i < 7 and board[r + dr * i][col + dc * i] == mark
                       for i in range(4)):
                    return True
    return False


def c4_view(g, note):
    grid_text = "\n".join("".join(x or "⚪" for x in row) for row in g["board"]) + "\n1️⃣2️⃣3️⃣4️⃣5️⃣6️⃣7️⃣"
    cols = [B(str(i + 1), f"x|c4|{i}", raw=True, style="primary") for i in range(7)]
    return M("Connect Four", "{b}\n{n}", "🔵", b=grid_text, n=note), KB([cols[:4], cols[4:]])


async def c4_cmd(_, m):
    if not m.from_user:
        return
    g = {"board": [[""] * 7 for _ in range(6)], "players": [m.from_user.id],
         "names": [html.escape(m.from_user.first_name or "Player")], "turn": 0}
    text, kb = c4_view(g, f"{g['names'][0]} 🔴 starts. Second player: tap when it's your turn.")
    msg = await m.reply(text, reply_markup=kb)
    mini[(m.chat.id, msg.id)] = g


async def rps_cmd(_, m):
    kb = KB([[B(v, f"x|rps|{k}", raw=True, style=s) for (k, v), s in zip(RPS.items(), ("danger", "primary", "success"))]])
    msg = await m.reply(M("Rock Paper Scissors", "Two players, tap your choice. It stays hidden.", "✊"), reply_markup=kb)
    mini[(m.chat.id, msg.id)] = {"picks": {}}


async def mini_button(_, cb):
    _x, kind, arg = cb.data.split("|")
    key, u = (cb.message.chat.id, cb.message.id), cb.from_user
    g = mini.get(key)
    if not g:
        return await cb.answer("This game has ended.", show_alert=True)
    name = html.escape(u.first_name or "Player")
    if kind == "rps":
        if u.id in g["picks"]:
            return await cb.answer("You already chose.")
        g["picks"][u.id] = (name, arg)
        await cb.answer(f"You chose {RPS[arg]}")
        if len(g["picks"]) == 2:
            mini.pop(key, None)
            (an, a), (bn, b) = g["picks"].values()
            result = "Draw!" if a == b else f"{an if a + b in ('rs', 'pr', 'sp') else bn} wins! 🏆"
            await cb.message.edit_text(M("Result", "{r}", "✊", r=f"{an}: {RPS[a]}\n{bn}: {RPS[b]}\n{result}"))
        return
    if len(g["players"]) == 1 and u.id != g["players"][0]:
        if g["turn"] != 1:
            return await cb.answer("Wait for the first move.")
        g["players"].append(u.id)
        g["names"].append(name)
    if g["turn"] >= len(g["players"]) or u.id != g["players"][g["turn"]]:
        return await cb.answer("Not your turn.")
    col = int(arg)
    row = next((r for r in range(5, -1, -1) if not g["board"][r][col]), None)
    if row is None:
        return await cb.answer("That column is full.")
    mark = "🔴🟡"[g["turn"]]
    g["board"][row][col] = mark
    done = None
    if c4_wins(g["board"], mark):
        done = f"{name} wins! 🏆"
    elif all(g["board"][0]):
        done = "Draw!"
    g["turn"] ^= 1
    nxt = g["names"][g["turn"]] if g["turn"] < len(g["names"]) else "Second player"
    text, kb = c4_view(g, done or f"Turn: {nxt} {'🔴🟡'[g['turn']]}")
    if done:
        mini.pop(key, None)
    await cb.answer()
    await cb.message.edit_text(text, reply_markup=None if done else kb)


def hang_text(g):
    shown = " ".join(x if x in g["found"] else "_" for x in g["answer"])
    return f"<code>{shown}</code>\nLives: {g['lives']}\nType one letter or the whole word."


async def typed_cmd(_, m):
    chat_id, kind = m.chat.id, m.command[0].lower()
    old = typing.get(chat_id)
    if old and time.time() - old["at"] < 120:
        return await m.reply(bad("A game is already running here."))
    if kind == "hangman":
        g = {"answer": random.choice(HANG_WORDS), "found": set(), "lives": 6}
        body, pts = hang_text(g), 5
    elif kind == "math":
        a, b = random.randint(11, 49), random.randint(3, 12)
        g = {"answer": str(a * b)}
        body, pts = f"First to solve wins: <b>{a} × {b}</b>", 3
    else:
        g = {"answer": str(random.randint(1, 100))}
        body, pts = "I picked a number from 1 to 100. Type your guess!", 5
    g.update(kind=kind, pts=pts, at=time.time())
    typing[chat_id] = g
    await m.reply(M(kind.title(), "{b}", "🧠", b=body))


async def typed_guess(_, m):
    g = typing.get(m.chat.id)
    if not g or not m.from_user or time.time() - g["at"] >= 120:
        return
    text, answer = m.text.strip().lower(), g["answer"]
    if g["kind"] == "hangman":
        if len(text) == 1 and text.isalpha() and text not in g["found"]:
            g["found"].add(text)
            if text not in answer:
                g["lives"] -= 1
            if not set(answer) <= g["found"]:
                if g["lives"]:
                    await m.reply(M("Hangman", "{b}", "🧠", b=hang_text(g)))
                else:
                    typing.pop(m.chat.id)
                    await m.reply(M("Game Over", "The word was {w}.", "💀", w=answer))
                return
        elif text != answer:
            return
    elif text != answer:
        if g["kind"] == "guess" and text.isdigit():
            await m.reply("⬆️ Higher" if int(text) < int(answer) else "⬇️ Lower")
        return
    typing.pop(m.chat.id)
    reward(m.chat.id, m.from_user, g["pts"])
    await m.reply(M("Correct!", "{u} wins {p} 💎", "🏆", u=who(m), p=g["pts"]))


async def dice_cmd(c, m):
    await c.send_dice(m.chat.id, DICE_GAMES[m.command[0].lower()])


def register_more(app):
    app.add_handler(MessageHandler(c4_cmd, filters.command("c4") & filters.group))
    app.add_handler(MessageHandler(rps_cmd, filters.command("rps") & filters.group))
    app.add_handler(MessageHandler(typed_cmd, filters.command(["hangman", "math", "guess"]) & filters.group))
    app.add_handler(MessageHandler(dice_cmd, filters.command(list(DICE_GAMES))))
    app.add_handler(MessageHandler(typed_guess, filters.group & filters.text), group=12)
    app.add_handler(CallbackQueryHandler(mini_button, filters.regex(r"^x\|")))


# ═════════════════ word seek: /new4 /new5 /new6 ═════════════════
SEEK_WORDS = {
    4: """bird book cake city cold dark desk door duck fire fish frog game gift gold hand hill home jump king
          kite lake leaf lion love milk moon nest park rain ring road rock rose sand ship snow song star tree
          wind wolf blue drum farm flag goat corn lamp""".split(),
    5: """apple beach bread brick chair cloud dance dream earth flame fruit ghost grape green heart horse house
          juice lemon light money mouse music night ocean paint peace piano plant queen river smile snake stone
          storm sugar table tiger train water whale world zebra""".split(),
    6: """animal banana bridge butter camera candle castle cherry circle coffee desert dragon flower forest
          friend garden guitar hammer island jungle ladder market mirror monkey orange pencil planet rabbit
          rocket school silver spider summer temple tomato window winter yellow""".split(),
}
seek = {}  # chat_id -> {answer, rows}
SEEK_MAX = 30


def score_guess(guess, answer):
    """🟩 right spot, 🟨 wrong spot, 🟥 not in the word (repeated letters counted properly)."""
    marks, left = ["🟥"] * len(answer), Counter()
    for i, (g, a) in enumerate(zip(guess, answer)):
        if g == a:
            marks[i] = "🟩"
        else:
            left[a] += 1
    for i, g in enumerate(guess):
        if marks[i] != "🟩" and left[g]:
            marks[i] = "🟨"
            left[g] -= 1
    return "".join(marks)


async def seek_new(_, m):
    n = int(m.command[0][-1])
    if m.chat.id in seek:
        return await m.reply(bad("A word game is already running. Use /endword to stop it."))
    seek[m.chat.id] = {"answer": random.choice(SEEK_WORDS[n]), "rows": []}
    await m.reply(M("Game Started", "Guess the {n}-letter word!\n🟩 right spot  🟨 wrong spot  🟥 not in word", "🔤", n=n))


async def seek_end(_, m):
    g = seek.pop(m.chat.id, None)
    if not g:
        return await m.reply(bad("No word game is running."))
    await m.reply(M("Game Ended", "The word was <b>{w}</b>", "🛑", w=g["answer"].upper()))


async def seek_guess(_, m):
    g = seek.get(m.chat.id)
    text = m.text.strip().lower()
    if not g or not m.from_user or len(text) != len(g["answer"]) or not (text.isascii() and text.isalpha()):
        return
    g["rows"].append(f"{score_guess(text, g['answer'])}  <code>{' '.join(text.upper())}</code>")
    n, used, answer = len(g["answer"]), len(g["rows"]), g["answer"]
    body = f"<i>{used}/{SEEK_MAX} guesses</i>\n" + "\n".join(g["rows"])
    await m.reply(M(f"{n}-letter mode", "{b}", "🔤", b=body))
    if text == answer:
        seek.pop(m.chat.id, None)
        reward(m.chat.id, m.from_user, n * 2)
        await m.reply(M("Correct!", "{u} found <b>{w}</b> and wins {p} 💎", "🏆", u=who(m), w=answer.upper(), p=n * 2))
    elif used >= SEEK_MAX:
        seek.pop(m.chat.id, None)
        await m.reply(M("Out of Guesses", "The word was <b>{w}</b>", "💀", w=answer.upper()))


def register_seek(app):
    app.add_handler(MessageHandler(seek_new, filters.command(["new4", "new5", "new6"]) & filters.group))
    app.add_handler(MessageHandler(seek_end, filters.command("endword") & filters.group))
    app.add_handler(MessageHandler(seek_guess, filters.group & filters.text), group=13)


# ───────────────────────── start ─────────────────────────
register_all(bot)
register_chat(bot)
register_games(bot)
register_more(bot)
register_files(bot)
register_seek(bot)
register_wordgame(bot)
register_auction(bot)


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
    start_schedules(bot)
    photo_task = asyncio.create_task(prefetch_photos())  # noqa: F841 (keep a reference)
    print(f"✅ Started as @{bot.me.username}", flush=True)
    await idle()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
