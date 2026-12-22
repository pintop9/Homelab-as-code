"""
🧠 av_interview.py — the AI interviews you about your TV and sound setup  (/avsetup)
=================================================================
Fills in the 🎯 My system profile (/avprofile) from a short chat instead of
toggles. The AI asks for exact models and how things are connected, asks
follow-ups where it matters (e.g. ARC vs eARC decides whether lossless/Atmos
TrueHD can reach the soundbar; what plays the video decides what can be passed
through), then shows what it concluded. Nothing is saved until you tap ✅.

Start: /avsetup, or 🧠 Set up with AI in /avprofile.
Answer by just typing. ❌ Cancel stops it. Uses local_ai (Claude if the PC is off).

Callback prefix "ax:"
"""
from __future__ import annotations

import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import local_ai
import media_profile as mp

MAX_TURNS = 8
KEY = "av_iv"

FIRST_QUESTION = (
    "🧠 <b>Let's set up your system.</b> Answer in your own words; exact model numbers help most.\n\n"
    "1️⃣ What's your <b>TV</b> (brand + model, e.g. <i>LG OLED55C3</i>, <i>Samsung QE55Q80C</i>)?\n"
    "2️⃣ What plays the <b>sound</b>: TV speakers, a soundbar, or an AV receiver? Model + speakers "
    "(e.g. <i>Samsung HW-Q600A 3.1.2</i>, <i>Denon AVR-X1700H with 5.1.2</i>).\n"
    "3️⃣ What <b>plays the video</b>: the TV's own Plex/Jellyfin app, or a box "
    "(Apple TV 4K, Nvidia Shield, Fire TV…)?\n"
    "4️⃣ How is the sound connected: HDMI <b>eARC</b>, HDMI ARC, optical, or don't know?"
)

SYSTEM = (
    "You set up a media server's playback profile by interviewing the owner about their gear. "
    "Use what you know about the exact models. Rules that matter:\n"
    "- Video: max resolution, and which HDR formats the TV supports (HDR10, HDR10+, Dolby Vision; "
    "Samsung TVs don't do Dolby Vision; LG OLEDs don't do HDR10+). HEVC is supported by nearly every "
    "4K TV; AV1 only by newer ones (roughly 2020+). If a streaming box plays the video, its formats "
    "matter as much as the TV's.\n"
    "- Audio reaches the speakers only if every link passes it: player → TV → soundbar/AVR.\n"
    "  * Optical: Dolby Digital and DTS 5.1 only (no DD+, no Atmos, no lossless).\n"
    "  * HDMI ARC: Dolby Digital, DD+ (incl. Atmos in DD+ on many recent soundbars); no lossless "
    "TrueHD / DTS-HD MA.\n"
    "  * HDMI eARC or the player plugged straight into the AVR: also lossless (TrueHD, DTS-HD MA) and "
    "Atmos in TrueHD.\n"
    "  * DTS: many 2018-2021 Samsung and 2020-2021 LG TVs do NOT pass DTS through; most AVRs and many "
    "soundbars decode it.\n"
    "  * The TV's built-in apps often can't pass lossless audio even over eARC; boxes like the "
    "Nvidia Shield can.\n"
    "- channels: the speaker layout without height channels, one of 2.0, 2.1, 3.1, 5.1, 7.1. "
    "atmos: true only if the system has height/up-firing speakers or virtual Atmos AND Atmos can reach it.\n"
    "Ask ONE short follow-up question at a time, only when the answer changes the profile "
    "(an unclear model, unknown connection). After at most 4 follow-ups, finish with your best "
    "judgment. When done, set done=true and fill the profile; 'summary' explains in 2-4 plain lines "
    "what will play and any limit worth knowing (e.g. 'Atmos only from DD+ releases, not TrueHD'). "
    "'devices' lists the models as the owner named them."
)

PROFILE_PROPS = {
    "tv_max_res": {"type": "integer", "enum": [2160, 1080, 720]},
    "tv_hdr10": {"type": "boolean"}, "tv_hdr10p": {"type": "boolean"}, "tv_dv": {"type": "boolean"},
    "tv_hevc": {"type": "boolean"}, "tv_av1": {"type": "boolean"},
    "channels": {"type": "string", "enum": ["2.0", "2.1", "3.1", "5.1", "7.1"]},
    "dd": {"type": "boolean"}, "ddp": {"type": "boolean"}, "dts": {"type": "boolean"},
    "atmos": {"type": "boolean"}, "lossless": {"type": "boolean"},
}
SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
        "question": {"type": "string"},
        "summary": {"type": "string"},
        "devices": {"type": "string"},
        "profile": {"type": "object", "properties": PROFILE_PROPS,
                    "required": list(PROFILE_PROPS), "additionalProperties": False},
    },
    "required": ["done", "question", "summary", "devices", "profile"],
    "additionalProperties": False,
}


def clean_profile(raw: dict) -> dict:
    """Keep only valid fields/values from the AI."""
    out = {}
    for k, spec in PROFILE_PROPS.items():
        v = (raw or {}).get(k)
        if spec["type"] == "boolean" and isinstance(v, bool):
            out[k] = v
        elif "enum" in spec and v in spec["enum"]:
            out[k] = v
        elif k == "tv_max_res" and str(v).isdigit() and int(v) in spec["enum"]:
            out[k] = int(v)
    return out


