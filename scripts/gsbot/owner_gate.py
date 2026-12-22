"""
🔒 owner_gate.py — one check before every handler: only the owner talks to the bot
=================================================================================
Many handlers (the core /status, /start, /dl, the catch-all button handler…) don't
check who is asking. Instead of trusting each one, this gate runs first (group -100,
before demo's -10) and drops every update whose sender isn't TELEGRAM_ALLOWED_USER_ID.

  • owner set   → anything not from that user id is dropped (logged, no reply).
  • owner unset → everything passes, as before (first-time setup); a warning is printed.

Also: safe_container_name(), for names that end up in a shell command.
"""
from __future__ import annotations

import os
import re

from telegram import Update
from telegram.ext import ApplicationHandlerStop, ContextTypes, TypeHandler

OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")

# Docker's own rule for container names
_CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def safe_container_name(name: str) -> bool:
    return bool(_CONTAINER_RE.fullmatch(name or ""))


def allowed(update: object, owner_id: int | None = None) -> bool:
    if owner_id is None:
        owner_id = OWNER_ID
    if not owner_id:
        return True
    user = getattr(update, "effective_user", None)
    return user is not None and user.id == owner_id


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        return
    user = getattr(update, "effective_user", None)
    print(f"[owner_gate] dropped update from user_id={getattr(user, 'id', None)}")
    raise ApplicationHandlerStop


def register(app) -> None:
    if not OWNER_ID:
        print("⚠️  TELEGRAM_ALLOWED_USER_ID is not set: ANYONE can use this bot.")
    app.add_handler(TypeHandler(Update, gate), group=-100)
