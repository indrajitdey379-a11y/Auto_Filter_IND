
"""
CHITROBARI CATALOG ENGINE
Version: 3.0

SOURCE COLLECTION: IND_BOTZ
CATALOGUE COLLECTION: CHITROBARI_CATALOG

Features:
- Movie and series grouping
- Video detection
- Filename cleaning
- Year extraction
- Print/source extraction
- Quality aggregation
- Series episode aggregation
- TMDB-ready titles
- Paginated catalogue search
- Original MongoDB documents remain unchanged
"""

import asyncio
import hashlib
import logging
import re
import time

from pymongo import UpdateOne

from database.ia_filterdb import db
from info import COLLECTION_NAME


logger = logging.getLogger(__name__)

SOURCE_COLLECTION = db[str(COLLECTION_NAME)]
CATALOG_COLLECTION = db["CHITROBARI_CATALOG"]

CATALOG_VERSION = 3

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
BATCH_SIZE = 500

BUILD_LOCK = asyncio.Lock()

_LAST_BUILD = 0
_BUILD_INTERVAL = 1800

_BUILDING = False
_BUILD_ERROR = None


# ============================================================
# VIDEO EXTENSIONS
# ============================================================

VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".avi", ".mov",
    ".m4v", ".webm", ".ts", ".mpeg",
    ".mpg", ".wmv", ".flv"
)


# ============================================================
# METADATA PATTERNS
# ============================================================

QUALITY_PATTERN = re.compile(
    r"\b(?:4320p|2160p|1440p|1080p|720p|576p|480p|360p|4k|8k)\b",
    re.I
)

SOURCE_PATTERN = re.compile(
    r"\b(?:"
    r"WEB[\s._-]*DL|"
    r"WEB[\s._-]*RIP|"
    r"BLU[\s._-]*RAY|"
    r"BD[\s._-]*RIP|"
    r"HD[\s._-]*RIP|"
    r"HDTV|"
    r"DVDRIP|"
    r"CAMRIP|"
    r"REMUX|"
    r"HDRIP"
    r")\b",
    re.I
)

CODEC_PATTERN = re.compile(
    r"\b(?:X265|X264|H\.?265|H\.?264|HEVC|AVC|AV1)\b",
    re.I
)

LANGUAGE_PATTERN = re.compile(
    r"\b(?:"
    r"HINDI|BENGALI|BANGLA|ENGLISH|"
    r"TAMIL|TELUGU|MALAYALAM|KANNADA|"
    r"MARATHI|GUJARATI|PUNJABI|"
    r"JAPANESE|KOREAN|CHINESE|"
    r"MULTI[\s._-]*AUDIO|DUAL[\s._-]*AUDIO"
    r")\b",
    re.I
)

EPISODE_PATTERNS = [
    re.compile(r"\bS\s*(\d{1,2})\s*E\s*(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,2})\s*x\s*(\d{1,3})\b", re.I),
    re.compile(r"\bSeason\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", re.I),
]


# ============================================================
# BASIC CLEANING
# ============================================================

def clean_filename(value):
    value = str(value or "")

    if not value:
        return ""

    value = re.sub(
        r"[\u200b-\u200f\ufeff]",
        "",
        value
    )

    value = re.sub(
        r"https?://\S+|www\.\S+",
        " ",
        value,
        flags=re.I
    )

    value = re.sub(
        r"\b(?:t\.me|telegram\.me)/\S+",
        " ",
        value,
        flags=re.I
    )

    value = re.sub(
        r"(?<![A-Za-z0-9])@[A-Za-z0-9_]{2,}",
        " ",
        value
    )

    value = re.sub(r"\[[^\]]{1,150}\]", " ", value)
    value = re.sub(r"\{[^}]{1,150}\}", " ", value)

    value = re.sub(
        r"\.(mkv|mp4|avi|mov|m4v|webm|ts|mpeg|mpg|wmv|flv)$",
        " ",
        value,
        flags=re.I
    )

    value = value.replace("_", " ")
    value = value.replace(".", " ")

    value = re.sub(r"\s+", " ", value)

    return value.strip(" -_.()[]{}")


# ============================================================
# VIDEO DETECTION
# ============================================================

