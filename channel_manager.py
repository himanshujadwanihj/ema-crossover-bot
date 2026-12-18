"""
channel_manager.py — Manages members, kicks, bans, and unbans for EMA Cross and EMA Signal Scanner channels.
Persists member lists and ban lists under /data/channel_members.json on Railway.
"""

import json
import os
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List

logger = logging.getLogger("channel_manager")

if os.path.isdir("/data"):
    CHANNEL_MEMBERS_FILE = "/data/channel_members.json"
    CHANNEL_BANNED_FILE = "/data/channel_banned.json"
else:
    CHANNEL_MEMBERS_FILE = "channel_members.json"
    CHANNEL_BANNED_FILE = "channel_banned.json"

BACKUP_MEMBERS_FILE = "channel_members_backup.json"

CHANNELS = {
    "-1004332146822": "EMA SIGNALS SCANNER",
    "-1004463573705": "EMA CROSS",
}

_members_cache = None
_banned_cache = None
_channel_bot = None

def get_channel_bot():
    """Returns the dedicated Bot instance with admin rights in both channels."""
    global _channel_bot
    if _channel_bot is None:
        from telegram import Bot
        from config import TELEGRAM_BOT_TOKEN
        _channel_bot = Bot(token=TELEGRAM_BOT_TOKEN)
    return _channel_bot

