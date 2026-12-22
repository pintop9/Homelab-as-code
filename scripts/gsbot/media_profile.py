"""
🎯 Media profile — what a release IS, and how well it fits YOUR system
=======================================================================
• parse(title)  → resolution / HDR / codec / source / audio format / channels,
  read from the release name ("…2160p.WEB-DL.DDP5.1.Atmos.DV.HDR10.H.265…").
• system_score(result) → score + reasons for how well that release plays on
  the user's TV + sound system (editable profile, saved to AV_PROFILE_FILE).

Default profile = Samsung 3.1 soundbar on HDMI ARC + a 4K HDR10/HDR10+ TV
without Dolby Vision. Edit it in Telegram with /avprofile (callback "av:").

Why the defaults matter:
  • A 3.1 soundbar decodes Dolby Digital / DD+ (and DTS on most Samsung bars)
    natively; lossless TrueHD / DTS-HD MA can't pass over plain ARC, so the bar
    gets a lossy core or the server has to transcode → those rank lower.
  • Atmos inside DD+ still plays (as DD+ 5.1) — neutral, not a bonus.
  • 5.1/7.1 fills the bar's centre channel (dialogue); stereo doesn't.
  • Dolby-Vision-ONLY releases (no HDR10 fallback) show wrong, purple/green
    colours on TVs without DV → heavily penalised unless the TV has DV.
"""

from __future__ import annotations

import html
import json
import math
import os
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


PROFILE_FILE = _env("AV_PROFILE_FILE", "av_profile.json")

# =============================================================
# 🔎 title parsing
# =============================================================
_R = lambda p: re.compile(p, re.IGNORECASE)
RE_2160 = _R(r"\b(2160p|4k|uhd)\b")
RE_1080 = _R(r"\b1080[pi]\b")
RE_720 = _R(r"\b720p\b")
RE_SD = _R(r"\b(480p|576p|sd|dvdrip|dvd|xvid|divx)\b")
RE_DV = _R(r"\b(dv|dovi|dolby[ ._-]?vision)\b")
RE_HDR10P = _R(r"\bhdr10(\+|plus|p)(?![a-z0-9])|\bhdr10\s*\+")
RE_HDR = _R(r"\bhdr(10)?\b|\bhdr10\+|\bhlg\b")
RE_HEVC = _R(r"\b(x265|h[ ._]?265|hevc)\b")
RE_AVC = _R(r"\b(x264|h[ ._]?264|avc)\b")
RE_AV1 = _R(r"\bav1\b")
RE_REMUX = _R(r"\bremux\b")
RE_BLURAY = _R(r"\b(blu[ ._-]?ray|bdrip|brrip|bdremux|bd25|bd50)\b")
RE_WEBDL = _R(r"\bweb[ ._-]?dl\b|\b(amzn|nf|atvp|dsnp|hmax|max|pcok|hulu)\b[ ._-]web\b")
RE_WEBRIP = _R(r"\bweb[ ._-]?rip\b|\bweb\b")
RE_HDTV = _R(r"\b(hdtv|pdtv)\b")
RE_CAM = _R(r"\b(cam|camrip|hdcam|ts|telesync|hdts|tc|telecine)\b")
RE_ATMOS = _R(r"\batmos\b")
RE_TRUEHD = _R(r"\btrue[ ._-]?hd\b")
RE_DTSHD = _R(r"\bdts[ ._-]?hd([ ._-]?ma)?\b|\bdts[ ._-]?x\b|\bdts[ ._-]?ma\b")
RE_DTS = _R(r"\bdts\b")
RE_DDP = _R(r"\b(ddp|dd\+|eac3|e[ ._-]?ac[ ._-]?3|dolby[ ._-]?digital[ ._-]?plus)(?:\d[ ._]?\d)?\b|\bddp(?=\d)")
RE_DD = _R(r"\b(dd|ac3|ac[ ._-]3|dolby[ ._-]?digital)(?:\d[ ._]?\d)?\b|\bdd(?=\d)")
RE_LPCM = _R(r"\b(lpcm|pcm|flac)\b")
RE_AAC = _R(r"\b(aac|mp3|opus)(?:\d[ ._]?\d)?\b|\baac(?=\d)")
RE_CH = _R(r"(?<![\d])([2567])[ ._]([01])(?![\d])")