def is_video_file(filename, file_type=None, mime_type=None):
    filename = str(filename or "").strip().lower()
    file_type = str(file_type or "").strip().lower()
    mime_type = str(mime_type or "").strip().lower()

    if file_type == "video":
        return True

    if mime_type.startswith("video/"):
        return True

    if mime_type in (
        "application/x-matroska",
        "application/matroska",
        "application/vnd.rn-realmedia",
        "application/x-msvideo",
        "video/mp2t",
    ):
        return True

    if filename.endswith(VIDEO_EXTENSIONS):
        return True

    # save_file() replaces dots with spaces.
    # Example: Movie.mkv becomes Movie mkv.
    extension_pattern = (
        r"(?<![a-z0-9])"
        r"(?:mkv|mp4|avi|mov|m4v|webm|ts|mpeg|mpg|wmv|flv)"
        r"(?![a-z0-9])"
    )

    return bool(re.search(extension_pattern, filename, re.I))


# ============================================================
# YEAR EXTRACTION
# ============================================================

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


# ============================================================
# EPISODE EXTRACTION
# ============================================================

def extract_episode(value):
    value = str(value or "")

    for pattern in EPISODE_PATTERNS:
        match = pattern.search(value)

        if match:
            return (
                int(match.group(1)),
                int(match.group(2)),
                match.start()
            )

    return None, None, -1


# ============================================================
# TITLE NORMALIZATION
# ============================================================

def normalize_title(value):
    value = str(value or "").lower()

    value = re.sub(
        r"[^a-z0-9]+",
        " ",
        value
    )

    return re.sub(r"\s+", " ", value).strip()


# ============================================================
# TMDB QUERY
# ============================================================

def make_tmdb_query(title, year=None):
    title = clean_filename(title)

    title = re.sub(
        r"\b(?:"
        r"1080p|720p|480p|2160p|1440p|576p|360p|4320p|4k|8k|"
        r"web.?dl|web.?rip|blu.?ray|x265|x264|hevc|avc|av1|"
        r"hdr|10bit|aac|ddp|dts|"
        r"hindi|bengali|bangla|english|tamil|telugu|"
        r"malayalam|kannada|multi.?audio|dual.?audio"
        r")\b",
        " ",
        title,
        flags=re.I
    )

    title = re.sub(
        r"\bS\s*\d{1,2}\s*E\s*\d{1,3}\b",
        " ",
        title,
        flags=re.I
    )

    title = re.sub(r"\s+", " ", title).strip()

    if year:
        return f"{title} ({year})"

    return title


# ============================================================
# PRINT DISPLAY FORMAT
# ============================================================

def format_print(sources, qualities):
    """
    Convert source metadata into a readable print label.

    Examples:
        HD-RIP + HD quality -> HD Rip {HD}
        WEB-DL + HD quality -> WEB-DL {HD}
        WEB-RIP + SD quality -> WEB-RIP
    """

    if not sources:
        return None

    source = sorted(sources)[0].upper()

    display_names = {
        "HD-RIP": "HD Rip",
        "HDRIP": "HD Rip",
        "WEB-DL": "WEB-DL",
        "WEB-RIP": "WEB-RIP",
        "BLU-RAY": "Blu-ray",
        "BD-RIP": "BD-Rip",
        "HDTV": "HDTV",
        "DVDRIP": "DVDRip",
        "CAMRIP": "CAMRip",
        "REMUX": "REMUX",
    }

    normalized_source = re.sub(
        r"[\s._]+",
        "-",
        source
    )

    display = display_names.get(
        normalized_source,
        source.title()
    )

    is_hd = any(
        int(re.sub(r"\D", "", quality) or 0) >= 720
        for quality in qualities
    )

    if normalized_source in ("HD-RIP", "HDRIP"):
        is_hd = True

    if is_hd:
        display += " {HD}"

    return display


