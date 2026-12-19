import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Set
from urllib.parse import unquote

from instagrapi import Client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ig_controller")

TG_TOKEN = os.environ["TG_TOKEN"]
TG_OWNER = int(os.environ.get("TG_OWNER", "0"))

SPEED_MAP = {
    "slow": (2.5, 2.5),
    "fast": (0.5, 0.7),
    "veryfast": (0.2, 0.25),
}

LOOP_CAP_MAP = {
    "loop_10m": 600,
    "loop_1h": 3600,
    "loop_6h": 21600,
}


@dataclass
class BotSession:
    chat_id: int
    stage: str = "idle"  # idle | wait_session | wait_owner | wait_duration | running
    session_id: Optional[str] = None
    owner_ig: Optional[str] = None
    owner_ig_id: Optional[int] = None
    ig_username: Optional[str] = None
    speed: str = "fast"
    max_loop_sec: int = 3600
    admins: Set[int] = field(default_factory=set)
    active_uloops: int = 0
    stop_loops: bool = False
    started_at: float = 0.0
    client: Optional[Client] = None
    poll_task: Optional[asyncio.Task] = None
    loop_tasks: Set[asyncio.Task] = field(default_factory=set)


SESSIONS: Dict[int, BotSession] = {}


def parse_duration(text: str) -> Optional[int]:
    t = text.strip().lower()
    if t == "default":
        return 3600
    if t.isdigit():
        return max(5, int(t))
    m = re.fullmatch(r"(\d+)\s*([smh])", t)
    if not m:
        return None
    val, unit = int(m.group(1)), m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600}[unit]
    return max(5, val * mult)


def is_authorized(user_id: int) -> bool:
    return TG_OWNER == 0 or user_id == TG_OWNER


def control_keyboard(s: BotSession) -> InlineKeyboardMarkup:
    mark = lambda cond, label: f"✓ {label}" if cond else label
    rows = [
        [
            InlineKeyboardButton(mark(s.speed == "slow", "slow"), callback_data="spd_slow"),
            InlineKeyboardButton(mark(s.speed == "fast", "fast"), callback_data="spd_fast"),
            InlineKeyboardButton(mark(s.speed == "veryfast", "veryfast"), callback_data="spd_veryfast"),
        ],
        [
            InlineKeyboardButton(mark(s.max_loop_sec == 600, "loop 10m"), callback_data="loop_10m"),
            InlineKeyboardButton(mark(s.max_loop_sec == 3600, "loop 1h"), callback_data="loop_1h"),
            InlineKeyboardButton(mark(s.max_loop_sec == 21600, "loop 6h"), callback_data="loop_6h"),
        ],
        [
            InlineKeyboardButton("↻ Refresh", callback_data="refresh"),
            InlineKeyboardButton("■ Stop bot", callback_data="stop"),
        ],
        [InlineKeyboardButton("← Back", callback_data="back")],
    ]
    return InlineKeyboardMarkup(rows)


def control_text(s: BotSession) -> str:
    poll, uloop = SPEED_MAP[s.speed]
    ig_handle = f"@{s.ig_username}" if s.ig_username else "unknown"
    owner_label = s.owner_ig or "unknown"
    return (
        "Bot control\n\n"
        f"IG: {ig_handle}\n"
        f"owner: {owner_label}\n"
        f"poll {poll}s | uloop {uloop}s | max loop {s.max_loop_sec}s\n"
        f"admins {len(s.admins)} | active uloops {s.active_uloops}"
    )


def send_ig_message(cl: Client, thread_id: str, text: str, reply_to_id: Optional[str] = None) -> None:
    if reply_to_id:
        try:
            cl.direct_send(text, thread_ids=[thread_id], reply_to_message_id=str(reply_to_id))
            return
        except TypeError:
            pass
        except Exception as exc:
            logger.debug("Swipe reply fallback to normal send: %s", exc)
    cl.direct_send(text, thread_ids=[thread_id])


