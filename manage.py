"""Group management: help/start, bans & warns, admin tools, locks/blocklist/flood/raid, filters/notes/rules, greetings."""
import re
import time
from collections import defaultdict, deque
from datetime import timedelta

from pyrogram import filters
from pyrogram.enums import ChatMembersFilter, ChatMemberStatus, ChatType
from pyrogram.enums import MessageEntityType as ET
from pyrogram.errors import RPCError
from pyrogram.handlers import CallbackQueryHandler, MessageHandler

from common import *  # noqa: F401,F403
from common import SUPPORT_URL, OWNER_URL, BOT_NAME, grid  # noqa: F401



# ════════════════════ misc ════════════════════
# name -> (emoji, button colour, page body).  Bodies are static templates (fx-styled, quoted).
HELP = {
    "Music": ("🎵", "success",
              "/play &lt;song/link&gt; – play instantly\n"
              "/pause, /resume, /skip\n/stop – stop and leave the voice chat\n/queue – up next\n"
              "/autoplay [on/off] – keep the music going\nCard buttons: seek, loop, shuffle, filters, settings\n/tagall [text] – mention everyone, /cancel to stop"),
    "Games": ("🎮", "success",
              "/uno, /ludo, /ttt, /endgame\n/new4, /new5, /new6, /endword\n/c4, /rps, /hangman, /math, /guess\n/dice, /dart, /basket, /football, /bowling, /slot\n/word – start a word round\n/wordgame on/off – a word every 2h\n/top – diamonds"),
    "Chat": ("💬", "primary", "Say my name or reply to me to chat.\n/chatbot on/off (admins)"),
    "Admin": ("👑", "primary",
              "/promote &lt;reply/@user/id&gt; [title] – e.g. /promote @user Captain\n/demote &lt;reply/@user/id&gt;\n/adminlist\n/admincache – refresh admin cache\n/adminerror &lt;on/off&gt;"),
    "Bans": ("🔨", "danger",
             "/kickme\n/ban /dban /sban /tban &lt;user&gt; [time] [reason]\n/unban\n"
             "/mute /dmute /smute /tmute\n/unmute\n/kick /dkick /skick\nTimes: 30s, 4m, 3h, 6d, 5w"),
    "Warnings": ("⚠️", "danger",
                 "/warn /dwarn /swarn &lt;user&gt; [reason]\n/warns [user]\n/rmwarn, /resetwarns\n"
                 "/setwarnlimit &lt;n&gt;\n/setwarnmode &lt;ban/kick/mute&gt;"),
    "Antiflood": ("🌊", "primary",
                  "/flood – settings\n/setflood &lt;n/off&gt;\n/setfloodtimer &lt;count&gt; &lt;30s&gt;\n"
                  "/floodmode &lt;ban/mute/kick/warn/tban/tmute&gt; [time]\n/clearflood &lt;on/off&gt;"),
    "AntiRaid": ("🛡", "primary",
                 "/antiraid [time/off]\n/raidtime &lt;time&gt; (default 6h)\n/raidactiontime &lt;time&gt; (default 1h)\n"
                 "/autoantiraid &lt;joins/min or off&gt;"),
    "Locks": ("🔒", "danger",
              "/lock &lt;items&gt;, /unlock &lt;items&gt;\n/locks, /locktypes\n/lockwarns &lt;on/off&gt;"),
    "Blocklists": ("🚫", "danger",
                   "/addblocklist &lt;trigger&gt; [reason]\n/rmblocklist &lt;trigger&gt;\n/blocklist\n"
                   "/blocklistmode &lt;nothing/ban/mute/kick/warn/tban/tmute&gt;\n/blocklistdelete &lt;on/off&gt;\n"
                   "/setblocklistreason, /resetblocklistreason\nWildcards: ? one char, * any chars, ** any chars incl. spaces"),
    "Approval": ("✅", "success",
                 "Approved users are ignored by locks, blocklists and antiflood.\n/approval – check status\n"
                 "/approve, /unapprove, /approved, /unapproveall"),
    "Filters": ("🧩", "primary",
                "/filter &lt;trigger&gt; &lt;reply&gt;\n/filters, /stopfilter &lt;trigger&gt; (or /stop &lt;trigger&gt;), /stopall\n\n"
                "Media: reply to a photo/video/gif/sticker with /filter trigger, or send the media with "
                "/filter trigger text as its caption."),
    "Notes": ("📝", "primary",
              "/save &lt;name&gt; &lt;text&gt; (or reply to a message/media)\n/get &lt;name&gt; or #name\n/notes, /clear &lt;name&gt;, /clearall"),
    "Greetings": ("👋", "success",
                  "/welcome [on/off], /goodbye [on/off]\n/setwelcome, /setgoodbye\n/resetwelcome, /resetgoodbye\n"
                  "/cleanwelcome &lt;on/off&gt;, /cleanservice &lt;on/off&gt;\n\n"
                  "Media welcome: reply to an image/video/gif with /setwelcome, or send the media with /setwelcome text."),
    "Rules": ("📜", "primary", "/setrules &lt;text&gt; (media allowed)\n/rules\n/clearrules"),
    "Pin & Purge": ("📌", "primary",
                    "/pin [loud] (reply)\n/unpin [reply]\n/unpinall\n/purge – delete everything from the replied message down\n/del – delete the replied message"),
    "Formatting": ("🎨", "success",
                   "Use Telegram's own bold/italic/links.\nButtons: [Label](buttonurl://example.com)\n"
                   "Same row: [Label](buttonurl://example.com:same)\n"
                   "Fillings: {first} {last} {fullname} {username} {mention} {id} {chatname} {count}"),
    "Misc": ("✨", "primary", "/id – chat and user IDs\n/info – user info\n/ping\nReply with /report or @admin to alert admins."),
}

MAIN_BODY = ("🎵 <b>Music</b> in voice chats with filters\n"
             "🎮 <b>Games</b> and word drops for diamonds\n"
             "💬 <b>Chat</b> with me any time\n"
             "🛡 <b>Management</b> to keep your group safe\n\n"
             "<i>Tap a button below to explore.</i>")


def _main_kb():
    btns = [B(f"{e} {n}", f"help:{n}", style=s) for n, (e, s, _) in HELP.items()]
    return KB(grid(btns, 2))


def _page(key):
    emoji, _, body = HELP[key]
    return (M(key, body, emoji, foot=True),
            KB([[B("◀️ Back", "help:back", style="primary"), B("🏠 Home", "home:start", style="success")]]))


async def start(c, m):
    if m.chat.type != ChatType.PRIVATE:
        return await m.reply_text(
            M("I'm Alive!", "Send /help in private for the full guide.\nUse /play to start the music.", "✨", foot=True),
            reply_markup=KB([[B("📚 Help", url=f"https://t.me/{c.me.username}?start=help", style="primary")]]))
    if len(m.command) > 1 and m.command[1] == "help":
        return await help_cmd(c, m)
    text, kw = _start_panel(c)
    await m.reply_text(text, **kw)