# ============================================================
# FILE PARSER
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

    cleaned = re.sub(
        r"\s+(mkv|mp4|avi|mov|m4v|webm|ts|mpeg|mpg|wmv|flv)$",
        "",
        cleaned,
        flags=re.I
    ).strip()

    if not cleaned:
        return None

    year = extract_year(cleaned)

    season, episode, episode_index = extract_episode(cleaned)

    is_series = episode_index >= 0

    if is_series:
        title_part = cleaned[:episode_index]
        media_type = "series"

    else:
        media_type = "movie"
        metadata_positions = []

        for pattern in (
            QUALITY_PATTERN,
            SOURCE_PATTERN,
            CODEC_PATTERN,
            LANGUAGE_PATTERN
        ):
            match = pattern.search(cleaned)

            if match:
                metadata_positions.append(match.start())

        if year:
            year_match = re.search(
                rf"(?<!\d){year}(?!\d)",
                cleaned
            )

            if year_match:
                metadata_positions.append(year_match.start())

        metadata_start = (
            min(metadata_positions)
            if metadata_positions
            else len(cleaned)
        )

        title_part = cleaned[:metadata_start]

    title_part = re.sub(
        r"(?<!\d)(19\d{2}|20\d{2})(?!\d)",
        " ",
        title_part
    )

    title = re.sub(
        r"[\s._\-()[\]]+",
        " ",
        title_part
    ).strip()

    title = re.sub(r"\s+", " ", title).strip()

    if not title:
        return None

    quality_match = QUALITY_PATTERN.search(cleaned)
    source_match = SOURCE_PATTERN.search(cleaned)
    codec_match = CODEC_PATTERN.search(cleaned)
    language_match = LANGUAGE_PATTERN.search(cleaned)

    quality = (
        quality_match.group(0).upper()
        if quality_match else None
    )

    if quality == "4K":
        quality = "2160P"

    if quality == "8K":
        quality = "4320P"

    source = (
        source_match.group(0).upper()
        if source_match else None
    )

    codec = (
        codec_match.group(0).upper()
        if codec_match else None
    )

    language = (
        language_match.group(0).upper()
        if language_match else None
    )

    return {
        "title": title,
        "normalized_title": normalize_title(title),
        "tmdb_query": make_tmdb_query(title, year),

        "type": media_type,
        "year": year,

        "season": season,
        "episode": episode,

        "quality": quality,
        "source": source,
        "codec": codec,
        "language": language
    }


# ============================================================
# GROUP IDENTIFIER
# ============================================================

def make_group_id(parsed):
    key = (
        parsed["type"]
        + "|"
        + parsed["normalized_title"]
    )

    if parsed["type"] == "movie":
        key += "|" + str(parsed["year"] or "unknown")

    return hashlib.sha1(
        key.encode("utf-8")
    ).hexdigest()


# ============================================================
# BUILD CATALOGUE
# ============================================================

