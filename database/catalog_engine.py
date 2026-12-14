
"""
CHITROBARI CATALOG ENGINE
Version: 4.0

Source collection: IND_BOTZ
Catalogue collection: CHITROBARI_CATALOG
File mapping collection: CHITROBARI_CATALOG_FILES

TMDB verified grouping.
Original indexed Telegram documents are never modified.
"""

import asyncio
import hashlib
import logging
import os
import re
import time

import aiohttp
from pymongo import UpdateOne

from database.ia_filterdb import db, db2
from info import COLLECTION_NAME, TMDB_API_KEY, MULTIPLE_DB

logger = logging.getLogger(__name__)

# ============================================================
# DATABASE COLLECTIONS
# ============================================================

# Old media: Primary MongoDB
# New media: Secondary MongoDB

SOURCE_COLLECTIONS = [
    db[str(COLLECTION_NAME)]
]

if MULTIPLE_DB:
    SOURCE_COLLECTIONS.append(
        db2[str(COLLECTION_NAME)]
    )

# Website catalogue always stays in Secondary DB
CATALOG_COLLECTION = db2["CHITROBARI_CATALOG"]

FILES_COLLECTION = db2["CHITROBARI_CATALOG_FILES"]

CATALOG_VERSION = 4
BATCH_SIZE = 300
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
BUILD_INTERVAL = 1800

# ============================================================
# READ MEDIA FROM BOTH DATABASES
# ============================================================

async def iter_source_documents():

    projection = {
        "_id": 1,
        "file_id": 1,
        "file_name": 1,
        "file_size": 1,
        "file_type": 1,
        "mime_type": 1,
        "cover": 1,
    }

    for source_collection in SOURCE_COLLECTIONS:

        cursor = source_collection.find(
            {},
            projection
        ).batch_size(BATCH_SIZE)

        async for document in cursor:
            yield document
            
BUILD_LOCK = asyncio.Lock()
_BUILDING = False
_BUILD_ERROR = None
_LAST_BUILD = 0

TMDB_URL = "https://api.themoviedb.org/3"
TMDB_TIMEOUT = 18
TMDB_CACHE_TTL = 86400

_tmdb_cache = {}
_tmdb_semaphore = asyncio.Semaphore(5)


# ============================================================
# REGEX
# ============================================================

VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".avi", ".mov", ".m4v",
    ".webm", ".ts", ".mpeg", ".mpg", ".wmv", ".flv"
)

QUALITY_PATTERN = re.compile(
    r"\b(4320p|2160p|1440p|1080p|720p|576p|480p|360p|4k|8k)\b",
    re.I
)

SOURCE_PATTERN = re.compile(
    r"\b(WEB[\s._-]*DL|WEB[\s._-]*RIP|BLU[\s._-]*RAY|"
    r"BD[\s._-]*RIP|HD[\s._-]*RIP|HDTV|DVDRIP|CAMRIP|"
    r"REMUX|HDRIP|HDCAM|HDTS|HALL[\s._-]*PRINT|"
    r"CAM|TELESYNC|TS)\b",
    re.I
)

CODEC_PATTERN = re.compile(
    r"\b(X265|X264|H\.?265|H\.?264|HEVC|AVC|AV1)\b",
    re.I
)

LANGUAGE_PATTERN = re.compile(
    r"\b(HINDI|BENGALI|BANGLA|ENGLISH|TAMIL|TELUGU|"
    r"MALAYALAM|KANNADA|MARATHI|GUJARATI|PUNJABI|"
    r"JAPANESE|KOREAN|CHINESE|MULTI[\s._-]*AUDIO|"
    r"DUAL[\s._-]*AUDIO)\b",
    re.I
)

EPISODE_PATTERNS = [
    re.compile(r"\bS\s*(\d{1,2})\s*E\s*(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,2})\s*x\s*(\d{1,3})\b", re.I),
    re.compile(r"\bSeason\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", re.I),
]

