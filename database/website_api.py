
"""
CHITROBARI WEBSITE API
Version: 4.0

Architecture:
Website -> Railway Bot API -> MongoDB

Original collection:
    IND_BOTZ (read only)

Catalogue:
    CHITROBARI_CATALOG

File mapping:
    CHITROBARI_CATALOG_FILES

Features:
    - API key authentication
    - TMDB verified catalogue
    - Movie variants
    - Series seasons and episodes
    - Combined season packs
    - Multiple quality/language variants
    - Catalogue status
    - Manual rebuild
    - Automatic refresh
"""

import os
import hmac
import asyncio
import logging
import re

from aiohttp import web

from info import COLLECTION_NAME

from database.ia_filterdb import db2, get_file_details

from database.catalog_engine import (
    get_catalogue,
    rebuild_catalogue,
    catalogue_status,
    start_catalogue_engine,
)


logger = logging.getLogger(__name__)


# ============================================================
# CONFIGURATION
# ============================================================

API_PREFIX = "/api/website"

API_KEY = os.environ.get(
    "WEBSITE_API_KEY",
    ""
).strip()

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SEARCH_LENGTH = 150

CATALOG_REFRESH_INTERVAL = 1800

CATALOG_COLLECTION = db2["CHITROBARI_CATALOG"]
FILES_COLLECTION = db2["CHITROBARI_CATALOG_FILES"]

_BACKGROUND_TASK = None


# ============================================================
# AUTHENTICATION
# ============================================================

@web.middleware
async def website_auth(request, handler):

    if not request.path.startswith(API_PREFIX + "/"):
        return await handler(request)

    if not API_KEY:
        logger.error(
            "[WEBSITE API] WEBSITE_API_KEY is not configured."
        )

        return web.json_response(
            {
                "success": False,
                "error": "Website API is not configured."
            },
            status=503
        )

    supplied_key = request.headers.get(
        "X-API-Key",
        ""
    ).strip()

    if not hmac.compare_digest(
        supplied_key,
        API_KEY
    ):
        return web.json_response(
            {
                "success": False,
                "error": "Unauthorized access."
            },
            status=401
        )

    return await handler(request)


# ============================================================
# RESPONSE HELPERS
# ============================================================

def success_response(data=None, status=200):

    response = {
        "success": True
    }

    if isinstance(data, dict):
        response.update(data)

    return web.json_response(
        response,
        status=status
    )


def error_response(message, status=400, extra=None):

    response = {
        "success": False,
        "error": message
    }

    if isinstance(extra, dict):
        response.update(extra)

    return web.json_response(
        response,
        status=status
    )


# ============================================================
# REQUEST VALIDATION
# ============================================================

def get_query(request):

    query = request.query.get(
        "q",
        ""
    ).strip()

    if len(query) > MAX_SEARCH_LENGTH:
        raise ValueError(
            "Search query is too long."
        )

    return query


def get_media_type(request):

    media_type = request.query.get(
        "type",
        ""
    ).strip().lower()

    if media_type in ("", "all"):
        return None

    if media_type not in ("movie", "series"):
        raise ValueError(
            "Invalid media type. Use movie or series."
        )

    return media_type


def get_page(request):

    try:
        page = int(
            request.query.get("page", 1)
        )

    except (TypeError, ValueError):
        raise ValueError(
            "Invalid page number."
        )

    if page < 1:
        raise ValueError(
            "Page number must be greater than zero."
        )

    return min(page, 100000)


def get_limit(request):

    try:
        limit = int(
            request.query.get(
                "limit",
                DEFAULT_LIMIT
            )
        )

    except (TypeError, ValueError):
        raise ValueError(
            "Invalid pagination limit."
        )

    return max(
        1,
        min(limit, MAX_LIMIT)
    )


# ============================================================
# SERIALIZATION HELPERS
# ============================================================

def safe_int(value, default=0):

    try:
        return int(value or 0)

    except (TypeError, ValueError):
        return default


def make_variant(document):

    """
    Convert one indexed file mapping into a Website variant.
    """

    return {
        "id": str(document.get("file_id") or ""),
        "fileName": document.get("file_name", ""),
        "quality": document.get("quality"),
        "resolution": document.get("quality"),
        "source": document.get("source"),
        "codec": document.get("codec"),
        "audio": None,
        "language": document.get("language"),
        "fileSize": safe_int(
            document.get("file_size")
        ),
    }


