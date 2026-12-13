
"""
CHITROBARI WEBSITE API
======================

Architecture:
Website -> Railway Bot API -> MongoDB

Original collection:
    IND_BOTZ

Prepared catalogue:
    CHITROBARI_CATALOG

Features:
    - API key authentication
    - Prepared catalogue search
    - Movie / Series filter
    - Server-side pagination
    - Catalogue status
    - Background catalogue builder
    - Automatic periodic rebuild
    - Media details API
    - Movie variants
    - Series seasons and episodes
    - Existing Telegram routes remain untouched
"""

import os
import hmac
import asyncio
import logging

from aiohttp import web

from info import COLLECTION_NAME
from database.ia_filterdb import (
    db,
    get_file_details,
    get_search_results,
)

from database.catalog_engine import (
    get_catalogue,
    rebuild_catalogue,
    catalogue_status,
    start_catalogue_engine,
    parse_media,
    normalize_title,
)


logger = logging.getLogger(__name__)

API_PREFIX = "/api/website"

API_KEY = os.environ.get(
    "WEBSITE_API_KEY",
    ""
).strip()

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SEARCH_LENGTH = 150

CATALOG_REFRESH_INTERVAL = 1800

_BACKGROUND_TASK = None


# ============================================================
# AUTHENTICATION
# ============================================================

@web.middleware
async def website_auth(request, handler):

    # Do not interfere with Telegram bot routes.
    if not request.path.startswith(API_PREFIX + "/"):
        return await handler(request)

    if not API_KEY:

        logger.error(
            "WEBSITE_API_KEY is missing."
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


def error_response(
    message,
    status=400,
    extra=None
):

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
            request.query.get(
                "page",
                1
            )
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
# CATALOGUE API
# ============================================================

async def catalog(request):

    try:

        query = get_query(request)

        media_type = get_media_type(
            request
        )

        page = get_page(
            request
        )

        limit = get_limit(
            request
        )

        # Read only the prepared catalogue.
        # Never scan the original collection here.

        result = await get_catalogue(
            query=query,
            media_type=media_type,
            page=page,
            limit=limit
        )

        items = result.get(
            "items",
            []
        )

        pagination = result.get(
            "pagination",
            {}
        )

        summary = result.get(
            "summary",
            {}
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

            "items": items,

            "pagination": pagination,

            "summary": summary,

            "database_count": 1,

            "catalogue_source": (
                "CHITROBARI_CATALOG"
            ),

            "original_collection": (
                str(COLLECTION_NAME)
            )

        })

    except ValueError as error:

        return error_response(
            str(error),
            400
        )

    except Exception:

        logger.exception(
            "Prepared catalogue API failed."
        )

        return error_response(
            "Unable to load prepared catalogue.",
            500
        )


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

        # Find selected file in the bot database.
        selected_files = await get_file_details(
            file_id
        )

        if not selected_files:

            return error_response(
                "Media not found.",
                404
            )

        selected = selected_files[0]

        selected_name = getattr(
            selected,
            "file_name",
            ""
        )

        selected_type = getattr(
            selected,
            "file_type",
            None
        )

        selected_mime = getattr(
            selected,
            "mime_type",
            None
        )

        parsed_selected = parse_media(
            selected_name,
            selected_type,
            selected_mime
        )

        if not parsed_selected:

            return error_response(
                "Unable to identify this media.",
                404
            )

        title = parsed_selected["title"]

        media_type = parsed_selected["type"]

        year = parsed_selected["year"]

        normalized_title = normalize_title(
            title
        )

        # Search matching indexed media.
        files, _, _ = await get_search_results(
            chat_id=None,
            query=title,
            max_results=500,
            offset=0,
            filter=False
        )

        variants = []
        episodes = {}

        for item in files:

            filename = getattr(
                item,
                "file_name",
                ""
            )

            parsed = parse_media(
                filename,
                getattr(item, "file_type", None),
                getattr(item, "mime_type", None)
            )

            if not parsed:
                continue

            if parsed["type"] != media_type:
                continue

            if normalize_title(
                parsed["title"]
            ) != normalized_title:
                continue

            if (
                media_type == "movie"
                and parsed["year"] != year
            ):
                continue

            item_id = str(
                getattr(item, "file_id", "")
            )

            if not item_id:
                continue

            variant = {

                "id": item_id,

                "quality": parsed.get(
                    "quality"
                ),

                "resolution": parsed.get(
                    "quality"
                ),

                "source": parsed.get(
                    "source"
                ),

                "codec": parsed.get(
                    "codec"
                ),

                "audio": None,

                "language": parsed.get(
                    "language"
                ),

                "fileSize": getattr(
                    item,
                    "file_size",
                    0
                )

            }

            if media_type == "movie":

                variants.append(
                    variant
                )

            else:

                season = parsed.get(
                    "season"
                )

                episode = parsed.get(
                    "episode"
                )

                if season is None or episode is None:
                    continue

                if season not in episodes:
                    episodes[season] = {}

                if episode not in episodes[season]:
                    episodes[season][episode] = []

                episodes[season][episode].append(
                    variant
                )

        # Movie response.
        if media_type == "movie":

            if not variants:

                return error_response(
                    "No playable files found.",
                    404
                )

            data = {

                "id": file_id,

                "title": title,

                "type": "movie",

                "year": year,

                "variants": variants

            }

        # Series response.
        else:

            seasons = []

            for season_number in sorted(
                episodes
            ):

                episode_list = []

                for episode_number in sorted(
                    episodes[season_number]
                ):

                    episode_list.append({

                        "episodeNumber": episode_number,

                        "title": (
                            f"Episode {episode_number}"
                        ),

                        "variants": (
                            episodes[season_number][episode_number]
                        )

                    })

                seasons.append({

                    "seasonNumber": season_number,

                    "episodes": episode_list

                })

            if not seasons:

                return error_response(
                    "No episodes found.",
                    404
                )

            data = {

                "id": file_id,

                "title": title,

                "type": "series",

                "seasons": seasons

            }

        return success_response({
            "data": data
        })

    except Exception:

        logger.exception(
            "Website media details API failed."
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

        "database_count": 1,

        "read_only": True,

        "catalogue_collection": (
            "CHITROBARI_CATALOG"
        ),

        "source_collection": (
            str(COLLECTION_NAME)
        )

    })