PACK_PATTERNS = [
    re.compile(r"\bS\s*(\d{1,2})(?:\s*(?:COMPLETE|FULL|PACK))?\b", re.I),
    re.compile(r"\bSeason\s*(\d{1,2})(?:\s*(?:Complete|Full|Pack))?\b", re.I),
    re.compile(r"\b(?:Complete|Full)\s*Season\s*(\d{1,2})\b", re.I),
]


# ============================================================
# BASIC HELPERS
# ============================================================

def normalize_title(value):
    value = str(value or "").lower()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def remove_serial_prefix(value):
    """
    Supported:
      0001 Housefull 5
      0001_Housefull_5
      0001-Housefull-5
      0001.Housefull.5

    Does not remove actual title number 1917.
    """

    value = str(value or "").strip()

    value = re.sub(
        r"^\s*\d{3,6}[\s._-]+(?=[A-Za-z])",
        "",
        value
    )

    return value.strip()


def clean_filename(value):
    value = str(value or "").strip()

    if not value:
        return ""

    value = re.sub(r"[\u200b-\u200f\ufeff]", "", value)
    value = re.sub(r"https?://\S+|www\.\S+", " ", value, flags=re.I)
    value = re.sub(r"\b(?:t\.me|telegram\.me)/\S+", " ", value, flags=re.I)
    value = re.sub(r"(?<![A-Za-z0-9])@[A-Za-z0-9_]{2,}", " ", value)

    value = re.sub(r"\[[^\]]{1,150}\]", " ", value)
    value = re.sub(r"\{[^}]{1,150}\}", " ", value)

    value = re.sub(
        r"\.(mkv|mp4|avi|mov|m4v|webm|ts|mpeg|mpg|wmv|flv)$",
        "",
        value,
        flags=re.I
    )

    value = remove_serial_prefix(value)

    value = value.replace("_", " ").replace(".", " ")
    value = re.sub(r"\s+", " ", value)

    return value.strip(" -_.()[]{}")


def is_video_file(filename, file_type=None, mime_type=None):
    filename = str(filename or "").lower()
    file_type = str(file_type or "").lower()
    mime_type = str(mime_type or "").lower()

    if file_type == "video" or mime_type.startswith("video/"):
        return True

    if mime_type in (
        "application/x-matroska",
        "application/matroska",
        "application/x-msvideo",
        "video/mp2t",
    ):
        return True

    if filename.endswith(VIDEO_EXTENSIONS):
        return True

    return bool(re.search(
        r"\b(mkv|mp4|avi|mov|m4v|webm|ts|mpeg|mpg|wmv|flv)\b",
        filename,
        re.I
    ))


def extract_year(value):
    matches = re.findall(
        r"(?<!\d)(19\d{2}|20\d{2})(?!\d)",
        str(value or "")
    )

    if not matches:
        return None

    year = int(matches[0])

    if 1900 <= year <= time.localtime().tm_year + 2:
        return year

    return None


def extract_episode(value):
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(str(value or ""))

        if match:
            return int(match.group(1)), int(match.group(2)), match.start()

    return None, None, -1


def extract_season_pack(value):
    """
    Returns season number for a season pack.
    An explicit episode pattern takes priority.
    """

    text = str(value or "")

    season, episode, index = extract_episode(text)

    if index >= 0:
        return None

    for pattern in PACK_PATTERNS:
        match = pattern.search(text)

        if match:
            return int(match.group(1))

    return None


def extract_metadata(text):
    quality_match = QUALITY_PATTERN.search(text)
    source_match = SOURCE_PATTERN.search(text)
    codec_match = CODEC_PATTERN.search(text)
    language_match = LANGUAGE_PATTERN.search(text)

    quality = quality_match.group(1).upper() if quality_match else None

    if quality == "4K":
        quality = "2160P"
    elif quality == "8K":
        quality = "4320P"

    source = source_match.group(1).upper() if source_match else None

    if source:
        source = re.sub(r"[\s._-]+", "-", source).strip("-")

    return {
        "quality": quality,
        "source": source,
        "codec": codec_match.group(1).upper() if codec_match else None,
        "language": language_match.group(1).upper() if language_match else None,
    }