def sort_variants(variants):

    def quality_value(item):

        quality = str(
            item.get("quality") or ""
        )

        return safe_int(
            re.sub(r"\D", "", quality)
        )

    return sorted(
        variants,
        key=quality_value,
        reverse=True
    )


# ============================================================
# CATALOGUE API
# ============================================================

async def catalog(request):

    try:

        query = get_query(request)
        media_type = get_media_type(request)

        page = get_page(request)
        limit = get_limit(request)

        result = await get_catalogue(
            query=query,
            media_type=media_type,
            page=page,
            limit=limit
        )

        return success_response({

            "mode": (
                "search"
                if query
                else "browse"
            ),

            "query": query,

            "type": (
                media_type
                if media_type
                else "all"
            ),

            "items": result.get(
                "items",
                []
            ),

            "pagination": result.get(
                "pagination",
                {}
            ),

            "summary": result.get(
                "summary",
                {}
            ),

            "catalogueSource": (
                "CHITROBARI_CATALOG"
            ),

            "originalCollection": (
                str(COLLECTION_NAME)
            ),

        })

    except ValueError as error:

        return error_response(
            str(error),
            400
        )

    except Exception:

        logger.exception(
            "[WEBSITE API] Catalogue search failed."
        )

        return error_response(
            "Unable to load catalogue.",
            500
        )


# ============================================================
# FIND FILE MAPPING
# ============================================================

async def find_file_mapping(file_id, selected):

    """
    Find the group mapping for the selected Telegram file.

    The original source collection is not modified.
    """

    mapping = await FILES_COLLECTION.find_one({
        "file_id": str(file_id)
    })

    if mapping:
        return mapping

    # Some older indexed documents may use _id
    # as the identifier instead of file_id.
    source_id = getattr(
        selected,
        "_id",
        None
    )

    if source_id is not None:

        mapping = await FILES_COLLECTION.find_one({
            "file_id": str(source_id)
        })

        if mapping:
            return mapping

    return None


# ============================================================
# GROUP FILES
# ============================================================

async def get_group_files(group_id):

    cursor = (
        FILES_COLLECTION.find({
            "group_id": group_id
        })
        .sort([
            ("season", 1),
            ("episode", 1),
            ("file_name", 1)
        ])
    )

    records = []

    async for document in cursor:
        records.append(document)

    return records


# ============================================================
# MOVIE DETAILS
# ============================================================

def build_movie_response(
    group,
    records,
    requested_id
):

    variants = []

    for record in records:

        variant = make_variant(record)

        if not variant["id"]:
            continue

        variants.append(variant)

    variants = sort_variants(variants)

    return {

        "id": requested_id,

        "catalogId": str(
            group.get("_id", "")
        ),

        "tmdbId": group.get("tmdb_id"),

        "title": group.get("title", ""),

        "type": "movie",

        "year": group.get("year"),

        "overview": group.get(
            "overview",
            ""
        ),

        "posterPath": group.get(
            "poster_path"
        ),

        "backdropPath": group.get(
            "backdrop_path"
        ),

        "qualities": group.get(
            "qualities",
            []
        ),

        "sources": group.get(
            "sources",
            []
        ),

        "languages": group.get(
            "languages",
            []
        ),

        "fileCount": group.get(
            "file_count",
            len(variants)
        ),

        "fileSize": group.get(
            "total_size",
            0
        ),

        "variants": variants,

    }


# ============================================================
# SERIES DETAILS
# ============================================================

