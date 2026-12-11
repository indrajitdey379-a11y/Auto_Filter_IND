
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
    - Single MongoDB database
    - Existing Telegram routes remain untouched
"""

import os
import hmac
import asyncio
import logging

from aiohttp import web

from info import COLLECTION_NAME
from database.ia_filterdb import db

from database.catalog_engine import (
    get_catalogue,
    rebuild_catalogue,
    catalogue_status,
    start_catalogue_engine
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
        # Never scan the original IND_BOTZ collection here.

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