def make_tmdb_query(title):
    return re.sub(r"\s+", " ", str(title or "")).strip()


# ============================================================
# MEDIA PARSER
# ============================================================

def parse_media(filename, file_type=None, mime_type=None):
    original = str(filename or "").strip()

    if not original:
        return None

    if not is_video_file(original, file_type, mime_type):
        return None

    cleaned = clean_filename(original)

    if not cleaned:
        return None

    year = extract_year(cleaned)

    season, episode, episode_index = extract_episode(cleaned)

    pack_season = None

    if episode_index >= 0:
        media_type = "series"
        title_part = cleaned[:episode_index]

    else:
        pack_season = extract_season_pack(cleaned)

        if pack_season is not None:
            media_type = "series"
            season = pack_season
            episode = None

            pack_match = None

            for pattern in PACK_PATTERNS:
                pack_match = pattern.search(cleaned)
                if pack_match:
                    break

            title_part = cleaned[:pack_match.start()] if pack_match else cleaned

        else:
            media_type = "movie"

            positions = []

            for pattern in (
                QUALITY_PATTERN,
                SOURCE_PATTERN,
                CODEC_PATTERN,
                LANGUAGE_PATTERN,
            ):
                match = pattern.search(cleaned)
                if match:
                    positions.append(match.start())

            if year:
                match = re.search(rf"(?<!\d){year}(?!\d)", cleaned)
                if match:
                    positions.append(match.start())

            title_part = cleaned[:min(positions)] if positions else cleaned

    # Remove release year only from the title portion.
    title_part = re.sub(
        r"(?<!\d)(19\d{2}|20\d{2})(?!\d)",
        " ",
        title_part
    )

    title = re.sub(r"[\s._\-()[\]]+", " ", title_part)
    title = re.sub(r"\s+", " ", title).strip()

    if not title:
        return None

    metadata = extract_metadata(cleaned)

    return {
        "title": title,
        "normalized_title": normalize_title(title),
        "tmdb_query": make_tmdb_query(title),
        "type": media_type,
        "year": year,
        "season": season,
        "episode": episode,
        "is_combined_pack": (
            media_type == "series"
            and season is not None
            and episode is None
        ),
        **metadata,
    }


# ============================================================
# TMDB MATCHING
# ============================================================

def _cache_get(key):
    item = _tmdb_cache.get(key)

    if not item:
        return None

    value, saved_at = item

    if time.time() - saved_at > TMDB_CACHE_TTL:
        _tmdb_cache.pop(key, None)
        return None

    return value


def _cache_set(key, value):
    _tmdb_cache[key] = (value, time.time())


def _similarity(a, b):
    """
    Conservative title comparison without extra dependencies.
    """

    a = normalize_title(a)
    b = normalize_title(b)

    if not a or not b:
        return 0

    if a == b:
        return 100

    at = set(a.split())
    bt = set(b.split())

    if not at or not bt:
        return 0

    overlap = len(at & bt) / max(len(at), len(bt))

    if a in b or b in a:
        overlap = max(overlap, 0.90)

    return round(overlap * 100, 2)