def build_series_response(
    group,
    records,
    requested_id
):

    seasons = {}

    season_packs = []

    for record in records:

        variant = make_variant(record)

        if not variant["id"]:
            continue

        season = record.get("season")
        episode = record.get("episode")

        is_pack = bool(
            record.get("is_combined_pack")
        )

        # Combined season pack is separate.
        if is_pack:

            season_packs.append({

                "seasonNumber": safe_int(
                    season
                ),

                "title": (
                    f"Season {safe_int(season)} Complete"
                ),

                "variants": [
                    variant
                ],

            })

            continue

        if season is None or episode is None:
            continue

        season = safe_int(season)
        episode = safe_int(episode)

        if season not in seasons:
            seasons[season] = {}

        if episode not in seasons[season]:
            seasons[season][episode] = []

        seasons[season][episode].append(
            variant
        )

    # Build only episodes which actually exist
    # in the indexed Telegram collection.

    season_list = []

    for season_number in sorted(seasons):

        episode_list = []

        for episode_number in sorted(
            seasons[season_number]
        ):

            variants = sort_variants(
                seasons[season_number][episode_number]
            )

            episode_list.append({

                "episodeNumber": episode_number,

                "title": (
                    f"Episode {episode_number:02d}"
                ),

                "variants": variants,

            })

        season_list.append({

            "seasonNumber": season_number,

            "episodes": episode_list,

        })

    return {

        "id": requested_id,

        "catalogId": str(
            group.get("_id", "")
        ),

        "tmdbId": group.get("tmdb_id"),

        "title": group.get("title", ""),

        "type": "series",

        "year": group.get("year"),

        "overview": group.get(
            "overview",
            ""
        ),

        "posterPath": group.get(
            "poster_path"
        ),

        "backdropPath": group.get(
            "backdrop_path"
        ),

        "totalSeasons": group.get(
            "total_seasons",
            len(season_list)
        ),

        "totalEpisodes": group.get(
            "total_episodes",
            0
        ),

        "fileCount": group.get(
            "file_count",
            len(records)
        ),

        "seasons": season_list,

        "seasonPacks": season_packs,

    }


# ============================================================
# MEDIA DETAILS API
# ============================================================

async def media_details(request):

    try:

        file_id = request.match_info.get(
            "id",
            ""
        ).strip()

        if not file_id:
            return error_response(
                "Media ID is required.",
                400
            )

        # Get the selected original Telegram file.
        selected_files = await get_file_details(
            file_id
        )

        if not selected_files:
            return error_response(
                "Media not found.",
                404
            )

        selected = selected_files[0]

        # Resolve the TMDB verified group through
        # the separate mapping collection.
        mapping = await find_file_mapping(
            file_id,
            selected
        )

        if not mapping:

            logger.warning(
                "[DETAILS] Mapping not found for file: %s",
                file_id
            )

            return error_response(
                "Catalogue mapping not found. Please rebuild the catalogue.",
                404
            )

        group_id = mapping.get("group_id")

        if not group_id:
            return error_response(
                "Invalid catalogue mapping.",
                500
            )

        group = await CATALOG_COLLECTION.find_one({
            "_id": group_id
        })

        if not group:
            return error_response(
                "Catalogue group not found.",
                404
            )

        records = await get_group_files(
            group_id
        )

        if not records:
            return error_response(
                "No indexed files found for this group.",
                404
            )

        media_type = group.get("type")

        if media_type == "movie":

            data = build_movie_response(
                group,
                records,
                file_id
            )

            if not data["variants"]:
                return error_response(
                    "No movie variants found.",
                    404
                )

        elif media_type == "series":

            data = build_series_response(
                group,
                records,
                file_id
            )

            if (
                not data["seasons"]
                and not data["seasonPacks"]
            ):
                return error_response(
                    "No indexed episodes or season packs found.",
                    404
                )

        else:
            return error_response(
                "Unsupported media type.",
                400
            )

        return success_response({
            "data": data
        })

    except Exception:

        logger.exception(
            "[WEBSITE API] Media details failed."
        )

        return error_response(
            "Unable to load media details.",
            500
        )


# ============================================================
# HEALTH API
# ============================================================

async def health(request):

    return success_response({

        "message": (
            "ChitroBari Website API is running."
        ),

        "status": "online",

        "catalogueCollection": (
            "CHITROBARI_CATALOG"
        ),

        "fileMappingCollection": (
            "CHITROBARI_CATALOG_FILES"
        ),

        "sourceCollection": (
            str(COLLECTION_NAME)
        ),

        "readOnlySource": True,

    })


# ============================================================
# DATABASE STATUS
# ============================================================