async def run_uloop(s: BotSession, thread_id: str, target_msg_id: Optional[str], duration_sec: int, text: str) -> None:
    s.active_uloops += 1
    deadline = time.monotonic() + min(duration_sec, s.max_loop_sec)
    try:
        while s.stage == "running" and not s.stop_loops and time.monotonic() < deadline:
            _, uloop_delay = SPEED_MAP[s.speed]
            try:
                await asyncio.to_thread(send_ig_message, s.client, thread_id, text, target_msg_id)
            except Exception as exc:
                logger.warning("uloop send failed: %s", exc)
                await asyncio.sleep(2)
                continue
            await asyncio.sleep(uloop_delay)
    finally:
        s.active_uloops = max(0, s.active_uloops - 1)


async def ig_poll_worker(s: BotSession) -> None:
    seen_ids: Set[str] = set()
    boot_done = False

    while s.stage == "running" and s.client is not None:
        poll_delay, _ = SPEED_MAP[s.speed]
        try:
            threads = await asyncio.to_thread(s.client.direct_threads, 15)
            for th in threads:
                if not th.messages:
                    continue
                msg = th.messages[0]
                mid = str(msg.id)
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                if len(seen_ids) > 1000:
                    seen_ids.clear()

                if not boot_done:
                    continue

                sender_id = int(getattr(msg, "user_id", 0) or 0)
                is_ctrl = sender_id == s.owner_ig_id or sender_id in s.admins
                raw_text = (msg.text or "").strip()
                if not is_ctrl or not raw_text.startswith("!"):
                    continue

                thread_id = str(th.id)
                reply_target = str(getattr(msg, "replied_to_message_id", "") or mid)
                parts = raw_text.split(maxsplit=1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""

                if cmd == "!help":
                    help_txt = (
                        "Commands:\n"
                        "!ping - check online\n"
                        "!status - speed & loops\n"
                        "!reply <text> - send message\n"
                        "!swipe <text> - swipe/reply to message\n"
                        "!uloop <sec> <text> - loop swipe reply\n"
                        "!stop - stop loops / bot"
                    )
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, help_txt, mid)

                elif cmd == "!ping":
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, "pong", mid)

                elif cmd == "!status":
                    poll, uloop = SPEED_MAP[s.speed]
                    st = (
                        f"online @{s.ig_username} | speed {s.speed} ({poll}s/{uloop}s) "
                        f"| cap {s.max_loop_sec}s | uloops {s.active_uloops}"
                    )
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, st, mid)

                elif cmd == "!reply" and arg:
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, arg, None)

                elif cmd == "!swipe" and arg:
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, arg, reply_target)

                elif cmd == "!uloop" and arg:
                    sub = arg.split(maxsplit=1)
                    if len(sub) == 2 and sub[0].isdigit():
                        dur = min(int(sub[0]), s.max_loop_sec)
                        loop_text = sub[1].strip()
                        s.stop_loops = False
                        t = asyncio.create_task(run_uloop(s, thread_id, reply_target, dur, loop_text))
                        s.loop_tasks.add(t)
                        t.add_done_callback(s.loop_tasks.discard)
                        await asyncio.to_thread(
                            send_ig_message, s.client, thread_id, f"uloop started ({dur}s)", mid
                        )
                    else:
                        await asyncio.to_thread(
                            send_ig_message, s.client, thread_id, "Usage: !uloop <sec> <text>", mid
                        )

                elif cmd == "!stop":
                    s.stop_loops = True
                    for t in list(s.loop_tasks):
                        t.cancel()
                    s.loop_tasks.clear()
                    await asyncio.to_thread(send_ig_message, s.client, thread_id, "loops stopped", mid)

            boot_done = True
        except Exception as exc:
            logger.warning("IG poll error: %s", exc)
            await asyncio.sleep(3)
            continue

        await asyncio.sleep(poll_delay)