def _start_panel(c):
    rows = [[B("➕ Add me to your group", url=f"https://t.me/{c.me.username}?startgroup=true", style="success")],
            [B("🎵 Music", "help:Music", style="primary"), B("🛡 Management", "help:Admin", style="danger")],
            [B("🎮 Games", "help:Games", style="success"), B("💬 Chat", "help:Chat", style="primary")],
            [B("📚 All commands", "help:back", style="danger")]]
    extra = []
    if SUPPORT_URL:
        extra.append(B("💬 Support", url=SUPPORT_URL, style="success"))
    if OWNER_URL:
        extra.append(B("👑 Owner", url=OWNER_URL, style="primary"))
    if extra:
        rows.append(extra)
    text = M(f"Welcome to {BOT_NAME}",
             "👋 Hey, I'm your group's new friend!\n\n" + MAIN_BODY, "✨", foot=True)
    return text, {"reply_markup": KB(rows)}


async def help_cmd(c, m):
    if m.chat.type != ChatType.PRIVATE:
        return await m.reply_text(
            M("Help", "Contact me in PM for the full guide.", "📚"),
            reply_markup=KB([[B("📚 Open help", url=f"https://t.me/{c.me.username}?start=help", style="primary")]]))
    await m.reply_text(M("Help & Commands", MAIN_BODY, "📚", foot=True), reply_markup=_main_kb())


async def help_cb(c, q):
    key = q.data.split(":", 1)[1]
    try:
        if key == "back" or key not in HELP:
            await q.message.edit_text(M("Help & Commands", MAIN_BODY, "📚", foot=True), reply_markup=_main_kb())
        else:
            text, kb = _page(key)
            await q.message.edit_text(text, reply_markup=kb)
    except Exception as e:  # "message is not modified" when the same button is tapped twice
        if "not_modified" not in str(e).lower() and "not modified" not in str(e).lower():
            raise
    await q.answer()


async def home_cb(c, q):
    text, kw = _start_panel(c)
    try:
        await q.message.edit_text(text, **kw)
    except Exception:
        pass
    await q.answer()


async def get_id(c, m):
    body = "Chat ID: {chat}\nYour ID: {me}"
    kw = {"chat": f"<code>{m.chat.id}</code>", "me": f"<code>{m.from_user.id if m.from_user else 0}</code>"}
    if m.reply_to_message and m.reply_to_message.from_user:
        body += "\nReplied user ID: {r}"
        kw["r"] = f"<code>{m.reply_to_message.from_user.id}</code>"
    await m.reply_text(M("IDs", body, "🆔", **kw))


async def info(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        uid = m.from_user.id
    try:
        u = await c.get_users(uid)
    except Exception:
        return await m.reply_text(M("User Info", "ID: {i}", "👤", i=f"<code>{uid}</code>"))
    await m.reply_text(M("User Info", "ID: {i}\nName: {n}\nUsername: {u}\nLink: {l}", "👤",
                         i=f"<code>{u.id}</code>", n=esc(full_name(u)),
                         u=f"@{u.username}" if u.username else "none", l=mention(u.id, "profile")))


async def ping(c, m):
    t = time.time()
    msg = await m.reply_text(M("Pong!", "", "🏓"))
    await msg.edit_text(M("Pong!", "Latency: {ms} ms", "🏓", ms=int((time.time() - t) * 1000)))


async def report(c, m):
    r = m.reply_to_message
    if m.chat.type == ChatType.PRIVATE or not r or not r.from_user:
        return await m.reply_text(bad("Reply to the message you want to report."))
    if m.from_user and r.from_user.id == m.from_user.id:
        return await m.reply_text(bad("You can't report yourself."))
    tags = ""
    async for a in c.get_chat_members(m.chat.id, filter=ChatMembersFilter.ADMINISTRATORS):
        if not a.user.is_bot:
            tags += f'<a href="tg://user?id={a.user.id}">\u200b</a>'
    await r.reply_text(M("Reported", "{u} was reported to the admins.", "🚨",
                         u=mention(r.from_user.id, full_name(r.from_user))) + tags)


_seen = {}


async def track(c, m):
    """Remember @username -> id so admins can use /ban @username."""
    users = [m.from_user]
    if m.reply_to_message:
        users.append(m.reply_to_message.from_user)
    users += list(m.new_chat_members or [])
    for u in users:
        if u and u.username and _seen.get(u.id) != u.username.lower():
            _seen[u.id] = u.username.lower()
            db.put(0, "uname", u.username.lower(), u.id)


def register_misc(app):
    cmd(app, "start", start)
    cmd(app, "help", help_cmd)
    cmd(app, "id", get_id)
    cmd(app, "info", info)
    cmd(app, "ping", ping)
    cmd(app, "report", report)
    app.add_handler(MessageHandler(report, filters.group & filters.regex(re.compile(r"(?i)^@admins?\b"))), group=4)
    app.add_handler(CallbackQueryHandler(help_cb, filters.regex(r"^help:")))
    app.add_handler(CallbackQueryHandler(home_cb, filters.regex(r"^home:")))
    app.add_handler(CallbackQueryHandler(promote_cb, filters.regex(r"^pr:")))
    app.add_handler(MessageHandler(track, filters.all), group=-2)


# ════════════════════ moderation ════════════════════
VERB = {"ban": ("Banned", "🔨"), "mute": ("Muted", "🔇"), "kick": ("Kicked", "👢")}
PAST = {"ban": "banned", "mute": "muted", "kick": "kicked"}


async def do_action(c, m, action, silent=False, delete=False, timed=False):
    chat = m.chat
    uid, name, rest = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("I can't find that user. Reply to them, or use an ID / an @username I've seen."))
    if uid == c.me.id:
        return await m.reply_text(bad("Nice try. I won't do that to myself."))
    if await is_admin(c, chat.id, uid):
        return await m.reply_text(bad("I can't do that to an admin."))
    td, tstr = None, ""
    if timed:
        td = parse_time(rest[0]) if rest else None
        if not td:
            return await m.reply_text(bad("Give a duration, e.g. 4m, 3h, 6d, 5w."))
        tstr, rest = rest[0], rest[1:]
    try:
        await apply_action(c, chat.id, uid, action, td)
    except RPCError as e:
        return await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))
    if delete and m.reply_to_message:
        await safe_delete(m.reply_to_message)
    if silent:
        return await safe_delete(m)
    word, icon = VERB[action]
    body, kw = "User: {u}", {"u": mention(uid, name)}
    if tstr:
        body += "\nDuration: {t}"
        kw["t"] = esc(tstr)
    if rest:
        body += "\nReason: {r}"
        kw["r"] = esc(" ".join(rest))
    await m.reply_text(M(word, body, icon, **kw))


def mk(action, **kw):
    async def h(c, m):
        await do_action(c, m, action, **kw)
    return admin_only("can_restrict_members")(h)


def mk_undo(action):
    async def h(c, m):
        uid, name, _ = await extract_user(c, m)
        if not uid:
            return await m.reply_text(bad("I can't find that user."))
        try:
            await apply_action(c, m.chat.id, uid, action)
        except RPCError as e:
            return await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))
        word, icon = ("Unbanned", "🕊") if action == "unban" else ("Unmuted", "🔊")
        await m.reply_text(M(word, "User: {u}", icon, u=mention(uid, name)))
    return admin_only("can_restrict_members")(h)


