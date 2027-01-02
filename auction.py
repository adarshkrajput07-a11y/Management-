"""IPL Mini / Mega auction. All money is stored in lakhs (100 = 1 crore)."""
import asyncio
import html
import io
import json
import logging
import os
import random
import time
import re

import aiohttp
from PIL import Image, ImageDraw, ImageFont
from pyrogram import filters
from pyrogram.errors import UserNotParticipant
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.handlers import CallbackQueryHandler, MessageHandler

from common import *  # noqa: F401,F403

SQUAD_MAX, SQUAD_MIN, OS_MAX, MIN_BASE, MAX_RETAIN = 25, 18, 8, 30, 6
PURSE = {"mini": 13000, "mega": 12000}
HOST = "Zyro"  # auctioneer name shown in announcements
state, tasks, locks, tokens = {}, {}, {}, {}
E = html.escape


# ═════════════ players (* = overseas, :TEAM = 2026 side, base in lakh) ═════════════
SETS = [
    ("Marquee", 200, "Virat Kohli:RCB, Rohit Sharma:MI, MS Dhoni:CSK, Jasprit Bumrah:MI, Suryakumar Yadav:MI, "
     "Shubman Gill:GT, Rishabh Pant:LSG, KL Rahul:DC, Shreyas Iyer:PBKS, Hardik Pandya:MI, Rashid Khan*:GT, "
     "Pat Cummins*:SRH, Travis Head*:SRH, Jos Buttler*:GT"),
    ("Batters", 150, "Yashasvi Jaiswal:RR, Abhishek Sharma:SRH, Ruturaj Gaikwad:CSK, Sai Sudharsan:GT, "
     "Tilak Varma:MI, Rajat Patidar:RCB, Rinku Singh:KKR, Ajinkya Rahane:KKR, Devdutt Padikkal:RCB, "
     "Karun Nair:DC, David Miller*:DC, Tim David*:RCB, Shimron Hetmyer*:RR, Aiden Markram*:LSG, "
     "Dewald Brevis*:CSK, Pathum Nissanka*:DC, Rovman Powell*:KKR, Sherfane Rutherford*:MI, Prithvi Shaw, Rahul Tripathi, Nitish Rana, Manish Pandey, Mayank Agarwal, Sarfaraz Khan, Harry Brook*, Devon Conway*, Jake Fraser-McGurk*, Ben Duckett*"),
    ("Wicketkeepers", 150, "Sanju Samson:CSK, Ishan Kishan:SRH, Dhruv Jurel:RR, Jitesh Sharma:RCB, "
     "Prabhsimran Singh:PBKS, Abishek Porel:DC, Heinrich Klaasen*:SRH, Nicholas Pooran*:LSG, Phil Salt*:RCB, "
     "Quinton de Kock*:MI, Tristan Stubbs*:DC, Ryan Rickelton*:MI, Josh Inglis*:LSG, Finn Allen*:KKR, Rahmanullah Gurbaz*, Jonny Bairstow*, Anuj Rawat, Kumar Kushagra, Urvil Patel, Robin Minz"),
    ("All-rounders", 150, "Ravindra Jadeja:RR, Axar Patel:DC, Shivam Dube:CSK, Washington Sundar:GT, "
     "Krunal Pandya:RCB, Nitish Kumar Reddy:SRH, Riyan Parag:RR, Venkatesh Iyer:RCB, Shardul Thakur:MI, "
     "Sunil Narine*:KKR, Cameron Green*:KKR, Mitchell Marsh*:LSG, Marcus Stoinis*:PBKS, Marco Jansen*:PBKS, "
     "Sam Curran*:RR, Liam Livingstone*:SRH, Will Jacks*:MI, Rachin Ravindra*:KKR, Azmatullah Omarzai*:PBKS, "
     "Jason Holder*:GT, Mitchell Santner*:MI, Ben Stokes*, Glenn Maxwell*, Daryl Mitchell*, Romario Shepherd*, Jacob Bethell*, Corbin Bosch*, Wiaan Mulder*, Deepak Hooda, Vijay Shankar, Shahbaz Ahmed, Ramandeep Singh"),
    ("Fast Bowlers", 150, "Mohammed Siraj:GT, Arshdeep Singh:PBKS, Mohammed Shami:LSG, Bhuvneshwar Kumar:RCB, "
     "Prasidh Krishna:GT, Harshit Rana:KKR, Deepak Chahar:MI, Khaleel Ahmed:CSK, Harshal Patel:SRH, "
     "T Natarajan:DC, Avesh Khan:LSG, Mayank Yadav:LSG, Trent Boult*:MI, Mitchell Starc*:DC, "
     "Josh Hazlewood*:RCB, Jofra Archer*:RR, Kagiso Rabada*:GT, Matheesha Pathirana*:KKR, "
     "Lockie Ferguson*:PBKS, Anrich Nortje*:LSG, Nathan Ellis*:CSK, Matt Henry*:CSK, Akash Deep, Mukesh Kumar, Umran Malik, Sandeep Sharma, Tushar Deshpande, Ishant Sharma, Jaydev Unadkat, Akash Madhwal, Gerald Coetzee*, Lungi Ngidi*, Spencer Johnson*, Nuwan Thushara*"),
    ("Spinners", 100, "Kuldeep Yadav:DC, Yuzvendra Chahal:PBKS, Varun Chakaravarthy:KKR, Ravi Bishnoi:RR, "
     "Rahul Chahar:CSK, Noor Ahmad*:CSK, Wanindu Hasaranga*:LSG, Akeal Hosein*:CSK, Sai Kishore, Mayank Markande, Suyash Sharma, Digvesh Rathi, Maheesh Theekshana*, Adam Zampa*, Keshav Maharaj*, Allah Ghazanfar*"),
    ("Uncapped", 30, "Vaibhav Suryavanshi:RR, Ayush Mhatre:CSK, Priyansh Arya:PBKS, Angkrish Raghuvanshi:KKR, "
     "Naman Dhir:MI, Ayush Badoni:LSG, Shashank Singh:PBKS, Nehal Wadhera:PBKS, Abdul Samad:LSG, "
     "Anshul Kamboj:CSK, Vaibhav Arora:KKR, Yash Dayal:RCB, Prashant Veer:CSK, Kartik Sharma:CSK, "
     "Shahrukh Khan:GT, Mohsin Khan:LSG, Ashutosh Sharma, Vipraj Nigam, Sameer Rizvi, Aniket Verma, Rahul Tewatia, Anukul Roy, Ashwani Kumar, Musheer Khan"),
]