async def tmdb_search(parsed, session):
    api_key = str(TMDB_API_KEY or "").strip()

    if not api_key:
        raise RuntimeError(
            "TMDB_API_KEY is missing. Catalogue build stopped safely."
        )

    media_type = parsed["type"]
    query = parsed["tmdb_query"]
    year = parsed.get("year")

    cache_key = (
        media_type,
        normalize_title(query),
        year
    )

    cached = _cache_get(cache_key)

    if cached is not None:
        return cached

    endpoint = "search/movie" if media_type == "movie" else "search/tv"

    params = {
        "api_key": api_key,
        "query": query,
        "include_adult": "false",
        "page": 1,
    }

    if year and media_type == "movie":
        params["year"] = year

    if year and media_type == "series":
        params["first_air_date_year"] = year

    async with _tmdb_semaphore:
        async with session.get(
            f"{TMDB_URL}/{endpoint}",
            params=params,
        ) as response:

            if response.status != 200:
                raise RuntimeError(
                    f"TMDB HTTP error: {response.status}"
                )

            payload = await response.json()

    results = payload.get("results", [])

    if not results:
        _cache_set(cache_key, False)
        return None

    best = None
    best_score = 0

    for item in results:
        official_title = (
            item.get("title")
            if media_type == "movie"
            else item.get("name")
        )

        if not official_title:
            continue

        score = _similarity(query, official_title)

        result_date = (
            item.get("release_date")
            if media_type == "movie"
            else item.get("first_air_date")
        )

        result_year = None

        if result_date and len(result_date) >= 4:
            try:
                result_year = int(result_date[:4])
            except ValueError:
                pass

        if year and result_year:
            if abs(year - result_year) > 1:
                score -= 25
            elif year == result_year:
                score += 5

        if score > best_score:
            best_score = score
            best = item

    # Do not blindly accept an unrelated TMDB result.
    if not best or best_score < 80:
        _cache_set(cache_key, False)
        logger.warning(
            "[TMDB] No reliable match: %s | score=%s",
            query,
            best_score
        )
        return None

    official_title = (
        best.get("title")
        if media_type == "movie"
        else best.get("name")
    )

    result_date = (
        best.get("release_date")
        if media_type == "movie"
        else best.get("first_air_date")
    )

    result_year = None

    if result_date and len(result_date) >= 4:
        try:
            result_year = int(result_date[:4])
        except ValueError:
            pass

    matched = {
        "tmdb_id": int(best["id"]),
        "title": official_title,
        "year": result_year,
        "overview": best.get("overview", ""),
        "poster_path": best.get("poster_path"),
        "backdrop_path": best.get("backdrop_path"),
        "vote_average": best.get("vote_average"),
    }

    _cache_set(cache_key, matched)

    logger.info(
        "[TMDB MATCH] %s | %s | ID=%s | score=%s",
        official_title,
        result_year,
        matched["tmdb_id"],
        best_score
    )

    return matched


# ============================================================
# GROUP ID
# ============================================================

def make_group_id(parsed):
    tmdb_id = parsed.get("tmdb_id")

    if not tmdb_id:
        raise ValueError("TMDB ID is required for grouping.")

    key = f'{parsed["type"]}|{tmdb_id}'

    if parsed["type"] == "movie":
        key += f'|{parsed.get("year") or "unknown"}'

    return hashlib.sha1(key.encode("utf-8")).hexdigest()


# ============================================================
# DISPLAY LABEL
# ============================================================

def format_print(sources, qualities):
    if not sources:
        return None

    names = {
        "WEB-DL": "WEB-DL",
        "WEB-RIP": "WEB-RIP",
        "HD-RIP": "HD Rip",
        "HDRIP": "HD Rip",
        "BLU-RAY": "Blu-ray",
        "BD-RIP": "BD-Rip",
        "HALL-PRINT": "Hall Print",
        "HDCAM": "HDCAM",
        "HDTS": "HDTS",
        "CAM": "CAM",
        "REMUX": "REMUX",
    }

    source = sorted(sources)[0].upper()
    display = names.get(source, source.title())

    if any(
        int(re.sub(r"\D", "", q) or 0) >= 720
        for q in qualities
    ):
        display += " {HD}"

    return display


# ============================================================
# CATALOGUE BUILDER
# ============================================================