def _load_members() -> Dict[str, Any]:
    global _members_cache
    if _members_cache is not None:
        return _members_cache

    data = {}
    if os.path.exists(CHANNEL_MEMBERS_FILE):
        try:
            with open(CHANNEL_MEMBERS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.error(f"Error loading {CHANNEL_MEMBERS_FILE}: {e}")

    # Dual backup recovery
    if not data and os.path.exists(BACKUP_MEMBERS_FILE):
        try:
            with open(BACKUP_MEMBERS_FILE, "r", encoding="utf-8") as fb:
                data = json.load(fb)
        except Exception:
            pass

    for ch_id, ch_title in CHANNELS.items():
        if ch_id not in data:
            data[ch_id] = {
                "title": ch_title,
                "members": {}
            }

    _members_cache = data
    return _members_cache

def _save_members(data: Dict[str, Any]) -> None:
    global _members_cache
    _members_cache = data
    try:
        os.makedirs(os.path.dirname(CHANNEL_MEMBERS_FILE) if os.path.dirname(CHANNEL_MEMBERS_FILE) else ".", exist_ok=True)
        with open(CHANNEL_MEMBERS_FILE, "w", encoding="utf-8") as f:
            json.dump(_members_cache, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving {CHANNEL_MEMBERS_FILE}: {e}")

    try:
        with open(BACKUP_MEMBERS_FILE, "w", encoding="utf-8") as fb:
            json.dump(_members_cache, fb, indent=2)
    except Exception:
        pass

def track_member_update(chat_id: str, user_id: str, username: str = None, first_name: str = None, status: str = "member"):
    """Tracks member join, leave, or status update in a channel."""
    data = _load_members()
    cid = str(chat_id).strip()
    uid = str(user_id).strip()

    if cid not in data:
        data[cid] = {"title": CHANNELS.get(cid, "Channel"), "members": {}}

    if status in ["member", "administrator", "creator", "restricted"]:
        data[cid]["members"][uid] = {
            "username": username or "",
            "first_name": first_name or "Unknown",
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
    elif status in ["left", "kicked"]:
        if uid in data[cid]["members"]:
            del data[cid]["members"][uid]

    _save_members(data)

def get_channel_members(chat_id: str) -> Dict[str, Any]:
    data = _load_members()
    cid = str(chat_id).strip()
    return data.get(cid, {}).get("members", {})

def get_all_channel_data() -> Dict[str, Any]:
    return _load_members()

def _load_banned() -> Dict[str, Any]:
    global _banned_cache
    if _banned_cache is not None:
        return _banned_cache

    data = {}
    if os.path.exists(CHANNEL_BANNED_FILE):
        try:
            with open(CHANNEL_BANNED_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception as e:
            logger.error(f"Error loading {CHANNEL_BANNED_FILE}: {e}")

    for ch_id, ch_title in CHANNELS.items():
        if ch_id not in data or not isinstance(data[ch_id], dict):
            data[ch_id] = {"title": ch_title, "banned": {}}
        elif not isinstance(data[ch_id].get("banned"), dict):
            data[ch_id]["banned"] = {}

    _banned_cache = data
    return _banned_cache

def _save_banned(data: Dict[str, Any]) -> None:
    global _banned_cache
    _banned_cache = data
    try:
        os.makedirs(os.path.dirname(CHANNEL_BANNED_FILE) if os.path.dirname(CHANNEL_BANNED_FILE) else ".", exist_ok=True)
        with open(CHANNEL_BANNED_FILE, "w", encoding="utf-8") as f:
            json.dump(_banned_cache, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving {CHANNEL_BANNED_FILE}: {e}")

def record_channel_ban(chat_id: str, user_id: str, username: str = "", first_name: str = "") -> None:
    """Persists a channel ban entry so admins can inspect and unban later."""
    data = _load_banned()
    cid = str(chat_id).strip()
    uid = str(user_id).strip()
    if cid not in data:
        data[cid] = {"title": CHANNELS.get(cid, "Channel"), "banned": {}}
    data[cid].setdefault("banned", {})[uid] = {
        "username": username or "",
        "first_name": first_name or "",
        "banned_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_banned(data)

def remove_channel_ban(chat_id: str, user_id: str) -> None:
    """Removes a user from the persisted channel ban archive."""
    data = _load_banned()
    cid = str(chat_id).strip()
    uid = str(user_id).strip()
    banned_map = (data.get(cid) or {}).get("banned")
    if isinstance(banned_map, dict) and uid in banned_map:
        del banned_map[uid]
        _save_banned(data)

def get_banned_channel_users(chat_id: str = None) -> Dict[str, Any]:
    """Returns persisted channel bans (per channel if chat_id passed, else merged by user_id)."""
    data = _load_banned()
    if chat_id is not None:
        return dict((data.get(str(chat_id).strip()) or {}).get("banned") or {})
    merged: Dict[str, Any] = {}
    for cid, cinfo in data.items():
        if not isinstance(cinfo, dict):
            continue
        title = cinfo.get("title") or CHANNELS.get(cid, "Channel")
        for uid, binfo in (cinfo.get("banned") or {}).items():
            uid_s = str(uid).strip()
            bdict = binfo if isinstance(binfo, dict) else {}
            entry = merged.setdefault(uid_s, {
                "username": bdict.get("username", ""),
                "first_name": bdict.get("first_name", ""),
                "banned_at": bdict.get("banned_at", ""),
                "channels": {},
            })
            if not entry["username"] and bdict.get("username"):
                entry["username"] = bdict["username"]
            if not entry["first_name"] and bdict.get("first_name"):
                entry["first_name"] = bdict["first_name"]
            if not entry["banned_at"] and bdict.get("banned_at"):
                entry["banned_at"] = bdict["banned_at"]
            entry["channels"][cid] = title
    return merged

async def kick_channel_member(bot, chat_id: str, user_id: str) -> tuple[bool, str]:
    """Kicks a member from a channel (bans then unbans so they are removed but not permanently blocked from re-joining)."""
    target_bot = bot or get_channel_bot()
    try:
        cid = int(chat_id)
        uid = int(user_id)
        await target_bot.ban_chat_member(chat_id=cid, user_id=uid)
        await target_bot.unban_chat_member(chat_id=cid, user_id=uid)
        track_member_update(str(chat_id), str(user_id), status="kicked")
        return True, "Kicked successfully"
    except Exception as e:
        logger.error(f"Failed to kick user {user_id} from {chat_id}: {e}")
        return False, str(e)

async def ban_channel_member(bot, chat_id: str, user_id: str) -> tuple[bool, str]:
    """Permanently bans a member from a channel."""
    target_bot = bot or get_channel_bot()
    try:
        cid = int(chat_id)
        uid = int(user_id)
        existing = get_channel_members(str(chat_id)).get(str(user_id).strip(), {})
        await target_bot.ban_chat_member(chat_id=cid, user_id=uid)
        track_member_update(str(chat_id), str(user_id), status="kicked")
        record_channel_ban(
            str(chat_id),
            str(user_id),
            username=existing.get("username", ""),
            first_name=existing.get("first_name", ""),
        )
        return True, "Banned permanently"
    except Exception as e:
        logger.error(f"Failed to ban user {user_id} from {chat_id}: {e}")
        return False, str(e)

async def unban_channel_member(bot, chat_id: str, user_id: str) -> tuple[bool, str]:
    """Unbans a member in a channel."""
    target_bot = bot or get_channel_bot()
    try:
        cid = int(chat_id)
        uid = int(user_id)
        await target_bot.unban_chat_member(chat_id=cid, user_id=uid, only_if_banned=True)
        remove_channel_ban(str(chat_id), str(user_id))
        return True, "Unbanned successfully"
    except Exception as e:
        logger.error(f"Failed to unban user {user_id} in {chat_id}: {e}")
        return False, str(e)

async def sync_channel_admins(bot):
    """Auto-discovers and populates channel administrators into member cache."""
    target_bot = bot or get_channel_bot()
    for ch_id in CHANNELS:
        try:
            admins = await target_bot.get_chat_administrators(ch_id)
            for a in admins:
                u = a.user
                if not u.is_bot:
                    track_member_update(
                        chat_id=ch_id,
                        user_id=str(u.id),
                        username=u.username,
                        first_name=u.first_name,
                        status=a.status
                    )
        except Exception as e:
            logger.debug(f"Could not auto-fetch admins for {ch_id}: {e}")
