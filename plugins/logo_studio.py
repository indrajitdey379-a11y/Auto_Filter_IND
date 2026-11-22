# plugins/logo_studio.py
# ChitroBari Logo Studio - isolated extension for plugins.tmdb
#
# Requirements:
#   - Pillow (PIL)
#   - niquests (already used by the poster engine)
#   - pymongo (optional; settings persist in MongoDB when DATABASE_URI2 exists)
#
# This module does not register a Telegram handler itself. The existing
# plugins.tmdb callback delegates ij:lc and ij:ls callbacks to this module.
# All settings are per-user; every user receives the same controls.

import asyncio
import io
import logging
import os
import tempfile
import time
import uuid
from copy import deepcopy
from urllib.parse import urlparse

from niquests import AsyncSession
from pyrogram.enums import ParseMode, ButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

LOGGER = logging.getLogger(__name__)

CALLBACK_PREFIX = "ij:ls:"
DOWNLOAD_TIMEOUT = 25
MAX_IMAGE_BYTES = 18 * 1024 * 1024
MAX_PREVIEW_VARIANTS = 4

# Keep callback payloads short: Telegram allows at most 64 bytes.
_STUDIO_SESSIONS = {}

DEFAULTS = {
    "mode": "auto",
    "preset": "cinematic",
    "position": "bottom-center",
    "scale": 0.42,
    "opacity": 1.0,
    "rotation": 0,
    "margin": 0.045,
    "shadow": True,
    "glow": False,
    "stroke": False,
    "blur": 0,
    "brightness": 1.0,
    "contrast": 1.05,
    "saturation": 1.0,
    "tint": "none",
    "font_size": 0.075,
    "font_color": "#FFFFFF",
    "font_outline": True,
    "font_shadow": True,
    "letter_spacing": 0,
    "text_align": "center",
    "logo_visible": True,
    "title_visible": False,
    "shadow_visible": True,
    "logo_first": True,
    "export_format": "PNG",
    "jpeg_quality": 94,
}

PRESETS = {
    "cinematic": {
        "position": "bottom-center", "scale": 0.42, "opacity": 1.0,
        "shadow": True, "glow": False, "stroke": False,
        "brightness": 1.0, "contrast": 1.08, "saturation": 1.0,
    },
    "minimal": {
        "position": "bottom-right", "scale": 0.30, "opacity": 0.92,
        "shadow": False, "glow": False, "stroke": False,
        "brightness": 1.0, "contrast": 1.0, "saturation": 1.0,
    },
    "premium": {
        "position": "center-bottom", "scale": 0.48, "opacity": 1.0,
        "shadow": True, "glow": True, "stroke": False,
        "brightness": 1.0, "contrast": 1.12, "saturation": 1.03,
    },
    "classic": {
        "position": "bottom-center", "scale": 0.38, "opacity": 1.0,
        "shadow": True, "glow": False, "stroke": True,
        "brightness": 1.0, "contrast": 1.04, "saturation": 0.96,
    },
    "modern": {
        "position": "top-right", "scale": 0.34, "opacity": 0.96,
        "shadow": True, "glow": False, "stroke": False,
        "brightness": 1.02, "contrast": 1.10, "saturation": 1.05,
    },
}

POSITIONS = (
    "top-left", "top-center", "top-right",
    "center-left", "center", "center-right",
    "bottom-left", "bottom-center", "bottom-right",
)

BOLD_SERIF = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙"
    "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳"
    "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗",
)

def _heading(value):
    return str(value).translate(BOLD_SERIF)

def _button(text, data, style=ButtonStyle.SUCCESS):
    # This module keeps the poster engine's existing mathematical-monospace
    # button look, without changing normal message values.
    mono = str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
        "𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉"
        "𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣"
        "𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿",
    )
    return InlineKeyboardButton(str(text).translate(mono), callback_data=data, style=style)