async def rebuild_catalogue(force=False):
    global _BUILDING, _BUILD_ERROR, _LAST_BUILD

    if BUILD_LOCK.locked():
        return {
            "success": False,
            "building": True,
            "message": "Catalogue build already running."
        }

    async with BUILD_LOCK:
        if (
            not force
            and _LAST_BUILD
            and time.time() - _LAST_BUILD < BUILD_INTERVAL
        ):
            return {
                "success": True,
                "skipped": True,
                "message": "Catalogue is fresh."
            }

        _BUILDING = True
        _BUILD_ERROR = None

        started = time.time()

        scanned = 0
        detected = 0
        unmatched = 0
        skipped = 0

        groups = {}
        file_operations = []

        logger.info("========== CHITROBARI CATALOGUE BUILD STARTED ==========")

        try:
            timeout = aiohttp.ClientTimeout(total=TMDB_TIMEOUT)

            async with aiohttp.ClientSession(timeout=timeout) as session:

                # Read old and new media from both databases
                async for document in iter_source_documents():
                    scanned += 1

                    filename = document.get("file_name", "")

                    parsed = parse_media(
                        filename,
                        document.get("file_type"),
                        document.get("mime_type"),
                    )

                    if not parsed:
                        skipped += 1
                        continue

                    detected += 1

                    logger.info(
                        "[SCAN] %s | parsed=%s | type=%s",
                        filename,
                        parsed["title"],
                        parsed["type"]
                    )

                    try:
                        tmdb = await tmdb_search(parsed, session)

                    except Exception:
                        logger.exception(
                            "[TMDB ERROR] %s",
                            parsed["tmdb_query"]
                        )
                        raise

                    if not tmdb:
                        unmatched += 1
                        logger.warning(
                            "[SKIP] No reliable TMDB match: %s",
                            filename
                        )
                        continue

                    parsed.update(tmdb)

                    group_id = make_group_id(parsed)

                    group = groups.setdefault(
                        group_id,
                        {
                            "_id": group_id,
                            "tmdb_id": tmdb["tmdb_id"],
                            "title": tmdb["title"],
                            "type": parsed["type"],
                            "year": tmdb.get("year"),
                            "qualities": set(),
                            "sources": set(),
                            "languages": set(),
                            "codecs": set(),
                            "seasons": set(),
                            "episodes": set(),
                            "season_packs": [],
                            "file_count": 0,
                            "total_size": 0,
                            "files": [],
                            "poster_path": tmdb.get("poster_path"),
                            "backdrop_path": tmdb.get("backdrop_path"),
                            "overview": tmdb.get("overview", ""),
                        }
                    )

                    group["file_count"] += 1
                    group["total_size"] += int(document.get("file_size", 0) or 0)

                    for key in ("quality", "source", "language", "codec"):
                        if parsed.get(key):
                            target = {
                                "quality": "qualities",
                                "source": "sources",
                                "language": "languages",
                                "codec": "codecs",
                            }[key]
                            group[target].add(parsed[key])

                    if parsed.get("season") is not None:
                        group["seasons"].add(parsed["season"])

                    if parsed["episode"] is not None:
                        group["episodes"].add(
                            (parsed["season"], parsed["episode"])
                        )

                    file_id = str(
                        document.get("file_id")
                        or document.get("_id")
                        or ""
                    )

                    file_record = {
                        "file_id": file_id,
                        "file_name": filename,
                        "file_size": int(document.get("file_size", 0) or 0),
                        "quality": parsed.get("quality"),
                        "source": parsed.get("source"),
                        "language": parsed.get("language"),
                        "codec": parsed.get("codec"),
                        "season": parsed.get("season"),
                        "episode": parsed.get("episode"),
                        "is_combined_pack": parsed["is_combined_pack"],
                    }

                    group["files"].append(file_record)

                    if parsed["is_combined_pack"]:
                        group["season_packs"].append(file_record)

                    file_operations.append(
                        UpdateOne(
                            {
                                "_id": hashlib.sha1(
                                    f'{group_id}|{file_id}'.encode()
                                ).hexdigest()
                            },
                            {
                                "$set": {
                                    "group_id": group_id,
                                    "tmdb_id": tmdb["tmdb_id"],
                                    "type": parsed["type"],
                                    **file_record,
                                    "generation": None,
                                }
                            },
                            upsert=True
                        )
                    )

                    if len(file_operations) >= BATCH_SIZE:
                        await FILES_COLLECTION.bulk_write(
                            file_operations,
                            ordered=False
                        )
                        file_operations.clear()

                    logger.info(
                        "[GROUP] %s | TMDB=%s | file=%s",
                        tmdb["title"],
                        tmdb["tmdb_id"],
                        filename
                    )

            # Do not replace a working catalogue if all matches failed.
            if detected > 0 and not groups:
                raise RuntimeError(
                    "No reliable TMDB matches found. "
                    "Existing catalogue was preserved."
                )

            if scanned == 0:
                raise RuntimeError(
                    "Source collection is empty. Existing catalogue preserved."
                )

            generation = hashlib.sha1(
                str(time.time()).encode()
            ).hexdigest()

            # Finish file mappings with this generation.
            if file_operations:
                for operation in file_operations:
                    operation._doc["$set"]["generation"] = generation

                await FILES_COLLECTION.bulk_write(
                    file_operations,
                    ordered=False
                )

            # Update all mapping documents created in this build.
            await FILES_COLLECTION.update_many(
                {"generation": None},
                {"$set": {"generation": generation}}
            )

            operations = []

            for group in groups.values():
                qualities = sorted(
                    group["qualities"],
                    key=lambda value: int(re.sub(r"\D", "", value) or 0),
                    reverse=True
                )

                seasons = sorted(group["seasons"])
                episodes = sorted(group["episodes"])

                document = {
                    "_id": group["_id"],
                    "tmdb_id": group["tmdb_id"],
                    "title": group["title"],
                    "type": group["type"],
                    "year": group["year"],
                    "overview": group["overview"],
                    "poster_path": group["poster_path"],
                    "backdrop_path": group["backdrop_path"],
                    "qualities": qualities,
                    "quality": " / ".join(qualities) or None,
                    "sources": sorted(group["sources"]),
                    "print": format_print(group["sources"], qualities),
                    "languages": sorted(group["languages"]),
                    "codecs": sorted(group["codecs"]),
                    "seasons": seasons,
                    "total_seasons": len(seasons),
                    "episodes": [
                        {
                            "season": season,
                            "episode": episode
                        }
                        for season, episode in episodes
                    ],
                    "total_episodes": len(episodes),
                    "season_pack_count": len(group["season_packs"]),
                    "file_count": group["file_count"],
                    "total_size": group["total_size"],
                    "sample_file_id": (
                        group["files"][0]["file_id"]
                        if group["files"] else None
                    ),
                    "search_text": normalize_title(
                        group["title"] + " " + str(group["year"] or "")
                    ),
                    "generation": generation,
                    "catalog_version": CATALOG_VERSION,
                    "updated_at": time.time(),
                }

                operations.append(
                    UpdateOne(
                        {"_id": group["_id"]},
                        {"$set": document},
                        upsert=True
                    )
                )

                logger.info(
                    "[SAVE] %s | TMDB=%s | files=%s | seasons=%s | episodes=%s | packs=%s",
                    group["title"],
                    group["tmdb_id"],
                    group["file_count"],
                    len(seasons),
                    len(episodes),
                    len(group["season_packs"])
                )

                if len(operations) >= BATCH_SIZE:
                    await CATALOG_COLLECTION.bulk_write(
                        operations,
                        ordered=False
                    )
                    operations.clear()

            if operations:
                await CATALOG_COLLECTION.bulk_write(
                    operations,
                    ordered=False
                )

            await CATALOG_COLLECTION.delete_many(
                {"generation": {"$ne": generation}}
            )

            await FILES_COLLECTION.delete_many(
                {"generation": {"$ne": generation}}
            )

            await CATALOG_COLLECTION.create_index(
                [("type", 1), ("tmdb_id", 1)]
            )
            await CATALOG_COLLECTION.create_index(
                [("search_text", 1)]
            )
            await FILES_COLLECTION.create_index(
                [("group_id", 1), ("season", 1), ("episode", 1)]
            )

            _LAST_BUILD = time.time()

            elapsed = round(time.time() - started, 2)

            logger.info("========== CATALOGUE BUILD FINISHED ==========")
            logger.info(
                "[SUMMARY] scanned=%s detected=%s matched=%s unmatched=%s groups=%s skipped=%s time=%ss",
                scanned,
                detected,
                detected - unmatched,
                unmatched,
                len(groups),
                skipped,
                elapsed
            )

            return {
                "success": True,
                "scanned": scanned,
                "detected": detected,
                "matched": detected - unmatched,
                "unmatched": unmatched,
                "groups": len(groups),
                "skipped": skipped,
                "time_seconds": elapsed,
            }

        except Exception as error:
            _BUILD_ERROR = str(error)
            logger.exception("[CATALOGUE BUILD FAILED]")
            return {
                "success": False,
                "error": str(error),
            }

        finally:
            _BUILDING = False


