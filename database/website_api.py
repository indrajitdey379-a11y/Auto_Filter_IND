
"""
============================================================
 CHITROBARI WEBSITE API
============================================================

Purpose:
    1. Website catalogue API
    2. Primary MongoDB support
    3. Secondary MongoDB support
    4. Search by filename
    5. Safe pagination
    6. Read-only website access
    7. API-key authentication

IMPORTANT:
    - Does not modify Telegram file-saving logic.
    - Does not modify Telegram streaming routes.
    - Does not modify Telegram download routes.
    - Website cannot rename or delete bot database files.

Required Environment Variables:
    WEBSITE_API_KEY

Existing Bot Configuration:
    COLLECTION_NAME
    MULTIPLE_DB
    DATABASE_URI2
============================================================
"""

import os
import hmac
import re
import logging
import asyncio

from aiohttp import web

from info import (
    COLLECTION_NAME,
    MULTIPLE_DB,
)

from database.ia_filterdb import (
    db,
    db2,
)


# ============================================================
# LOGGER
# ============================================================

logger = logging.getLogger(__name__)


# ============================================================
# API CONFIGURATION
# ============================================================

API_PREFIX = "/api/website"

API_KEY = os.environ.get(
    "WEBSITE_API_KEY",
    ""
).strip()

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

MAX_SEARCH_LENGTH = 150

COLLECTION_NAME = str(COLLECTION_NAME)

# Primary MongoDB collection
primary_collection = db[COLLECTION_NAME]

# Secondary MongoDB collection
# When MULTIPLE_DB is disabled, db2 points to the primary DB.
secondary_collection = db2[COLLECTION_NAME]


# ============================================================
# DATABASE CONFIGURATION
# ============================================================

def get_database_collections():
    """
    Return the active database collections.

    Primary database is always included.

    Secondary database is included only when
    MULTIPLE_DB is enabled.
    """

    collections = [
        ("primary", primary_collection)
    ]

    if MULTIPLE_DB:
        collections.append(
            ("secondary", secondary_collection)
        )

    return collections


# ============================================================
# API AUTHENTICATION MIDDLEWARE
# ============================================================

@web.middleware
async def website_auth(request, handler):
    """
    Authenticate only Website API routes.

    Other bot routes are passed to their original handlers.

    This means the existing Telegram stream/download
    routes are not authenticated by this middleware.
    """

    # Keep all existing non-Website routes untouched.
    if not request.path.startswith(API_PREFIX + "/"):
        return await handler(request)

    # API key must be configured.
    if not API_KEY:
        logger.error(
            "WEBSITE_API_KEY is missing from environment variables."
        )

        return web.json_response(
            {
                "success": False,
                "error": "Website API is not configured."
            },
            status=503
        )

    # Read API key from request header.
    supplied_key = request.headers.get(
        "X-API-Key",
        ""
    ).strip()

    # Secure comparison.
    if not hmac.compare_digest(
        supplied_key,
        API_KEY
    ):
        logger.warning(
            "Unauthorized Website API request: %s",
            request.path
        )

        return web.json_response(
            {
                "success": False,
                "error": "Unauthorized access."
            },
            status=401
        )

    return await handler(request)


# ============================================================
# COMMON RESPONSE HELPERS
# ============================================================

def error_response(
    message,
    status=400
):
    """
    Standard API error response.
    """

    return web.json_response(
        {
            "success": False,
            "error": message
        },
        status=status
    )


def success_response(
    data=None,
    status=200
):
    """
    Standard API success response.
    """

    response_data = {
        "success": True
    }

    if isinstance(data, dict):
        response_data.update(data)

    return web.json_response(
        response_data,
        status=status
    )


# ============================================================
# REQUEST VALIDATION
# ============================================================

def get_limit(request):
    """
    Validate and return pagination limit.

    Minimum: 1
    Maximum: 100
    Default: 20
    """

    raw_limit = request.query.get(
        "limit",
        str(DEFAULT_LIMIT)
    )

    try:
        limit = int(raw_limit)

    except (TypeError, ValueError):
        raise ValueError(
            "Invalid pagination limit."
        )

    if limit < 1:
        limit = 1

    if limit > MAX_LIMIT:
        limit = MAX_LIMIT

    return limit


def get_search_query(request):
    """
    Validate search query.

    Regex input is escaped to prevent
    user-supplied regex expressions.
    """

    query = request.query.get(
        "q",
        ""
    ).strip()

    if len(query) > MAX_SEARCH_LENGTH:
        raise ValueError(
            "Search query is too long."
        )

    return query