# ============================================================
# DATABASE STATUS
# ============================================================

async def database_status(request):

    try:

        await db.command(
            "ping"
        )

        status = await catalogue_status()

        return success_response({

            "database": "connected",

            "source_collection": (
                str(COLLECTION_NAME)
            ),

            "catalogue_collection": (
                "CHITROBARI_CATALOG"
            ),

            "database_count": 1,

            "catalogue": status

        })

    except Exception:

        logger.exception(
            "Database status check failed."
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

                "building": True

            }, status=202)

        # Run the builder in the background.
        asyncio.create_task(
            rebuild_catalogue(force=True)
        )

        return success_response({

            "message": (
                "Catalogue rebuild has started."
            ),

            "building": True

        }, status=202)

    except Exception:

        logger.exception(
            "Could not start catalogue rebuild."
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
        "Catalogue automatic refresh loop started."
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
                "Starting scheduled catalogue refresh."
            )

            await rebuild_catalogue(
                force=True
            )

        except asyncio.CancelledError:

            logger.info(
                "Catalogue refresh loop stopped."
            )

            raise

        except Exception:

            logger.exception(
                "Scheduled catalogue refresh failed."
            )

            await asyncio.sleep(60)


# ============================================================
# STARTUP INITIALIZATION
# ============================================================

async def initialize_catalogue():

    global _BACKGROUND_TASK

    try:

        logger.info(
            "Initializing ChitroBari Catalogue Engine."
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
            "Catalogue Engine initialization completed."
        )

    except Exception:

        logger.exception(
            "Catalogue Engine initialization failed."
        )


# ============================================================
# REGISTER ROUTES
# ============================================================

def setup_website_api(app):

    if getattr(
        app,
        "_chitrobari_website_api_registered",
        False
    ):

        logger.warning(
            "Website API already registered."
        )

        return

    # Add API authentication middleware.
    app.middlewares.append(
        website_auth
    )

    # Health.
    app.router.add_get(
        "/api/website/health",
        health
    )

    # MongoDB and catalogue status.
    app.router.add_get(
        "/api/website/database-status",
        database_status
    )

    # Prepared catalogue.
    app.router.add_get(
        "/api/website/catalog",
        catalog
    )

    # Media details.
    app.router.add_get(
        "/api/website/media/{id}",
        media_details
    )

    # Authenticated manual rebuild.
    app.router.add_post(
        "/api/website/catalog/rebuild",
        rebuild
    )

    app._chitrobari_website_api_registered = True

    # Start background initialization.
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
        "MongoDB: SINGLE DATABASE"
    )

    logger.info(
        "Source: %s",
        COLLECTION_NAME
    )

    logger.info(
        "Catalogue: CHITROBARI_CATALOG"
    )

    logger.info(
        "Catalogue API: /api/website/catalog"
    )

    logger.info(
        "Media API: /api/website/media/{id}"
    )

    logger.info(
        "Health API: /api/website/health"
    )

    logger.info(
        "Status API: /api/website/database-status"
    )

    logger.info(
        "Rebuild API: /api/website/catalog/rebuild"
    )

    logger.info(
        "Website API: AUTHENTICATED"
    )

    logger.info(
        "Existing Telegram routes: UNCHANGED"
    )

    logger.info(
        "=========================================="
    )
