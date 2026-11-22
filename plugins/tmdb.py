import asyncio
import importlib
import os
import hashlib
import json
import re
import time
import uuid
from html import escape
from urllib.parse import unquote

from niquests import AsyncSession
from pyrogram import Client, filters
from pyrogram.enums import ParseMode, ButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

# Root-level imports: Pyrogram loads this file as plugins.tmdb, not as a
# submodule of the bot package. Relative imports beginning with ".." fail.
import logging

LOGGER = logging.getLogger(__name__)

# ============================================================
# CHITRO BARI FONT ENGINE
# Telegram buttons do not support custom font files. This converts normal
# Latin text to Unicode Mathematical Monospace characters instead.
# Bengali characters, emoji, HTML tags and entities remain unchanged.
# ============================================================
_MONO_MAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉"
    "𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣"
    "𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿"
)

def _stylize_plain(value):
    return str(value).translate(_MONO_MAP)

def _stylize_html(value):
    # Message bodies keep normal readable text. Style headings explicitly;
    # mathematical monospace is reserved for inline keyboard labels.
    return str(value or "")

# Keep Pyrogram's real button implementation, but style every button label.
_NativeInlineKeyboardButton = InlineKeyboardButton
def InlineKeyboardButton(*args, **kwargs):
    args = list(args)
    if args:
        args[0] = _stylize_plain(args[0])
    elif "text" in kwargs:
        kwargs["text"] = _stylize_plain(kwargs["text"])
    return _NativeInlineKeyboardButton(*args, **kwargs)

# Config Manager এই প্রজেক্টে নেই, তাই Environment ও info.py থেকে API Key নেওয়া হবে।
Config = None


# Local task decorator — external helper package required নেই।
def new_task(func):
    return func


# Local message sender — Pyrogram-এর native reply_text ব্যবহার করবে।
async def send_message(message, text, *args, **kwargs):
    kwargs.setdefault("parse_mode", ParseMode.HTML)
    return await message.reply_text(text, *args, **kwargs)

# ============================================================
# INDRAJIT TMDB POSTER SEARCH
# Commands: /p, /poster
# Search results -> choose title -> Poster / Backdrop / Logo
# ============================================================

TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/"
TMDB_WORKER = "https://tmdbapi.the-zake.workers.dev/3"

OWNER_USERNAME = "INDRA99999"
OWNER_URL = "https://t.me/INDRA99999"

# Put your own direct image URL here (Telegram-supported image URL).
POSTER_MENU_IMAGE = "https://i.ibb.co/r2hCDJxG/file-00000000fa788211b8ffbeb894891e60.png"

CACHE_TTL = 20 * 60
MAX_SEARCH_RESULTS = 15
MAX_IMAGES_PER_CATEGORY = 30
REQUEST_TIMEOUT = 18

_quality_tags = re.compile(
    r"\b(?:"
    r"\d{3,4}p|4k|8k|x26[45]|h\.?26[45]|hevc|avc|xvid|divx|"
    r"aac\d?|ac3|eac3|ddp?\d(?:\.\d)?|dts(?:-hd)?|truehd|atmos|"
    r"hdr\d*|10bit|8bit|web-?dl|web-?rip|blu-?ray|bd-?rip|br-?rip|"
    r"dvd-?rip|hdts|cam-?rip|hdtv|remux|repack|esubs?|msubs?|"
    r"subbed|dubbed|dsnp|amzn|hmax|hotstar|mkv|mp4|m4v|avi|webm|"
    r"mpe?g|rar|zip|7z|part\d+"
    r")\b",
    re.IGNORECASE,
)
_site_prefix = re.compile(
    r"^\W*(?:www\.)?[\w-]+\."
    r"(?:com|net|org|xyz|me|in|to|co|cc|info|tv|link|app|online|"
    r"site|club|work|icu|top|vip|pro|party|fun|cam|lol|sbs|ws)"
    r"(?:\s*[-–—]+\s*|\s+)",
    re.IGNORECASE,
)

# Short-lived in-memory session store. Callback data remains below Telegram's
# 64-byte callback-data limit.
_SESSIONS = {}
_API_CACHE = {}


def _now():
    return time.monotonic()


def _prune_store(store, ttl=CACHE_TTL, max_items=350):
    now = _now()
    expired = [
        key for key, value in store.items()
        if now - value.get("_created", now) > ttl
    ]
    for key in expired:
        store.pop(key, None)

    while len(store) > max_items:
        oldest = min(store, key=lambda item: store[item].get("_created", now))
        store.pop(oldest, None)


_MONGO_COLLECTION = None
_MONGO_TRIED = False


def _mongo_cache_collection():
    """Optional cache in its own DB/collection; never touches Auto Filter data."""
    global _MONGO_COLLECTION, _MONGO_TRIED
    if _MONGO_TRIED:
        return _MONGO_COLLECTION
    _MONGO_TRIED = True
    uri = os.getenv("DATABASE_URI2", "") or _info_value("POSTER_DATABASE_URI", "") or _info_value("DATABASE_URI2", "")
    if not uri:
        return None
    try:
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=1200, connectTimeoutMS=1200)
        _MONGO_COLLECTION = client["chitrobari_poster_engine"]["api_cache"]
    except Exception:
        LOGGER.warning("MongoDB poster cache unavailable; using memory cache only.")
        _MONGO_COLLECTION = None
    return _MONGO_COLLECTION