def get_cursor(request):
    """
    Read pagination cursor.

    In this database, Media.file_id is stored
    as a StringField with attribute='_id'.

    Therefore MongoDB _id is treated as a string.
    """

    cursor = request.query.get(
        "after",
        ""
    ).strip()

    if len(cursor) > 500:
        raise ValueError(
            "Invalid pagination cursor."
        )

    return cursor


# ============================================================
# MONGODB SEARCH FILTER
# ============================================================

def build_mongo_filter(
    query="",
    after=""
):
    """
    Build a safe MongoDB query.

    Search:
        file_name

    Pagination:
        _id greater than the previous cursor.
    """

    conditions = []

    if query:
        escaped_query = re.escape(query)

        conditions.append(
            {
                "file_name": {
                    "$regex": escaped_query,
                    "$options": "i"
                }
            }
        )

    if after:
        conditions.append(
            {
                "_id": {
                    "$gt": after
                }
            }
        )

    if not conditions:
        return {}

    if len(conditions) == 1:
        return conditions[0]

    return {
        "$and": conditions
    }


# ============================================================
# DATABASE PROJECTION
# ============================================================

CATALOG_PROJECTION = {
    "_id": 1,
    "file_name": 1,
    "file_size": 1,
    "file_type": 1,
    "mime_type": 1,
    "caption": 1,
    "cover": 1
}


# ============================================================
# DATABASE DOCUMENT FORMATTER
# ============================================================

def format_media_document(
    document,
    database_name
):
    """
    Convert MongoDB document into Website JSON format.

    MongoDB _id is converted into a string so that
    JSON serialization does not fail.
    """

    file_id = str(
        document.get("_id", "")
    )

    return {
        "file_id": file_id,

        "file_name": document.get(
            "file_name",
            ""
        ),

        "file_size": document.get(
            "file_size",
            0
        ),

        "file_type": document.get(
            "file_type"
        ),

        "mime_type": document.get(
            "mime_type"
        ),

        "caption": document.get(
            "caption"
        ),

        "cover": document.get(
            "cover"
        ),

        "database": database_name
    }


# ============================================================
# FETCH FILES FROM ONE DATABASE
# ============================================================

async def fetch_database_files(
    collection,
    database_name,
    mongo_filter,
    limit
):
    """
    Fetch files from a single MongoDB collection.

    Fetches limit + 1 records so the API can
    determine whether another page exists.
    """

    cursor = (
        collection.find(
            mongo_filter,
            CATALOG_PROJECTION
        )
        .sort(
            "_id",
            1
        )
        .limit(
            limit + 1
        )
    )

    documents = await cursor.to_list(
        length=limit + 1
    )

    formatted_documents = []

    for document in documents:
        formatted_documents.append(
            format_media_document(
                document,
                database_name
            )
        )

    return formatted_documents


# ============================================================
# FETCH FILES FROM ALL ACTIVE DATABASES
# ============================================================

async def fetch_catalog_files(
    mongo_filter,
    limit
):
    """
    Fetch files from Primary and Secondary DB.

    When MULTIPLE_DB is disabled:
        Only Primary DB is searched.

    When MULTIPLE_DB is enabled:
        Both databases are searched.

    Results are merged and sorted by file_id.
    """

    collections = get_database_collections()

    tasks = []

    for database_name, collection in collections:
        tasks.append(
            fetch_database_files(
                collection=collection,
                database_name=database_name,
                mongo_filter=mongo_filter,
                limit=limit
            )
        )

    results = await asyncio.gather(
        *tasks
    )

    merged_files = []

    for database_files in results:
        merged_files.extend(
            database_files
        )

    # Sort using the string file_id.
    merged_files.sort(
        key=lambda item: item["file_id"]
    )

    # Remove duplicate file IDs if any.
    unique_files = []
    seen_ids = set()

    for item in merged_files:
        file_id = item["file_id"]

        if file_id in seen_ids:
            continue

        seen_ids.add(file_id)

        unique_files.append(item)

    return unique_files


# ============================================================
# WEBSITE CATALOG API
# ============================================================