def _db_collection():
    uri = os.getenv("DATABASE_URI2", "").strip()
    if not uri:
        try:
            import info
            uri = str(getattr(info, "DATABASE_URI2", "") or getattr(info, "POSTER_DATABASE_URI", "") or "").strip()
        except Exception:
            uri = ""
    if not uri:
        return None
    try:
        from pymongo import MongoClient
        # Separate namespace; never touches Auto Filter collections.
        client = MongoClient(uri, serverSelectionTimeoutMS=1500, connectTimeoutMS=1500)
        return client["chitrobari_poster_engine"]["logo_studio_users"]
    except Exception:
        LOGGER.warning("Logo Studio MongoDB unavailable; settings will use memory only.")
        return None

_COLLECTION = None
_COLLECTION_CHECKED = False

def _collection():
    global _COLLECTION, _COLLECTION_CHECKED
    if not _COLLECTION_CHECKED:
        _COLLECTION_CHECKED = True
        _COLLECTION = _db_collection()
    return _COLLECTION

def _load_settings(user_id):
    settings = deepcopy(DEFAULTS)
    collection = _collection()
    if collection is not None:
        try:
            doc = collection.find_one({"_id": int(user_id)})
            if doc and isinstance(doc.get("settings"), dict):
                settings.update(doc["settings"])
        except Exception:
            LOGGER.exception("Logo Studio settings load failed")
    return settings

def _save_settings(user_id, settings):
    collection = _collection()
    if collection is None:
        return
    try:
        collection.update_one(
            {"_id": int(user_id)},
            {"$set": {"settings": settings, "updated_at": time.time()}},
            upsert=True,
        )
    except Exception:
        LOGGER.exception("Logo Studio settings save failed")

def _safe_number(value, low, high, default):
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default

def _clamp_settings(settings):
    result = deepcopy(DEFAULTS)
    result.update(settings or {})
    if result.get("mode") not in ("auto", "manual"):
        result["mode"] = "auto"
    if result.get("preset") not in PRESETS:
        result["preset"] = "cinematic"
    if result.get("position") not in POSITIONS:
        result["position"] = "bottom-center"
    result["scale"] = _safe_number(result.get("scale"), 0.12, 0.85, 0.42)
    result["opacity"] = _safe_number(result.get("opacity"), 0.1, 1.0, 1.0)
    result["rotation"] = int(_safe_number(result.get("rotation"), -25, 25, 0))
    result["margin"] = _safe_number(result.get("margin"), 0.0, 0.15, 0.045)
    result["blur"] = int(_safe_number(result.get("blur"), 0, 12, 0))
    result["brightness"] = _safe_number(result.get("brightness"), 0.5, 1.6, 1.0)
    result["contrast"] = _safe_number(result.get("contrast"), 0.5, 1.8, 1.05)
    result["saturation"] = _safe_number(result.get("saturation"), 0.0, 2.0, 1.0)
    result["font_size"] = _safe_number(result.get("font_size"), 0.025, 0.18, 0.075)
    result["jpeg_quality"] = int(_safe_number(result.get("jpeg_quality"), 60, 100, 94))
    return result

async def _download(url):
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise ValueError("Invalid image URL.")
    async with AsyncSession(timeout=DOWNLOAD_TIMEOUT) as session:
        response = await session.get(url)
    if response.status_code >= 400:
        raise RuntimeError(f"Image download failed (HTTP {response.status_code}).")
    data = bytes(response.content)
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise RuntimeError("Image is empty or too large for Logo Studio.")
    return data

def _position_xy(position, width, height, logo_w, logo_h, margin):
    mx, my = int(width * margin), int(height * margin)
    if position.startswith("top"):
        y = my
    elif position.startswith("center"):
        y = (height - logo_h) // 2
    else:
        y = height - logo_h - my
    if position.endswith("left"):
        x = mx
    elif position.endswith("right"):
        x = width - logo_w - mx
    else:
        x = (width - logo_w) // 2
    return max(0, x), max(0, y)

