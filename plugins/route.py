
from aiohttp import web
import re
import math
import logging
import secrets
import mimetypes

from aiohttp.http_exceptions import BadStatusLine

from dreamxbotz.Bot import multi_clients, work_loads
from dreamxbotz.server.exceptions import FIleNotFound, InvalidHash
from dreamxbotz.util.custom_dl import ByteStreamer
from dreamxbotz.util.render_template import render_page

from database.temporary_links import get_temporary_link

import info

logger = logging.getLogger(__name__)

routes = web.RouteTableDef()


@routes.get("/favicon.ico")
async def favicon_route_handler(request):
    return web.FileResponse(
        "dreamxbotz/template/favicon.ico"
    )


@routes.get("/", allow_head=True)
async def root_route_handler(request):
    return web.json_response("dreamxbotz")


# ============================================================
# EXISTING WATCH PAGE
# ============================================================

@routes.get(r"/watch/{path:\S+}", allow_head=True)
async def watch_handler(request: web.Request):
    try:
        path = request.match_info["path"]

        match = re.search(
            r"^([a-zA-Z0-9_-]{6})(\d+)$",
            path
        )

        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id_match = re.search(
                r"(\d+)(?:/\S+)?",
                path
            )

            if not id_match:
                raise web.HTTPNotFound(text="Not found")

            id = int(id_match.group(1))
            secure_hash = request.rel_url.query.get("hash")

        return web.Response(
            text=await render_page(id, secure_hash),
            content_type="text/html"
        )

    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)

    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)

    except (
        AttributeError,
        BadStatusLine,
        ConnectionResetError
    ):
        pass

    except Exception as e:
        logger.exception("Watch page error")
        raise web.HTTPInternalServerError(text=str(e))


# ============================================================
# EXISTING DOWNLOAD PAGE
# ============================================================

@routes.get(r"/download/{path:\S+}", allow_head=True)
async def download_page_handler(request: web.Request):
    try:
        path = request.match_info["path"]

        id_match = re.search(
            r"(\d+)(?:/\S+)?",
            path
        )

        if not id_match:
            raise web.HTTPNotFound(text="Not found")

        id = int(id_match.group(1))
        secure_hash = request.rel_url.query.get("hash")

        return web.Response(
            text=await render_page(
                id,
                secure_hash,
                force_download=True
            ),
            content_type="text/html"
        )

    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)

    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)

    except Exception as e:
        logger.exception("Download page error")
        raise web.HTTPInternalServerError(text=str(e))


# ============================================================
# CHITROBARI TEMPORARY STREAM / DOWNLOAD
# ============================================================

@routes.get(
    r"/temp/{token:[a-zA-Z0-9_-]+}",
    allow_head=True
)
async def temporary_stream_handler(request: web.Request):
    """
    Website temporary URL:
    /temp/{token}

    Token -> MongoDB -> LOG_CHANNEL message
    """

    token = request.match_info.get("token", "")

    try:
        record = await get_temporary_link(token)

        if not record:
            raise web.HTTPNotFound(
                text="This temporary link has expired or is invalid."
            )

        action = record.get("action")

        if action not in ("stream", "download"):
            raise web.HTTPForbidden(
                text="Invalid temporary link action."
            )

        chat_id = record.get("chat_id")
        message_id = record.get("message_id")
        secure_hash = record.get("secure_hash")

        if not chat_id or not message_id or not secure_hash:
            raise web.HTTPNotFound(
                text="Temporary media information is unavailable."
            )

        return await media_streamer(
            request=request,
            id=int(message_id),
            secure_hash=str(secure_hash),
            chat_id=int(chat_id),
            force_download=(action == "download")
        )

    except web.HTTPException:
        raise

    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)

    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)

    except Exception:
        logger.exception(
            "Temporary media streaming failed."
        )

        raise web.HTTPInternalServerError(
            text="Unable to stream this temporary media."
        )


# ============================================================
# EXISTING GENERAL STREAM ROUTE
# ============================================================

@routes.get(r"/{path:\S+}", allow_head=True)
async def stream_handler(request: web.Request):
    try:
        path = request.match_info["path"]

        match = re.search(
            r"^([a-zA-Z0-9_-]{6})(\d+)$",
            path
        )

        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id_match = re.search(
                r"(\d+)(?:/\S+)?",
                path
            )

            if not id_match:
                raise web.HTTPNotFound(text="Not found")

            id = int(id_match.group(1))
            secure_hash = request.rel_url.query.get("hash")

        return await media_streamer(
            request,
            id,
            secure_hash
        )

    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)

    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)

    except web.HTTPNotFound:
        raise

    except (
        AttributeError,
        BadStatusLine,
        ConnectionResetError
    ):
        pass

    except Exception as e:
        logger.exception("General stream route error")
        raise web.HTTPInternalServerError(text=str(e))