QUALITY_KEYS = [("2160", "2160p · 4K"), ("1080", "1080p"), ("720", "720p"),
                ("480", "SD"), ("0", "Unknown")]
AUDIO_KEYS = [("atmos", "Atmos"), ("lossless", "Lossless (TrueHD / DTS-HD)"),
              ("ddp", "DD+ (E-AC3)"), ("dd", "Dolby Digital (AC3)"), ("dts", "DTS"),
              ("aac", "AAC / stereo"), ("unk", "Unknown")]


def parse(title: str) -> dict:
    t = re.sub(r"[\[\]()]", " ", title or "")
    res = 2160 if RE_2160.search(t) else 1080 if RE_1080.search(t) else 720 if RE_720.search(t) \
        else 480 if RE_SD.search(t) else 0
    dv = bool(RE_DV.search(t))
    hdr10p = bool(RE_HDR10P.search(t))
    hdr = bool(RE_HDR.search(t)) or hdr10p
    codec = "av1" if RE_AV1.search(t) else "hevc" if RE_HEVC.search(t) else "avc" if RE_AVC.search(t) else ""
    source = ("cam" if RE_CAM.search(t) else "remux" if RE_REMUX.search(t) else
              "bluray" if RE_BLURAY.search(t) else "webdl" if RE_WEBDL.search(t) else
              "webrip" if RE_WEBRIP.search(t) else "hdtv" if RE_HDTV.search(t) else "")
    atmos = bool(RE_ATMOS.search(t))
    if RE_TRUEHD.search(t):
        audio = "truehd"
    elif RE_DTSHD.search(t):
        audio = "dtshd"
    elif RE_LPCM.search(t):
        audio = "lpcm"
    elif RE_DDP.search(t):
        audio = "ddp"
    elif RE_DTS.search(t):
        audio = "dts"
    elif RE_DD.search(t):
        audio = "dd"
    elif RE_AAC.search(t):
        audio = "aac"
    else:
        audio = ""
    m = RE_CH.search(t)
    channels = f"{m.group(1)}.{m.group(2)}" if m else ""
    if not channels and audio == "aac":
        channels = "2.0"
    return {"res": res, "dv": dv, "hdr10p": hdr10p, "hdr": hdr, "codec": codec, "source": source,
            "audio": audio, "atmos": atmos, "channels": channels}


def quality_key(info: dict) -> str:
    return str(info["res"]) if info["res"] in (2160, 1080, 720, 480) else "0"


def audio_keys(info: dict) -> set[str]:
    """A release can match several audio filters (e.g. DD+ Atmos → ddp + atmos)."""
    a = info["audio"]
    keys = set()
    if info["atmos"]:
        keys.add("atmos")
    if a in ("truehd", "dtshd", "lpcm"):
        keys.add("lossless")
    elif a in ("ddp", "dd", "dts", "aac"):
        keys.add(a)
    if not keys:
        keys.add("unk")
    return keys


_AUDIO_NAME = {"truehd": "TrueHD", "dtshd": "DTS-HD", "lpcm": "LPCM", "ddp": "DD+", "dd": "DD",
               "dts": "DTS", "aac": "AAC"}
_SOURCE_NAME = {"remux": "REMUX", "bluray": "BluRay", "webdl": "WEB-DL", "webrip": "WEBRip",
                "hdtv": "HDTV", "cam": "CAM"}


def badges(info: dict) -> str:
    """'📺 2160p DV HDR10 HEVC WEB-DL · 🔊 DD+ 5.1 Atmos' (only what was detected)."""
    v = []
    if info["res"]:
        v.append("4K" if info["res"] == 2160 else "SD" if info["res"] == 480 else f"{info['res']}p")
    if info["dv"]:
        v.append("DV")
    if info["hdr10p"]:
        v.append("HDR10+")
    elif info["hdr"]:
        v.append("HDR")
    if info["codec"]:
        v.append(info["codec"].upper() if info["codec"] != "avc" else "x264")
    if info["source"]:
        v.append(_SOURCE_NAME[info["source"]])
    a = []
    if info["audio"]:
        a.append(_AUDIO_NAME[info["audio"]])
    if info["channels"]:
        a.append(info["channels"])
    if info["atmos"]:
        a.append("Atmos")
    out = []
    if v:
        out.append("📺 " + " ".join(v))
    if a:
        out.append("🔊 " + " ".join(a))
    return " · ".join(out)