def _smart_text_logo(draw, image, title, settings):
    # Fallback is explicitly a generated title treatment, not original artwork.
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    title = (title or "").strip()
    if not title:
        return image
    font_size = max(18, int(image.width * settings["font_size"]))
    candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    )
    font = None
    for path in candidates:
        try:
            font = ImageFont.truetype(path, font_size)
            break
        except Exception:
            pass
    if font is None:
        font = ImageFont.load_default()
    max_width = int(image.width * 0.78)
    words = title.split()
    lines, current = [], ""
    for word in words:
        test = (current + " " + word).strip()
        if draw.textbbox((0, 0), test, font=font)[2] <= max_width or not current:
            current = test
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    lines = lines[:3]
    line_boxes = [draw.textbbox((0, 0), line, font=font, stroke_width=max(1, font_size // 22)) for line in lines]
    line_h = max((b[3] - b[1] for b in line_boxes), default=font_size)
    total_h = line_h * len(lines) + int(font_size * 0.22) * (len(lines) - 1)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    y = int(image.height * 0.70)
    y = min(y, image.height - total_h - int(image.height * 0.04))
    for line, box in zip(lines, line_boxes):
        text_w = box[2] - box[0]
        x = (image.width - text_w) // 2
        stroke = max(1, font_size // 24) if settings.get("font_outline") else 0
        fill = settings.get("font_color") or "#FFFFFF"
        try:
            ld.text((x, y), line, font=font, fill=fill, stroke_width=stroke, stroke_fill="#111111")
        except Exception:
            ld.text((x, y), line, font=font, fill=(255, 255, 255, 255))
        y += line_h + int(font_size * 0.22)
    if settings.get("font_shadow"):
        alpha = layer.getchannel("A").filter(ImageFilter.GaussianBlur(max(2, font_size // 16)))
        shadow = Image.new("RGBA", image.size, (0, 0, 0, 150))
        shadow.putalpha(alpha)
        image.alpha_composite(shadow, (0, int(font_size * 0.045)))
    image.alpha_composite(layer)
    return image

def _render(backdrop_bytes, logo_bytes, title, settings, variant=0):
    from PIL import Image, ImageEnhance, ImageFilter, ImageDraw
    settings = _clamp_settings(settings)
    base = Image.open(io.BytesIO(backdrop_bytes)).convert("RGBA")
    original_size = base.size
    if settings["brightness"] != 1:
        base = ImageEnhance.Brightness(base).enhance(settings["brightness"])
    if settings["contrast"] != 1:
        base = ImageEnhance.Contrast(base).enhance(settings["contrast"])
    if settings["saturation"] != 1:
        rgb = Image.new("RGB", base.size)
        rgb.paste(base.convert("RGB"))
        rgb = ImageEnhance.Color(rgb).enhance(settings["saturation"])
        rgb.putalpha(base.getchannel("A"))
        base = rgb.convert("RGBA")
    if settings["blur"]:
        base = base.filter(ImageFilter.GaussianBlur(settings["blur"]))

    logo = None
    if logo_bytes and settings.get("logo_visible", True):
        logo = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
    if logo is None and settings.get("title_visible"):
        draw = ImageDraw.Draw(base)
        base = _smart_text_logo(draw, base, title, settings)
    elif logo is not None:
        # Four independent, safe-to-preview variants.
        scale = settings["scale"]
        if variant == 1:
            scale *= 0.88
        elif variant == 2:
            scale *= 1.08
        elif variant == 3:
            settings["shadow"] = not settings["shadow"]
        max_w = max(1, int(base.width * scale))
        ratio = min(1.0, max_w / max(1, logo.width))
        new_size = (max(1, int(logo.width * ratio)), max(1, int(logo.height * ratio)))
        logo = logo.resize(new_size, Image.Resampling.LANCZOS)
        if settings["rotation"]:
            logo = logo.rotate(settings["rotation"], expand=True, resample=Image.Resampling.BICUBIC)
        if settings["opacity"] < 1:
            alpha = logo.getchannel("A").point(lambda a: int(a * settings["opacity"]))
            logo.putalpha(alpha)
        if settings.get("stroke"):
            alpha = logo.getchannel("A").filter(ImageFilter.MaxFilter(5))
            outline = Image.new("RGBA", logo.size, (0, 0, 0, 0))
            outline.putalpha(alpha)
            base_x, base_y = _position_xy(settings["position"], base.width, base.height, logo.width, logo.height, settings["margin"])
            base.alpha_composite(outline, (base_x, base_y))
        x, y = _position_xy(settings["position"], base.width, base.height, logo.width, logo.height, settings["margin"])
        if settings.get("shadow"):
            alpha = logo.getchannel("A").filter(ImageFilter.GaussianBlur(max(2, int(base.width * 0.006))))
            shadow = Image.new("RGBA", logo.size, (0, 0, 0, 170))
            shadow.putalpha(alpha)
            base.alpha_composite(shadow, (x + max(2, base.width // 180), y + max(2, base.width // 180)))
        if settings.get("glow"):
            alpha = logo.getchannel("A").filter(ImageFilter.GaussianBlur(max(3, int(base.width * 0.012))))
            glow = Image.new("RGBA", logo.size, (255, 255, 255, 100))
            glow.putalpha(alpha)
            base.alpha_composite(glow, (x, y))
        base.alpha_composite(logo, (x, y))

    # Export at source backdrop resolution.
    if base.size != original_size:
        base = base.resize(original_size, Image.Resampling.LANCZOS)
    return base.convert("RGB")

def _auto_settings(backdrop_bytes, logo_bytes, base_settings):
    # Lightweight image analysis: use center brightness and contrast to select
    # a safer edge position. Face/subject segmentation is not claimed here.
    from PIL import Image, ImageStat
    settings = _clamp_settings(base_settings)
    try:
        image = Image.open(io.BytesIO(backdrop_bytes)).convert("RGB")
        w, h = image.size
        left = image.crop((0, 0, w // 2, h))
        right = image.crop((w // 2, 0, w, h))
        luma_left = ImageStat.Stat(left.convert("L")).mean[0]
        luma_right = ImageStat.Stat(right.convert("L")).mean[0]
        if luma_left > luma_right + 12:
            settings["position"] = "bottom-right"
        elif luma_right > luma_left + 12:
            settings["position"] = "bottom-left"
        else:
            settings["position"] = "bottom-center"
        settings["scale"] = 0.40 if w >= 1600 else 0.34
        settings["margin"] = 0.05
        settings["shadow"] = True
        settings["glow"] = min(luma_left, luma_right) < 70
        settings["contrast"] = 1.04
    except Exception:
        pass
    if not logo_bytes:
        settings["title_visible"] = True
    return settings


async def _edit_studio_message(message, text, markup):
    """Edit either a photo caption or a plain text Studio message."""
    try:
        if getattr(message, "photo", None) or getattr(message, "document", None):
            return await message.edit_caption(
                caption=text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
        return await message.edit_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    except Exception:
        LOGGER.exception("Logo Studio menu edit failed")
        raise

def _studio_text(session):
    settings = session["settings"]
    title = (session.get("item") or {}).get("title") or "Unknown title"
    source = "Original transparent logo" if session.get("logo_url") else "Generated title logo (fallback)"
    return (
        "💜 <b>CHITROBARI • LOGO STUDIO</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎬 {title}\n"
        f"🧩 {_heading('MODE')}: {settings['mode'].title()}\n"
        f"🎨 {_heading('PRESET')}: {settings['preset'].title()}\n"
        f"🖼 {_heading('LOGO SOURCE')}: {source}\n"
        f"📍 {_heading('POSITION')}: {settings['position']}\n"
        f"📏 {_heading('SCALE')}: {settings['scale']:.2f}\n"
        f"🌫 {_heading('OPACITY')}: {settings['opacity']:.2f}\n\n"
        "Choose a control below. Your settings are saved separately for your account."
    )

def _main_keyboard(key, settings):
    return InlineKeyboardMarkup([
        [_button("✨ AUTO STUDIO", f"{CALLBACK_PREFIX}mode:{key}:auto"),
         _button("🎛 MANUAL STUDIO", f"{CALLBACK_PREFIX}mode:{key}:manual")],
        [_button("🎨 PRESETS", f"{CALLBACK_PREFIX}presets:{key}"),
         _button("📍 POSITION", f"{CALLBACK_PREFIX}position:{key}")],
        [_button("📏 SIZE / OPACITY", f"{CALLBACK_PREFIX}size:{key}"),
         _button("✨ EFFECTS", f"{CALLBACK_PREFIX}effects:{key}")],
        [_button("🔤 TITLE / TEXT", f"{CALLBACK_PREFIX}text:{key}"),
         _button("🧱 LAYERS", f"{CALLBACK_PREFIX}layers:{key}")],
        [_button("🪄 PREVIEW 4 STYLES", f"{CALLBACK_PREFIX}preview:{key}")],
        [_button("↩ UNDO", f"{CALLBACK_PREFIX}undo:{key}"),
         _button("↪ REDO", f"{CALLBACK_PREFIX}redo:{key}")],
        [_button("♻ RESTORE DEFAULT", f"{CALLBACK_PREFIX}reset:{key}"),
         _button("✖ CLOSE", f"{CALLBACK_PREFIX}close:{key}", ButtonStyle.DANGER)],
        [_button("🔙 BACK TO ARTWORK", f"{CALLBACK_PREFIX}back:{key}", ButtonStyle.PRIMARY)],
    ])

def _sub_keyboard(key, page, settings):
    rows = []
    if page == "presets":
        for name in PRESETS:
            mark = "✓ " if settings["preset"] == name else ""
            rows.append([_button(mark + name.title(), f"{CALLBACK_PREFIX}preset:{key}:{name}")])
    elif page == "position":
        for row in (POSITIONS[0:3], POSITIONS[3:6], POSITIONS[6:9]):
            rows.append([_button(("✓ " if p == settings["position"] else "") + p, f"{CALLBACK_PREFIX}pos:{key}:{p}") for p in row])
    elif page == "size":
        rows.extend([
            [_button("SIZE −", f"{CALLBACK_PREFIX}adjust:{key}:scale:-0.10"),
             _button("SIZE +", f"{CALLBACK_PREFIX}adjust:{key}:scale:0.15")],
            [_button("OPACITY −", f"{CALLBACK_PREFIX}adjust:{key}:opacity:-0.1"),
             _button("OPACITY +", f"{CALLBACK_PREFIX}adjust:{key}:opacity:0.1")],
            [_button("ROTATE −5°", f"{CALLBACK_PREFIX}adjust:{key}:rotation:-5"),
             _button("ROTATE +5°", f"{CALLBACK_PREFIX}adjust:{key}:rotation:5")],
            [_button("SAFE MARGIN −", f"{CALLBACK_PREFIX}adjust:{key}:margin:-0.01"),
             _button("SAFE MARGIN +", f"{CALLBACK_PREFIX}adjust:{key}:margin:0.01")],
        ])
    elif page == "effects":
        for field, label in (("shadow", "Shadow"), ("glow", "Glow"), ("stroke", "Outline")):
            rows.append([_button(f"{label}: {'ON' if settings[field] else 'OFF'}", f"{CALLBACK_PREFIX}toggle:{key}:{field}")])
        rows.extend([
            [_button("BRIGHTNESS −", f"{CALLBACK_PREFIX}adjust:{key}:brightness:-0.05"),
             _button("BRIGHTNESS +", f"{CALLBACK_PREFIX}adjust:{key}:brightness:0.10")],
            [_button("CONTRAST −", f"{CALLBACK_PREFIX}adjust:{key}:contrast:-0.05"),
             _button("CONTRAST +", f"{CALLBACK_PREFIX}adjust:{key}:contrast:0.10")],
            [_button("SATURATION −", f"{CALLBACK_PREFIX}adjust:{key}:saturation:-0.1"),
             _button("SATURATION +", f"{CALLBACK_PREFIX}adjust:{key}:saturation:0.1")],
        ])
    elif page == "text":
        rows.extend([
            [_button(f"GENERATED TITLE: {'ON' if settings['title_visible'] else 'OFF'}", f"{CALLBACK_PREFIX}toggle:{key}:title_visible")],
            [_button("FONT SIZE −", f"{CALLBACK_PREFIX}adjust:{key}:font_size:-0.01"),
             _button("FONT SIZE +", f"{CALLBACK_PREFIX}adjust:{key}:font_size:0.02")],
            [_button(f"TEXT OUTLINE: {'ON' if settings['font_outline'] else 'OFF'}", f"{CALLBACK_PREFIX}toggle:{key}:font_outline"),
             _button(f"TEXT SHADOW: {'ON' if settings['font_shadow'] else 'OFF'}", f"{CALLBACK_PREFIX}toggle:{key}:font_shadow")],
        ])
    elif page == "layers":
        for field, label in (("logo_visible", "Logo"), ("title_visible", "Title"), ("shadow_visible", "Shadow")):
            rows.append([_button(f"{label}: {'VISIBLE' if settings[field] else 'HIDDEN'}", f"{CALLBACK_PREFIX}toggle:{key}:{field}")])
    rows.append([_button("🔙 BACK", f"{CALLBACK_PREFIX}home:{key}", ButtonStyle.PRIMARY),
                 _button("✖ CLOSE", f"{CALLBACK_PREFIX}close:{key}", ButtonStyle.DANGER)])
    return InlineKeyboardMarkup(rows)

async def _render_preview_buffer(session, variant=0):
    """Render the current settings into an in-memory PNG for the live preview."""
    settings = _clamp_settings(session["settings"])
    backdrop, logo = await asyncio.gather(
        _download(session["backdrop_url"]),
        _download(session["logo_url"]) if session.get("logo_url") else asyncio.sleep(0, result=None),
    )
    if not logo:
        settings["title_visible"] = True
    image = await asyncio.to_thread(
        _render, backdrop, logo,
        (session.get("item") or {}).get("title", ""),
        settings, variant
    )
    buffer = io.BytesIO()
    buffer.name = "chitrobari_logo_studio_live.png"
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


async def _refresh_live_preview(query, session):
    """Edit the SAME Telegram photo message whenever a setting changes."""
    key = session["key"]
    page = session.get("page", "home")
    markup = (
        _main_keyboard(key, session["settings"])
        if page == "home"
        else _sub_keyboard(key, page, session["settings"])
    )
    try:
        buffer = await _render_preview_buffer(session)
        media = InputMediaPhoto(
            media=buffer,
            caption=_studio_text(session),
            parse_mode=ParseMode.HTML,
        )
        await query.message.edit_media(media, reply_markup=markup)
        return True
    except Exception:
        LOGGER.exception("Logo Studio live preview refresh failed")
        # Keep the controls usable if Telegram rejects media editing.
        try:
            await _edit_studio_message(query.message, _studio_text(session), markup)
        except Exception:
            pass
        return False


async def open_studio(client, query, poster_session, key):
    """Open Studio from the existing ij:lc:<poster-session-key> button."""
    user_id = query.from_user.id
    item = poster_session.get("selected") or {}
    artwork = poster_session.get("artwork") or {}
    backdrops = artwork.get("backdrops") or []
    logos = artwork.get("logos") or []
    if not backdrops:
        return await query.answer("A backdrop is required to start Logo Studio.", show_alert=True)
    current_page = max(0, min(int(poster_session.get("page", 0)), len(backdrops) - 1))
    backdrop_url = backdrops[current_page]
    logo_url = logos[0] if logos else None
    studio_key = uuid.uuid4().hex[:7]
    settings = _load_settings(user_id)
    if settings.get("mode") == "auto":
        try:
            backdrop_bytes = await _download(backdrop_url)
            logo_bytes = await _download(logo_url) if logo_url else None
            settings = _auto_settings(backdrop_bytes, logo_bytes, settings)
        except Exception:
            LOGGER.exception("Logo Studio auto analysis failed; using saved defaults.")
    _STUDIO_SESSIONS[studio_key] = {
        "user_id": user_id,
        "chat_id": query.message.chat.id,
        "poster_key": key,
        "key": studio_key,
        "item": deepcopy(item),
        "backdrop_url": backdrop_url,
        "logo_url": logo_url,
        "settings": _clamp_settings(settings),
        "undo": [],
        "redo": [],
        "page": "home",
        "created": time.monotonic(),
    }
    _save_settings(user_id, _STUDIO_SESSIONS[studio_key]["settings"])
    await query.answer("Opening Logo Studio...")
    session = _STUDIO_SESSIONS[studio_key]
    try:
        buffer = await _render_preview_buffer(session)
        media = InputMediaPhoto(
            media=buffer,
            caption=_studio_text(session),
            parse_mode=ParseMode.HTML,
        )
        await query.message.edit_media(
            media,
            reply_markup=_main_keyboard(studio_key, settings),
        )
    except Exception:
        LOGGER.exception("Could not place the first live Logo Studio preview")
        try:
            await query.message.edit_caption(
                caption=_studio_text(session),
                reply_markup=_main_keyboard(studio_key, settings),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            await query.message.reply_text(
                _studio_text(session),
                reply_markup=_main_keyboard(studio_key, settings),
                parse_mode=ParseMode.HTML,
            )

async def _render_send(query, session, variant=0, label="Preview"):
    settings = _clamp_settings(session["settings"])
    backdrop, logo = await asyncio.gather(
        _download(session["backdrop_url"]),
        _download(session["logo_url"]) if session.get("logo_url") else asyncio.sleep(0, result=None),
    )
    if not logo:
        settings["title_visible"] = True
    image = await asyncio.to_thread(_render, backdrop, logo, (session.get("item") or {}).get("title", ""), settings, variant)
    buffer = io.BytesIO()
    buffer.name = "chitrobari_logo_studio.png"
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    await query.message.reply_photo(
        photo=buffer,
        caption=f"🪄 <b>{_heading(label)}</b>\n{(session.get('item') or {}).get('title', 'Unknown')}\n"
                f"<i>{'Generated title logo' if not session.get('logo_url') else 'Original artwork logo'}</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[
            _button("⬅ PREVIOUS", f"{CALLBACK_PREFIX}preview:{session['key']}"),
            _button("✅ APPLY / SEND", f"{CALLBACK_PREFIX}apply:{session['key']}:{variant}"),
        ], [
            _button("🔙 STUDIO", f"{CALLBACK_PREFIX}home:{session['key']}", ButtonStyle.PRIMARY),
        ]]),
    )

async def handle_callback(client, query):
    data = query.data or ""
    if not data.startswith(CALLBACK_PREFIX):
        return False
    parts = data.split(":")
    if len(parts) < 3:
        await query.answer()
        return True
    action, key = parts[2], parts[3] if len(parts) > 3 else ""
    session = _STUDIO_SESSIONS.get(key)
    if action == "close":
        if session and session["user_id"] != query.from_user.id:
            return await query.answer("𝚃𝚑𝚒𝚜 𝚒𝚜 𝚗𝚘𝚝 𝚢𝚘𝚞𝚛 𝚛𝚎𝚚𝚞𝚎𝚜𝚝!", show_alert=True)
        _STUDIO_SESSIONS.pop(key, None)
        try:
            await query.message.delete()
        except Exception:
            await query.answer("Closed.")
        return True
    if not session:
        await query.answer("𝚂𝚃𝚄𝙳𝙸𝙾 𝚂𝙴𝚂𝚂𝙸𝙾𝙽 𝙴𝚇𝙿𝙸𝚁𝙴𝙳", show_alert=True)
        return True
    if session["user_id"] != query.from_user.id:
        await query.answer("𝚃𝚑𝚒𝚜 𝚒𝚜 𝚗𝚘𝚝 𝚢𝚘𝚞𝚛 𝚛𝚎𝚚𝚞𝚎𝚜𝚝!", show_alert=True)
        return True
    if session.get("chat_id") != query.message.chat.id:
        await query.answer("This Studio belongs to another chat.", show_alert=True)
        return True
    settings = session["settings"]
    session["key"] = key
    await query.answer()

    if action == "back":
        # Restore the exact artwork preview that opened Logo Studio.
        try:
            from plugins.tmdb import _SESSIONS, _show_category
            poster_key = session["poster_key"]
            poster = _SESSIONS.get(poster_key)
            if poster and poster.get("user_id") == query.from_user.id:
                category = poster.get("category") or "backdrops"
                page = int(poster.get("page", 0))
                _STUDIO_SESSIONS.pop(key, None)
                await _show_category(query, poster_key, poster, category, page)
                return True
        except Exception:
            LOGGER.exception("Could not restore poster preview from Logo Studio")
        return await query.answer("Original preview could not be restored. Close Studio and reopen it.", show_alert=True)
    if action == "home":
        session["page"] = "home"
        return await _edit_studio_message(
            query.message, _studio_text(session), _main_keyboard(key, settings)
        )
    if action == "mode":
        mode = parts[4] if len(parts) > 4 else "auto"
        if mode in ("auto", "manual"):
            session["undo"].append(deepcopy(settings))
            settings["mode"] = mode
            if mode == "auto":
                try:
                    b = await _download(session["backdrop_url"])
                    l = await _download(session["logo_url"]) if session.get("logo_url") else None
                    settings.update(_auto_settings(b, l, settings))
                except Exception:
                    LOGGER.exception("Auto mode analysis failed")
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action in ("presets", "position", "size", "effects", "text", "layers"):
        session["page"] = action
        return await _edit_studio_message(
            query.message,
            f"🪄 <b>LOGO STUDIO • {_heading(action.upper())}</b>\n\nCurrent setting: {settings.get('preset')}",
            _sub_keyboard(key, action, settings)
        )
    if action == "preset":
        preset = parts[4] if len(parts) > 4 else "cinematic"
        if preset in PRESETS:
            session["undo"].append(deepcopy(settings))
            settings.update(PRESETS[preset])
            settings["preset"] = preset
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action == "pos":
        position = parts[4] if len(parts) > 4 else "bottom-center"
        if position in POSITIONS:
            session["undo"].append(deepcopy(settings))
            settings["position"] = position
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action == "adjust":
        field = parts[4] if len(parts) > 4 else ""
        try:
            amount = float(parts[5])
            current = float(settings.get(field, 0))
            if field in ("scale", "opacity", "rotation", "margin", "brightness", "contrast", "saturation", "font_size"):
                session["undo"].append(deepcopy(settings))
                settings[field] = current + amount
                _clamp_settings(settings)
                _save_settings(query.from_user.id, settings)
        except (ValueError, IndexError):
            pass
        return await _refresh_live_preview(query, session)
    if action == "toggle":
        field = parts[4] if len(parts) > 4 else ""
        if field in ("shadow", "glow", "stroke", "title_visible", "logo_visible", "shadow_visible", "font_outline", "font_shadow"):
            session["undo"].append(deepcopy(settings))
            settings[field] = not bool(settings[field])
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action == "preview":
        try:
            for variant in range(MAX_PREVIEW_VARIANTS):
                await _render_send(query, session, variant, f"Preview {variant + 1}/4")
            return True
        except Exception as error:
            LOGGER.exception("Logo Studio preview failed")
            return await query.answer(f"Preview failed: {str(error)[:150]}", show_alert=True)
    if action == "apply":
        try:
            variant = int(parts[4]) if len(parts) > 4 else 0
            await _render_send(query, session, variant, "Applied artwork")
            _save_settings(query.from_user.id, settings)
            return True
        except Exception as error:
            LOGGER.exception("Logo Studio apply failed")
            return await query.answer(f"Export failed: {str(error)[:150]}", show_alert=True)
    if action == "undo":
        if session["undo"]:
            session["redo"].append(deepcopy(settings))
            session["settings"] = session["undo"].pop()
            settings = session["settings"]
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action == "redo":
        if session["redo"]:
            session["undo"].append(deepcopy(settings))
            session["settings"] = session["redo"].pop()
            settings = session["settings"]
            _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    if action == "reset":
        session["undo"].append(deepcopy(settings))
        session["settings"] = deepcopy(DEFAULTS)
        settings = session["settings"]
        _save_settings(query.from_user.id, settings)
        return await _refresh_live_preview(query, session)
    return True
