
import logging

from aiohttp import web

from database.temporary_links import create_temporary_link


logger = logging.getLogger(__name__)


async def create_temporary_link_api(request: web.Request):
    """
    Website API:
    POST /api/website/temporary-link

    Request:
    {
        "fileId": "MongoDB indexed file ID",
        "action": "stream"
    }
    """

    try:
        if not request.can_read_body:
            return web.json_response(
                {
                    "success": False,
                    "message": "Request body is required."
                },
                status=400
            )

        try:
            payload = await request.json()

        except Exception:
            return web.json_response(
                {
                    "success": False,
                    "message": "Invalid JSON request."
                },
                status=400
            )

        if not isinstance(payload, dict):
            return web.json_response(
                {
                    "success": False,
                    "message": "Invalid request format."
                },
                status=400
            )

        file_id = payload.get("fileId")
        action = payload.get("action")

        if not isinstance(file_id, str) or not file_id.strip():
            return web.json_response(
                {
                    "success": False,
                    "message": "File ID is required."
                },
                status=400
            )

        if action not in ("stream", "download"):
            return web.json_response(
                {
                    "success": False,
                    "message": "Action must be stream or download."
                },
                status=400
            )

        result = await create_temporary_link(
            file_id=file_id,
            action=action
        )

        return web.json_response(
            {
                "success": True,
                "url": result["url"],
                "action": result["action"],
                "fileName": result["fileName"],
                "expiresAt": result["expiresAt"],
                "validForSeconds": result["validForSeconds"],
            },
            status=200
        )

    except FileNotFoundError:
        return web.json_response(
            {
                "success": False,
                "message": "Selected file was not found in MongoDB."
            },
            status=404
        )

    except ValueError as error:
        return web.json_response(
            {
                "success": False,
                "message": str(error)
            },
            status=400
        )

    except Exception:
        logger.exception(
            "Website temporary-link generation failed."
        )

        return web.json_response(
            {
                "success": False,
                "message": "Temporary link generation failed."
            },
            status=500
        )


def setup_temporary_api(app: web.Application):
    """
    Register the temporary-link API route.
    """

    if getattr(
        app,
        "_chitrobari_temporary_api_registered",
        False
    ):
        logger.warning(
            "Temporary API already registered."
        )
        return

    app.router.add_post(
        "/api/website/temporary-link",
        create_temporary_link_api
    )

    app._chitrobari_temporary_api_registered = True

    logger.info(
        "CHITROBARI TEMPORARY LINK API REGISTERED."
    )