# ============================================================
# CATALOGUE SEARCH
# ============================================================

async def get_catalogue(
    query="",
    media_type=None,
    page=1,
    limit=DEFAULT_LIMIT
):
    query = str(query or "").strip()[:150]
    page = max(1, int(page or 1))
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

    filters = {}

    if media_type in ("movie", "series"):
        filters["type"] = media_type

    if query:
        normalized = normalize_title(query)

        if normalized:
            filters["search_text"] = {
                "$regex": re.escape(normalized),
                "$options": "i",
            }

    total = await CATALOG_COLLECTION.count_documents(filters)

    total_pages = (total + limit - 1) // limit if total else 0

    cursor = (
        CATALOG_COLLECTION.find(filters)
        .sort("title", 1)
        .skip((page - 1) * limit)
        .limit(limit)
    )

    items = []

    async for doc in cursor:
        items.append({
            "id": str(doc.get("sample_file_id") or ""),
            "catalogId": str(doc["_id"]),
            "tmdbId": doc.get("tmdb_id"),
            "title": doc.get("title", ""),
            "type": doc.get("type", "movie"),
            "year": doc.get("year"),
            "overview": doc.get("overview", ""),
            "posterPath": doc.get("poster_path"),
            "backdropPath": doc.get("backdrop_path"),
            "quality": doc.get("quality"),
            "qualities": doc.get("qualities", []),
            "sources": doc.get("sources", []),
            "print": doc.get("print"),
            "languages": doc.get("languages", []),
            "seasons": doc.get("seasons", []),
            "totalSeasons": doc.get("total_seasons", 0),
            "totalEpisodes": doc.get("total_episodes", 0),
            "seasonPackCount": doc.get("season_pack_count", 0),
            "fileCount": doc.get("file_count", 0),
            "fileSize": doc.get("total_size", 0),
        })

    movie_count = await CATALOG_COLLECTION.count_documents({"type": "movie"})
    series_count = await CATALOG_COLLECTION.count_documents({"type": "series"})

    return {
        "items": items,
        "query": query,
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "totalPages": total_pages,
            "hasNextPage": page < total_pages,
            "hasPreviousPage": page > 1 and total > 0,
        },
        "summary": {
            "total": movie_count + series_count,
            "movies": movie_count,
            "series": series_count,
        },
    }