async def kickme(c, m):
    if not is_group(m) or not m.from_user:
        return
    if await is_admin(c, m.chat.id, m.from_user.id):
        return await m.reply_text(bad("I can't kick admins."))
    try:
        await apply_action(c, m.chat.id, m.from_user.id, "kick")
        await m.reply_text(M("Bye!", "See you around 👋", "👢"))
    except RPCError as e:
        await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))


# ------------------------------------------------------------------ warnings
async def warn_user(bot, chat_id, uid, name, reason=""):
    """Add a warning; returns the panel to send. Used by /warn and by blocklist/flood 'warn' modes."""
    rec = db.get(chat_id, "warn", str(uid), {"count": 0, "reasons": []})
    rec["count"] += 1
    if reason:
        rec["reasons"].append(reason)
    limit = db.get(chat_id, "set", "warn_limit", 3)
    tail, kw = ("\nReason: {r}", {"r": esc(reason)}) if reason else ("", {})
    if rec["count"] >= limit:
        mode = db.get(chat_id, "set", "warn_mode", "ban")
        try:
            await apply_action(bot, chat_id, uid, mode)
        except RPCError as e:
            return bad("Couldn't {a} {u}: {e}", a=mode, u=mention(uid, name), e=esc(emsg(e)))
        db.delete(chat_id, "warn", str(uid))
        return M("Limit Reached", "{u} hit {n}/{n} warnings and was {p}." + tail, "🚨",
                 u=mention(uid, name), n=limit, p=PAST[mode], **kw)
    db.put(chat_id, "warn", str(uid), rec)
    return M("Warned", "User: {u}\nWarnings: {c}/{n}" + tail, "⚠️",
             u=mention(uid, name), c=rec["count"], n=limit, **kw)


def mk_warn(silent=False, delete=False):
    async def h(c, m):
        uid, name, rest = await extract_user(c, m)
        if not uid:
            return await m.reply_text(bad("Reply to a user (or give an ID/@username) to warn them."))
        if await is_admin(c, m.chat.id, uid):
            return await m.reply_text(bad("I can't warn admins."))
        txt = await warn_user(c, m.chat.id, uid, name, " ".join(rest))
        if delete and m.reply_to_message:
            await safe_delete(m.reply_to_message)
        if silent:
            return await safe_delete(m)
        await m.reply_text(txt)
    return admin_only("can_restrict_members")(h)


async def warns(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        uid, name = m.from_user.id, full_name(m.from_user)
    rec = db.get(m.chat.id, "warn", str(uid), {"count": 0, "reasons": []})
    limit = db.get(m.chat.id, "set", "warn_limit", 3)
    body, kw = "User: {u}\nWarnings: {c}/{n}", {}
    if rec["reasons"]:
        body += "\n\nReasons:\n{r}"
        kw["r"] = "\n".join(f"• {esc(r)}" for r in rec["reasons"])
    await m.reply_text(M("Warnings", body, "⚠️", u=mention(uid, name), c=rec["count"], n=limit, **kw))


@admin_only("can_restrict_members")
async def resetwarns(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username."))
    db.delete(m.chat.id, "warn", str(uid))
    await m.reply_text(ok("Warnings reset for {u}.", u=mention(uid, name)))


@admin_only("can_restrict_members")
async def rmwarn(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username."))
    rec = db.get(m.chat.id, "warn", str(uid))
    if not rec:
        return await m.reply_text(bad("They have no warnings."))
    rec["count"] -= 1
    if rec["reasons"]:
        rec["reasons"].pop()
    if rec["count"] <= 0:
        db.delete(m.chat.id, "warn", str(uid))
    else:
        db.put(m.chat.id, "warn", str(uid), rec)
    await m.reply_text(ok("Removed one warning from {u}.", u=mention(uid, name)))


@admin_only("can_change_info")
async def setwarnlimit(c, m):
    a = get_args(m)
    if not a or not a[0].isdigit() or int(a[0]) < 1:
        return await m.reply_text(usage("/setwarnlimit <number>"))
    db.put(m.chat.id, "set", "warn_limit", int(a[0]))
    await m.reply_text(ok("Warn limit set to {n}.", n=a[0]))


@admin_only("can_change_info")
async def setwarnmode(c, m):
    a = get_args(m)
    if not a or a[0].lower() not in ("ban", "kick", "mute"):
        return await m.reply_text(usage("/setwarnmode <ban/kick/mute>"))
    db.put(m.chat.id, "set", "warn_mode", a[0].lower())
    await m.reply_text(ok("Warn mode set to {x}.", x=a[0].lower()))


def register_moderation(app):
    for pre, kw in (("", {}), ("d", {"delete": True}), ("s", {"silent": True})):
        cmd(app, pre + "ban", mk("ban", **kw))
        cmd(app, pre + "mute", mk("mute", **kw))
        cmd(app, pre + "kick", mk("kick", **kw))
    cmd(app, "tban", mk("ban", timed=True))
    cmd(app, "tmute", mk("mute", timed=True))
    cmd(app, "unban", mk_undo("unban"))
    cmd(app, "unmute", mk_undo("unmute"))
    cmd(app, "kickme", kickme)
    cmd(app, "warn", mk_warn())
    cmd(app, "dwarn", mk_warn(delete=True))
    cmd(app, "swarn", mk_warn(silent=True))
    cmd(app, ["warns", "warnings"], warns)
    cmd(app, "resetwarns", resetwarns)
    cmd(app, "rmwarn", rmwarn)
    cmd(app, "setwarnlimit", setwarnlimit)
    cmd(app, "setwarnmode", setwarnmode)


# ════════════════════ admin ════════════════════
RIGHTS = {
    "can_delete_messages": "Delete messages",
    "can_restrict_members": "Ban / mute",
    "can_pin_messages": "Pin messages",
    "can_invite_users": "Invite users",
    "can_manage_video_chats": "Voice chats",
    "can_change_info": "Change group info",
    "can_promote_members": "Add new admins",
}
DEFAULT_ON = ("can_delete_messages", "can_restrict_members", "can_pin_messages",
              "can_invite_users", "can_manage_video_chats")
promotions = {}  # (chat_id, message_id) -> pending promotion


async def grantable(c, chat_id, user):
    """Rights this admin may hand out: never more than they hold themselves."""
    if user is None or user.id in OWNERS:
        return set(RIGHTS)
    mem = await get_member(c, chat_id, user.id)
    if mem and mem.status == ChatMemberStatus.OWNER:
        return set(RIGHTS)
    if not mem or mem.status != ChatMemberStatus.ADMINISTRATOR or not mem.privileges:
        return set()
    if not mem.privileges.can_promote_members:
        return set()
    return {r for r in RIGHTS if getattr(mem.privileges, r, False)}


def promote_view(p):
    btns = [B(f"{'✅' if k in p['on'] else '❌'} {label}", f"pr:{k}",
              style="success" if k in p["on"] else "danger") for k, label in RIGHTS.items()]
    rows = grid(btns, 2) + [[B("✔️ Confirm", "pr:ok", style="primary"), B("✖️ Cancel", "pr:no", style="danger")]]
    body = "User: {u}\nTap to choose the rights, then press Confirm."
    return M("Promote", body, "👑", u=mention(p["uid"], p["name"])), KB(rows)


@admin_only("can_promote_members")
async def promote(c, m):
    uid, name, rest = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username.\n"
                                      "Add a title after it: /promote @user Captain"))
    allowed = await grantable(c, m.chat.id, m.from_user)
    p = {"uid": uid, "name": name, "title": " ".join(rest).strip()[:16],
         "on": set(DEFAULT_ON) & allowed, "by": m.from_user.id if m.from_user else None}
    text, kb = promote_view(p)
    msg = await m.reply_text(text, reply_markup=kb)
    promotions[(m.chat.id, msg.id)] = p


async def promote_cb(c, q):
    chat_id, key = q.message.chat.id, (q.message.chat.id, q.message.id)
    p = promotions.get(key)
    if not p:
        return await q.answer("This request expired. Use /promote again.", show_alert=True)
    allowed = await grantable(c, chat_id, q.from_user)
    if not allowed or (p["by"] and q.from_user.id != p["by"]):
        return await q.answer("Only the admin who used /promote can choose.", show_alert=True)
    act = q.data.split(":", 1)[1]
    if act in RIGHTS:
        if act not in allowed:
            return await q.answer("You don't have this right yourself.", show_alert=True)
        p["on"].symmetric_difference_update({act})
        text, kb = promote_view(p)
        await q.answer()
        return await q.message.edit_text(text, reply_markup=kb)
    promotions.pop(key, None)
    await q.answer()
    if act != "ok":
        return await q.message.edit_text(M("Cancelled", "Nobody was promoted.", "✖️"))
    granted = p["on"] & allowed
    try:
        await c.promote_chat_member(chat_id, p["uid"], priv(can_manage_chat=True, **{r: True for r in granted}))
    except RPCError as e:
        return await q.message.edit_text(bad("Failed: {e}", e=esc(emsg(e))))
    clear_admin_cache(chat_id)
    lines = [f"✅ {label}" for r, label in RIGHTS.items() if r in granted] or ["Basic admin only"]
    if p["title"]:
        try:
            await c.set_administrator_title(chat_id, p["uid"], p["title"])
            lines.append(f"Title: {esc(p['title'])}")
        except RPCError as e:
            lines.append(f"Title failed: {esc(emsg(e))}")
    await q.message.edit_text(M("Promoted", "User: {u}\n{r}", "👑", u=mention(p["uid"], p["name"]),
                                r="\n".join(lines)))


@admin_only("can_promote_members")
async def demote(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username."))
    try:
        await c.promote_chat_member(m.chat.id, uid, priv())
    except RPCError as e:
        return await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))
    clear_admin_cache(m.chat.id)
    await m.reply_text(M("Demoted", "User: {u}", "⬇️", u=mention(uid, name)))


