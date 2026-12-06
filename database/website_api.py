
import hmac
import os
import re

from aiohttp import web
from info import COLLECTION_NAME
from database.ia_filterdb import db

API_KEY = os.environ.get("WEBSITE_API_KEY", "").strip()
collection = db[COLLECTION_NAME]


@web.middleware
async def website_auth(request, handler):
    # Normal streaming and download routes remain public
    if not request.path.startswith("/api/website/"):
        return await handler(request)

    if not API_KEY:
        return web.json_response(
            {"error": "Website API is not configured"},
            status=503
        )

    supplied = request.headers.get("X-API-Key", "")

    if not hmac.compare_digest(supplied, API_KEY):
        return web.json_response(
            {"error": "Unauthorized"},
            status=401
        )

    return await handler(request)

async def catalog(request):
    try:
        limit = min(max(int(request.query.get("limit", 20)), 1), 100)
        after = request.query.get("after", "").strip()
        query = request.query.get("q", "").strip()

        mongo_filter = {}

        if after:
            mongo_filter["_id"] = {"$gt": after}

        if query:
            mongo_filter["file_name"] = {
                "$regex": re.escape(query),
                "$options": "i"
            }

        cursor = (
            collection.find(
                mongo_filter,
                {
                    "_id": 1,
                    "file_name": 1,
                    "file_size": 1,
                    "file_type": 1,
                    "mime_type": 1,
                    "caption": 1,
                    "cover": 1
                }
            )
            .sort("_id", 1)
            .limit(limit + 1)
        )

        files = await cursor.to_list(length=limit + 1)

        has_more = len(files) > limit
        files = files[:limit]

        next_cursor = files[-1]["_id"] if has_more and files else None

        for item in files:
            item["file_id"] = item.pop("_id")

        return web.json_response({
            "success": True,
            "files": files,
            "next_cursor": next_cursor,
            "has_more": has_more
        })

    except Exception:
        return web.json_response(
            {"error": "Catalog request failed"},
            status=500
        )


async def rename_media(request):
    try:
        file_id = request.match_info["file_id"]
        data = await request.json()

        new_name = str(data.get("file_name", "")).strip()

        if not new_name or len(new_name) > 500:
            return web.json_response(
                {"error": "Invalid file name"},
                status=400
            )

        result = await collection.update_one(
            {"_id": file_id},
            {"$set": {"file_name": new_name}}
        )

        if result.matched_count == 0:
            return web.json_response(
                {"error": "Media not found"},
                status=404
            )

        return web.json_response({
            "success": True,
            "message": "Media renamed"
        })

    except Exception:
        return web.json_response(
            {"error": "Rename failed"},
            status=500
        )


async def delete_media(request):
    try:
        data = await request.json()
        ids = data.get("file_ids", [])

        if not isinstance(ids, list) or not ids or len(ids) > 500:
            return web.json_response(
                {"error": "Provide 1 to 500 file IDs"},
                status=400
            )

        ids = list(dict.fromkeys(
            str(item).strip() for item in ids if item
        ))

        if not ids:
            return web.json_response(
                {"error": "No valid file IDs"},
                status=400
            )

        result = await collection.delete_many({
            "_id": {"$in": ids}
        })

        return web.json_response({
            "success": True,
            "deleted_count": result.deleted_count
        })

    except Exception:
        return web.json_response(
            {"error": "Delete failed"},
            status=500
        )


def setup_website_api(app):
    app.middlewares.append(website_auth)

    app.router.add_get("/api/website/catalog", catalog)
    app.router.add_patch(
        "/api/website/media/{file_id}",
        rename_media
    )
    app.router.add_delete(
        "/api/website/media",
        delete_media
    )