async def database_status(request):

    try:

        await db2.command("ping")

        status = await catalogue_status()

        mapping_count = await FILES_COLLECTION.count_documents({})

        return success_response({

            "database": "connected",

            "sourceCollection": (
                str(COLLECTION_NAME)
            ),

            "catalogueCollection": (
                "CHITROBARI_CATALOG"
            ),

            "fileMappingCollection": (
                "CHITROBARI_CATALOG_FILES"
            ),

            "catalogue": status,

            "mappedFiles": mapping_count,

        })

    except Exception:

        logger.exception(
            "[WEBSITE API] Database status failed."
        )

        return error_response(
            "MongoDB connection failed.",
            503
        )


# ============================================================
# MANUAL CATALOGUE REBUILD
# ============================================================

async def rebuild(request):

    try:

        status = await catalogue_status()

        if status.get("building"):

            return success_response({

                "message": (
                    "Catalogue rebuild is already running."
                ),

                "building": True,

            }, status=202)

        asyncio.create_task(
            rebuild_catalogue(force=True)
        )

        return success_response({

            "message": (
                "Catalogue rebuild has started."
            ),

            "building": True,

        }, status=202)

    except Exception:

        logger.exception(
            "[WEBSITE API] Could not start rebuild."
        )

        return error_response(
            "Could not start catalogue rebuild.",
            500
        )


# ============================================================
# AUTOMATIC REFRESH LOOP
# ============================================================

async def catalogue_refresh_loop():

    logger.info(
        "[CATALOGUE] Automatic refresh loop started."
    )

    while True:

        try:

            await asyncio.sleep(
                CATALOG_REFRESH_INTERVAL
            )

            status = await catalogue_status()

            if status.get("building"):
                continue

            logger.info(
                "[CATALOGUE] Scheduled refresh started."
            )

            result = await rebuild_catalogue(
                force=True
            )

            if result.get("success"):

                logger.info(
                    "[CATALOGUE] Scheduled refresh completed: %s",
                    result
                )

            else:

                logger.error(
                    "[CATALOGUE] Scheduled refresh failed: %s",
                    result
                )

        except asyncio.CancelledError:

            logger.info(
                "[CATALOGUE] Refresh loop stopped."
            )

            raise

        except Exception:

            logger.exception(
                "[CATALOGUE] Scheduled refresh error."
            )

            await asyncio.sleep(60)


# ============================================================
# STARTUP INITIALIZATION
# ============================================================

async def initialize_catalogue():

    global _BACKGROUND_TASK

    try:

        logger.info(
            "=========================================="
        )

        logger.info(
            "CHITROBARI CATALOGUE INITIALIZATION"
        )

        await start_catalogue_engine()

        if (
            _BACKGROUND_TASK is None
            or _BACKGROUND_TASK.done()
        ):

            _BACKGROUND_TASK = asyncio.create_task(
                catalogue_refresh_loop()
            )

        logger.info(
            "[CATALOGUE] Initialization completed."
        )

    except Exception:

        logger.exception(
            "[CATALOGUE] Initialization failed."
        )


# ============================================================
# REGISTER WEBSITE ROUTES
# ============================================================

def setup_website_api(app):

    if getattr(
        app,
        "_chitrobari_website_api_registered",
        False
    ):

        logger.warning(
            "[WEBSITE API] Already registered."
        )

        return

    app.middlewares.append(
        website_auth
    )

    # Health.
    app.router.add_get(
        "/api/website/health",
        health
    )

    # Database and catalogue status.
    app.router.add_get(
        "/api/website/database-status",
        database_status
    )

    # Catalogue listing and search.
    app.router.add_get(
        "/api/website/catalog",
        catalog
    )

    # Movie and Series details.
    app.router.add_get(
        "/api/website/media/{id}",
        media_details
    )

    # Manual catalogue rebuild.
    app.router.add_post(
        "/api/website/catalog/rebuild",
        rebuild
    )

    app._chitrobari_website_api_registered = True

    asyncio.get_running_loop().create_task(
        initialize_catalogue()
    )

    logger.info(
        "=========================================="
    )

    logger.info(
        "CHITROBARI WEBSITE API STARTED"
    )

    logger.info(
        "Source: %s",
        COLLECTION_NAME
    )

    logger.info(
        "Catalogue: CHITROBARI_CATALOG"
    )

    logger.info(
        "File mappings: CHITROBARI_CATALOG_FILES"
    )

    logger.info(
        "=========================================="
    )