async def adminlist(c, m):
    if not is_group(m):
        return await m.reply_text(bad("Groups only."))
    owners, admins = [], []
    async for a in c.get_chat_members(m.chat.id, filter=ChatMembersFilter.ADMINISTRATORS):
        if a.user.is_bot:
            continue
        line = f"{'👑' if a.status == ChatMemberStatus.OWNER else '•'} {mention(a.user.id, full_name(a.user))}"
        (owners if a.status == ChatMemberStatus.OWNER else admins).append(line)
    await m.reply_text(M("Admins · {t}", "{l}", "👑", t=esc(m.chat.title), l="\n".join(owners + admins)))


@admin_only()
async def admincache(c, m):
    clear_admin_cache(m.chat.id)
    await m.reply_text(ok("Admin cache refreshed."))


@admin_only()
async def anonadmin(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/adminerror <yes/no/on/off>"))
    db.put(m.chat.id, "set", "adminerror", v)
    await m.reply_text(ok("Admin error messages: {v}.", v="on" if v else "off"))


@admin_only("can_pin_messages")
async def pin(c, m):
    r = m.reply_to_message
    if not r:
        return await m.reply_text(bad("Reply to the message you want to pin. Add {w} to notify members.",
                                      w="<code>loud</code>"))
    loud = any(x.lower() in ("loud", "notify") for x in get_args(m))
    try:
        await c.pin_chat_message(m.chat.id, r.id, disable_notification=not loud)
    except RPCError as e:
        await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))


@admin_only("can_pin_messages")
async def unpin(c, m):
    r = m.reply_to_message
    try:
        if r:
            await c.unpin_chat_message(m.chat.id, r.id)
        else:
            return await m.reply_text(bad("Reply to the message you want to unpin."))
    except RPCError as e:
        await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))


@owner_only
async def unpinall(c, m):
    try:
        await c.unpin_all_chat_messages(m.chat.id)
        await m.reply_text(ok("Unpinned all messages."))
    except RPCError as e:
        await m.reply_text(bad("Failed: {e}", e=esc(emsg(e))))


@admin_only("can_delete_messages")
async def purge(c, m):
    r = m.reply_to_message
    if not r:
        return await m.reply_text(bad("Reply to the message you want to purge from."))
    ids = list(range(r.id, m.id + 1))
    for i in range(0, len(ids), 100):
        try:
            await c.delete_messages(m.chat.id, ids[i:i + 100])
        except Exception:
            pass
    done = await c.send_message(m.chat.id, ok("Purge complete.", title="Purged"), **reply_kw(None, thread(m)))
    del_later(done, 5)


@admin_only("can_delete_messages")
async def del_msg(c, m):
    if not m.reply_to_message:
        return await m.reply_text(bad("Reply to the message you want to delete."))
    await safe_delete(m.reply_to_message)
    await safe_delete(m)


def register_admin(app):
    cmd(app, "promote", promote)
    cmd(app, "demote", demote)
    cmd(app, "adminlist", adminlist)
    cmd(app, "admincache", admincache)
    cmd(app, "adminerror", anonadmin)
    cmd(app, "pin", pin)
    cmd(app, "unpin", unpin)
    cmd(app, "unpinall", unpinall)
    cmd(app, "purge", purge)
    cmd(app, "del", del_msg)


# ════════════════════ protection ════════════════════
MODES = ("nothing", "ban", "mute", "kick", "warn", "tban", "tmute")
INVITE = re.compile(r"(t\.me/(\+|joinchat/)|telegram\.me/joinchat)", re.I)


def _has(m, *types):
    return any(e.type in types for e in list(m.entities or []) + list(m.caption_entities or []))


LOCKS = {
    "all": lambda m: True,
    "audio": lambda m: bool(m.audio),
    "voice": lambda m: bool(m.voice),
    "video": lambda m: bool(m.video),
    "videonote": lambda m: bool(m.video_note),
    "photo": lambda m: bool(m.photo),
    "sticker": lambda m: bool(m.sticker),
    "gif": lambda m: bool(m.animation),
    "document": lambda m: bool(m.document and not m.animation),
    "media": lambda m: bool(m.photo or m.video or m.animation or m.document or m.audio
                            or m.voice or m.video_note or m.sticker),
    "contact": lambda m: bool(m.contact),
    "location": lambda m: bool(m.location or m.venue),
    "poll": lambda m: bool(m.poll),
    "game": lambda m: bool(m.game),
    "emojigame": lambda m: bool(m.dice),
    "forward": lambda m: bool(m.forward_date or getattr(m, "forward_origin", None)),
    "inline": lambda m: bool(m.via_bot),
    "command": lambda m: (m.text or "").startswith("/"),
    "url": lambda m: _has(m, ET.URL, ET.TEXT_LINK),
    "email": lambda m: _has(m, ET.EMAIL),
    "invitelink": lambda m: bool(INVITE.search(m.text or m.caption or "")),
    "bot": lambda m: False,  # enforced on join (see greetings.py)
}