def ipl_players():
    out = []
    for title, base, line in SETS:
        for item in line.split(", "):
            name, _, team = item.partition(":")
            out.append({"set": title, "n": name.rstrip("*"), "base": base,
                        "os": name.endswith("*"), "prev": team})
    return out


# ═════════════ player pictures ═════════════
API = "https://en.wikipedia.org/w/api.php"
# Wikimedia limits bots that give no contact, so put your Telegram link in OWNER_URL
CONTACT = os.getenv("OWNER_URL") or os.getenv("SUPPORT_URL") or "no-contact"
HEADERS = {"User-Agent": f"ZyroAuctionBot/1.0 ({CONTACT}) aiohttp"}


def photo_key(name):
    return " ".join(name.lower().split())


def set_photo(name, file_id):
    db.put(0, "pimg", photo_key(name), file_id)


def del_photo(name):
    return db.delete(0, "pimg", photo_key(name))


def saved_photo(name):
    return db.get(0, "pimg", photo_key(name))


MY_PHOTOS = "player_photos"  # your own files, e.g. player_photos/Virat Kohli.jpg
CACHE = os.path.join(os.path.dirname(os.getenv("DB_PATH", "matrix.db")) or ".", "player_cache")
last_error = ""


def local_photo(name):
    for folder in (MY_PHOTOS, CACHE):
        for ext in ("jpg", "jpeg", "png"):
            path = os.path.join(folder, f"{name}.{ext}")
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    return f.read()
    return None


async def _get(s, url, tries=4, **kw):
    """GET that waits as long as Wikipedia asks after a 429 (too many requests)."""
    global last_error
    for attempt in range(tries):
        async with s.get(url, **kw) as r:
            if r.status == 200:
                return await r.read()
            last_error = f"HTTP {r.status}"
            if r.status != 429:
                return None
            wait = r.headers.get("Retry-After", "")
        if attempt + 1 < tries:
            await asyncio.sleep(min(int(wait) if wait.isdigit() else 30 * (attempt + 1), 300))
    return None


def _session():
    return aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=15))


def _is_player(name, page):
    words = photo_key(name).split()
    title = page.get("title", "").lower().split(" (")[0]
    return bool(title and page.get("thumbnail") and "cricket" in page.get("description", "").lower()
                and words[-1] in title.split() and title[0] == words[0][0])


PAGE_PARAMS = {"action": "query", "format": "json", "prop": "pageimages|description",
               "piprop": "thumbnail", "pithumbsize": "500", "pilimit": "50"}


async def batch_urls(s, names):
    """Photo links for up to 50 players with ONE request (exact article titles)."""
    raw = await _get(s, API, params={**PAGE_PARAMS, "titles": "|".join(names), "redirects": "1"})
    if not raw:
        return None  # rate limited or offline: try again later
    query = json.loads(raw).get("query", {})
    moved = {x["from"]: x["to"] for x in query.get("normalized", []) + query.get("redirects", [])}
    pages = {p["title"]: p for p in query.get("pages", {}).values()}
    out = {}
    for name in names:
        title = name
        for _ in range(3):
            title = moved.get(title, title)
        if _is_player(name, pages.get(title, {})):
            out[name] = pages[title]["thumbnail"]["source"]
    return out


async def search_url(s, name, tries=4):
    """For names whose article title differs, e.g. "Name (cricketer)"."""
    raw = await _get(s, API, tries, params={**PAGE_PARAMS, "generator": "search",
                                            "gsrsearch": f"{name} cricketer", "gsrlimit": "3"})
    pages = json.loads(raw).get("query", {}).get("pages", {}) if raw else {}
    return next((p["thumbnail"]["source"] for p in sorted(pages.values(), key=lambda p: p.get("index", 9))
                 if _is_player(name, p)), None)


def keep_photo(name, data):
    try:
        os.makedirs(CACHE, exist_ok=True)
        with open(os.path.join(CACHE, f"{name}.jpg"), "wb") as f:
            f.write(data)
    except OSError:
        logging.exception("could not save photo")


async def get_photo(name):
    """Photo from disk, else ONE quick try (a live auction must not wait on Wikipedia)."""
    global last_error
    data = local_photo(name)
    if data:
        return data
    try:
        async with _session() as s:
            url = await asyncio.wait_for(search_url(s, name, tries=1), 6)
            data = url and await asyncio.wait_for(_get(s, url, 1), 6)
    except Exception as e:
        last_error = repr(e)[:150]
        data = None
    if data:
        keep_photo(name, data)
    return data


def missing_photos(names):
    return [n for n in names if not saved_photo(n) and not local_photo(n)]


async def prefetch_photos():
    """Runs in the background from startup and keeps trying until the pictures are in."""
    global last_error
    names = [p["n"] for p in ipl_players()]
    for _ in range(24):
        todo = missing_photos(names)
        if not todo:
            break
        last_error = ""
        try:
            async with _session() as s:
                urls = {}
                for i in range(0, len(todo), 50):
                    found = await batch_urls(s, todo[i:i + 50])
                    if found is None:
                        break
                    urls.update(found)
                    await asyncio.sleep(3)
                for name in todo:
                    url = urls.get(name)
                    if not url:
                        url = await search_url(s, name)
                        await asyncio.sleep(3)
                    data = url and await _get(s, url)
                    if data:
                        keep_photo(name, data)
                    await asyncio.sleep(3)  # slow on purpose, to stay under the limit
        except Exception as e:
            last_error = repr(e)[:150]
            logging.warning("photo download pass failed: %r", e)
        logging.info("player photos: %s still missing %s", len(missing_photos(names)), last_error)
        await asyncio.sleep(600)