# =============================================================
# ⚙️ profile
# =============================================================
PRESETS = {
    "samsung31": {
        "label": "Samsung 3.1 soundbar (HDMI ARC)",
        "channels": "3.1", "dd": True, "ddp": True, "dts": True, "atmos": False, "lossless": False,
    },
    "avr51atmos": {
        "label": "5.1.2 AV receiver with Atmos (eARC)",
        "channels": "5.1", "dd": True, "ddp": True, "dts": True, "atmos": True, "lossless": True,
    },
    "tvstereo": {
        "label": "TV speakers (stereo)",
        "channels": "2.0", "dd": True, "ddp": True, "dts": False, "atmos": False, "lossless": False,
    },
}
DEFAULT_PROFILE = {
    "name": "My system",
    "tv_max_res": 2160, "tv_hdr10": True, "tv_hdr10p": True, "tv_dv": False,
    "tv_hevc": True, "tv_av1": False,
    "sound_preset": "samsung31", **{k: v for k, v in PRESETS["samsung31"].items() if k != "label"},
    "max_gb_movie": 0, "max_gb_episode": 0,
}


def load_profile() -> dict:
    try:
        with open(PROFILE_FILE) as fh:
            data = json.load(fh)
        return {**DEFAULT_PROFILE, **(data if isinstance(data, dict) else {})}
    except FileNotFoundError:
        return dict(DEFAULT_PROFILE)
    except Exception as e:
        print(f"[avprofile] could not read {PROFILE_FILE}: {e}")
        return dict(DEFAULT_PROFILE)


def save_profile(p: dict) -> None:
    tmp = PROFILE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(p, fh, indent=2)
    os.replace(tmp, PROFILE_FILE)


def sound_label(p: dict) -> str:
    pre = PRESETS.get(p.get("sound_preset") or "")
    if pre and all(p.get(k) == v for k, v in pre.items() if k != "label"):
        return pre["label"]
    fmts = [n for k, n in (("dd", "DD"), ("ddp", "DD+"), ("dts", "DTS"), ("atmos", "Atmos"),
                           ("lossless", "lossless")) if p.get(k)]
    return f"custom {p.get('channels')} ({', '.join(fmts) or 'no formats'})"


def tv_label(p: dict) -> str:
    res = {2160: "4K", 1080: "1080p", 720: "720p"}.get(int(p.get("tv_max_res") or 0), "?")
    hdr = [n for k, n in (("tv_hdr10", "HDR10"), ("tv_hdr10p", "HDR10+"), ("tv_dv", "Dolby Vision")) if p.get(k)]
    return f"{res} TV" + (f" · {'/'.join(hdr)}" if hdr else " · SDR")


def short_label(p: dict | None = None) -> str:
    p = p or load_profile()
    return f"{sound_label(p).split(' (')[0]} · {tv_label(p)}"