# ------------------------------------------------------------------ raid helpers (used by greetings.py)
_joins = defaultdict(deque)


def raid_active(chat_id):
    return db.get(chat_id, "set", "raid_until", 0) > time.time()


def note_join(chat_id):
    n = db.get(chat_id, "set", "autoraid", 0)
    if not n:
        return
    dq, now = _joins[chat_id], time.time()
    dq.append(now)
    while dq and now - dq[0] > 60:
        dq.popleft()
    if len(dq) > n:
        db.put(chat_id, "set", "raid_until", now + db.get(chat_id, "set", "raidtime", 21600))


# ------------------------------------------------------------------ enforcement
def bl_regex(trigger):
    p = re.escape(trigger).replace(r"\*\*", ".*").replace(r"\*", r"\S*").replace(r"\?", r"\S")
    return re.compile(rf"(?<!\w){p}(?!\w)", re.I)


async def run_mode(bot, chat, user, mode, reason, thread_id=None):
    parts = (mode or "nothing").split()
    a = parts[0]
    if a == "nothing":
        return
    name = full_name(user)
    try:
        if a == "warn":
            txt = await warn_user(bot, chat.id, user.id, name, reason)
        else:
            td = parse_time(parts[1]) if len(parts) > 1 else None
            if a in ("tban", "tmute"):
                td = td or timedelta(days=1)
            await apply_action(bot, chat.id, user.id, {"tban": "ban", "tmute": "mute"}.get(a, a), td)
            txt = M("Action Taken", "User: {u}\nAction: {a}\nReason: {r}", "🛡",
                    u=mention(user.id, name), a=esc(a), r=esc(reason))
    except RPCError as e:
        txt = bad("Couldn't {a} {u}: {e}", a=a, u=mention(user.id, name), e=esc(emsg(e)))
    await bot.send_message(chat.id, txt, **reply_kw(None, thread_id))


_flood = {}
_timed = defaultdict(deque)


async def protect(c, m):
    chat, user = m.chat, m.from_user
    if not user or m.sender_chat:
        return
    if await msg_is_admin(c, m) or db.get(chat.id, "approved", str(user.id)):
        return
    text = m.text or m.caption or ""

    # --- locks
    locked = db.items(chat.id, "lock")
    hit = next((t for t in locked if t in LOCKS and LOCKS[t](m)), None)
    if hit:
        await safe_delete(m)
        if db.get(chat.id, "set", "lockwarns", False):
            n = await c.send_message(chat.id, M("Locked", "{u}, {k} is locked here.", "🔒",
                                                u=mention(user.id, full_name(user)), k=f"<code>{hit}</code>"),
                                     **reply_kw(None, thread(m)))
            del_later(n, 6)
        return m.stop_propagation()

    # --- blocklist
    if text:
        for trig, reason in db.items(chat.id, "bl").items():
            if bl_regex(trig).search(text):
                if db.get(chat.id, "set", "bl_delete", True):
                    await safe_delete(m)
                mode = db.get(chat.id, "set", "bl_mode", "nothing")
                await run_mode(c, chat, user, mode,
                               reason or db.get(chat.id, "set", "bl_reason", "") or f"Blocklisted: {trig}",
                               thread(m))
                return m.stop_propagation()

    # --- antiflood
    limit = db.get(chat.id, "set", "flood", 0)
    timer = db.get(chat.id, "set", "flood_timer", None)  # [count, seconds]
    ids = None
    if limit:
        st = _flood.get(chat.id)
        if st and st["uid"] == user.id:
            st["ids"].append(m.id)
        else:
            st = _flood[chat.id] = {"uid": user.id, "ids": [m.id]}
        if len(st["ids"]) >= limit:
            ids = st["ids"]
            _flood.pop(chat.id, None)
    if ids is None and timer:
        dq, now = _timed[(chat.id, user.id)], time.time()
        dq.append((now, m.id))
        while dq and now - dq[0][0] > timer[1]:
            dq.popleft()
        if len(dq) >= timer[0]:
            ids = [i for _, i in dq]
            dq.clear()
    if ids is not None:
        if db.get(chat.id, "set", "clearflood", False):
            try:
                await c.delete_messages(chat.id, ids)
            except Exception:
                pass
        await run_mode(c, chat, user, db.get(chat.id, "set", "flood_mode", "mute"),
                       "Flooding the chat.", thread(m))
        return m.stop_propagation()