# ============================================================
# STREAMER CACHE
# ============================================================

class_cache = {}


# ============================================================
# MEDIA STREAMER
# ============================================================

async def media_streamer(
    request: web.Request,
    id: int,
    secure_hash: str,
    chat_id: int = None,
    force_download: bool = False
):
    range_header = request.headers.get("Range", 0)

    if not work_loads:
        raise web.HTTPServiceUnavailable(
            text="No streaming client is available."
        )

    index = min(
        work_loads,
        key=work_loads.get
    )

    faster_client = multi_clients[index]

    if info.MULTI_CLIENT:
        logger.info(
            "Client %s is now serving %s",
            index,
            request.remote
        )

    # Existing links use BIN_CHANNEL.
    # Temporary links use LOG_CHANNEL.
    source_chat_id = (
        int(chat_id)
        if chat_id is not None
        else int(info.BIN_CHANNEL)
    )

    cache_key = (
        faster_client,
        source_chat_id
    )

    if cache_key in class_cache:
        tg_connect = class_cache[cache_key]
    else:
        tg_connect = ByteStreamer(
            faster_client,
            chat_id=source_chat_id
        )

        class_cache[cache_key] = tg_connect

    file_id = await tg_connect.get_file_properties(id)

    if not secure_hash or file_id.unique_id[:6] != secure_hash:
        logger.warning(
            "Invalid hash for message ID %s in channel %s",
            id,
            source_chat_id
        )
        raise InvalidHash

    file_size = file_id.file_size

    if range_header:
        try:
            from_bytes, until_bytes = (
                range_header.replace("bytes=", "").split("-")
            )

            from_bytes = int(from_bytes)

            until_bytes = (
                int(until_bytes)
                if until_bytes
                else file_size - 1
            )

        except (ValueError, TypeError):
            return web.Response(
                status=416,
                body="416: Invalid Range",
                headers={
                    "Content-Range": f"bytes */{file_size}"
                }
            )

    else:
        from_bytes = request.http_range.start or 0

        until_bytes = (
            request.http_range.stop or file_size
        ) - 1

    if (
        until_bytes >= file_size
        or from_bytes < 0
        or until_bytes < from_bytes
    ):
        return web.Response(
            status=416,
            body="416: Range not satisfiable",
            headers={
                "Content-Range": f"bytes */{file_size}"
            }
        )

    chunk_size = 1024 * 1024

    until_bytes = min(
        until_bytes,
        file_size - 1
    )

    offset = (
        from_bytes - (from_bytes % chunk_size)
    )

    first_part_cut = from_bytes - offset

    last_part_cut = (
        until_bytes % chunk_size
    ) + 1

    req_length = (
        until_bytes - from_bytes + 1
    )

    part_count = (
        math.ceil((until_bytes + 1) / chunk_size)
        - math.floor(offset / chunk_size)
    )

    body = tg_connect.yield_file(
        file_id,
        index,
        offset,
        first_part_cut,
        last_part_cut,
        part_count,
        chunk_size
    )

    mime_type = file_id.mime_type
    file_name = file_id.file_name

    if mime_type:
        if not file_name:
            try:
                file_name = (
                    f"{secrets.token_hex(2)}."
                    f"{mime_type.split('/')[1]}"
                )
            except (
                IndexError,
                AttributeError
            ):
                file_name = (
                    f"{secrets.token_hex(2)}.unknown"
                )

    else:
        if file_name:
            mime_type = (
                mimetypes.guess_type(file_name)[0]
                or "application/octet-stream"
            )
        else:
            mime_type = "application/octet-stream"
            file_name = (
                f"{secrets.token_hex(2)}.unknown"
            )

    disposition = (
        "attachment"
        if force_download
        else "inline"
    )

    resp_headers = {
        "Content-Type": mime_type,
        "Content-Length": str(req_length),
        "Content-Disposition": (
            f'{disposition}; filename="{file_name}"'
        ),
        "Accept-Ranges": "bytes",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "Range, Content-Type",
        "Access-Control-Expose-Headers": (
            "Content-Length, Content-Range, Accept-Ranges"
        ),
    }

    if range_header:
        resp_headers["Content-Range"] = (
            f"bytes {from_bytes}-{until_bytes}/{file_size}"
        )

    return web.Response(
        status=206 if range_header else 200,
        body=body,
        headers=resp_headers
    )