# ============================================================
# STATUS
# ============================================================

async def catalogue_status():
    count = await CATALOG_COLLECTION.count_documents({})

    return {
        "ready": count > 0,
        "building": _BUILDING,
        "error": _BUILD_ERROR,
        "last_build": _LAST_BUILD,
        "total_groups": count,
    }


# ============================================================
# STARTUP
# ============================================================

async def start_catalogue_engine():
    try:
        await CATALOG_COLLECTION.create_index(
            [("type", 1), ("tmdb_id", 1)]
        )

        await CATALOG_COLLECTION.create_index(
            [("search_text", 1)]
        )

        await FILES_COLLECTION.create_index(
            [("group_id", 1), ("season", 1), ("episode", 1)]
        )

        count = await CATALOG_COLLECTION.count_documents({})

        outdated = await CATALOG_COLLECTION.count_documents({
            "catalog_version": {"$ne": CATALOG_VERSION}
        })

        if count == 0 or outdated:
            logger.info(
                "[STARTUP] Catalogue rebuild required. count=%s outdated=%s",
                count,
                outdated
            )

            asyncio.create_task(
                rebuild_catalogue(force=True)
            )

        else:
            logger.info(
                "[STARTUP] Catalogue ready. groups=%s",
                count
            )

    except Exception:
        logger.exception(
            "[STARTUP] Catalogue engine initialization failed."
        )