async def start_ig_session(s: BotSession, app: Application) -> None:
    if s.poll_task and not s.poll_task.done():
        s.poll_task.cancel()

    s.stop_loops = False
    cl = Client()
    clean_sid = unquote((s.session_id or "").strip())
    await asyncio.to_thread(cl.login_by_sessionid, clean_sid)

    me = await asyncio.to_thread(cl.account_info)
    s.ig_username = me.username

    if s.owner_ig:
        clean_owner = s.owner_ig.lstrip("@").strip()
        if clean_owner.isdigit():
            s.owner_ig_id = int(clean_owner)
        else:
            info = await asyncio.to_thread(cl.user_info_by_username, clean_owner)
            s.owner_ig_id = int(info.pk)

    s.client = cl
    s.stage = "running"
    s.started_at = time.time()
    s.poll_task = asyncio.create_task(ig_poll_worker(s))

    owner_disp = (
        f"@{s.owner_ig.lstrip('@')}"
        if s.owner_ig and not s.owner_ig.lstrip("@").isdigit()
        else str(s.owner_ig)
    )
    await app.bot.send_message(
        chat_id=s.chat_id,
        text=f"@{s.ig_username} is online (owner {owner_disp}). Send !help in an Instagram chat with it.",
    )
    await app.bot.send_message(
        chat_id=s.chat_id,
        text=control_text(s),
        reply_markup=control_keyboard(s),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_authorized(user.id):
        return
    chat_id = update.effective_chat.id
    s = SESSIONS.setdefault(chat_id, BotSession(chat_id=chat_id))
    s.stage = "wait_session"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Add Bot", callback_data="add_bot")]])
    await update.message.reply_text(
        "Send the Instagram session ID (I'll delete your message after reading it):",
        reply_markup=kb,
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_authorized(user.id):
        return
    msg = update.message
    chat_id = update.effective_chat.id
    s = SESSIONS.setdefault(chat_id, BotSession(chat_id=chat_id))
    text = (msg.text or "").strip()

    if s.stage == "wait_session":
        s.session_id = text
        try:
            await msg.delete()
        except Exception:
            pass
        s.stage = "wait_owner"
        await context.bot.send_message(
            chat_id=chat_id,
            text="Now send this bot's OWNER (Instagram username or numeric user id):",
        )
        return

    if s.stage == "wait_owner":
        s.owner_ig = text
        s.stage = "wait_duration"
        await context.bot.send_message(
            chat_id=chat_id,
            text="Speed: fast\nSend max !uloop duration (e.g. 30s, 10m, 1h) or 'default' (1h):",
        )
        return

    if s.stage == "wait_duration":
        dur = parse_duration(text)
        if dur is None:
            await msg.reply_text("Invalid format. Use 30s, 10m, 1h, or 'default'.")
            return
        s.max_loop_sec = dur
        await msg.reply_text("Logging into Instagram...")
        try:
            await start_ig_session(s, context.application)
        except Exception as exc:
            s.stage = "wait_session"
            await msg.reply_text(f"Login failed: {exc}\nSend a fresh session ID:")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not is_authorized(query.from_user.id):
        return
    await query.answer()
    chat_id = query.message.chat_id
    s = SESSIONS.setdefault(chat_id, BotSession(chat_id=chat_id))
    data = query.data

    if data == "add_bot":
        s.stage = "wait_session"
        await query.edit_message_text(
            "Send the Instagram session ID (I'll delete your message after reading it):"
        )
    elif data in SPEED_MAP:
        s.speed = data
        await query.edit_message_text(control_text(s), reply_markup=control_keyboard(s))
    elif data in LOOP_CAP_MAP:
        s.max_loop_sec = LOOP_CAP_MAP[data]
        await query.edit_message_text(control_text(s), reply_markup=control_keyboard(s))
    elif data == "refresh":
        await query.edit_message_text(control_text(s), reply_markup=control_keyboard(s))
    elif data == "stop":
        s.stage = "idle"
        s.stop_loops = True
        for t in list(s.loop_tasks):
            t.cancel()
        s.loop_tasks.clear()
        if s.poll_task and not s.poll_task.done():
            s.poll_task.cancel()
        await query.edit_message_text("Bot stopped. Send /start to log in again.")
    elif data == "back":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Add Bot", callback_data="add_bot")]])
        await query.edit_message_text("Main menu", reply_markup=kb)


def main() -> None:
    app = Application.builder().token(TG_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