async def rebuild_catalogue(force=False):
    global _LAST_BUILD
    global _BUILDING
    global _BUILD_ERROR

    if BUILD_LOCK.locked():
        return {
            "success": False,
            "building": True,
            "message": "Catalogue build is already running."
        }

    async with BUILD_LOCK:

        if (
            not force
            and _LAST_BUILD
            and time.time() - _LAST_BUILD < _BUILD_INTERVAL
        ):
            return {
                "success": True,
                "skipped": True,
                "message": "Catalogue is already fresh."
            }

        _BUILDING = True
        _BUILD_ERROR = None

        started = time.time()

        groups = {}

        scanned = 0
        skipped = 0
        detected = 0

        try:
            cursor = SOURCE_COLLECTION.find(
                {},
                {
                    "_id": 1,
                    "file_name": 1,
                    "file_size": 1,
                    "file_type": 1,
                    "mime_type": 1,
                    "cover": 1
                }
            ).batch_size(BATCH_SIZE)

            async for document in cursor:
                scanned += 1

                filename = document.get("file_name", "")

                parsed = parse_media(
                    filename,
                    document.get("file_type"),
                    document.get("mime_type")
                )

                if not parsed:
                    skipped += 1
                    continue

                detected += 1

                group_id = make_group_id(parsed)

                group = groups.get(group_id)

                if group is None:
                    group = {
                        "_id": group_id,

                        "title": parsed["title"],
                        "normalized_title": parsed["normalized_title"],
                        "tmdb_query": parsed["tmdb_query"],

                        "type": parsed["type"],
                        "year": parsed["year"],

                        "qualities": set(),
                        "languages": set(),
                        "sources": set(),
                        "codecs": set(),

                        "seasons": set(),
                        "episodes": set(),

                        "file_count": 0,
                        "total_size": 0,

                        "has_cover": False,

                        "sample_file_id": str(
                            document.get("_id", "")
                        ),

                        "original_file_name": filename,

                        "catalog_version": CATALOG_VERSION
                    }

                    groups[group_id] = group

                group["file_count"] += 1

                group["total_size"] += int(
                    document.get("file_size", 0) or 0
                )

                if parsed["quality"]:
                    group["qualities"].add(parsed["quality"])

                if parsed["language"]:
                    group["languages"].add(parsed["language"])

                if parsed["source"]:
                    group["sources"].add(parsed["source"])

                if parsed["codec"]:
                    group["codecs"].add(parsed["codec"])

                if parsed["season"] is not None:
                    group["seasons"].add(parsed["season"])

                if (
                    parsed["season"] is not None
                    and parsed["episode"] is not None
                ):
                    group["episodes"].add(
                        (
                            parsed["season"],
                            parsed["episode"]
                        )
                    )

                if document.get("cover"):
                    group["has_cover"] = True

            # Never erase a valid existing catalogue if
            # this parser detects zero groups.
            if scanned > 0 and not groups:
                raise RuntimeError(
                    "No video files were detected. "
                    "Existing catalogue was not replaced. "
                    "Check file_type, mime_type and file_name."
                )

            generation = hashlib.sha1(
                str(time.time()).encode()
            ).hexdigest()

            operations = []

            for group in groups.values():

                qualities = sorted(
                    group["qualities"],
                    key=lambda value: int(
                        re.sub(r"\D", "", value) or 0
                    ),
                    reverse=True
                )

                languages = sorted(group["languages"])
                seasons = sorted(group["seasons"])
                episodes = sorted(group["episodes"])

                # User-facing episode list:
                # 01, 02, 03
                episode_numbers = sorted({
                    episode_number
                    for season_number, episode_number in episodes
                })

                episode_labels = [
                    f"{number:02d}"
                    for number in episode_numbers
                ]

                print_label = format_print(
                    group["sources"],
                    qualities
                )

                catalogue_document = {
                    "_id": group["_id"],

                    "title": group["title"],
                    "normalized_title": group["normalized_title"],
                    "tmdb_query": group["tmdb_query"],

                    "type": group["type"],
                    "year": group["year"],

                    "qualities": qualities,
                    "quality": " / ".join(qualities) or None,

                    "sources": sorted(group["sources"]),
                    "print": print_label,

                    "languages": languages,
                    "language": " / ".join(languages) or None,

                    "codecs": sorted(group["codecs"]),

                    "seasons": seasons,
                    "total_seasons": len(seasons),

                    "episodes": episode_labels,
                    "total_episodes": len(episodes),

                    "file_count": group["file_count"],
                    "total_size": group["total_size"],

                    "has_cover": group["has_cover"],

                    "sample_file_id": group["sample_file_id"],
                    "original_file_name": group["original_file_name"],

                    "search_text": (
                        group["normalized_title"]
                        + " "
                        + normalize_title(group["tmdb_query"])
                    ),

                    "generation": generation,
                    "catalog_version": CATALOG_VERSION,
                    "updated_at": time.time()
                }

                operations.append(
                    UpdateOne(
                        {"_id": group["_id"]},
                        {"$set": catalogue_document},
                        upsert=True
                    )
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

            # Remove stale catalogue records only after
            # successful processing and writes.
            await CATALOG_COLLECTION.delete_many({
                "generation": {"$ne": generation}
            })

            await CATALOG_COLLECTION.create_index(
                [("type", 1), ("normalized_title", 1)]
            )

            await CATALOG_COLLECTION.create_index(
                [("normalized_title", 1)]
            )

            await CATALOG_COLLECTION.create_index(
                [("search_text", 1)]
            )

            _LAST_BUILD = time.time()

            elapsed = round(time.time() - started, 2)

            logger.info(
                "Catalogue built: scanned=%s detected=%s groups=%s skipped=%s time=%ss",
                scanned,
                detected,
                len(groups),
                skipped,
                elapsed
            )

            return {
                "success": True,
                "scanned": scanned,
                "detected": detected,
                "groups": len(groups),
                "skipped": skipped,
                "time_seconds": elapsed
            }

        except Exception as error:
            _BUILD_ERROR = str(error)

            logger.exception("Catalogue rebuild failed.")

            return {
                "success": False,
                "error": str(error)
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
        normalized_query = normalize_title(query)

        if normalized_query:
            filters["search_text"] = {
                "$regex": re.escape(normalized_query),
                "$options": "i"
            }

    total = await CATALOG_COLLECTION.count_documents(filters)

    total_pages = (
        (total + limit - 1) // limit
        if total else 0
    )

    cursor = (
        CATALOG_COLLECTION.find(
            filters,
            {
                "_id": 1,
                "sample_file_id": 1,
                "title": 1,
                "tmdb_query": 1,
                "type": 1,
                "year": 1,
                "print": 1,
                "quality": 1,
                "qualities": 1,
                "language": 1,
                "languages": 1,
                "episodes": 1,
                "has_cover": 1,
                "total_seasons": 1,
                "total_episodes": 1,
                "file_count": 1,
                "total_size": 1
            }
        )
        .sort("title", 1)
        .skip((page - 1) * limit)
        .limit(limit)
    )

    items = []

    async for document in cursor:
        source_id = document.get("sample_file_id")

        if not source_id:
            continue

        items.append({
            "id": str(source_id),
            "catalogId": str(document["_id"]),

            "title": document.get("title", ""),

            "tmdbQuery": document.get(
                "tmdb_query",
                document.get("title", "")
            ),

            "type": document.get("type", "movie"),
            "year": document.get("year"),

            "print": document.get("print"),

            "quality": document.get("quality"),
            "qualities": document.get("qualities", []),

            "episodes": document.get("episodes", []),

            "language": document.get("language"),
            "languages": document.get("languages", []),

            "hasCover": bool(document.get("has_cover")),

            "totalSeasons": document.get("total_seasons", 0),
            "totalEpisodes": document.get("total_episodes", 0),

            "fileCount": document.get("file_count", 0),
            "fileSize": document.get("total_size", 0)
        })

    movie_count = await CATALOG_COLLECTION.count_documents({
        "type": "movie"
    })

    series_count = await CATALOG_COLLECTION.count_documents({
        "type": "series"
    })

    return {
        "items": items,
        "query": query,

        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "totalPages": total_pages,
            "hasNextPage": page < total_pages,
            "hasPreviousPage": page > 1 and total > 0
        },

        "summary": {
            "total": movie_count + series_count,
            "movies": movie_count,
            "series": series_count
        }
    }


# ============================================================
# CATALOGUE STATUS
# ============================================================

async def catalogue_status():
    count = await CATALOG_COLLECTION.count_documents({})

    return {
        "ready": count > 0,
        "building": _BUILDING,
        "error": _BUILD_ERROR,
        "last_build": _LAST_BUILD,
        "total_groups": count
    }


# ============================================================
# BACKGROUND STARTUP
# ============================================================

# ============================================================
# BACKGROUND STARTUP
# ============================================================

async def start_catalogue_engine():
    try:
        await CATALOG_COLLECTION.create_index(
            [("type", 1), ("normalized_title", 1)]
        )

        count = await CATALOG_COLLECTION.count_documents({})

        outdated = await CATALOG_COLLECTION.count_documents({
            "catalog_version": {"$ne": CATALOG_VERSION}
        })

        if count == 0:
            logger.info(
                "Catalogue is empty. Starting initial full build."
            )

            asyncio.create_task(
                rebuild_catalogue(force=True)
            )

        elif outdated > 0:
            logger.warning(
                "Old catalogue version detected: %s outdated groups. "
                "Starting one-time migration rebuild. "
                "Existing catalogue will remain available until rebuild completes.",
                outdated
            )

            asyncio.create_task(
                rebuild_catalogue(force=True)
            )

        else:
            logger.info(
                "Catalogue is up to date: %s groups. "
                "No startup rebuild required.",
                count
            )

    except Exception:
        logger.exception(
            "Catalogue startup initialization failed."
        )