def _font(size):
    try:
        return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def name_card(name):
    img = Image.new("RGB", (800, 800), (11, 22, 58))
    d = ImageDraw.Draw(img)
    d.ellipse((250, 100, 550, 400), fill=(245, 183, 0))
    initials = "".join(w[0] for w in name.split()[:2]).upper()
    d.text((400, 250), initials, font=_font(130), fill=(11, 22, 58), anchor="mm")
    size = 72
    while size > 28 and d.textlength(name.upper(), font=_font(size)) > 740:
        size -= 4
    d.text((400, 530), name.upper(), font=_font(size), fill="white", anchor="mm")
    d.text((400, 660), "IPL AUCTION", font=_font(44), fill=(245, 183, 0), anchor="mm")
    return img


async def photo_for(name):
    """Returns (source, remember). `remember` means: save the sent file_id for next time."""
    fid = saved_photo(name)
    if fid:
        return fid, False
    data = await get_photo(name)
    if data:
        f = io.BytesIO(data)
        f.name = "player.jpg"
        return f, True
    f = io.BytesIO()
    name_card(name).save(f, "JPEG", quality=90)
    f.seek(0)
    f.name = "player.jpg"
    return f, False


# ═════════════ GIFs and team logos (GIFs per group, logos shared) ═════════════
GIF_TEXT = {"bid": ("NEW BID!", (20, 90, 200)), "sold": ("SOLD!", (20, 140, 70)),
            "unsold": ("UNSOLD", (170, 40, 40))}
_default_gifs = {}


def default_gif(kind):
    """A small pulsing banner, used until the auctioneer adds GIFs."""
    text, color = GIF_TEXT[kind]
    frames = []
    for size in (56, 64, 72, 80, 88, 80, 72, 64):
        img = Image.new("RGB", (480, 270), color)
        d = ImageDraw.Draw(img)
        d.rectangle((14, 14, 466, 256), outline=(255, 210, 60), width=6)
        d.text((240, 135), text, font=_font(size), fill="white", anchor="mm")
        frames.append(img)
    f = io.BytesIO()
    frames[0].save(f, "GIF", save_all=True, append_images=frames[1:], duration=90, loop=0)
    f.seek(0)
    f.name = f"{kind}.gif"
    return f


async def gif_post(chat, kind, text, reply_to=None):
    """Send `text` on a random GIF of this kind; plain text if the GIF fails."""
    saved = db.get(chat, "gif", kind) or []
    source = random.choice(saved) if saved else _default_gifs.get(kind) or default_gif(kind)
    video = isinstance(source, str) and source.startswith("video:")
    if video:
        source = source[6:]
    try:
        if reply_to:
            send = reply_to.reply_video if video else reply_to.reply_animation
            msg = await send(source, caption=text)
        else:
            send = bot.send_video if video else bot.send_animation
            msg = await send(chat, source, caption=text)
        if not saved and getattr(msg, "animation", None):
            _default_gifs[kind] = msg.animation.file_id  # upload only once
    except Exception:
        logging.exception("gif failed")
        await bot.send_message(chat, text)


async def send_logo(chat, team, text=None):
    """Send the team's uploaded logo; returns False if there is none."""
    logo = db.get(0, "logo", team.lower())  # one logo for every group
    if not logo:
        return False
    try:
        await bot.send_photo(chat, logo, caption=text or E(team))
        return True
    except Exception:
        logging.exception("logo failed")
        return False


# ═════════════ official playzone: join to play ═════════════
PLAYZONE_LINK = "https://t.me/+C6gOBbtVi_82N2U1"
_members = {}  # user id -> time the membership was last confirmed


async def in_playzone(user):
    group = db.get(0, "playzone", "chat")  # set once with /setplayzone
    if not group or user.id in OWNERS or time.time() - _members.get(user.id, 0) < 600:
        return True
    try:
        member = await bot.get_chat_member(group, user.id)
        status = member.status.name
        joined = status not in ("LEFT", "BANNED") and not (
            status == "RESTRICTED" and getattr(member, "is_member", True) is False)
    except UserNotParticipant:
        joined = False
    except Exception:
        logging.exception("playzone check failed; is the bot an admin there?")
        return True
    if joined:
        _members[user.id] = time.time()
    return joined


def join_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Join Official Playzone", url=PLAYZONE_LINK)]])


# ───────────── helpers ─────────────
def load(chat):
    if chat not in state:
        state[chat] = db.get(chat, "auction", "state")
    return state[chat]


def save(chat):
    db.put(chat, "auction", "state", state.get(chat))


def money(v):
    return f"₹{v / 100:g} Cr" if v >= 100 else f"₹{v} L"