def _yn(v) -> str:
    return "✅" if v else "❌"


def render_proposal(new: dict, cur: dict, summary: str, devices: str) -> str:
    res = {2160: "4K", 1080: "1080p", 720: "720p"}
    rows = [("TV max", res.get(new.get("tv_max_res"), "?"), res.get(cur.get("tv_max_res"), "?"))]
    for k, n in (("tv_hdr10", "HDR10"), ("tv_hdr10p", "HDR10+"), ("tv_dv", "Dolby Vision"),
                 ("tv_hevc", "HEVC"), ("tv_av1", "AV1"), ("dd", "Dolby Digital"), ("ddp", "DD+"),
                 ("dts", "DTS"), ("atmos", "Atmos"), ("lossless", "Lossless (TrueHD/DTS-HD)")):
        rows.append((n, _yn(new.get(k)), _yn(cur.get(k))))
    rows.append(("Speakers", new.get("channels", "?"), cur.get("channels", "?")))
    lines = ["🧠 <b>Here's what I worked out</b>", f"<i>{html.escape(devices)}</i>", ""]
    for name, nv, cv in rows:
        changed = " ← was " + cv if nv != cv else ""
        lines.append(f"{name}: <b>{nv}</b>{html.escape(changed)}")
    lines += ["", html.escape(summary), "",
              "<i>Model knowledge can be wrong. Check it before saving; you can fine-tune in /avprofile.</i>"]
    return "\n".join(lines)


def _kb_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="ax:x")]])


def _kb_done() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Save", callback_data="ax:s"),
                                  InlineKeyboardButton("🔁 Start over", callback_data="ax:go")],
                                 [InlineKeyboardButton("❌ Cancel", callback_data="ax:x")]])


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(mp_owner()) and u is not None and u.id == mp_owner()


def mp_owner() -> int:
    import os
    return int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")


async def _begin(chat, context) -> None:
    context.chat_data[KEY] = {"history": [], "turns": 0, "proposal": None}
    await chat.send_message(FIRST_QUESTION, parse_mode="HTML", reply_markup=_kb_cancel())


async def avsetup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await _begin(update.effective_chat, context)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = context.chat_data.get(KEY)
    if not st or not _is_owner(update) or st.get("proposal"):
        return
    chat = update.effective_chat
    answer = update.message.text.strip()
    if st["turns"] == 0:
        answer = "My setup: " + answer
    st["turns"] += 1
    force = st["turns"] >= MAX_TURNS
    prompt = answer + ("\n\n(No more questions: finish now with done=true.)" if force else "")
    await context.bot.send_chat_action(chat.id, "typing")
    try:
        text, source = await local_ai.ask(prompt, system=SYSTEM, history=st["history"], schema=SCHEMA)
        data = local_ai.parse_json(text)
    except local_ai.AIUnavailable as e:
        await chat.send_message(f"🧠 AI unavailable: {e}. Try again later or use /avprofile.")
        raise ApplicationHandlerStop
    except (ValueError, AttributeError):
        await chat.send_message("🧠 I didn't get a usable answer. Say that again in other words?",
                                reply_markup=_kb_cancel())
        raise ApplicationHandlerStop
    st["history"] += [{"role": "user", "content": prompt}, {"role": "assistant", "content": text}]
    prof = clean_profile(data.get("profile") or {})
    if (data.get("done") or force) and len(prof) == len(PROFILE_PROPS):
        st["proposal"] = {"profile": prof, "summary": str(data.get("summary") or ""),
                          "devices": str(data.get("devices") or "")}
        await chat.send_message(render_proposal(prof, mp.load_profile(), st["proposal"]["summary"],
                                                st["proposal"]["devices"])
                                + (f"\n<i>{html.escape(source)}</i>" if "Claude" in source else ""),
                                parse_mode="HTML", reply_markup=_kb_done())
    else:
        q = str(data.get("question") or "").strip() or "Anything else about how it's connected?"
        await chat.send_message(f"🧠 {html.escape(q)}", parse_mode="HTML", reply_markup=_kb_cancel())
    raise ApplicationHandlerStop


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    action = q.data.split(":")[1]
    if action == "go":
        await q.answer()
        await _begin(q.message.chat, context)
    elif action == "x":
        context.chat_data.pop(KEY, None)
        await q.answer("Cancelled")
        await q.edit_message_reply_markup(None)
    elif action == "s":
        st = context.chat_data.pop(KEY, None)
        if not st or not st.get("proposal"):
            await q.answer("Nothing to save, start again with /avsetup", show_alert=True)
            return
        p = {**mp.load_profile(), **st["proposal"]["profile"], "sound_preset": "ai",
             "devices": st["proposal"]["devices"], "setup_note": st["proposal"]["summary"]}
        mp.save_profile(p)
        await q.answer("Saved")
        await q.edit_message_reply_markup(None)
        text, kb = mp.editor_view(p, note="✅ Saved from the AI setup.")
        await q.message.chat.send_message(text, parse_mode="HTML", reply_markup=kb)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ax:"))
    app.add_handler(CommandHandler(["avsetup", "setup_av"], avsetup_cmd))
    # group -2: before /claude chat mode (-1) and the bot's own text handler (0)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=-2)
    print("✅ /avsetup registered  (AI interview for the 🎯 My system profile)")
