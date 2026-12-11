
"""
CHITROBARI WEBSITE API
Single MongoDB Database Edition

Website -> Railway Bot API -> MongoDB
Read-only API. Telegram routes remain untouched.
"""

import os
import re
import hmac
import logging

from aiohttp import web

from info import COLLECTION_NAME
from database.ia_filterdb import db


logger = logging.getLogger(__name__)

API_PREFIX = "/api/website"
API_KEY = os.environ.get("WEBSITE_API_KEY", "").strip()

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_SEARCH_LENGTH = 150

# Only one MongoDB collection
media_collection = db[str(COLLECTION_NAME)]


# ============================================================
# AUTHENTICATION
# ============================================================

@web.middleware
async def website_auth(request, handler):

    # Do not interfere with existing bot routes
    if not request.path.startswith(API_PREFIX + "/"):
        return await handler(request)

    if not API_KEY:
        logger.error("WEBSITE_API_KEY is missing.")

        return web.json_response(
            {
                "success": False,
                "error": "Website API is not configured."
            },
            status=503
        )

    supplied_key = request.headers.get(
        "X-API-Key", ""
    ).strip()

    if not hmac.compare_digest(supplied_key, API_KEY):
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

def error_response(message, status=400):
    return web.json_response(
        {
            "success": False,
            "error": message
        },
        status=status
    )


def success_response(data=None, status=200):

    response = {"success": True}

    if isinstance(data, dict):
        response.update(data)

    return web.json_response(response, status=status)


# ============================================================
# REQUEST VALIDATION
# ============================================================

def get_limit(request):

    try:
        limit = int(
            request.query.get("limit", DEFAULT_LIMIT)
        )
    except (TypeError, ValueError):
        raise ValueError("Invalid pagination limit.")

    return max(1, min(limit, MAX_LIMIT))


def get_search_query(request):

    query = request.query.get("q", "").strip()

    if len(query) > MAX_SEARCH_LENGTH:
        raise ValueError("Search query is too long.")

    return query


def get_cursor(request):

    cursor = request.query.get("after", "").strip()

    if len(cursor) > 500:
        raise ValueError("Invalid pagination cursor.")

    return cursor


# ============================================================
# MONGODB FILTER
# ============================================================

def build_mongo_filter(query="", after=""):

    conditions = []

    if query:
        conditions.append({
            "file_name": {
                "$regex": re.escape(query),
                "$options": "i"
            }
        })

    if after:
        conditions.append({
            "_id": {"$gt": after}
        })

    if not conditions:
        return {}

    if len(conditions) == 1:
        return conditions[0]

    return {"$and": conditions}


# ============================================================
# DOCUMENT FORMATTER
# ============================================================

PROJECTION = {
    "_id": 1,
    "file_name": 1,
    "file_size": 1,
    "file_type": 1,
    "mime_type": 1,
    "caption": 1,
    "cover": 1
}


def format_media_document(document):

    return {
        "file_id": str(document.get("_id", "")),
        "file_name": document.get("file_name", ""),
        "file_size": document.get("file_size", 0),
        "file_type": document.get("file_type"),
        "mime_type": document.get("mime_type"),
        "caption": document.get("caption"),
        "cover": document.get("cover")
    }


# ============================================================
# CATALOG API
# ============================================================

async def catalog(request):

    try:
        limit = get_limit(request)
        query = get_search_query(request)
        after = get_cursor(request)

        mongo_filter = build_mongo_filter(
            query=query,
            after=after
        )

        cursor = (
            media_collection.find(
                mongo_filter,
                PROJECTION
            )
            .sort("_id", 1)
            .limit(limit + 1)
        )

        documents = await cursor.to_list(
            length=limit + 1
        )

        has_more = len(documents) > limit

        if has_more:
            documents = documents[:limit]

        files = [
            format_media_document(document)
            for document in documents
        ]

        next_cursor = None

        if has_more and files:
            next_cursor = files[-1]["file_id"]

        return success_response({
            "files": files,
            "count": len(files),
            "limit": limit,
            "query": query,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "database_count": 1
        })

    except ValueError as e:
        return error_response(str(e), 400)

    except Exception:
        logger.exception("Website catalogue API failed.")

        return error_response(
            "Unable to load catalogue.",
            500
        )


# ============================================================
# HEALTH API
# ============================================================

async def health(request):

    return success_response({
        "message": "ChitroBari Website API is running.",
        "database_count": 1,
        "read_only": True
    })


# ============================================================
# DATABASE STATUS
# ============================================================

async def database_status(request):

    try:
        await db.command("ping")

        return success_response({
            "database": "connected",
            "collection": str(COLLECTION_NAME)
        })

    except Exception:
        logger.exception("MongoDB connection check failed.")

        return success_response({
            "database": "disconnected",
            "collection": str(COLLECTION_NAME)
        })


# ============================================================
# REGISTER ROUTES
# ============================================================

def setup_website_api(app):

    if getattr(
        app,
        "_chitrobari_website_api_registered",
        False
    ):
        logger.warning("Website API already registered.")
        return

    app.middlewares.append(website_auth)

    app.router.add_get(
        "/api/website/health",
        health
    )

    app.router.add_get(
        "/api/website/database-status",
        database_status
    )

    app.router.add_get(
        "/api/website/catalog",
        catalog
    )

    app._chitrobari_website_api_registered = True

    logger.info("==========================================")
    logger.info("CHITROBARI WEBSITE API STARTED")
    logger.info("MongoDB: Single Database")
    logger.info("Collection: %s", COLLECTION_NAME)
    logger.info("Catalogue: /api/website/catalog")
    logger.info("Health: /api/website/health")
    logger.info("Database Status: /api/website/database-status")
    logger.info("Website API: READ ONLY")
    logger.info("Existing Telegram routes: Unchanged")
    logger.info("==========================================")