def parse_money(s):
    """'2', '2cr' = 2 crore; '75l' = 75 lakh."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(cr|c|l|lakh|lac)?", s.strip().lower())
    if not m:
        return None
    return round(float(m[1]) * (1 if (m[2] or "").startswith("l") else 100))


def parse_base(s):
    """Base price: a bare 20 or more means lakh (30 = ₹30 L), smaller means crore (2 = ₹2 Cr)."""
    s = s.strip()
    if re.fullmatch(r"\d+", s) and int(s) >= 20:
        return int(s)
    return parse_money(s)


def step(v):
    return 5 if v < 100 else 10 if v < 200 else 20 if v < 300 else 25


def uid_keys(u):
    return {str(u.id)} | ({"@" + u.username.lower()} if u.username else set())


def team_of(a, user):
    keys = uid_keys(user)
    return next((k for k, t in a["teams"].items() if keys & set(t["mgrs"])), None)


def cant_buy(t, price, overseas):
    if len(t["squad"]) >= SQUAD_MAX:
        return f"Squad is full ({SQUAD_MAX})."
    if overseas and sum(p["os"] for p in t["squad"]) >= OS_MAX:
        return f"Overseas limit reached ({OS_MAX})."
    spendable = t["purse"] - max(0, SQUAD_MIN - len(t["squad"]) - 1) * MIN_BASE
    if price > spendable:
        return f"Max bid is {money(max(spendable, 0))} (money is reserved to reach {SQUAD_MIN} players)."
    return None


async def say(chat, title, body="", icon="🏏", kb=None):
    return await bot.send_message(chat, M(title, "{b}" if body else "", icon, b=body), reply_markup=kb)


def clock(a):
    """Bid timer; shorter in the accelerated round."""
    return min(a["timer"], 10) if a.get("fast") else a["timer"]


LOT_GAP = 5   # seconds between one player and the next
SET_WAIT = 60  # seconds between pinning a set and its first player
# (seconds left, call), announced after the last bid
COUNTDOWN = [(10, "⚡ 10 SECONDS LEFT! ⚡"), (3, "☝️ GOING ONCE!"), (2, "✌️ GOING TWICE!"), (1, "🔥 GOING THRICE!")]
CAPPED_SLABS = [1800, 1400, 1100, 1800, 1400]
UNCAPPED_PRICE = 400


def calls(a):
    return [c for c in COUNTDOWN if c[0] < clock(a)]


def start_clock(chat):
    """(Re)start the lot clock; with a bid on the table the countdown calls are scheduled too."""
    a = state[chat]
    a["call"] = 0
    todo = calls(a) if a["leader"] else []
    arm(chat, clock(a) - todo[0][0] if todo else clock(a))


async def advance(chat):
    a = state[chat]
    if not a["queue"]:
        return await next_lot(chat)
    a["stage"] = "between"
    save(chat)
    arm(chat, LOT_GAP)


# ───────────── engine ─────────────
def disarm(chat):
    tokens[chat] = tokens.get(chat, 0) + 1
    task = tasks.pop(chat, None)
    if task and task is not asyncio.current_task():
        task.cancel()


def arm(chat, secs):
    disarm(chat)
    token = tokens[chat]

    async def run():
        await asyncio.sleep(secs)
        async with locks.setdefault(chat, asyncio.Lock()):
            if tokens.get(chat) == token:
                try:
                    await expire(chat)
                except Exception:
                    logging.exception("auction timer failed")

    tasks[chat] = asyncio.create_task(run())


async def next_lot(chat):
    a = state[chat]
    if not a["queue"]:
        a.update(phase="done", lot=None)
        disarm(chat)
        save(chat)
        return await say(chat, "🎊 All Sets Completed 🎊",
                         f"Unsold players: {len(a['unsold'])}\n/accelerated (all) or /accelerated Name, Name\n"
                         "Or /endauction to finish.", "🏁")
    lot = a["queue"][0]
    if lot["set"] != a.get("set"):
        a.update(set=lot["set"], lot=None, stage="gap")
        save(chat)
        names = [f"{i}. {E(p['n'])} — {money(p['base'])}{' ✈️' if p['os'] else ' 🇮🇳'}"
                 for i, p in enumerate((p for p in a["queue"] if p["set"] == lot["set"]), 1)]
        pin = None
        for i in range(0, len(names), 50):
            tail = f"\n\n⏰ Bidding starts in {a['gap']}s." if i + 50 >= len(names) else ""
            msg = await say(chat, f"✨ Set: {E(lot['set'])}", "\n".join(names[i:i + 50]) + tail, "📋")
            pin = pin or msg
        try:
            if a.get("pin"):
                await bot.unpin_chat_message(chat, a["pin"])
            await pin.pin(disable_notification=False)
            a["pin"] = pin.id
        except Exception:
            await say(chat, "Could Not Pin", "Make me admin with Pin messages permission.", "⚠️")
        save(chat)
        return arm(chat, a["gap"])
    a.update(lot=a["queue"].pop(0), bid=0, leader=None, stage="bid", call=0, msg=None)
    a["lot_no"] = a.get("lot_no", 0) + 1
    save(chat)
    await post_lot(chat)
    start_clock(chat)


def lot_text(a):
    lot = a["lot"]
    prev = f"\n🔙 Previous team: {E(lot['prev'])}" if lot.get("prev") else ""
    lead = E(a["teams"][a["leader"]]["name"]) if a["leader"] else "No bids yet"
    low = a["bid"] + step(a["bid"]) if a["bid"] else lot["base"]
    body = (f"🌟 <b>{E(lot['n'])}</b>{' ✈️ <i>Overseas</i>' if lot['os'] else ' 🇮🇳'}\n🗂 {E(lot['set'])}{prev}\n"
            f"━━━━━━━━━━━━\n"
            f"🏷 Base price: <b>{money(lot['base'])}</b>\n"
            f"💸 Current bid: <b>{money(a['bid']) if a['bid'] else '—'}</b>\n👑 Highest bidder: <b>{lead}</b>\n━━━━━━━━━━━━\n"
            f"🙋 /bid to bid · ⬆️ next {money(low)}\n⏳ Sold {clock(a)}s after the last bid\n🎙 Auctioneer: {HOST}")
    return M(f"🔥 Now On The Block · Lot {a.get('lot_no', 1)}", "{b}", "🏏", b=body)


async def post_lot(chat):
    a = state[chat]
    name = a["lot"]["n"]
    try:
        source, remember = await photo_for(name)
        msg = await bot.send_photo(chat, source, caption=lot_text(a))
        if remember:
            set_photo(name, msg.photo.file_id)
    except Exception:
        logging.exception("player photo failed")
        msg = await bot.send_message(chat, lot_text(a))
    a["msg"] = msg.id
    save(chat)


async def refresh_lot(chat):
    a = state[chat]
    try:
        await bot.edit_message_caption(chat, a["msg"], lot_text(a))
    except Exception:
        pass


async def sold(chat, key, how="Bought"):
    a = state[chat]
    lot, price, t = a["lot"], a["bid"], a["teams"][key]
    t["purse"] -= price
    t["squad"].append({"n": lot["n"], "p": price, "os": lot["os"], "how": how})
    capped = (f"\n✈️ Overseas fee cap: player gets {money(1800)}; the full bid leaves the purse."
              if a["mode"] == "mini" and lot["os"] and price > 1800 else "")
    a.update(lot=None, last={"team": key, "lot": lot})
    save(chat)
    body = (f"🎉 <b>{E(lot['n'])}</b>\n🏟 Goes to <b>{E(t['name'])}</b>\n💰 For <b>{money(price)}</b>"
            f"{' (RTM)' if how == 'RTM' else ''}\n👛 Purse left: {money(t['purse'])}{capped}\n🎙 Auctioneer: {HOST}")
    await gif_post(chat, "sold", M("🔨 SOLD! SOLD! SOLD!", "{b}", "🥳", b=body))
    await send_logo(chat, t["name"])
    await advance(chat)


async def expire(chat):
    a = load(chat)
    if not a or a["phase"] != "live":
        return
    stage = a["stage"]
    if stage in ("gap", "between"):
        return await next_lot(chat)
    lot = a["lot"]
    if stage == "bid":
        if not a["leader"]:
            a["unsold"].append(lot)
            a["lot"] = None
            save(chat)
            await gif_post(chat, "unsold", M("💔 Unsold", "{b}", "🚫", b=f"😔 <b>{E(lot['n'])}</b> went unsold."))
            return await advance(chat)
        todo, i = calls(a), a.get("call", 0)
        if i < len(todo):
            a["call"] = i + 1
            save(chat)
            try:
                await say(chat, todo[i][1],
                          f"{E(lot['n'])} · <b>{money(a['bid'])}</b> · <b>{E(a['teams'][a['leader']]['name'])}</b>",
                          "⏳" if not i else "🔨")
            except Exception:
                logging.exception("countdown message failed")  # the clock must keep running
            return arm(chat, todo[i][0] - (todo[i + 1][0] if i + 1 < len(todo) else 0))
        prev = (lot.get("prev") or "").lower()
        t = a["teams"].get(prev)
        if a["mode"] == "mega" and t and prev != a["leader"] and t["rtm"] > 0 \
                and not cant_buy(t, a["bid"], lot["os"]):
            a["stage"] = "rtm"
            save(chat)
            await say(chat, "🛡 Right To Match", f"<b>{E(t['name'])}</b>, send /rtm to match "
                      f"{money(a['bid'])} for {E(lot['n'])}.", "🃏")
            return arm(chat, a["timer"])
        return await sold(chat, a["leader"])
    if stage == "raise":
        return await ask_match(chat)
    await sold(chat, a["leader"])  # RTM window passed


async def ask_match(chat):
    a = state[chat]
    a["stage"] = "match"
    save(chat)
    t = a["teams"][a["lot"]["prev"].lower()]
    await say(chat, "⚔️ Final Match", f"<b>{E(t['name'])}</b>, send /rtm to pay {money(a['bid'])}"
              f".", "🃏")
    arm(chat, a["timer"])


# ───────────── commands ─────────────
HELP = """🎙 <b>Auctioneer</b>
/auction – choose Mini or Mega
/addcap @captain Team Name
/addvc Team Name @username
/retain Team | Player | price | os | uncapped
(Mega: leave price out for IPL slabs)
/unretain Team | Player
Sets are built in. Optional: /clearsets, /addset
<code>Name | base | os | prev=Team</code>
/setpurse 120 (crore) · /auctioneer @user
/startauction (then it runs by itself)
/sold · /pass
/undosale · /pauseauc · /resumeauc
/settimer 20 · /setgap 60 (wait after a set)
/setimg Name (reply to photo) · /delimg Name
/checkimages
/accelerated [names] · /endauction