# =============================================================
# 🎯 scoring
# =============================================================
def system_score(r: dict, p: dict | None = None, is_episode: bool | None = None) -> tuple[float, list[str]]:
    """Higher = better fit. Returns (score, problems[]) — problems are short
    human reasons shown next to a release (empty list = great fit)."""
    p = p or load_profile()
    info = r.get("_av") or parse(r.get("title") or "")
    s, bad = 0.0, []
    res, tv = info["res"], int(p.get("tv_max_res") or 2160)
    # ---- video
    if res:
        if res == tv:
            s += 30
        elif res > tv:
            s -= 30
            bad.append(f"{res}p > your TV")
        else:
            s += {2160: 30, 1080: 20, 720: 8, 480: -5}.get(res, 0) - (10 if tv == 2160 and res <= 720 else 0)
    if info["dv"] and not p.get("tv_dv"):
        if info["hdr"] and p.get("tv_hdr10"):
            s += 4                                  # DV + HDR10 fallback layer: fine
        else:
            s -= 45
            bad.append("Dolby-Vision-only (wrong colours without DV)")
    elif info["dv"] and p.get("tv_dv"):
        s += 12
    if info["hdr10p"] and p.get("tv_hdr10p"):
        s += 10
    elif info["hdr"] and not info["dv"]:
        if p.get("tv_hdr10"):
            s += 8
        else:
            s -= 15
            bad.append("HDR on an SDR TV")
    if info["codec"] == "hevc" and not p.get("tv_hevc"):
        s -= 20
        bad.append("HEVC not supported")
    if info["codec"] == "av1" and not p.get("tv_av1"):
        s -= 25
        bad.append("AV1 not supported")
    s += {"remux": 6, "bluray": 5, "webdl": 4, "webrip": 2, "hdtv": -2, "cam": -100}.get(info["source"], 0)
    if info["source"] == "cam":
        bad.append("CAM recording")
    # ---- audio
    a = info["audio"]
    if a == "ddp":
        s += 20 if p.get("ddp") else -8
        if not p.get("ddp"):
            bad.append("DD+ not decoded")
    elif a == "dd":
        s += 18 if p.get("dd") else -8
    elif a == "dts":
        s += 15 if p.get("dts") else -12
        if not p.get("dts"):
            bad.append("DTS not supported")
    elif a in ("truehd", "dtshd", "lpcm"):
        if p.get("lossless"):
            s += 24
        else:
            s -= 10
            bad.append("lossless audio needs eARC")
    elif a == "aac":
        s -= 4 if p.get("channels") not in ("2.0",) else 0
    if info["atmos"]:
        s += 10 if p.get("atmos") else 0
    ch = info["channels"]
    want_multi = p.get("channels") not in ("2.0", "2.1")
    if ch in ("5.1", "6.1", "7.1"):
        s += 6 if want_multi else 0
    elif ch in ("2.0", "2.1") and want_multi:
        s -= 6
        bad.append("stereo only")
    # ---- size cap
    size_gb = (int(r.get("size") or 0)) / 1e9
    if is_episode is None:
        is_episode = bool(re.search(r"\bs\d{1,2}\s*e\d", r.get("title") or "", re.IGNORECASE))
    cap = float(p.get("max_gb_episode" if is_episode else "max_gb_movie") or 0)
    if cap and size_gb > cap:
        s -= 20
        bad.append(f"{size_gb:.0f} GB > your {cap:g} GB limit")
    # ---- health
    seeds = int(r.get("seeders") or 0)
    s += 8 * math.log10(1 + seeds)
    if seeds < 3:
        s -= 15
        bad.append("almost no seeders")
    return s, bad


def fit_line(r: dict, p: dict | None = None) -> str:
    s, bad = system_score(r, p)
    if not bad:
        return f"🎯 <b>{s:.0f}</b> ✅ great fit"
    return f"🎯 <b>{s:.0f}</b> ⚠️ " + html.escape("; ".join(bad[:2]), quote=False)


# =============================================================
# 🎛 /avprofile editor (callback "av:")
# =============================================================
_TOGGLES = [("tv_hdr10", "HDR10"), ("tv_hdr10p", "HDR10+"), ("tv_dv", "Dolby Vision"),
            ("tv_hevc", "HEVC/x265"), ("tv_av1", "AV1")]
_SOUND_TOGGLES = [("dd", "Dolby Digital"), ("ddp", "DD+"), ("dts", "DTS"), ("atmos", "Atmos"),
                  ("lossless", "Lossless (eARC)")]
_CH_CYCLE = ["2.0", "2.1", "3.1", "5.1", "7.1"]
_RES_CYCLE = [2160, 1080, 720]
_GB_CYCLE = [0, 2, 4, 8, 15, 30, 60]


def _on(v) -> str:
    return "✅" if v else "⬜"