async def catalog(request):
    """
    GET /api/website/catalog

    Supported parameters:

        limit=20
        after=LAST_FILE_ID
        q=SEARCH_QUERY

    Example:

        /api/website/catalog?limit=20

        /api/website/catalog?limit=20&after=FILE_ID

        /api/website/catalog?limit=20&q=Avengers
    """

    try:
        # -----------------------------------------------
        # Validate request parameters
        # -----------------------------------------------

        limit = get_limit(request)

        query = get_search_query(
            request
        )

        after = get_cursor(
            request
        )

        # -----------------------------------------------
        # Build MongoDB filter
        # -----------------------------------------------

        mongo_filter = build_mongo_filter(
            query=query,
            after=after
        )

        # -----------------------------------------------
        # Fetch from active databases
        # -----------------------------------------------

        files = await fetch_catalog_files(
            mongo_filter=mongo_filter,
            limit=limit
        )

        # -----------------------------------------------
        # Determine pagination
        # -----------------------------------------------

        has_more = len(files) > limit

        if has_more:
            files = files[:limit]

        # -----------------------------------------------
        # Generate next cursor
        # -----------------------------------------------

        next_cursor = None

        if has_more and files:
            next_cursor = files[-1]["file_id"]

        # -----------------------------------------------
        # API response
        # -----------------------------------------------

        return success_response(
            {
                "files": files,

                "count": len(files),

                "limit": limit,

                "query": query,

                "next_cursor": next_cursor,

                "has_more": has_more,

                "multiple_db": bool(MULTIPLE_DB)
            }
        )

    except ValueError as e:
        return error_response(
            str(e),
            status=400
        )

    except Exception:
        logger.exception(
            "Website catalogue API failed."
        )

        return error_response(
            "Unable to load catalogue.",
            status=500
        )


# ============================================================
# WEBSITE API HEALTH CHECK
# ============================================================

async def health(request):
    """
    GET /api/website/health

    Checks whether the Website API is responding.

    This does not expose database credentials
    or connection strings.
    """

    return success_response(
        {
            "message": "ChitroBari Website API is running.",

            "multiple_db": bool(MULTIPLE_DB),

            "read_only": True
        }
    )


# ============================================================
# DATABASE CONNECTION CHECK
# ============================================================

async def database_status(request):
    """
    GET /api/website/database-status

    Checks MongoDB connectivity.

    No sensitive connection information is returned.
    """

    try:
        await db.command(
            "ping"
        )

        primary_status = "connected"

    except Exception:
        logger.exception(
            "Primary database connection check failed."
        )

        primary_status = "disconnected"

    secondary_status = "disabled"

    if MULTIPLE_DB:
        try:
            await db2.command(
                "ping"
            )

            secondary_status = "connected"

        except Exception:
            logger.exception(
                "Secondary database connection check failed."
            )

            secondary_status = "disconnected"

    return success_response(
        {
            "primary_database": primary_status,

            "secondary_database": secondary_status,

            "multiple_db": bool(MULTIPLE_DB)
        }
    )


# ============================================================
# REGISTER WEBSITE API ROUTES
# ============================================================

def setup_website_api(app):
    """
    Register Website API routes.

    IMPORTANT:
        This function must be called before
        aiohttp AppRunner.setup().

    Your existing bot.py already calls:

        web_app = await web_server()
        setup_website_api(web_app)
        app = web.AppRunner(web_app)

    So bot.py does not need to be changed.
    """

    # Prevent accidental duplicate registration.
    if getattr(
        app,
        "_chitrobari_website_api_registered",
        False
    ):
        logger.warning(
            "Website API is already registered."
        )

        return

    # -----------------------------------------------
    # Add authentication middleware
    # -----------------------------------------------

    app.middlewares.append(
        website_auth
    )

    # -----------------------------------------------
    # Public Website API routes
    # -----------------------------------------------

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

    # -----------------------------------------------
    # Read-only API:
    # No PATCH route.
    # No DELETE route.
    # No database modification route.
    # -----------------------------------------------

    app._chitrobari_website_api_registered = True

    logger.info(
        "=================================================="
    )

    logger.info(
        "CHITROBARI WEBSITE API REGISTERED"
    )

    logger.info(
        "Primary DB: Enabled"
    )

    logger.info(
        "Secondary DB: %s",
        "Enabled" if MULTIPLE_DB else "Disabled"
    )

    logger.info(
        "Catalogue API: /api/website/catalog"
    )

    logger.info(
        "Health API: /api/website/health"
    )

    logger.info(
        "Database Status API: /api/website/database-status"
    )

    logger.info(
        "Website API: READ ONLY"
    )

    logger.info(
        "Telegram Stream/Download routes: Left unchanged"
    )

    logger.info(
        "=================================================="
    )