def _cache_key_text(key):
    try:
        raw = json.dumps(key, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = str(key)
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()


def _cache_get(key):
    item = _API_CACHE.get(key)
    if item and _now() - item[0] <= CACHE_TTL:
        return item[1]
    _API_CACHE.pop(key, None)
    collection = _mongo_cache_collection()
    if collection is not None:
        try:
            doc = collection.find_one({"_id": _cache_key_text(key), "expires": {"$gt": time.time()}})
            if doc:
                _API_CACHE[key] = (_now(), doc["payload"])
                return doc["payload"]
        except Exception:
            LOGGER.debug("MongoDB cache read failed; continuing with API.", exc_info=True)
    return None


def _cache_set(key, value):
    _API_CACHE[key] = (_now(), value)
    while len(_API_CACHE) > 250:
        oldest = min(_API_CACHE, key=lambda item: _API_CACHE[item][0])
        _API_CACHE.pop(oldest, None)
    collection = _mongo_cache_collection()
    if collection is not None:
        try:
            collection.update_one(
                {"_id": _cache_key_text(key)},
                {"$set": {"expires": time.time() + CACHE_TTL, "payload": value}},
                upsert=True,
            )
        except Exception:
            LOGGER.debug("MongoDB cache write failed; continuing with memory cache.", exc_info=True)


def _clean_query(raw):
    """Remove common release/quality tags while preserving the actual title."""
    title = unquote(str(raw or ""))
    title = re.sub(r"https?://\S+", " ", title)
    title = re.sub(r"\b(?:t|telegram)\.me/\S+", " ", title, flags=re.I)
    title = re.sub(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}", " ", title)
    title = _site_prefix.sub("", title)
    title = re.sub(r"\bwww\S*", " ", title, flags=re.I)
    title = title.replace("_", " ")

    year = None
    years = list(re.finditer(r"\b(?:19|20)\d{2}\b", title))
    if years:
        match = years[-1]
        year = match.group(0)
        title = f"{title[:match.start()]} {title[match.end():]}"

    title = _quality_tags.sub(" ", title)
    title = re.sub(
        r"(?:^|\s)(?:S\d{1,2}E\d{1,3}|S\d{1,2}|"
        r"E(?:PISODE)?\s?\d{1,4})(?=$|\s)",
        " ",
        title,
        flags=re.I,
    )
    title = re.sub(r"\b(?:season|episode)\s*\d{1,4}\b", " ", title, flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" -_.")
    return title, year


def _normal(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _tokens(value):
    return set(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def _tmdb_token():
    # Accept either the TMDB v4 Bearer token or the v3 API key already used
    # by the existing bot configuration.
    return str(
        getattr(Config, "TMDB_ACCESS_TOKEN", "")
        or getattr(Config, "TMDB_API_KEY", "")
        or os.getenv("TMDB_ACCESS_TOKEN", "")
        or os.getenv("TMDB_API_KEY", "")
    ).strip()


def _api_targets():
    token = _tmdb_token()
    if token:
        headers = {"accept": "application/json"}
        params = {}
        if len(token) < 50:
            params["api_key"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"
        return [
            (TMDB_API, headers, params),
            (TMDB_WORKER, {"accept": "application/json"}, {}),
        ]
    return [(TMDB_WORKER, {"accept": "application/json"}, {})]


async def _request_json(path, params=None):
    params = dict(params or {})
    for base, headers, auth_params in _api_targets():
        for attempt in range(3):
            try:
                async with AsyncSession(timeout=REQUEST_TIMEOUT) as session:
                    response = await session.get(
                        f"{base}{path}",
                        headers=headers,
                        params={**params, **auth_params},
                    )

                if response.status_code in (401, 403):
                    LOGGER.warning("TMDB authorization rejected by %s", base)
                    break
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        await asyncio.sleep(0.6 * (2 ** attempt))
                        continue
                    break
                if response.status_code >= 400:
                    LOGGER.warning("TMDB HTTP %s for %s", response.status_code, path)
                    break

                payload = response.json()
                return payload if isinstance(payload, dict) else None
            except Exception as error:
                LOGGER.warning(
                    "TMDB request failed (%s, try %s/3): %s",
                    base, attempt + 1, error,
                )
                if attempt < 2:
                    await asyncio.sleep(0.6 * (2 ** attempt))
    return None


def _media_title(item):
    return (
        item.get("title")
        or item.get("name")
        or item.get("original_title")
        or item.get("original_name")
        or "Untitled"
    )


def _media_date(item):
    return item.get("release_date") or item.get("first_air_date") or ""


def _score_result(item, query, year=None):
    title = _media_title(item)
    q_norm, t_norm = _normal(query), _normal(title)
    if not q_norm or not t_norm:
        return None

    if q_norm == t_norm:
        score = 12000
    elif t_norm.startswith(q_norm):
        score = 8000
    elif q_norm in t_norm:
        score = 5000
    else:
        q_tokens, t_tokens = _tokens(query), _tokens(title)
        overlap = len(q_tokens & t_tokens)
        if not q_tokens or overlap == 0:
            return None
        score = int(3000 * overlap / len(q_tokens))

    result_year = _media_date(item)[:4]
    if year:
        score += 8000 if result_year == year else -1800

    if _normal(item.get("original_title") or item.get("original_name")) == q_norm:
        score += 800

    score += min(float(item.get("popularity") or 0), 200) * 2
    score += min(int(item.get("vote_count") or 0), 20000) * 0.08
    return score


async def _search_tmdb(raw_query):
    query, year = _clean_query(raw_query)
    if len(query) < 2:
        return []

    cache_key = ("search", _normal(query), year)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    payload = await _request_json(
        "/search/multi",
        {
            "query": query,
            "include_adult": "false",
            "language": "en-US",
            "page": 1,
        },
    )
    if not payload:
        return []

    results = [
        item for item in payload.get("results", [])
        if item.get("media_type") in ("movie", "tv") and item.get("id")
    ]

    scored = []
    for item in results:
        score = _score_result(item, query, year)
        if score is not None:
            scored.append((score, item))

    scored.sort(
        key=lambda pair: (
            pair[0],
            float(pair[1].get("popularity") or 0),
            int(pair[1].get("vote_count") or 0),
        ),
        reverse=True,
    )

    # If a year was explicitly supplied and there are exact-year matches,
    # place those first without hiding other relevant results.
    if year:
        scored.sort(
            key=lambda pair: (
                1 if _media_date(pair[1]).startswith(year) else 0,
                pair[0],
            ),
            reverse=True,
        )

    output = []
    seen = set()
    for _, item in scored:
        identity = (item.get("media_type"), item.get("id"))
        if identity in seen:
            continue
        seen.add(identity)
        output.append({
            "media_type": item["media_type"],
            "id": int(item["id"]),
            "title": _media_title(item),
            "year": _media_date(item)[:4],
            "overview": item.get("overview") or "",
            "poster_path": item.get("poster_path"),
            "backdrop_path": item.get("backdrop_path"),
            "vote_average": item.get("vote_average"),
            "vote_count": item.get("vote_count"),
        })
        if len(output) >= MAX_SEARCH_RESULTS:
            break

    _cache_set(cache_key, output)
    return output


def _image_sort(item):
    return (
        int(item.get("vote_count") or 0),
        int(item.get("width") or 0) * int(item.get("height") or 0),
    )


def _ordered_images(items):
    # Prioritize English and language-neutral artwork, then Indian languages.
    language_order = ("en", None, "hi", "bn", "ta", "te", "ml", "kn", "mr", "gu", "pa", "ur")
    ordered = []
    seen = set()
    for language in language_order:
        group = [x for x in items if x.get("iso_639_1") == language]
        for item in sorted(group, key=_image_sort, reverse=True):
            path = item.get("file_path")
            if path and path not in seen:
                ordered.append(item)
                seen.add(path)

    rest = [x for x in items if x.get("iso_639_1") not in language_order]
    for item in sorted(rest, key=_image_sort, reverse=True):
        path = item.get("file_path")
        if path and path not in seen:
            ordered.append(item)
            seen.add(path)
    return ordered


async def _get_artwork(media_type, media_id, fallback=None):
    cache_key = ("artwork", media_type, media_id)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    payload = await _request_json(
        f"/{media_type}/{media_id}/images",
        {
            "include_image_language":
                "en,null,hi,bn,ta,te,ml,kn,mr,gu,pa,ur,fr,es,de,it,ja,ko,zh"
        },
    )

    artwork = {
        "posters": [], "backdrops": [], "logos": [], "clearart": [], "banner": [], "thumbnail": [],
        "meta": {"posters": [], "backdrops": [], "logos": [], "clearart": [], "banner": [], "thumbnail": []},
    }
    if payload:
        grouped = {
            "posters": _ordered_images(payload.get("posters") or []),
            "backdrops": _ordered_images([
                item for item in (payload.get("backdrops") or [])
                if float(item.get("aspect_ratio") or 0) >= 1.45
            ]),
            "logos": _ordered_images(payload.get("logos") or []),
        }
        sizes = {"posters": "w780", "backdrops": "original", "logos": "w500"}
        for category, entries in grouped.items():
            for item in entries[:MAX_IMAGES_PER_CATEGORY]:
                path = item.get("file_path")
                if not path:
                    continue
                artwork[category].append(TMDB_IMAGE + sizes[category] + path)
                artwork["meta"][category].append({
                    "language": item.get("iso_639_1") or "",
                    "width": int(item.get("width") or 0),
                    "height": int(item.get("height") or 0),
                    "aspect_ratio": float(item.get("aspect_ratio") or 0),
                    "format": (path.rsplit(".", 1)[-1] or "jpg").upper(),
                })

    if fallback:
        for category, field, size in (
            ("posters", "poster_path", "w780"),
            ("backdrops", "backdrop_path", "original"),
        ):
            if not artwork[category] and fallback.get(field):
                artwork[category] = [TMDB_IMAGE + size + fallback[field]]
                artwork["meta"][category] = [{
                    "language": "", "width": 0, "height": 0,
                    "aspect_ratio": 0, "format": fallback[field].rsplit(".", 1)[-1].upper(),
                }]

    # Fanart.tv adds genuine clear art, banners and thumbnails when available.
    fanart = await _get_fanart_extra(media_type, media_id)
    for category in ("posters", "backdrops", "logos", "clearart", "banner", "thumbnail"):
        artwork.setdefault(category, [])
        artwork.setdefault("meta", {}).setdefault(category, [])
        if category in ("posters", "backdrops", "logos"):
            continue
        for url, info in zip(fanart.get(category, []), fanart.get("meta", {}).get(category, [])):
            if url not in artwork[category]:
                artwork[category].append(url)
                artwork["meta"][category].append(info)
    # Merge Fanart extras for the existing TMDB categories as well, after TMDB.
    for category in ("posters", "backdrops", "logos"):
        for url, info in zip(fanart.get(category, []), fanart.get("meta", {}).get(category, [])):
            if url not in artwork[category]:
                artwork[category].append(url)
                artwork["meta"][category].append(info)

    _cache_set(cache_key, artwork)
    return artwork


def _tmdb_page_url(item):
    return f"https://www.themoviedb.org/{item['media_type']}/{item['id']}"


def _kind_label(kind):
    return {
        "posters": "🖼 Poster / Portrait",
        "backdrops": "🌄 Backdrop / Landscape",
        "logos": "🔤 Logo",
        "clearart": "🎨 Clear Art",
        "banner": "🧾 Banner",
        "thumbnail": "🖼 Thumbnail",
    }.get(kind, "Artwork")


def _new_session(user_id, chat_id, results, search_query="", requester_name="", requester_username=""):
    _prune_store(_SESSIONS)
    key = uuid.uuid4().hex[:9]
    _SESSIONS[key] = {
        "_created": _now(),
        "user_id": user_id,
        "chat_id": chat_id,
        "results": results,
        "search_query": search_query,
        "requester_name": requester_name,
        "requester_username": requester_username,
        "selected": None,
        "artwork": None,
        "category": None,
        "page": 0,
        "language": "all",
    }
    return key


def _get_session(key, user_id):
    _prune_store(_SESSIONS)
    session = _SESSIONS.get(key)
    if not session or session["user_id"] != user_id:
        return None
    return session


def _search_keyboard(key, results):
    rows = []
    for index, item in enumerate(results):
        title = item["title"]
        if item.get("year"):
            title += f" ({item['year']})"
        media = "🎬" if item["media_type"] == "movie" else "📺"
        rows.append([InlineKeyboardButton(
            f"{media} {title[:48]}",
            callback_data=f"ij:s:{key}:{index}",
            style=ButtonStyle.SUCCESS,
        )])
    rows.append([InlineKeyboardButton(
        "✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER
    )])
    return InlineKeyboardMarkup(rows)


def _category_keyboard(key, item, session=None):
    artwork = item.get("artwork") or {}
    language = (session or {}).get("language", "all")
    counts = {}
    for category in ("posters", "backdrops", "logos"):
        urls = artwork.get(category) or []
        meta = (artwork.get("meta") or {}).get(category) or []
        if language == "all":
            counts[category] = len(urls)
        else:
            counts[category] = sum(1 for m in meta if (m.get("language") or "") == language)

    rows = [
        [InlineKeyboardButton(f"🖼  𝐏𝐨𝐬𝐭𝐞𝐫   ·   {counts['posters']}", callback_data=f"ij:c:{key}:posters:0", style=ButtonStyle.SUCCESS)],
        [InlineKeyboardButton(f"🌄  𝐋𝐚𝐧𝐝𝐬𝐜𝐚𝐩𝐞   ·   {counts['backdrops']}", callback_data=f"ij:c:{key}:backdrops:0", style=ButtonStyle.SUCCESS)],
        [InlineKeyboardButton(f"🔤  𝐋𝐨𝐠𝐨   ·   {counts['logos']}", callback_data=f"ij:c:{key}:logos:0", style=ButtonStyle.SUCCESS)],
        [InlineKeyboardButton(f"🌐  𝐋𝐚𝐧𝐠𝐮𝐚𝐠𝐞: {language.upper()}", callback_data=f"ij:l:{key}", style=ButtonStyle.PRIMARY)],
        [
            InlineKeyboardButton("🔙 𝐁𝐚𝐜𝐤", callback_data=f"ij:r:{key}", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton("✖ 𝐂𝐥𝐨𝐬𝐞", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def _language_keyboard(key, current):
    choices = [
        ("all", "🌍 All Languages"), ("en", "🇬🇧 English"),
        ("hi", "🇮🇳 Hindi"), ("bn", "🇧🇩 Bengali"),
        ("ta", "Tamil"), ("te", "Telugu"), ("ml", "Malayalam"),
        ("kn", "Kannada"), ("mr", "Marathi"), ("ur", "Urdu"),
    ]
    rows = []
    for code, label in choices:
        prefix = "✓ " if code == current else ""
        rows.append([InlineKeyboardButton(
            prefix + label, callback_data=f"ij:v:{key}:{code}",
            style=ButtonStyle.SUCCESS if code == current else ButtonStyle.PRIMARY,
        )])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data=f"ij:d:{key}", style=ButtonStyle.PRIMARY)])
    rows.append([InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER)])
    return InlineKeyboardMarkup(rows)


def _filtered_artwork(session, category):
    artwork = session.get("artwork") or {}
    urls = artwork.get(category) or []
    meta = (artwork.get("meta") or {}).get(category) or []
    language = session.get("language", "all")
    if language == "all":
        return urls, meta
    pairs = [(url, meta[i] if i < len(meta) else {}) for i, url in enumerate(urls)]
    pairs = [(url, info) for url, info in pairs if (info.get("language") or "") == language]
    return [x[0] for x in pairs], [x[1] for x in pairs]


def _item_tmdb_page_url(item):
    if item.get("media_type") and item.get("id"):
        return _tmdb_page_url(item)
    raw_id = str(item.get("tmdb_id") or "")
    match = re.search(r"(\d+)$", raw_id)
    if match:
        media = "tv" if item.get("show_type") == "series" else "movie"
        return f"https://www.themoviedb.org/{media}/{match.group(1)}"
    return "https://www.themoviedb.org/"


def _artwork_keyboard(key, item, category, page, total, image_url):
    rows = [[
        InlineKeyboardButton("⬅ Prev", callback_data=f"ij:c:{key}:{category}:{max(0, page - 1)}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton(f"{page + 1} / {total}", callback_data=f"ij:nop:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("Next ➡", callback_data=f"ij:c:{key}:{category}:{min(total - 1, page + 1)}", style=ButtonStyle.SUCCESS),
    ]]
    rows.append([
        InlineKeyboardButton("📥 Send Photo", callback_data=f"ij:sp:{key}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton("📄 Send File", callback_data=f"ij:sd:{key}", style=ButtonStyle.PRIMARY),
    ])
    rows.append([
        InlineKeyboardButton("🔗 Direct Image", url=image_url, style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("🎬 TMDB Page", url=_tmdb_page_url(item), style=ButtonStyle.SUCCESS),
    ])
    rows.append([
        InlineKeyboardButton("🔙 Back", callback_data=f"ij:d:{key}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton("🔙 Results", callback_data=f"ij:r:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(rows)


def _result_caption(item):
    year = f" ({escape(item['year'])})" if item.get("year") else ""
    media = "MOVIE" if item["media_type"] == "movie" else "TV SERIES"
    rating = item.get("vote_average")
    rating_text = f"{float(rating):.1f}/10" if rating is not None else "N/A"
    overview = (item.get("overview") or "").strip()
    if len(overview) > 650:
        overview = overview[:647].rsplit(" ", 1)[0] + "..."
    lines = [
        f"🎬 <b>{escape(item['title'])}{year}</b>",
        f"📌 <b>Type:</b> {media}",
        f"⭐ <b>Rating:</b> {rating_text}",
    ]
    if overview:
        lines.extend(["", escape(overview)])
    lines.extend(["", f"👨‍💻 <b>INDRAJIT</b>  •  <a href=\"{OWNER_URL}\">@{OWNER_USERNAME}</a>"])
    return "\n".join(lines)


def _selected_menu_caption(item, session):
    """Clean, spacious caption shown after a title is selected."""
    requester = escape(session.get("requester_name") or "Telegram User")
    username = session.get("requester_username") or ""
    username_line = f"\n@{escape(username)}" if username else ""
    searched = escape(session.get("search_query") or item.get("title") or "")
    title = escape(item.get("title") or "Unknown")
    year = f" ({escape(item['year'])})" if item.get("year") else ""
    media = "MOVIE" if item.get("media_type") == "movie" else "TV SERIES"

    return (
        "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 𝐏𝐎𝐒𝐓𝐄𝐑 𝐔𝐏</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 <b>REQUESTED BY</b>{requester}{username_line}\n\n"
        f"🔎 <b>YOUR SEARCH</b>{searched}\n\n"
        f"🎬 <b>SELECTED TITLE</b>{title}{year}\n\n"
        f"📌 <b>CONTENT TYPE</b>{media}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>SELECT YOUR ARTWORK CATEGORY</b>\n"
        "🖼  Poster     🌄  Landscape     🔤  Logo\n\n"
        f'👨‍💻 <a href="{OWNER_URL}">INDRAJIT • @{OWNER_USERNAME}</a>'
    )


async def _show_selected_menu(query, key, session, item):
    caption = _selected_menu_caption(item, session)
    markup = _category_keyboard(key, item, session)
    image_url = POSTER_MENU_IMAGE.strip()

    # If the user has not inserted an image link yet, keep the menu functional.
    if not image_url or image_url == "PASTE_YOUR_IMAGE_LINK_HERE":
        await _safe_edit_text(query, caption, markup)
        return

    try:
        await query.message.edit_media(
            InputMediaPhoto(media=image_url, caption=_stylize_html(caption), parse_mode=ParseMode.HTML),
            reply_markup=markup,
        )
    except Exception as error:
        LOGGER.warning("Custom poster menu image edit failed: %s", error)
        try:
            await query.message.reply_photo(
                photo=image_url,
                caption=caption,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
            try:
                await query.message.delete()
            except Exception:
                pass
        except Exception as photo_error:
            LOGGER.warning("Custom poster menu image send failed: %s", photo_error)
            await _safe_edit_text(query, caption, markup)


async def _safe_answer(query, text=None, alert=False):
    try:
        await query.answer(text=text, show_alert=alert)
    except Exception:
        pass


async def _safe_edit_text(query, text, markup=None):
    try:
        # Search-results menus can be shown as captions after the user has
        # already opened a poster preview.
        if query.message.photo or query.message.document or query.message.video:
            await query.message.edit_caption(
                caption=text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
        else:
            await query.message.edit_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
    except Exception as error:
        LOGGER.warning("TMDB callback text edit failed: %s", error)


async def _show_category(query, key, session, category, page):
    item = session.get("selected")
    images, metadata = _filtered_artwork(session, category)
    if not images:
        language = session.get("language", "all")
        await _safe_answer(
            query,
            f"No {_kind_label(category)} images found for {language.upper()}.",
            True,
        )
        return

    page = max(0, min(int(page), len(images) - 1))
    session["category"] = category
    session["page"] = page
    image_url = images[page]
    info = metadata[page] if page < len(metadata) else {}
    width, height = info.get("width") or 0, info.get("height") or 0
    resolution = f"{width} × {height}" if width and height else "Not provided"
    lang = (info.get("language") or "Language-neutral").upper()
    fmt = info.get("format") or "IMAGE"
    ratio = info.get("aspect_ratio") or 0
    ratio_text = f"{ratio:.2f}:1" if ratio else "Not provided"

    caption = (
        "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 𝐏𝐎𝐒𝐓𝐄𝐑 𝐔𝐏</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎬 <b>{escape(item['title'])}</b>"
        + (f" ({escape(item['year'])})" if item.get("year") else "")
        + f"\n\n📂 <b>𝐀𝐑𝐓𝐖𝐎𝐑𝐊</b>{_kind_label(category)}"
        + f"\n\n🌐 <b>𝐋𝐀𝐍𝐆𝐔𝐀𝐆𝐄</b>{lang}"
        + f"\n\n📐 <b>𝐑𝐄𝐒𝐎𝐋𝐔𝐓𝐈𝐎𝐍</b>{resolution}"
        + f"\n\n🧩 <b>𝐀𝐒𝐏𝐄𝐂𝐓 𝐑𝐀𝐓𝐈𝐎</b>{ratio_text}"
        + f"\n\n🗂 <b>𝐅𝐎𝐑𝐌𝐀𝐓</b>{escape(fmt)}"
        + f"\n\n🖼 <b>𝐈𝐌𝐀𝐆𝐄</b>{page + 1} / {len(images)}"
        + "\n\n━━━━━━━━━━━━━━━━━━━━"
        + f"\n👨‍💻 <a href=\"{OWNER_URL}\">ᑕᕼITᖇOᗷᗩᖇI • ᑭOՏTᗴᖇ ᑌᑭ</a>"
    )
    markup = _artwork_keyboard(key, item, category, page, len(images), image_url)

    try:
        await query.message.edit_media(
            InputMediaPhoto(media=image_url, caption=_stylize_html(caption), parse_mode=ParseMode.HTML),
            reply_markup=markup,
        )
    except Exception:
        try:
            await query.message.reply_photo(
                photo=image_url, caption=_stylize_html(caption), reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
            try:
                await query.message.delete()
            except Exception:
                pass
        except Exception as error:
            LOGGER.warning("TMDB image preview failed: %s", error)
            await _safe_answer(query, "Image preview could not be loaded.", True)




# ============================================================================
# CHITROBARI POSTER + OTT EXTENSION — SINGLE FILE BUILD
#
# This is a drop-in replacement for the previous TMDB plugin. It intentionally
# keeps the original TMDB artwork search, caption design, image preview,
# Prev/Next, Send Photo, Send File, Direct Image, TMDB Page, Categories,
# Results, and Language filter. New OTT features are added around that flow.
#
# Button colors: SUCCESS for normal actions; DANGER only for Close; PRIMARY is
# reserved for a small number of Back/secondary navigation actions.
# ============================================================================

OTT_BASE_DEVELOPER = "https://api.movieofthenight.com/v4"
OTT_BASE_RAPIDAPI = "https://streaming-availability.p.rapidapi.com"
OTT_COUNTRY = "IN"
OTT_PROVIDER_NAMES = ("Netflix", "Prime Video", "JioHotstar", "ZEE5", "Hoichoi")
OTT_CACHE_TTL = 30 * 60
_OTT_CACHE = {}


def _info_value(name, default=None):
    try:
        info = importlib.import_module("info")
        return getattr(info, name, default)
    except Exception:
        return default


def _ott_config():
    """Read secrets at runtime; never put real API keys in this source file."""
    keys = [
        os.getenv("OTT_API_KEY_1", "") or "",
        os.getenv("OTT_API_KEY_2", "") or "",
        os.getenv("OTT_API_KEY_3", "") or "",
    ]
    info_keys = _info_value("OTT_API_KEYS", []) or []
    for i in range(min(3, len(info_keys))):
        if not keys[i]:
            keys[i] = str(info_keys[i] or "")
    mode = (os.getenv("OTT_API_MODE") or _info_value("OTT_API_MODE", "developer") or "developer").lower()
    country = (os.getenv("OTT_COUNTRY") or _info_value("OTT_COUNTRY", OTT_COUNTRY) or OTT_COUNTRY).upper()
    providers = _info_value("OTT_PROVIDERS", OTT_PROVIDER_NAMES) or OTT_PROVIDER_NAMES
    base = OTT_BASE_RAPIDAPI if mode == "rapidapi" else OTT_BASE_DEVELOPER
    header = "X-RapidAPI-Key" if mode == "rapidapi" else "X-API-Key"
    return [k.strip() for k in keys if str(k).strip()], base, header, country.lower(), tuple(providers)


def _live_settings():
    url = os.getenv("POSTER_LIVE_IMAGE_URL", "") or _info_value("POSTER_LIVE_IMAGE_URL", "") or ""
    try:
        delay = int(os.getenv("POSTER_LIVE_DELETE_SECONDS", "") or _info_value("POSTER_LIVE_DELETE_SECONDS", 4) or 4)
    except (TypeError, ValueError):
        delay = 4
    return str(url).strip(), max(1, min(delay, 15))


def _cache_get_ott(key):
    cached = _cache_get(("ott", key))
    if cached is not None:
        return cached
    item = _OTT_CACHE.get(key)
    if not item or _now() - item[0] > OTT_CACHE_TTL:
        _OTT_CACHE.pop(key, None)
        return None
    return item[1]


def _cache_set_ott(key, value):
    _OTT_CACHE[key] = (_now(), value)
    _cache_set(("ott", key), value)
    while len(_OTT_CACHE) > 150:
        oldest = min(_OTT_CACHE, key=lambda k: _OTT_CACHE[k][0])
        _OTT_CACHE.pop(oldest, None)


async def _ott_request_json(path, params=None):
    keys, base, header, country, providers = _ott_config()
    if not keys:
        raise RuntimeError("OTT API key missing. Add OTT_API_KEY_1 in Hugging Face Secrets.")

    # A second key is used only when the previous key is rejected as invalid.
    # HTTP 429 is a quota/rate-limit response: stop immediately, do not rotate.
    last_auth_error = None
    for key in keys:
        for attempt in range(2):
            try:
                async with AsyncSession(timeout=REQUEST_TIMEOUT) as session:
                    response = await session.get(
                        f"{base.rstrip('/')}/{path.lstrip('/')}",
                        headers={header: key, "accept": "application/json"},
                        params=params or {},
                    )
                status = response.status_code
                if status in (401, 403):
                    last_auth_error = f"HTTP {status}"
                    break
                if status == 429:
                    raise RuntimeError("OTT API quota/rate limit reached (HTTP 429). Please wait for quota reset.")
                if status >= 500 and attempt == 0:
                    await asyncio.sleep(0.8)
                    continue
                if status >= 400:
                    body = str(getattr(response, "text", ""))[:180]
                    raise RuntimeError(f"OTT API HTTP {status}: {body}")
                data = response.json()
                if isinstance(data, (dict, list)):
                    return data
                return {}
            except RuntimeError as exc:
                if "429" in str(exc):
                    raise
                if attempt == 0 and "HTTP 5" in str(exc):
                    await asyncio.sleep(0.8)
                    continue
                raise
            except Exception as exc:
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise RuntimeError(f"OTT API request failed: {exc}") from exc
    raise PermissionError(f"All configured OTT API keys were rejected ({last_auth_error}). Check the key source/mode.")


def _ott_show_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("shows"), list):
            return data["shows"]
        if isinstance(data.get("results"), list):
            return data["results"]
    return []


def _ott_year(show):
    return str(show.get("releaseYear") or show.get("firstAirYear") or "")


def _provider_name(option):
    service = option.get("service") or {}
    if isinstance(service, dict):
        return str(service.get("name") or service.get("id") or "Unknown service")
    return str(service or "Unknown service")


def _provider_allowed(name, preferred):
    name_norm = re.sub(r"[^a-z0-9]", "", name.lower())
    aliases = {
        "netflix": ("netflix",),
        "primevideo": ("primevideo", "amazonprimevideo", "prime"),
        "jiohotstar": ("jiohotstar", "hotstar", "disneyplushotstar"),
        "zee5": ("zee5",),
        "hoichoi": ("hoichoi",),
    }
    for pref in preferred:
        key = re.sub(r"[^a-z0-9]", "", str(pref).lower())
        for alias in aliases.get(key, (key,)):
            if alias and (name_norm == alias or alias in name_norm):
                return True
    return False


def _ott_options(show, country, preferred):
    raw = (show.get("streamingOptions") or {}).get(country, []) or []
    selected = [x for x in raw if _provider_allowed(_provider_name(x), preferred)]
    return selected


async def _search_ott(raw_query):
    query, year = _clean_query(raw_query)
    if len(query) < 2:
        return []
    keys, base, header, country, providers = _ott_config()
    cache_key = (country, _normal(query), year, tuple(providers))
    cached = _cache_get_ott(cache_key)
    if cached is not None:
        return cached
    data = await _ott_request_json(
        "shows/search/title",
        {"title": query, "country": country, "output_language": "en", "series_granularity": "show"},
    )
    output = []
    seen = set()
    for show in _ott_show_list(data):
        title = str(show.get("title") or show.get("originalTitle") or "Unknown")
        show_year = _ott_year(show)
        score = 100 if _normal(title) == _normal(query) else 0
        if _normal(query) in _normal(title) or _normal(title) in _normal(query):
            score += 35
        if year and show_year == year:
            score += 50
        if year and show_year and show_year != year:
            score -= 20
        identity = str(show.get("id") or show.get("tmdbId") or title + show_year)
        if identity in seen:
            continue
        seen.add(identity)
        image_set = show.get("imageSet") or {}
        options = _ott_options(show, country, providers)
        output.append({
            "id": show.get("id"),
            "title": title,
            "year": show_year,
            "show_type": show.get("showType") or "",
            "tmdb_id": show.get("tmdbId"),
            "imdb_id": show.get("imdbId"),
            "overview": show.get("overview") or "",
            "image": image_set,
            "streaming_options": options,
            "has_preferred_availability": bool(options),
            "_score": score,
            "raw": show,
        })
    output.sort(key=lambda x: (x["_score"], bool(x["has_preferred_availability"])), reverse=True)
    for item in output:
        item.pop("_score", None)
    _cache_set_ott(cache_key, output[:MAX_SEARCH_RESULTS])
    return output[:MAX_SEARCH_RESULTS]


def _image_set_url(image_set, keys, sizes):
    """Read only documented imageSet keys; never invent a URL."""
    if not isinstance(image_set, dict):
        return None
    for key in keys:
        value = image_set.get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return value
        if isinstance(value, dict):
            for size in sizes:
                url = value.get(size)
                if isinstance(url, str) and url.startswith("https://"):
                    return url
            for url in value.values():
                if isinstance(url, str) and url.startswith("https://"):
                    return url
    return None


def _ott_artwork_from_item(item):
    """Normalize Movie of the Night imageSet into the legacy preview categories."""
    image_set = item.get("image") or {}
    artwork = {k: [] for k in ("posters", "backdrops", "logos", "clearart", "banner", "thumbnail")}
    meta = {k: [] for k in artwork}
    entries = (
        ("posters", ("verticalPoster",), ("w720", "w600", "w480", "w360", "w240"), "OTT Poster"),
        ("banner", ("horizontalPoster",), ("w1440", "w1080", "w720", "w480", "w360"), "OTT Horizontal Poster"),
        ("backdrops", ("horizontalBackdrop", "verticalBackdrop"), ("w1440", "w1080", "w720", "w480", "w360"), "OTT Backdrop"),
        ("thumbnail", ("verticalBackdrop", "horizontalBackdrop"), ("w720", "w600", "w480", "w360", "w240"), "OTT Thumbnail"),
    )
    for category, keys, sizes, label in entries:
        url = _image_set_url(image_set, keys, sizes)
        if url:
            artwork[category].append(url)
            meta[category].append({"language": "", "width": 0, "height": 0, "aspect_ratio": 0, "format": "JPEG", "source": "Movie of the Night", "label": label})
    return {**artwork, "meta": meta}


async def _get_fanart_extra(media_type, media_id):
    """Fetch Fanart.tv categories; missing categories remain empty."""
    key = str(
        getattr(Config, "FANART_API_KEY", "")
        or os.getenv("FANART_API_KEY", "")
        or _info_value("FANART_API_KEY", "")
    ).strip()
    empty = {k: [] for k in ("posters", "backdrops", "logos", "clearart", "banner", "thumbnail")}
    empty["meta"] = {k: [] for k in empty if k != "meta"}
    if not key or not media_id:
        return empty
    cached = _cache_get(("fanart", media_type, str(media_id)))
    if cached is not None:
        return cached
    endpoint = "movies" if media_type == "movie" else "tv"
    try:
        async with AsyncSession(timeout=REQUEST_TIMEOUT) as session:
            response = await session.get(
                f"https://webservice.fanart.tv/v3/{endpoint}/{media_id}",
                params={"api_key": key},
            )
        if response.status_code != 200:
            return empty
        data = response.json() or {}
    except Exception:
        LOGGER.exception("Fanart.tv artwork request failed")
        return empty
    mapping = {
        "movieposter": "posters", "tvposter": "posters",
        "moviebackground": "backdrops", "showbackground": "backdrops",
        "movielogo": "logos", "hdtvlogo": "logos", "clearlogo": "logos",
        "movieclearart": "clearart", "clearart": "clearart",
        "moviebanner": "banner", "tvbanner": "banner",
        "moviethumb": "thumbnail", "tvthumb": "thumbnail",
    }
    for raw_key, category in mapping.items():
        values = data.get(raw_key) or []
        values = sorted(values, key=lambda x: int(x.get("likes") or 0), reverse=True)
        for value in values[:MAX_IMAGES_PER_CATEGORY]:
            url = value.get("url")
            if url and url.startswith("https://"):
                empty[category].append(url)
                empty["meta"][category].append({
                    "language": value.get("lang") or "", "width": int(value.get("width") or 0),
                    "height": int(value.get("height") or 0), "aspect_ratio": 0,
                    "format": url.rsplit(".", 1)[-1].split("?")[0].upper(),
                    "source": "Fanart.tv", "likes": int(value.get("likes") or 0),
                })
    _cache_set(("fanart", media_type, str(media_id)), empty)
    return empty


async def _get_ott_artwork(item):
    artwork = _ott_artwork_from_item(item)
    tmdb_id = str(item.get("tmdb_id") or "")
    media_type = "tv" if item.get("show_type") == "series" else "movie"
    # Movie of the Night's title images are used first. Fanart fills genuine
    # extra categories (clear art, logos, banners, thumbnails) when available.
    if tmdb_id:
        match = re.search(r"(\d+)$", tmdb_id)
        if match:
            extra = await _get_fanart_extra(media_type, match.group(1))
            for category in artwork:
                if category == "meta":
                    continue
                existing = set(artwork.get(category) or [])
                for url, info in zip(extra.get(category, []), extra.get("meta", {}).get(category, [])):
                    if url not in existing:
                        artwork[category].append(url)
                        artwork["meta"][category].append(info)
                        existing.add(url)
    return artwork


def _source_choice_keyboard(key):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📺 OTT Poster", callback_data=f"ij:src:{key}:ott", style=ButtonStyle.SUCCESS),
            InlineKeyboardButton("🎬 TMDB Poster", callback_data=f"ij:src:{key}:tmdb", style=ButtonStyle.SUCCESS),
        ],
        [
            InlineKeyboardButton("🔙 Back", callback_data=f"ij:home:{key}", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
        ],
    ])


def _search_keyboard(key, results):
    rows = []
    for index, item in enumerate(results):
        title = item.get("title") or "Unknown"
        if item.get("year"):
            title += f" ({item['year']})"
        media = "🎬" if item.get("media_type") == "movie" else "📺"
        rows.append([InlineKeyboardButton(
            f"{media} {title[:48]}", callback_data=f"ij:s:{key}:{index}", style=ButtonStyle.SUCCESS
        )])
    rows.append([
        InlineKeyboardButton("🔙 Back", callback_data=f"ij:backsrc:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(rows)


def _language_keyboard(key, current):
    choices = [
        ("all", "🌍 All Languages"), ("en", "🇬🇧 English"),
        ("hi", "🇮🇳 Hindi"), ("bn", "🇧🇩 Bengali"),
        ("ta", "Tamil"), ("te", "Telugu"), ("ml", "Malayalam"),
        ("kn", "Kannada"), ("mr", "Marathi"), ("ur", "Urdu"),
    ]
    rows = []
    for code, label in choices:
        prefix = "✓ " if code == current else ""
        rows.append([InlineKeyboardButton(
            prefix + label, callback_data=f"ij:v:{key}:{code}", style=ButtonStyle.SUCCESS
        )])
    rows.append([
        InlineKeyboardButton("🔙 Back", callback_data=f"ij:d:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(rows)


def _ott_results_keyboard(key, results):
    rows = []
    for index, item in enumerate(results[:MAX_SEARCH_RESULTS]):
        title = item.get("title") or "Unknown"
        year = f" ({item['year']})" if item.get("year") else ""
        badge = "✅" if item.get("has_preferred_availability") else "🖼"
        rows.append([InlineKeyboardButton(
            f"{badge} {title[:42]}{year}"[:60],
            callback_data=f"ij:os:{key}:{index}",
            style=ButtonStyle.SUCCESS,
        )])
    rows.append([
        InlineKeyboardButton("🔙 Back", callback_data=f"ij:backsrc:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
    ])
    return InlineKeyboardMarkup(rows)


def _ott_result_caption(item):
    year = f" ({escape(str(item.get('year')))})" if item.get("year") else ""
    options = item.get("streaming_options") or []
    names = []
    for option in options:
        name = _provider_name(option)
        if name not in names:
            names.append(name)
    availability = "\n".join(f"• {escape(name)}" for name in names) if names else "Not found on the selected providers in India"
    overview = escape((item.get("overview") or "")[:450])
    return (
        "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • OTT SEARCH</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎬 <b>{escape(item.get('title') or 'Unknown')}{year}</b>\n\n"
        "📺 <b>INDIA AVAILABILITY</b>\n" + availability +
        (f"\n\n{overview}" if overview else "") +
        "\n\n< i >Streaming data: Movie of the Night</i>"
    ).replace("< i >", "<i>")


def _category_keyboard(key, item, session=None):
    artwork = item.get("artwork") or {}
    language = (session or {}).get("language", "all")
    labels = (
        ("posters", "🖼 Poster / Portrait"),
        ("backdrops", "🌄 Landscape / Backdrop"),
        ("logos", "🔤 Logo"),
        ("clearart", "🎨 Clear Art"),
        ("banner", "🧾 Banner"),
        ("thumbnail", "🖼 Thumbnail"),
    )
    rows = []
    for category, label in labels:
        urls = artwork.get(category) or []
        meta = (artwork.get("meta") or {}).get(category) or []
        if language == "all":
            count = len(urls)
        else:
            count = sum(1 for info in meta if (info.get("language") or "") == language)
        rows.append([InlineKeyboardButton(
            f"{label}   ·   {count}", callback_data=f"ij:c:{key}:{category}:0", style=ButtonStyle.SUCCESS
        )])
    rows.extend([
        [InlineKeyboardButton(f"🌐 Language: {language.upper()}", callback_data=f"ij:l:{key}", style=ButtonStyle.SUCCESS)],
        [
            InlineKeyboardButton("🔙 Back", callback_data=f"ij:r:{key}", style=ButtonStyle.PRIMARY),
            InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
        ],
    ])
    return InlineKeyboardMarkup(rows)


def _artwork_keyboard(key, item, category, page, total, image_url):
    rows = [[
        InlineKeyboardButton("⬅ Prev", callback_data=f"ij:c:{key}:{category}:{max(0, page - 1)}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton(f"{page + 1} / {total}", callback_data=f"ij:nop:{key}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton("Next ➡", callback_data=f"ij:c:{key}:{category}:{min(total - 1, page + 1)}", style=ButtonStyle.SUCCESS),
    ], [
        InlineKeyboardButton("📥 Send Photo", callback_data=f"ij:sp:{key}", style=ButtonStyle.SUCCESS),
        InlineKeyboardButton("📄 Send File", callback_data=f"ij:sd:{key}", style=ButtonStyle.SUCCESS),
    ], [
        InlineKeyboardButton("🔗 Direct Image", url=image_url, style=ButtonStyle.SUCCESS),
        InlineKeyboardButton("🎬 TMDB Page", url=_item_tmdb_page_url(item), style=ButtonStyle.SUCCESS),
    ], [
        InlineKeyboardButton("🔙 Back", callback_data=f"ij:d:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("🔙 Results", callback_data=f"ij:r:{key}", style=ButtonStyle.PRIMARY),
        InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER),
    ]]
    current_session = _SESSIONS.get(key, {})
    artwork = current_session.get("artwork") or {}
    if category == "backdrops":
        rows.insert(-1, [InlineKeyboardButton("🪄 Logo Composer", callback_data=f"ij:lc:{key}", style=ButtonStyle.SUCCESS)])
    # Required extra OTT button on the original TMDB image preview.
    if current_session.get("source") == "tmdb":
        rows.insert(-1, [InlineKeyboardButton("📺 OTT", callback_data=f"ij:ott:{key}", style=ButtonStyle.SUCCESS)])
    return InlineKeyboardMarkup(rows)


async def _safe_answer(query, text=None, alert=False):
    try:
        await query.answer(text=text or "", show_alert=alert)
    except Exception:
        pass


async def _safe_edit_text(query, text, markup=None):
    try:
        if query.message.photo or query.message.document or query.message.video:
            await query.message.edit_caption(caption=_stylize_html(text), reply_markup=markup, parse_mode=ParseMode.HTML)
        else:
            await query.message.edit_text(
    _stylize_html(text),
    reply_markup=markup,
    parse_mode=ParseMode.HTML
            )
    except Exception as error:
        LOGGER.warning("Poster engine message edit failed: %s", error)


async def _show_results(query, key, session):
    source = session.get("source") or "tmdb"
    results = session.get("results") or []
    if source == "ott":
        text = (
            "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • OTT RESULTS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🔎 <b>Search:</b> {escape(session.get('search_query') or session.get('query') or '')}\n"
            f"📚 <b>Found:</b> {len(results)} titles\n\n"
            "<i>Choose a title to view OTT artwork and India availability.</i>\n"
            '<i>Data by <a href="https://www.movieofthenight.com/about/api">Movie of the Night</a></i>'
        )
        markup = _ott_results_keyboard(key, results)
    else:
        text = (
            "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • TMDB RESULTS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🔎 <b>Search:</b> {escape(session.get('search_query') or session.get('query') or '')}\n"
            f"📚 <b>Found:</b> {len(results)} titles\n\n"
            "<i>Choose a movie or TV series.</i>"
        )
        markup = _search_keyboard(key, results)
    await _safe_edit_text(query, text, markup)


async def _run_source_search(query, key, session, source, message=None, callback=None):
    # সার্চ চলাকালীন Running emoji-সহ status দেখানো হবে।
    if callback:
        await _safe_edit_text(
            callback,
            f"💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • {source.upper()} SEARCH</b>\n\n"
            f"🔎 <b>{escape(str(query))}</b>\n"
            "🏃‍♂️ Searching... Please wait.",
            None,
        )
    try:
        if source == "ott":
            results = await _search_ott(query)
        else:
            results = await _search_tmdb(query)
    except Exception as error:
        LOGGER.exception("%s search failed", source.upper())
        text = f"❌ <b>{source.upper()} search failed</b>\n\n<code>{escape(str(error)[:250])}</code>"
        if callback:
            await _safe_edit_text(callback, text, InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data=f"ij:backsrc:{key}", style=ButtonStyle.PRIMARY), InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER)]]))
        elif message:
            await send_message(message, text)
        return
    session["source"] = source
    session["results"] = results
    session["selected"] = None
    session["artwork"] = None
    if not results:
        text = f"❌ <b>No {source.upper()} result found.</b>\n\nTry another spelling or add the release year."
        if callback:
            await _safe_edit_text(callback, text, InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data=f"ij:backsrc:{key}", style=ButtonStyle.PRIMARY), InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER)]]))
        elif message:
            await send_message(message, text)
        return
    if callback:
        await _show_results(callback, key, session)
    elif message:
        if source == "ott":
            await send_message(message, f"💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • OTT RESULTS</b>\n\n🔎 <b>{escape(query)}</b>\n📚 {len(results)} matching titles", reply_markup=_ott_results_keyboard(key, results))
        else:
            await send_message(message, f"💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • TMDB RESULTS</b>\n\n🔎 <b>{escape(query)}</b>\n📚 {len(results)} matching titles", reply_markup=_search_keyboard(key, results))


async def _show_category(query, key, session, category, page):
    item = session.get("selected") or {}
    artwork = session.get("artwork") or {}
    images = artwork.get(category) or []
    meta = (artwork.get("meta") or {}).get(category) or []
    if not images:
        return await _safe_answer(query, f"No {_kind_label(category)} images found.", True)
    page = max(0, min(int(page), len(images) - 1))
    session["category"], session["page"] = category, page
    image_url = images[page]
    info = meta[page] if page < len(meta) else {}
    width, height = info.get("width") or 0, info.get("height") or 0
    resolution = f"{width} × {height}" if width and height else "Not provided"
    lang = (info.get("language") or "Language-neutral").upper()
    ratio = info.get("aspect_ratio") or 0
    ratio_text = f"{ratio:.2f}:1" if ratio else "Not provided"
    fmt = info.get("format") or "IMAGE"
    caption = (
        "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 𝐏𝐎𝐒𝐓𝐄𝐑 𝐔𝐏</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎬 <b>{escape(item.get('title') or 'Unknown')}</b>"
        + (f" ({escape(str(item.get('year') or ''))})" if item.get("year") else "")
        + f"\n\n📂 <b>ARTWORK</b>\n{_kind_label(category)}"
        + f"\n\n🌐 <b>LANGUAGE</b>\n{escape(lang)}"
        + f"\n\n📐 <b>RESOLUTION</b>\n{resolution}"
        + f"\n\n🧩 <b>ASPECT RATIO</b>\n{ratio_text}"
        + f"\n\n🗂 <b>FORMAT</b>\n{escape(str(fmt))}"
        + f"\n\n🖼 <b>IMAGE</b>\n{page + 1} / {len(images)}"
        + "\n\n━━━━━━━━━━━━━━━━━━━━"
        + f"\n👨‍💻 <a href=\"{OWNER_URL}\">CHITROBARI • POSTER UP</a>"
    )
    markup = _artwork_keyboard(key, item, category, page, len(images), image_url)
    try:
        await query.message.edit_media(InputMediaPhoto(media=image_url, caption=_stylize_html(caption), parse_mode=ParseMode.HTML), reply_markup=markup)
    except Exception as error:
        LOGGER.debug("Preview edit_media fallback: %s", error)
        try:
            await query.message.reply_photo(photo=image_url, caption=_stylize_html(caption), reply_markup=markup, parse_mode=ParseMode.HTML)
            try:
                await query.message.delete()
            except Exception:
                pass
        except Exception:
            await _safe_answer(query, "Image preview could not be loaded. Try Direct Image.", True)


async def _show_selected_menu(query, key, session, item):
    item["artwork"] = session.get("artwork") or {}
    caption = _selected_menu_caption(item, session)
    if session.get("source") == "ott":
        caption = caption.replace("SELECT YOUR ARTWORK CATEGORY", "SELECT YOUR OTT ARTWORK CATEGORY")
        options = item.get("streaming_options") or []
        provider_lines = []
        for option in options:
            name = _provider_name(option)
            service_url = option.get("link") or option.get("url")
            provider_lines.append(f"• {escape(name)}" + (f' — <a href="{escape(service_url, quote=True)}">Watch</a>' if service_url else ""))
        if provider_lines:
            caption += "\n\n📺 <b>INDIA OTT AVAILABILITY</b>\n" + "\n".join(provider_lines)
        else:
            caption += "\n\n📺 <b>INDIA OTT AVAILABILITY</b>\nNot found on selected providers."
        caption += '\n\n<i>Streaming availability by <a href="https://www.movieofthenight.com/about/api">Movie of the Night</a></i>'
    markup = _category_keyboard(key, item, session)
    image_url = POSTER_MENU_IMAGE.strip()
    if not image_url or image_url == "PASTE_YOUR_IMAGE_LINK_HERE":
        await _safe_edit_text(query, caption, markup)
        return
    try:
        await query.message.edit_media(InputMediaPhoto(media=image_url, caption=_stylize_html(caption), parse_mode=ParseMode.HTML), reply_markup=markup)
    except Exception:
        try:
            await query.message.reply_photo(photo=image_url, caption=_stylize_html(caption), reply_markup=markup, parse_mode=ParseMode.HTML)
            try:
                await query.message.delete()
            except Exception:
                pass
        except Exception:
            await _safe_edit_text(query, caption, markup)


async def _select_result(query, key, session, index, source):
    try:
        item = session["results"][int(index)]
    except (IndexError, ValueError, TypeError):
        return await _safe_answer(query, "Invalid selection.", True)
    session["selected"] = item
    session["source"] = source
    session["category"] = None
    session["page"] = 0
    if source == "ott":
        session["artwork"] = await _get_ott_artwork(item)
    else:
        session["artwork"] = await _get_artwork(item["media_type"], item["id"], item)
        # The original TMDB preview now also offers the OTT shortcut.
    await _show_selected_menu(query, key, session, item)


# ============================================================
# OPTIONAL OCR + LOGO COMPOSER (single-file implementation)
# OCR is informational only; missing Tesseract never blocks artwork.
# Logo Composer combines a transparent Fanart/TMDB logo with a backdrop.
# ============================================================
async def _download_image_bytes(url):
    async with AsyncSession(timeout=REQUEST_TIMEOUT) as session:
        response = await session.get(url)
        if response.status_code >= 400:
            raise RuntimeError(f"Image download HTTP {response.status_code}")
        return bytes(response.content)

async def _compose_logo_backdrop(backdrop_url, logo_url):
    """Return a temporary PNG path, or None when optional libraries fail."""
    try:
        from io import BytesIO
        from PIL import Image
        import tempfile
        backdrop_bytes, logo_bytes = await asyncio.gather(
            _download_image_bytes(backdrop_url), _download_image_bytes(logo_url)
        )
        backdrop = Image.open(BytesIO(backdrop_bytes)).convert("RGBA")
        logo = Image.open(BytesIO(logo_bytes)).convert("RGBA")
        max_width = max(1, int(backdrop.width * 0.48))
        if logo.width > max_width:
            new_height = max(1, int(logo.height * max_width / logo.width))
            logo = logo.resize((max_width, new_height), Image.Resampling.LANCZOS)
        x = (backdrop.width - logo.width) // 2
        y = int(backdrop.height * 0.68)
        backdrop.alpha_composite(logo, (x, y))
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".png")
        handle.close()
        backdrop.save(handle.name, "PNG")
        return handle.name
    except Exception as error:
        LOGGER.info("Optional Logo Composer unavailable: %s", error)
        return None

def _optional_ocr_text(image_path):
    try:
        import pytesseract
        from PIL import Image
        return pytesseract.image_to_string(Image.open(image_path)).strip()
    except Exception:
        return ""

async def tmdb_callback(_, query):
    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 2:
        return await _safe_answer(query)
    action = parts[1]
    if action == "nop":
        key = parts[2] if len(parts) > 2 else ""
        session = _SESSIONS.get(key)
        if session and session.get("user_id") != query.from_user.id:
            return await _safe_answer(query, "𝚃𝚑𝚒𝚜 𝚒𝚜 𝚗𝚘𝚝 𝚢𝚘𝚞𝚛 𝚛𝚎𝚚𝚞𝚎𝚜𝚝!", True)
        return await _safe_answer(query)
    # Logo Studio has its own callback namespace and per-user session store.
    # Delegate before the TMDB poster-session lookup below.
    if action == "ls":
        from plugins.logo_studio import handle_callback
        return await handle_callback(_, query)
    if action == "x":
        key = parts[2] if len(parts) > 2 else ""
        session = _SESSIONS.get(key)
        if session and session.get("user_id") != query.from_user.id:
            return await _safe_answer(query, "𝚃𝚑𝚒𝚜 𝚒𝚜 𝚗𝚘𝚝 𝚢𝚘𝚞𝚛 𝚛𝚎𝚚𝚞𝚎𝚜𝚝!", True)
        _SESSIONS.pop(key, None)
        try:
            await query.message.delete()
        except Exception:
            await _safe_answer(query, "Menu closed.")
        return

    key = parts[2] if len(parts) > 2 else ""
    session = _SESSIONS.get(key)
    if not session:
        return await _safe_answer(query, "This menu expired. Please search again.", True)
    # Every inline action is scoped to the user who created THIS exact request.
    if session.get("user_id") != query.from_user.id:
        return await _safe_answer(query, "𝚃𝚑𝚒𝚜 𝚒𝚜 𝚗𝚘𝚝 𝚢𝚘𝚞𝚛 𝚛𝚎𝚚𝚞𝚎𝚜𝚝!", True)
    if session.get("chat_id") and query.message.chat.id != session.get("chat_id"):
        return await _safe_answer(query, "This menu belongs to another chat.", True)

    if action == "src":
        if len(parts) < 4 or parts[3] not in ("ott", "tmdb"):
            return await _safe_answer(query, "Invalid source.", True)
        await _safe_answer(query, "Searching...")
        return await _run_source_search(session["query"], key, session, parts[3], callback=query)

    if action == "home":
        await _safe_answer(query)
        return await _safe_edit_text(
            query,
            "↩️ <b>POSTER SEARCH</b>\n\nSearch selection cancelled. Send <code>/p Movie Name</code> to start again.",
            InlineKeyboardMarkup([[InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER)]]),
        )

    if action == "backsrc":
        if session.get("entry_mode") == "direct_ott":
            await _safe_edit_text(query, "Use <code>/ott Movie Name</code> to search OTT artwork.", InlineKeyboardMarkup([[InlineKeyboardButton("✖ Close", callback_data=f"ij:x:{key}", style=ButtonStyle.DANGER)]]))
        else:
            await _safe_edit_text(query, f"💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • POSTER SEARCH</b>\n\n🔎 <b>{escape(session.get('query',''))}</b>\n\nChoose a source:", _source_choice_keyboard(key))
        return await _safe_answer(query)

    if action == "s":
        await _safe_answer(query)
        return await _select_result(query, key, session, parts[3], "tmdb")

    if action == "os":
        await _safe_answer(query)
        return await _select_result(query, key, session, parts[3], "ott")

    if action == "c":
        if len(parts) < 5:
            return await _safe_answer(query, "Invalid category.", True)
        category = parts[3]
        if category not in ("posters", "backdrops", "logos", "clearart", "banner", "thumbnail"):
            return await _safe_answer(query, "Unknown category.", True)
        try:
            page = int(parts[4])
        except ValueError:
            page = 0
        await _safe_answer(query)
        return await _show_category(query, key, session, category, page)

    if action == "d":
        await _safe_answer(query)
        item = session.get("selected")
        if item:
            return await _show_selected_menu(query, key, session, item)
        return

    if action == "l":
        await _safe_answer(query)
        return await _safe_edit_text(query, "🌐 <b>SELECT ARTWORK LANGUAGE</b>\n\nChoose a language to filter artwork.", _language_keyboard(key, session.get("language", "all")))

    if action == "v":
        language = parts[3] if len(parts) > 3 else "all"
        allowed = {"all", "en", "hi", "bn", "ta", "te", "ml", "kn", "mr", "ur"}
        if language not in allowed:
            return await _safe_answer(query, "Unknown language filter.", True)
        session["language"] = language
        await _safe_answer(query)
        item = session.get("selected")
        if item:
            return await _show_selected_menu(query, key, session, item)
        return

    if action in ("sp", "sd"):
        category, page = session.get("category"), session.get("page", 0)
        if not category:
            return await _safe_answer(query, "Choose an artwork first.", True)
        images = (session.get("artwork") or {}).get(category) or []
        if not images or page >= len(images):
            return await _safe_answer(query, "Image is no longer available.", True)
        try:
            if action == "sp":
                await query.message.reply_photo(images[page], quote=True)
            else:
                await query.message.reply_document(images[page], quote=True)
            return await _safe_answer(query, "Sent successfully.")
        except Exception as error:
            LOGGER.warning("Send artwork failed: %s", error)
            return await _safe_answer(query, "Could not send this image. Try Direct Image.", True)

    if action == "r":
        await _safe_answer(query)
        return await _show_results(query, key, session)

    if action == "ott":
        await _safe_answer(query, "Opening OTT results...")
        session["query"] = session.get("search_query") or session.get("query") or ""
        return await _run_source_search(session["query"], key, session, "ott", callback=query)

    if action == "lc":
        from plugins.logo_studio import open_studio
        return await open_studio(client=_, query=query, poster_session=session, key=key)

    if action == "b":
        await _safe_answer(query)
        if session.get("selected"):
            return await _show_selected_menu(query, key, session, session["selected"])
        return await _show_results(query, key, session)

    return await _safe_answer(query)


def _poster_chat_allowed(message):
    """Respect POSTER_REQUEST_GROUP_ID when it is configured in info.py."""
    allowed_id = _info_value("POSTER_REQUEST_GROUP_ID", None)
    if allowed_id in (None, "", 0, "0"):
        return True
    try:
        return int(message.chat.id) == int(allowed_id)
    except (TypeError, ValueError):
        return False


async def _optional_live(message):
    url, delay = _live_settings()
    if not url:
        return
    try:
        live = await message.reply_photo(url)
        await asyncio.sleep(delay)
        await live.delete()
    except Exception:
        LOGGER.warning("Optional live poster image failed; continuing without it.")


@Client.on_callback_query(filters.regex(r"^ij:"))
async def _poster_engine_callback(client, query):
    try:
        await tmdb_callback(client, query)
    except Exception as error:
        LOGGER.exception("Poster/OTT callback failed")
        await _safe_answer(query, f"Something went wrong: {str(error)[:120]}", True)


@Client.on_message(filters.command(["p", "poster"]) & filters.group)
@new_task
async def tmdb(_, message):
    if not message.from_user or not _poster_chat_allowed(message):
        return
    if len(message.command) < 2:
        return await send_message(message, "🎬 <b>CHITROBARI POSTER SEARCH</b>\n\n<b>Usage:</b> <code>/p Movie Name</code>\n<b>Alias:</b> <code>/poster Movie Name</code>\n\n<b>Example:</b> <code>/p Housefull</code>\n\nChoose OTT Poster or TMDB Poster after entering a title.")
    raw_query = " ".join(message.command[1:]).strip()
    query, _ = _clean_query(raw_query)
    if len(query) < 2:
        return await send_message(message, "⚠️ <b>Please enter a valid movie or series name.</b>")
    await _optional_live(message)
    requester = message.from_user
    requester_name = " ".join(filter(None, [requester.first_name, requester.last_name]))
    key = _new_session(requester.id, message.chat.id, [], search_query=raw_query, requester_name=requester_name, requester_username=requester.username or "")
    session = _SESSIONS[key]
    session.update({"query": raw_query, "entry_mode": "choice", "source": "choice"})
    text = (
        "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • POSTER SEARCH</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔎 <b>YOUR SEARCH</b>\n{escape(raw_query)}\n\n"
        "<b>SELECT YOUR POSTER SOURCE</b>\n\n"
        "📺 OTT Poster — streaming artwork\n"
        "🎬 TMDB Poster — TMDB + Fanart.tv artwork\n\n"
        f"👨‍💻 <a href=\"{OWNER_URL}\">INDRAJIT • @{OWNER_USERNAME}</a>"
    )
    return await send_message(message, text, reply_markup=_source_choice_keyboard(key))


@Client.on_message(filters.command(["ott"]) & filters.group)
@new_task
async def ott_command(_, message):
    if not message.from_user or not _poster_chat_allowed(message):
        return
    if len(message.command) < 2:
        return await send_message(message, "📺 <b>OTT POSTER SEARCH</b>\n\nUsage: <code>/ott Movie Name</code>\nExample: <code>/ott Housefull</code>\n\nThis command searches OTT directly without the source-choice screen.")
    raw_query = " ".join(message.command[1:]).strip()
    query, _ = _clean_query(raw_query)
    if len(query) < 2:
        return await send_message(message, "⚠️ <b>Please enter a valid movie or series name.</b>")
    await _optional_live(message)
    requester = message.from_user
    requester_name = " ".join(filter(None, [requester.first_name, requester.last_name]))
    key = _new_session(requester.id, message.chat.id, [], search_query=raw_query, requester_name=requester_name, requester_username=requester.username or "")
    session = _SESSIONS[key]
    session.update({"query": raw_query, "entry_mode": "direct_ott", "source": "ott"})
    waiting = await send_message(message, f"💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • OTT SEARCH</b>\n\n🔎 <code>{escape(raw_query)}</code>\n🏃‍♂️ Searching...")
    try:
        results = await _search_ott(raw_query)
        session["results"] = results
        if not results:
            text = "❌ <b>No OTT title result found.</b>\n\nTry another spelling or release year."
            if waiting:
                return await waiting.edit_text(_stylize_html(text))
            return await send_message(message, text)
        text = (
            "💜 <b>𝐂𝐇𝐈𝐓𝐑𝐎𝐁𝐀𝐑𝐈 • OTT RESULTS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🔎 <b>Search:</b> {escape(raw_query)}\n"
            f"📚 <b>Found:</b> {len(results)} titles\n\n"
            "<i>Choose a title to view OTT artwork and India availability.</i>\n"
            '<i>Data by <a href="https://www.movieofthenight.com/about/api">Movie of the Night</a></i>'
        )
        if waiting:
            return await waiting.edit_text(_stylize_html(text), reply_markup=_ott_results_keyboard(key, results))
        return await send_message(message, text, reply_markup=_ott_results_keyboard(key, results))
    except Exception as error:
        LOGGER.exception("Direct OTT command failed")
        text = f"❌ <b>OTT search failed</b>\n\n<code>{escape(str(error)[:250])}</code>"
        if waiting:
            return await waiting.edit_text(_stylize_html(text))
        return await send_message(message, text)