def editor_view(p: dict, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    gb = lambda v: "no limit" if not v else f"≤ {v:g} GB"
    lines = [
        "🎯 <b>My system</b> — used by the <b>🎯 My system</b> sort in /dl",
        "",
    ] + ([f"🧾 <b>Gear:</b> {html.escape(p['devices'])}"] if p.get("devices") else []) + [
        f"📺 <b>TV:</b> {html.escape(tv_label(p))}"
        + (", HEVC" if p.get("tv_hevc") else "") + (", AV1" if p.get("tv_av1") else ""),
        f"🔊 <b>Sound:</b> {html.escape(sound_label(p))} · {p.get('channels')} channels",
        f"💾 <b>Size:</b> movies {gb(p.get('max_gb_movie'))} · episodes {gb(p.get('max_gb_episode'))}",
        "",
        "<i>Releases that match get ranked up; ones your gear can't play well "
        "(e.g. Dolby-Vision-only on a non-DV TV, lossless audio over plain ARC) get a ⚠️.</i>",
    ]
    if note:
        lines += ["", note]
    res_txt = "4K" if int(p["tv_max_res"]) == 2160 else f"{p['tv_max_res']}p"
    rows = [
        [InlineKeyboardButton("🧠 Set up with AI (asks about your models)", callback_data="ax:go")],
        [InlineKeyboardButton(f"📺 Max: {res_txt} ⟳", callback_data="av:res")],
        [InlineKeyboardButton(f"{_on(p.get(k))} {n}", callback_data=f"av:t:{k}") for k, n in _TOGGLES[:3]],
        [InlineKeyboardButton(f"{_on(p.get(k))} {n}", callback_data=f"av:t:{k}") for k, n in _TOGGLES[3:]],
    ]
    rows += [[InlineKeyboardButton(("● " if p.get("sound_preset") == k else "") + v["label"].split(" (")[0],
                                   callback_data=f"av:p:{k}")] for k, v in PRESETS.items()]
    rows += [
        [InlineKeyboardButton(f"{_on(p.get(k))} {n}", callback_data=f"av:t:{k}") for k, n in _SOUND_TOGGLES[:3]],
        [InlineKeyboardButton(f"{_on(p.get(k))} {n}", callback_data=f"av:t:{k}") for k, n in _SOUND_TOGGLES[3:]]
        + [InlineKeyboardButton(f"🔈 {p.get('channels')} ⟳", callback_data="av:ch")],
        [InlineKeyboardButton(f"🎬 Movie {gb(p.get('max_gb_movie'))} ⟳", callback_data="av:gb:max_gb_movie"),
         InlineKeyboardButton(f"📺 Episode {gb(p.get('max_gb_episode'))} ⟳", callback_data="av:gb:max_gb_episode")],
        [InlineKeyboardButton("↩️ Reset to defaults", callback_data="av:reset"),
         InlineKeyboardButton("✅ Done", callback_data="av:done")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def avprofile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = editor_view(load_profile())
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else ""
    p = load_profile()
    if act == "open":
        text, kb = editor_view(p)
        await query.message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        return
    if act == "done":
        try:
            await query.edit_message_text(f"🎯 Saved — <b>{html.escape(short_label(p))}</b>.\n"
                                          "<i>Pick ↕️ Sort → 🎯 My system on any /dl results.</i>",
                                          parse_mode="HTML")
        except TelegramError:
            pass
        return
    if act == "t" and len(parts) > 2 and parts[2] in dict(_TOGGLES + _SOUND_TOGGLES):
        p[parts[2]] = not p.get(parts[2])
        if parts[2] in dict(_SOUND_TOGGLES):
            p["sound_preset"] = ""
    elif act == "res":
        cur = int(p.get("tv_max_res") or 2160)
        p["tv_max_res"] = _RES_CYCLE[(_RES_CYCLE.index(cur) + 1) % len(_RES_CYCLE)] if cur in _RES_CYCLE else 2160
    elif act == "ch":
        cur = p.get("channels")
        p["channels"] = _CH_CYCLE[(_CH_CYCLE.index(cur) + 1) % len(_CH_CYCLE)] if cur in _CH_CYCLE else "3.1"
        p["sound_preset"] = ""
    elif act == "p" and len(parts) > 2 and parts[2] in PRESETS:
        p.update({k: v for k, v in PRESETS[parts[2]].items() if k != "label"}, sound_preset=parts[2])
    elif act == "gb" and len(parts) > 2 and parts[2] in ("max_gb_movie", "max_gb_episode"):
        cur = p.get(parts[2]) or 0
        p[parts[2]] = _GB_CYCLE[(_GB_CYCLE.index(cur) + 1) % len(_GB_CYCLE)] if cur in _GB_CYCLE else 0
    elif act == "reset":
        p = dict(DEFAULT_PROFILE)
    else:
        return
    save_profile(p)
    text, kb = editor_view(p)
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            print(f"[avprofile] edit failed: {e}")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^av:"))
    app.add_handler(CommandHandler(["avprofile", "mysystem"], avprofile_cmd))
    print(f"✅ AV profile registered  ({short_label()})")