🏏 <b>Teams</b>
/bid (next price) or /bid 2.5 (crore), /bid 75l
/rtm – Mega only

👥 <b>Everyone</b>
/team [name] · /teams · /purse · /sets · /unsold

🎬 <b>GIFs and logos</b> (reply to the file)
/addgif bid|sold|unsold · /delgifs bid
/setlogo CSK"""


def menu_kb():
    return KB([[B("⚡ IPL Mini Auction", "auc:mini", style="primary"),
                B("👑 IPL Mega Auction", "auc:mega", style="success")]])


def may_run(a, user):
    return str(a["by"]) in uid_keys(user) or user.id in OWNERS


async def choose_mode(_, cb):
    chat, user, mode = cb.message.chat.id, cb.from_user, cb.data[4:]
    a = load(chat)
    if not await in_playzone(user):
        await cb.answer("Join the official playzone first. Send /auction for the link.", show_alert=True)
    elif not (user.id in OWNERS or await is_admin(bot, chat, user.id)):
        await cb.answer("Admins only.", show_alert=True)
    elif a and a["phase"] in ("live", "paused"):
        await cb.answer("An auction is running. Use /endauction first.", show_alert=True)
    else:
        disarm(chat)
        state[chat] = {"mode": mode, "by": user.id, "purse": PURSE[mode], "timer": 20, "gap": SET_WAIT,
                       "teams": {}, "sets": ipl_players(), "queue": [], "unsold": [], "phase": "setup",
                       "lot": None, "set": None, "stage": None, "bid": 0, "leader": None}
        save(chat)
        await cb.answer()
        rule = "No RTM, unlimited retentions." if mode == "mini" else \
            f"Max {MAX_RETAIN} retentions + RTM cards combined."
        await say(chat, f"🎪 IPL {mode.title()} Auction Created",
                  f"🎙 Auctioneer: {mention(user.id, user.first_name)}\n👛 Purse: {money(PURSE[mode])}\n📜 {rule}\n"
                  f"{len(state[chat]['sets'])} players are ready in sets.\n👉 Next: /addteam for each friend, then /startauction", "🏆")
    cb.stop_propagation()


async def command(_, m):
    chat, user = m.chat.id, m.from_user
    if not user:
        return await m.reply(bad("Turn off anonymous admin to use the auction."))
    name = m.command[0].lower().split("@")[0]
    parts = (m.text or m.caption or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if name == "setplayzone":
        if user.id not in OWNERS:
            return await m.reply(bad("Only the bot owner can set the playzone."))
        db.put(0, "playzone", "chat", chat)
        return await m.reply(ok("This group is now the official playzone."))
    if name in ("auction", "bid", "rtm") and not await in_playzone(user):
        return await m.reply(bad("Join the official playzone to play the auction."), reply_markup=join_kb())
    if name == "checkimages":  # slow, so it runs outside the auction lock
        return await check_images(m)
    async with locks.setdefault(chat, asyncio.Lock()):
        a = load(chat)
        if name == "auchelp":
            return await m.reply(M("Auction Help", HELP, "📖"))
        if name == "auction":
            return await m.reply(M("IPL Auction", "🔥 Choose your auction type.\nThis replaces any old setup.",
                                   "🏆"), reply_markup=menu_kb())
        if not a:
            return await m.reply(bad("No auction here. Start with /auction."))
        if name in ("teams", "purse", "sets", "unsold"):
            return await show(m, a, name)
        if name == "bid":
            return await bid(m, a, arg)
        if name == "team":
            return await show_team(m, a, arg)
        if name == "rtm":
            key = team_of(a, user)
            lot = a["lot"]
            if a["phase"] != "live" or a["stage"] not in ("rtm", "match") or key != lot["prev"].lower():
                return await m.reply(bad("You can't use RTM now."))
            why = cant_buy(a["teams"][key], a["bid"], lot["os"])
            if why:
                return await m.reply(bad(why))
            if a["stage"] == "match":
                disarm(chat)
                a["teams"][key]["rtm"] -= 1
                return await sold(chat, key, "RTM")
            a["stage"] = "raise"
            save(chat)
            await say(chat, "RTM Used", f"<b>{E(a['teams'][a['leader']]['name'])}</b> may raise once with "
                      f"/bid amount.", "🃏")
            return arm(chat, a["timer"])
        if not may_run(a, user):
            return await m.reply(bad("Only the auctioneer can do that."))
        if name in ("addgif", "delgifs"):
            kind = arg.lower()
            reply = m.reply_to_message
            source = None
            for x in (m, reply):
                if x and getattr(x, "animation", None):
                    source = x.animation.file_id
                elif x and getattr(x, "video", None):
                    source = "video:" + x.video.file_id
                if source:
                    break
            if kind not in GIF_TEXT or name == "addgif" and not source:
                return await m.reply(usage("Send the GIF or video yourself (not from another bot), "
                                           "then reply to it with /addgif bid, sold or unsold"))
            saved = (db.get(chat, "gif", kind) or []) + [source] if name == "addgif" else []
            db.put(chat, "gif", kind, saved[-30:])
            return await m.reply(ok(f"{len(saved[-30:])} {kind} clips saved."))
        if name == "setlogo":
            if user.id not in OWNERS:
                return await m.reply(bad("Logos apply to every group, so only the bot owner can set them."))
            reply = m.reply_to_message
            photo = m.photo or (reply.photo if reply else None)
            if not arg or not photo:
                return await m.reply(usage("Reply to a logo picture with /setlogo CSK"))
            db.put(0, "logo", arg.lower(), photo.file_id)
            return await m.reply(ok(E(f"Logo saved for {arg}.")))
        if name in ("setimg", "delimg"):
            reply = m.reply_to_message
            photo = m.photo or (reply.photo if reply else None)
            if not arg or name == "setimg" and not photo:
                return await m.reply(usage("Reply to a photo with /setimg Player Name"))
            if name == "setimg":
                set_photo(arg, photo.file_id)
                return await m.reply(ok(E(f"Photo saved for {arg}.")))
            return await m.reply(ok("Photo removed.") if del_photo(arg) else bad("No saved photo for that name."))
        await admin(m, a, name, arg)


async def show_team(m, a, arg):
    key = arg.lower() if arg else team_of(a, m.from_user)
    t = a["teams"].get(key)
    if not t:
        return await m.reply(usage("/team (your squad) or /team CSK"))
    body = "\n".join(squad_lines(t)) or "No players yet"
    text = M(t["name"] if "<" not in t["name"] else "Team", "{b}", "🏏", b=E(
        f"{body}\n\n👛 Purse left: {money(t['purse'])}\n👥 Players {len(t['squad'])}/{SQUAD_MAX} · "
        f"✈️ Overseas {sum(p['os'] for p in t['squad'])}/{OS_MAX}"))
    if len(text) <= 1000 and await send_logo(m.chat.id, t["name"], text):
        return
    await send_logo(m.chat.id, t["name"])
    await m.reply(text)


async def check_images(m):
    """Only reports; the background download does the fetching, so this adds no requests."""
    a = load(m.chat.id)
    if not a or not may_run(a, m.from_user):
        return await m.reply(bad("Send /auction first. Only the auctioneer can check photos."))
    players = list(dict.fromkeys(p["n"] for p in a["sets"]))
    missing = missing_photos(players)
    head = f"{len(players) - len(missing)}/{len(players)} photos ready."
    if missing:
        head += " The rest keep downloading in the background; check again later."
        if last_error:
            head += f"\nLast download error: {last_error}"
    body = head + ("\n\n" + "\n".join(missing) if missing else "")
    await m.reply(M("Player Photos", "{b}", "🖼", expand=True, b=E(body[:3500])))


async def bid(m, a, arg):
    chat, key = m.chat.id, team_of(a, m.from_user)
    if a["phase"] != "live" or a["stage"] not in ("bid", "raise"):
        return await m.reply(bad("Bidding is not open."))
    if chat not in tasks:
        return await m.reply(bad("Bot restarted. Auctioneer: send /resumeauc."))
    if not key:
        return await m.reply(bad("Only a team manager or VC can bid."))
    lot, raising = a["lot"], a["stage"] == "raise"
    if raising and key != a["leader"]:
        return await m.reply(bad("Only the highest bidder can raise now."))
    if not raising and key == a["leader"]:
        return await m.reply(bad("Your team already leads."))
    low = a["bid"] + step(a["bid"]) if a["bid"] else lot["base"]
    price = parse_money(arg) if arg else low
    if price is None or price < low:
        return await m.reply(bad(f"Minimum bid is {money(low)}."))
    why = cant_buy(a["teams"][key], price, lot["os"])
    if why:
        return await m.reply(bad(why))
    a.update(bid=price, leader=key)
    save(chat)
    await gif_post(chat, "bid", M("🚀 New Bid!", "{b}", "💰", b=f"🙋 <b>{E(a['teams'][key]['name'])}</b>\n"
                                  f"💸 <b>{money(price)}</b> for 🌟 {E(lot['n'])}"), reply_to=m)
    if raising:
        await refresh_lot(chat)
        return await ask_match(chat)
    start_clock(chat)
    await refresh_lot(chat)


async def admin(m, a, name, arg):
    chat, teams = m.chat.id, a["teams"]
    setup = a["phase"] == "setup"
    if name in ("addteam", "addcap", "retain", "setpurse") and not setup:
        return await m.reply(bad("Only possible before /startauction."))
    if name in ("addteam", "addcap", "addvc"):
        replied = m.reply_to_message.from_user if m.reply_to_message else None
        if name == "addcap":
            name = "addteam"
        arg = re.sub(r"^(@\w+)\s+(.+)$", r"\2 \1", arg)
        found = re.search(r"@(\w+)\s*$", arg)
        who_ = "@" + found[1].lower() if found else str(replied.id) if replied else None
        team = (arg[:found.start()] if found else arg).strip()[:40]
        if not who_ or not team or "|" in team:
            return await m.reply(usage(f"/{name} Team Name @username (or reply to the user)"))
        key = team.lower()
        if any(who_ in t["mgrs"] for k, t in teams.items() if k != key):
            return await m.reply(bad("That user already manages another team."))
        if name == "addvc":
            if key not in teams:
                return await m.reply(bad("No such team."))
            teams[key]["mgrs"] = teams[key]["mgrs"][:1] + [who_]
        elif key in teams:
            teams[key]["mgrs"][0] = who_
        else:
            teams[key] = {"name": team, "mgrs": [who_], "purse": a["purse"], "squad": [], "rtm": 0}
        save(chat)
        return await m.reply(ok(E(team) + " saved."))
    if name == "retain":
        f = [x.strip() for x in arg.split("|")]
        t = teams.get(f[0].lower())
        if not t or len(f) < 2 or not f[1]:
            return await m.reply(usage("/retain Team | Player | price | os | uncapped"))
        flags = [x.lower() for x in f[2:]]
        wanted = f[1].lower()
        hits = [p for p in a["sets"] if p["n"].lower() == wanted] \
            or [p for p in a["sets"] if wanted in p["n"].lower()]
        if a["sets"] and len(hits) != 1:
            names = ", ".join(p["n"] for p in hits[:8])
            return await m.reply(bad(E(f"Which one? {names}" if hits else
                                       f"{f[1]} is not in the sets, or is already retained.")))
        pick = hits[0] if hits else None
        f[1] = pick["n"] if pick else f[1]
        overseas = pick["os"] if pick else "os" in flags
        uncapped = "uncapped" in flags or bool(pick and pick["set"] == "Uncapped")
        price = next((v for v in map(parse_money, flags) if v is not None), None)
        if a["mode"] == "mega":
            same = sum(p["how"] == "Retained" and p.get("uc", False) == uncapped for p in t["squad"])
            if same >= (2 if uncapped else 5):
                return await m.reply(bad("Mega rule: max 5 capped and 2 uncapped retentions."))
            if price is None:
                price = UNCAPPED_PRICE if uncapped else CAPPED_SLABS[same]
        if price is None:
            return await m.reply(bad("Give the price. Example: /retain CSK | Player | 12"))
        if a["mode"] == "mega" and len(t["squad"]) >= MAX_RETAIN:
            return await m.reply(bad(f"Max {MAX_RETAIN} retentions in a Mega auction."))
        if len(t["squad"]) >= SQUAD_MAX or price > t["purse"] \
                or overseas and sum(p["os"] for p in t["squad"]) >= OS_MAX:
            return await m.reply(bad("Squad, overseas or purse limit exceeded."))
        t["purse"] -= price
        t["squad"].append({"n": f[1], "p": price, "os": overseas, "how": "Retained", "uc": uncapped,
                           "card": pick})
        if pick:
            a["sets"].remove(pick)
        save(chat)
        return await m.reply(ok(E(f"{f[1]} retained by {t['name']} for {money(price)}.")))
    if name == "unretain" and setup:
        f = [x.strip() for x in arg.split("|")]
        t = teams.get(f[0].lower())
        entry = t and len(f) > 1 and next(
            (p for p in t["squad"] if p["n"].lower() == f[1].lower()), None)
        if not entry:
            return await m.reply(usage("/unretain Team | Full player name"))
        t["squad"].remove(entry)
        t["purse"] += entry["p"]
        if entry.get("card"):
            a["sets"].append(entry["card"])
        save(chat)
        return await m.reply(ok(E(f"{entry['n']} is back in the auction.")))
    if name == "clearsets" and setup:
        a["sets"] = []
        save(chat)
        return await m.reply(ok("Built-in sets removed. Add your own with /addset."))
    if name == "addset":
        lines = arg.split("\n")
        title, players, skipped = lines[0].strip()[:40], [], []
        for line in lines[1:]:
            f = [x.strip() for x in line.split("|")]
            base = parse_base(f[1]) if len(f) > 1 else None
            if not f[0] or not base:
                skipped.append(line)
                continue
            prev = next((x[5:].strip() for x in f[2:] if x.lower().startswith("prev=")), "")
            players.append({"set": title, "n": f[0][:50], "base": base,
                            "os": any(x.lower() == "os" for x in f[2:]), "prev": prev})
        if not title or not players:
            return await m.reply(usage("/addset Marquee\nName | 2 | os | prev=Team"))
        a["sets"] += players
        if a["phase"] != "setup":
            a["queue"] += players
        save(chat)
        return await m.reply(ok(f"{len(players)} players added to {E(title)}."
                                + (f" Skipped {len(skipped)} bad lines." if skipped else "")))
    if name in ("setpurse", "settimer", "setgap"):
        value = parse_money(arg) if name == "setpurse" else int(arg) if arg.isdigit() else None
        low = 1 if name == "setpurse" else 5
        if value is None or not low <= value <= (10 ** 7 if name == "setpurse" else 600):
            return await m.reply(usage(f"/{name} number"))
        if name == "setpurse":
            if any(a["purse"] - t["purse"] > value for t in teams.values()):
                return await m.reply(bad("A team has already spent more than that."))
            for t in teams.values():
                t["purse"] += value - a["purse"]
        a[name[3:]] = value
        save(chat)
        return await m.reply(ok("Updated."))
    if name == "startauction":
        if not setup or len(teams) < 2:
            return await m.reply(bad("Need at least 2 teams and an auction not yet started."))
        a["sets"] = a["sets"] or ipl_players()
        for t in teams.values():
            t["rtm"] = max(0, MAX_RETAIN - len(t["squad"])) if a["mode"] == "mega" else 0
        kept = {p["n"].lower() for t in teams.values() for p in t["squad"]}  # retained
        queue, groups = [], {}
        for p in a["sets"]:
            if p["n"].lower() not in kept:
                groups.setdefault(p["set"], []).append(p)
        for group in groups.values():
            random.shuffle(group)  # a fresh order inside each set every game
            queue += group
        a.update(queue=queue, phase="live", set=None)
        return await next_lot(chat)
    if name == "auctioneer":
        replied = m.reply_to_message.from_user if m.reply_to_message else None
        found = re.fullmatch(r"@(\w+)", arg)
        who_ = "@" + found[1].lower() if found else replied.id if replied else None
        if not who_:
            return await m.reply(usage("/auctioneer @username (or reply to the user)"))
        a["by"] = who_
        save(chat)
        return await m.reply(ok("Auctioneer changed."))
    if name == "sold" and a["phase"] == "live" and a["lot"]:
        if a["stage"] == "bid" and not a["leader"]:
            return await m.reply(bad("No bids yet. Use /pass to mark the player unsold."))
        a["call"] = len(COUNTDOWN)
        disarm(chat)
        return await expire(chat)
    if name == "undosale":
        last = a.get("last")
        if not last or a["leader"] and a["lot"] or a["phase"] not in ("live", "paused", "done"):
            return await m.reply(bad("Nothing to undo, or a bid is already running."))
        disarm(chat)
        t = teams[last["team"]]
        entry = t["squad"].pop()
        t["purse"] += entry["p"]
        t["rtm"] += entry["how"] == "RTM"
        current = [a["lot"]] if a["lot"] else []
        a.update(queue=[last["lot"], *current, *a["queue"]], lot=None, leader=None, bid=0,
                 stage="gap", phase="live", last=None, set=last["lot"]["set"])
        save(chat)
        await m.reply(ok(E(f"Sale of {entry['n']} undone. Auctioning again in {LOT_GAP}s.")))
        return arm(chat, LOT_GAP)
    if name == "pauseauc" and a["phase"] == "live":
        disarm(chat)
        a["phase"] = "paused"
        save(chat)
        return await m.reply(ok("Auction paused."))
    if name == "resumeauc" and (a["phase"] == "paused" or a["phase"] == "live" and chat not in tasks):
        a["phase"] = "live"
        save(chat)
        if not a["lot"]:
            if a["stage"] not in ("gap", "between"):
                return await next_lot(chat)
            arm(chat, LOT_GAP)
        elif a["stage"] == "bid":
            start_clock(chat)
        else:
            arm(chat, a["timer"])
        return await m.reply(ok("Auction resumed."))
    if name in ("skiplot", "pass") and a["phase"] == "live" and a["lot"]:
        disarm(chat)
        a["unsold"].append(a["lot"])
        a["lot"] = None
        a["leader"] = None
        await m.reply(ok("Player moved to unsold."))
        return await advance(chat)
    if name in ("accelerated", "startunsold") and a["phase"] == "done" and a["unsold"]:
        wanted = {x.strip().lower() for x in re.split(r"[,\n]", arg) if x.strip()}
        picked = [p for p in a["unsold"] if not wanted or p["n"].lower() in wanted]
        if not picked:
            return await m.reply(bad("None of those names are in /unsold."))
        a.update(queue=[dict(p, set="Accelerated Round") for p in picked],
                 unsold=[p for p in a["unsold"] if p not in picked], phase="live", set=None, fast=True)
        return await next_lot(chat)
    if name == "endauction":
        disarm(chat)
        a.update(phase="ended", lot=None)
        save(chat)
        return await report(chat, a)
    await m.reply(bad("That command can't be used right now."))


def squad_lines(t):
    return [f"{i}. {p['n']}{' (OS)' if p['os'] else ''} - {money(p['p'])} [{p['how']}]"
            for i, p in enumerate(t["squad"], 1)]


async def report(chat, a):
    out = []
    for t in a["teams"].values():
        short = f"\n⚠️ Below {SQUAD_MIN} players" if len(t["squad"]) < SQUAD_MIN else ""
        body = E("\n".join(squad_lines(t)) or "No players")
        await say(chat, E(t["name"]), f"{body}\n\nPurse left: {money(t['purse'])}{short}", "🏆")
        out += [t["name"], *squad_lines(t), f"Purse left: {money(t['purse'])}", ""]
    out += ["UNSOLD", *[p["n"] for p in a["unsold"]]]
    buys = sorted(((p["p"], p["n"], t["name"]) for t in a["teams"].values()
                   for p in t["squad"] if p["how"] != "Retained"), reverse=True)[:5]
    if buys:
        await say(chat, "🌟 Top 5 Buys", E("\n".join(f"💸 {n} → {tn}: {money(v)}" for v, n, tn in buys)), "💎")
    f = io.BytesIO("\n".join(out).encode())
    f.name = "auction_result.txt"
    await bot.send_document(chat, f)


async def show(m, a, name):
    if name == "unsold":
        body = "\n".join(p["n"] for p in a["unsold"]) or "None"
    elif name == "sets":
        counts = {}
        for p in (a["sets"] if a["phase"] == "setup" else a["queue"]):
            counts[p["set"]] = counts.get(p["set"], 0) + 1
        body = "\n".join(f"{k}: {v}" for k, v in counts.items()) or "None left"
    else:
        body = "\n".join(
            f"{t['name']}: {money(t['purse'])} | {len(t['squad'])}/{SQUAD_MAX} | "
            f"OS {sum(p['os'] for p in t['squad'])}/{OS_MAX}"
            + (f" | RTM {t['rtm']}" if a["mode"] == "mega" and a["phase"] != "setup" else "")
            for t in a["teams"].values()) or "No teams yet"
        mine = team_of(a, m.from_user)
        if name == "purse" and mine:
            body += "\n\nYour squad:\n" + ("\n".join(squad_lines(a["teams"][mine])) or "Empty")
    await m.reply(M(name.title(), "{b}", {"teams": "🏟", "purse": "👛", "sets": "🗂", "unsold": "💔"}[name], expand=True, b=E(body[:3500])))


COMMANDS = ["auction", "auchelp", "addteam", "addvc", "retain", "unretain", "addset", "setpurse", "settimer",
            "setgap", "startauction", "pauseauc", "resumeauc", "skiplot", "startunsold", "accelerated",
            "endauction", "sold", "pass", "addcap", "clearsets", "setimg", "delimg", "checkimages", "auctioneer", "undosale", "bid", "rtm", "teams", "team", "purse", "sets", "unsold",
            "addgif", "delgifs", "setlogo", "setplayzone"]


def register_auction(app):
    app.add_handler(MessageHandler(command, filters.command(COMMANDS) & filters.group), 7)
    app.add_handler(CallbackQueryHandler(choose_mode, filters.regex(r"^auc:(mini|mega)$")), -7)