# ------------------------------------------------------------------ approval
@admin_only()
async def approve(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username."))
    db.put(m.chat.id, "approved", str(uid), name)
    await m.reply_text(M("Approved", "{u} is approved.\nLocks, blocklists and antiflood won't apply to them.", "✅",
                         u=mention(uid, name)))


@admin_only()
async def unapprove(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        return await m.reply_text(bad("Reply to a user or give an ID/@username."))
    if db.delete(m.chat.id, "approved", str(uid)):
        await m.reply_text(ok("{u} is no longer approved.", u=mention(uid, name)))
    else:
        await m.reply_text(bad("They weren't approved."))


@admin_only()
async def approved(c, m):
    d = db.items(m.chat.id, "approved")
    if not d:
        return await m.reply_text(note("No approved users."))
    await m.reply_text(M("Approved Users", "{l}", "✅", l="\n".join(f"• {mention(int(k), v)}" for k, v in d.items())))


@owner_only
async def unapproveall(c, m):
    await m.reply_text(ok("Unapproved {n} users.", n=db.clear(m.chat.id, "approved")))


async def approval(c, m):
    uid, name, _ = await extract_user(c, m)
    if not uid:
        uid, name = m.from_user.id, full_name(m.from_user)
    is_ok = db.get(m.chat.id, "approved", str(uid))
    await m.reply_text(note("{u} is {s}.", u=mention(uid, name), s="approved" if is_ok else "not approved",
                            title="Approval"))


# ------------------------------------------------------------------ locks
def _lock_args(m):
    return [a.lower() for a in get_args(m)]


@admin_only("can_change_info")
async def lock(c, m):
    a = _lock_args(m)
    badk = [x for x in a if x not in LOCKS]
    if not a or badk:
        return await m.reply_text(bad("Unknown lock type: {x}. See /locktypes.", x=esc(", ".join(badk) or "(none given)")))
    for x in a:
        db.put(m.chat.id, "lock", x, True)
    await m.reply_text(M("Locked", "{x}", "🔒", x=esc(", ".join(a))))


@admin_only("can_change_info")
async def unlock(c, m):
    a = _lock_args(m)
    if not a:
        return await m.reply_text(usage("/unlock <type(s)>"))
    for x in a:
        db.delete(m.chat.id, "lock", x)
    await m.reply_text(M("Unlocked", "{x}", "🔓", x=esc(", ".join(a))))


async def locks(c, m):
    d = sorted(db.items(m.chat.id, "lock"))
    await m.reply_text(M("Active Locks", "{x}", "🔒", x=esc(", ".join(d)) if d else "nothing"))


async def locktypes(c, m):
    await m.reply_text(M("Lockable Items", "{x}", "🔒", x=esc(", ".join(sorted(LOCKS))), expand=True))


@admin_only("can_change_info")
async def lockwarns(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/lockwarns <yes/no/on/off>"))
    db.put(m.chat.id, "set", "lockwarns", v)
    await m.reply_text(ok("Lock warnings {v}.", v="on" if v else "off"))


# ------------------------------------------------------------------ blocklist
@admin_only("can_change_info")
async def addblocklist(c, m):
    trig, reason = split_trigger(raw_after_command(m))
    if not trig:
        return await m.reply_text(usage('/addblocklist <trigger> <reason>   (quote multi-word: "bad word")'))
    db.put(m.chat.id, "bl", trig, reason.strip())
    await m.reply_text(M("Blocklisted", "{t}", "🚫", t=f"<code>{esc(trig)}</code>"))


@admin_only("can_change_info")
async def rmblocklist(c, m):
    trig, _ = split_trigger(raw_after_command(m))
    if trig and db.delete(m.chat.id, "bl", trig):
        await m.reply_text(ok("Removed from the blocklist."))
    else:
        await m.reply_text(bad("That trigger isn't blocklisted."))


@owner_only
async def unblocklistall(c, m):
    await m.reply_text(ok("Removed {n} blocklist triggers.", n=db.clear(m.chat.id, "bl")))


async def blocklist(c, m):
    d = db.items(m.chat.id, "bl")
    if not d:
        return await m.reply_text(note("The blocklist is empty."))
    mode = db.get(m.chat.id, "set", "bl_mode", "nothing")
    await m.reply_text(M("Blocklist · {a}", "{l}", "🚫", a=esc(mode),
                         l="\n".join(f"• <code>{esc(k)}</code>" for k in sorted(d)), expand=len(d) > 10))


@admin_only("can_change_info")
async def blocklistmode(c, m):
    a = get_args(m)
    if not a or a[0].lower() not in MODES:
        return await m.reply_text(usage("/blocklistmode <nothing/ban/mute/kick/warn/tban/tmute> [time]"))
    db.put(m.chat.id, "set", "bl_mode", " ".join(a).lower())
    await m.reply_text(ok("Blocklist action: {a}", a=esc(" ".join(a).lower())))


@admin_only("can_change_info")
async def blocklistdelete(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/blocklistdelete <yes/no/on/off>"))
    db.put(m.chat.id, "set", "bl_delete", v)
    await m.reply_text(ok("Delete blocklisted messages: {v}.", v="on" if v else "off"))


@admin_only("can_change_info")
async def setblocklistreason(c, m):
    db.put(m.chat.id, "set", "bl_reason", raw_after_command(m))
    await m.reply_text(ok("Default blocklist reason set."))


@admin_only("can_change_info")
async def resetblocklistreason(c, m):
    db.delete(m.chat.id, "set", "bl_reason")
    await m.reply_text(ok("Default blocklist reason reset."))


# ------------------------------------------------------------------ antiflood
async def flood(c, m):
    cid = m.chat.id
    lim = db.get(cid, "set", "flood", 0)
    t = db.get(cid, "set", "flood_timer", None)
    await m.reply_text(M(
        "Antiflood", "Consecutive: {a}\nTimed: {b}\nAction: {c}\nClear flood messages: {d}", "🌊",
        a=f"{lim} msgs" if lim else "off", b=f"{t[0]} msgs / {t[1]}s" if t else "off",
        c=esc(db.get(cid, "set", "flood_mode", "mute")),
        d="on" if db.get(cid, "set", "clearflood", False) else "off"))


@admin_only("can_change_info")
async def setflood(c, m):
    a = get_args(m)
    if not a:
        return await m.reply_text(usage("/setflood <number/off>"))
    if a[0].lower() in ("off", "no", "0"):
        db.put(m.chat.id, "set", "flood", 0)
        return await m.reply_text(ok("Antiflood disabled."))
    if not a[0].isdigit() or int(a[0]) < 2:
        return await m.reply_text(bad("Give a number of 2 or more."))
    db.put(m.chat.id, "set", "flood", int(a[0]))
    await m.reply_text(ok("Antiflood triggers after {n} consecutive messages.", n=a[0]))


@admin_only("can_change_info")
async def setfloodtimer(c, m):
    a = get_args(m)
    if a and a[0].lower() in ("off", "no"):
        db.put(m.chat.id, "set", "flood_timer", None)
        return await m.reply_text(ok("Timed antiflood disabled."))
    td = parse_time(a[1]) if len(a) > 1 else None
    if not a or not a[0].isdigit() or not td:
        return await m.reply_text(usage("/setfloodtimer <count> <duration>   e.g. /setfloodtimer 10 30s"))
    db.put(m.chat.id, "set", "flood_timer", [int(a[0]), int(td.total_seconds())])
    await m.reply_text(ok("Timed antiflood: {n} messages in {t}.", n=a[0], t=esc(a[1])))


@admin_only("can_change_info")
async def floodmode(c, m):
    a = get_args(m)
    if not a or a[0].lower() not in MODES[1:]:
        return await m.reply_text(usage("/floodmode <ban/mute/kick/warn/tban/tmute> [time]"))
    db.put(m.chat.id, "set", "flood_mode", " ".join(a).lower())
    await m.reply_text(ok("Flood action: {a}", a=esc(" ".join(a).lower())))


@admin_only("can_change_info")
async def clearflood(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/clearflood <yes/no/on/off>"))
    db.put(m.chat.id, "set", "clearflood", v)
    await m.reply_text(ok("Delete flood messages: {v}.", v="on" if v else "off"))


# ------------------------------------------------------------------ antiraid
def _fmt(secs):
    return f"{int(secs // 3600)}h {int(secs % 3600 // 60)}m"


@admin_only("can_restrict_members")
async def antiraid(c, m):
    a = get_args(m)
    if a and a[0].lower() in ("off", "no") or (not a and raid_active(m.chat.id)):
        db.put(m.chat.id, "set", "raid_until", 0)
        return await m.reply_text(ok("Antiraid disabled."))
    if a:
        td = parse_time(a[0])
        if not td:
            return await m.reply_text(usage("/antiraid [time/off]   e.g. /antiraid 3h"))
        secs = td.total_seconds()
    else:
        secs = db.get(m.chat.id, "set", "raidtime", 21600)
    db.put(m.chat.id, "set", "raid_until", time.time() + secs)
    await m.reply_text(M("Antiraid On", "Enabled for {t}.\nNew joins are temporarily banned.", "🛡", t=_fmt(secs)))


def _time_setting(key, default, label):
    @admin_only("can_restrict_members")
    async def h(c, m):
        a = get_args(m)
        if not a:
            return await m.reply_text(note("{l}: {t}", l=label, t=_fmt(db.get(m.chat.id, "set", key, default))))
        td = parse_time(a[0])
        if not td:
            return await m.reply_text(bad("Give a time like 30m, 6h, 1d."))
        db.put(m.chat.id, "set", key, int(td.total_seconds()))
        await m.reply_text(ok("{l} set to {t}.", l=label, t=esc(a[0])))
    return h


@admin_only("can_restrict_members")
async def autoantiraid(c, m):
    a = get_args(m)
    if not a:
        return await m.reply_text(usage("/autoantiraid <joins per minute/off>"))
    if a[0].lower() in ("off", "no", "0"):
        db.put(m.chat.id, "set", "autoraid", 0)
        return await m.reply_text(ok("Automatic antiraid disabled."))
    if not a[0].isdigit():
        return await m.reply_text(bad("Give a number."))
    db.put(m.chat.id, "set", "autoraid", int(a[0]))
    await m.reply_text(ok("Antiraid auto-enables if more than {n} users join in a minute.", n=a[0]))


def register_protection(app):
    app.add_handler(MessageHandler(protect, filters.group & ~filters.service), group=-1)
    cmd(app, "approve", approve)
    cmd(app, "unapprove", unapprove)
    cmd(app, "approved", approved)
    cmd(app, "unapproveall", unapproveall)
    cmd(app, "approval", approval)
    cmd(app, "lock", lock)
    cmd(app, "unlock", unlock)
    cmd(app, "locks", locks)
    cmd(app, "locktypes", locktypes)
    cmd(app, "lockwarns", lockwarns)
    cmd(app, "addblocklist", addblocklist)
    cmd(app, "rmblocklist", rmblocklist)
    cmd(app, "unblocklistall", unblocklistall)
    cmd(app, "blocklist", blocklist)
    cmd(app, "blocklistmode", blocklistmode)
    cmd(app, "blocklistdelete", blocklistdelete)
    cmd(app, "setblocklistreason", setblocklistreason)
    cmd(app, "resetblocklistreason", resetblocklistreason)
    cmd(app, "flood", flood)
    cmd(app, "setflood", setflood)
    cmd(app, "setfloodtimer", setfloodtimer)
    cmd(app, "floodmode", floodmode)
    cmd(app, "clearflood", clearflood)
    cmd(app, "antiraid", antiraid)
    cmd(app, "raidtime", _time_setting("raidtime", 21600, "Raid duration"))
    cmd(app, "raidactiontime", _time_setting("raidaction", 3600, "Raid ban time"))
    cmd(app, "autoantiraid", autoantiraid)


# ════════════════════ content ════════════════════
def _valid(c):
    return bool(c["text"] or c["type"])


# ------------------------------------------------------------------ filters
@admin_only("can_change_info")
async def add_filter(c, m):
    trig, rest = split_trigger(html_after_command(m))
    if not trig:
        return await m.reply_text(usage('/filter <trigger> <reply>   (multi-word: /filter "good morning" Hello!)')
                                  + "\n\n" + note("Or reply to any message (photo, video, gif, sticker...) with /filter trigger.",
                                                  title="Tip"))
    content = build_content(m, rest)
    if not _valid(content):
        return await m.reply_text(bad("Give me a reply text, or reply to a message/media."))
    db.put(m.chat.id, "filter", trig, content)
    await m.reply_text(ok("Filter {t} saved.", t=f"<code>{esc(trig)}</code>"))


async def list_filters(c, m):
    names = sorted(db.items(m.chat.id, "filter"))
    if not names:
        return await m.reply_text(note("No filters in this chat."))
    await m.reply_text(M("Filters", "{l}", "🧩", l="\n".join(f"• <code>{esc(n)}</code>" for n in names),
                         expand=len(names) > 10))


@admin_only("can_change_info")
async def stop_filter(c, m):
    trig, _ = split_trigger(raw_after_command(m))
    if not trig:
        return await m.reply_text(usage("/stopfilter <trigger>"))
    if db.delete(m.chat.id, "filter", trig):
        await m.reply_text(ok("Filter stopped."))
    else:
        await m.reply_text(bad("No such filter."))


@owner_only
async def stop_all(c, m):
    await m.reply_text(ok("Removed {n} filters.", n=db.clear(m.chat.id, "filter")))


async def filter_watch(c, m):
    text = str(m.text or m.caption or "")
    if not text or text.startswith("/") or not m.from_user or not is_group(m):
        return
    for trig, content in db.items(m.chat.id, "filter").items():
        if re.search(rf"(?<!\w){re.escape(trig)}(?!\w)", text, re.I):
            fills = await make_fills(m.from_user, m.chat, c)
            try:
                await send_content(c, m.chat.id, content, fills, reply_to=m.id, thread_id=thread(m))
            except Exception as e:  # noqa: BLE001
                print("filter send failed:", e)
            break


# ------------------------------------------------------------------ notes
@admin_only("can_change_info")
async def save_note(c, m):
    name, rest = split_trigger(html_after_command(m))
    if not name:
        return await m.reply_text(usage("/save <name> <text>   (or reply to a message/media)"))
    content = build_content(m, rest)
    if not _valid(content):
        return await m.reply_text(bad("Give me some text, or reply to a message/media."))
    db.put(m.chat.id, "note", name, content)
    await m.reply_text(ok("Saved note {n}.\nGet it with {g} or {h}.", n=f"<code>{esc(name)}</code>",
                          g=f"<code>/get {esc(name)}</code>", h=f"<code>#{esc(name)}</code>"))


async def _send_note(c, m, name):
    content = db.get(m.chat.id, "note", name.lower())
    if not content:
        return await m.reply_text(bad("Note not found."))
    fills = await make_fills(m.from_user, m.chat, c)
    await send_content(c, m.chat.id, content, fills, reply_to=m.id, thread_id=thread(m))


async def get_note(c, m):
    a = get_args(m)
    if not a:
        return await m.reply_text(usage("/get <name>"))
    await _send_note(c, m, a[0])


async def hash_note(c, m):
    mm = re.match(r"^#(\w+)", str(m.text or ""))
    if mm and m.from_user and db.get(m.chat.id, "note", mm[1].lower()):
        await _send_note(c, m, mm[1])


async def list_notes(c, m):
    names = sorted(db.items(m.chat.id, "note"))
    if not names:
        return await m.reply_text(note("No notes in this chat."))
    await m.reply_text(M("Notes", "{l}", "📝", l="\n".join(f"• <code>#{esc(n)}</code>" for n in names),
                         expand=len(names) > 10))


@admin_only("can_change_info")
async def clear_note(c, m):
    a = get_args(m)
    if not a:
        return await m.reply_text(usage("/clear <name>"))
    if db.delete(m.chat.id, "note", a[0].lower()):
        await m.reply_text(ok("Note removed."))
    else:
        await m.reply_text(bad("No such note."))


@owner_only
async def clear_all_notes(c, m):
    await m.reply_text(ok("Removed {n} notes.", n=db.clear(m.chat.id, "note")))


# ------------------------------------------------------------------ rules
@admin_only("can_change_info")
async def set_rules(c, m):
    content = build_content(m, html_after_command(m))
    if not _valid(content):
        return await m.reply_text(usage("/setrules <text>   (or reply to a message)"))
    db.put(m.chat.id, "set", "rules", content)
    await m.reply_text(ok("Rules saved."))


async def rules(c, m):
    content = db.get(m.chat.id, "set", "rules")
    if not content:
        return await m.reply_text(note("No rules have been set for this chat yet."))
    await send_content(c, m.chat.id, content, reply_to=m.id, thread_id=thread(m))


@admin_only("can_change_info")
async def clear_rules(c, m):
    db.delete(m.chat.id, "set", "rules")
    await m.reply_text(ok("Rules cleared."))


def register_content(app):
    cmd(app, "filter", add_filter)
    cmd(app, "filters", list_filters)
    cmd(app, "stopfilter", stop_filter)   # /stop <trigger> is routed here by music.py (plain /stop stops the music)
    cmd(app, "stopall", stop_all)
    cmd(app, ["save", "setnote"], save_note)
    cmd(app, "get", get_note)
    cmd(app, "notes", list_notes)
    cmd(app, "clear", clear_note)
    cmd(app, "clearall", clear_all_notes)
    cmd(app, "setrules", set_rules)
    cmd(app, "rules", rules)
    cmd(app, "clearrules", clear_rules)
    app.add_handler(MessageHandler(filter_watch, filters.group & (filters.text | filters.caption)), group=1)
    app.add_handler(MessageHandler(hash_note, filters.group & filters.regex(r"^#\w+")), group=2)


# ════════════════════ greetings ════════════════════
DEFAULT_WELCOME = {
    "text": ("<b>✨ 𝗪𝗲𝗹𝗰𝗼𝗺𝗲!</b>\n\n<blockquote><b>✨ Hey {mention}, welcome to {chatname}! 👋\n"
             "🎧 Play music with /play • 📜 Read the /rules</b></blockquote>"),
    "type": None, "file_id": None, "buttons": []}
DEFAULT_GOODBYE = {
    "text": "<b>👋 𝗚𝗼𝗼𝗱𝗯𝘆𝗲!</b>\n\n<blockquote><b>💔 {first} left the chat. We'll miss you!</b></blockquote>",
    "type": None, "file_id": None, "buttons": []}
_last_welcome = {}


async def on_join(c, m):
    chat = m.chat
    for u in m.new_chat_members:
        if u.id == c.me.id:
            await m.reply_text(
                M("Thanks for adding me!", "Make me an admin (delete messages + ban users + invite users) and "
                  "start a voice chat.\nSend /help to see everything I can do.", "✨", foot=True),
                reply_markup=KB([[B("📚 Commands", url=f"https://t.me/{c.me.username}?start=help", style="primary")]]))
            continue
        note_join(chat.id)
        if raid_active(chat.id):
            try:
                await apply_action(c, chat.id, u.id, "ban", timedelta(seconds=db.get(chat.id, "set", "raidaction", 3600)))
            except RPCError:
                pass
            continue
        adder = m.from_user
        if u.is_bot and db.get(chat.id, "lock", "bot") and adder and not await is_admin(c, chat.id, adder.id):
            try:
                await apply_action(c, chat.id, u.id, "kick")
            except RPCError:
                pass
            continue
        if not db.get(chat.id, "set", "welcome", True):
            continue
        content = db.get(chat.id, "greet", "welcome", DEFAULT_WELCOME)
        try:
            fills = await make_fills(u, chat, c)
            sent = await send_content(c, chat.id, content, fills, thread_id=thread(m))
        except RPCError as e:
            print("welcome failed:", e)
            continue
        if db.get(chat.id, "set", "cleanwelcome", False):
            old = _last_welcome.pop(chat.id, None)
            if old:
                try:
                    await c.delete_messages(chat.id, old)
                except Exception:
                    pass
            _last_welcome[chat.id] = sent.id


async def on_left(c, m):
    u = m.left_chat_member
    if not u or u.id == c.me.id or not db.get(m.chat.id, "set", "goodbye", False):
        return
    content = db.get(m.chat.id, "greet", "goodbye", DEFAULT_GOODBYE)
    try:
        await send_content(c, m.chat.id, content, await make_fills(u, m.chat, c), thread_id=thread(m))
    except RPCError as e:
        print("goodbye failed:", e)


async def clean_service(c, m):
    if db.get(m.chat.id, "set", "cleanservice", False):
        await safe_delete(m)


def _toggle(key, default, label, fallback):
    @admin_only("can_change_info")
    async def h(c, m):
        a = get_args(m)
        if not a:  # show status + preview of the current message
            on = db.get(m.chat.id, "set", key, default)
            await m.reply_text(M(label, "Currently {s}.\nPreview below 👇", "👋", s="on ✅" if on else "off ❌"))
            content = db.get(m.chat.id, "greet", key, fallback)
            return await send_content(c, m.chat.id, content, await make_fills(m.from_user, m.chat, c),
                                      thread_id=thread(m))
        v = parse_bool(a[0])
        if v is None:
            return await m.reply_text(usage(f"/{key} <yes/no/on/off>"))
        db.put(m.chat.id, "set", key, v)
        await m.reply_text(ok("{l} {s}.", l=label, s="enabled" if v else "disabled"))
    return h


def _setter(key, label):
    @admin_only("can_change_info")
    async def h(c, m):
        content = build_content(m, html_after_command(m))
        if not (content["text"] or content["type"]):
            return await m.reply_text(M(
                f"Set {label}",
                f"Send /set{key} with text, or reply to / caption an image, video or gif with it.\n"
                "Fillings: {first} {last} {fullname} {username} {mention} {id} {chatname} {count}\n"
                "Buttons: [Label](buttonurl://example.com)", "👋"))
        db.put(m.chat.id, "greet", key, content)
        await m.reply_text(ok("{l} message saved{t}.", l=label, t=f" with {content['type']}" if content["type"] else ""))
    return h


def _reset(key, label):
    @admin_only("can_change_info")
    async def h(c, m):
        db.delete(m.chat.id, "greet", key)
        await m.reply_text(ok("{l} message reset to default.", l=label))
    return h


@admin_only("can_change_info")
async def cleanwelcome(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/cleanwelcome <yes/no/on/off>"))
    db.put(m.chat.id, "set", "cleanwelcome", v)
    await m.reply_text(ok("Clean welcome {v}.", v="on" if v else "off"))


@admin_only("can_change_info")
async def cleanservice(c, m):
    a = get_args(m)
    v = parse_bool(a[0]) if a else None
    if v is None:
        return await m.reply_text(usage("/cleanservice <yes/no/on/off>"))
    db.put(m.chat.id, "set", "cleanservice", v)
    await m.reply_text(ok("Service message cleaning {v}.", v="on" if v else "off"))


def register_greetings(app):
    cmd(app, "welcome", _toggle("welcome", True, "Welcome messages", DEFAULT_WELCOME))
    cmd(app, "goodbye", _toggle("goodbye", False, "Goodbye messages", DEFAULT_GOODBYE))
    cmd(app, "setwelcome", _setter("welcome", "Welcome"))
    cmd(app, "setgoodbye", _setter("goodbye", "Goodbye"))
    cmd(app, "resetwelcome", _reset("welcome", "Welcome"))
    cmd(app, "resetgoodbye", _reset("goodbye", "Goodbye"))
    cmd(app, "cleanwelcome", cleanwelcome)
    cmd(app, "cleanservice", cleanservice)
    app.add_handler(MessageHandler(on_join, filters.new_chat_members), group=1)
    app.add_handler(MessageHandler(on_left, filters.left_chat_member), group=1)
    app.add_handler(MessageHandler(clean_service, filters.group & filters.service), group=3)


def register_all(app):
    for fn in (register_misc, register_moderation, register_admin,
               register_protection, register_content, register_greetings):
        fn(app)
