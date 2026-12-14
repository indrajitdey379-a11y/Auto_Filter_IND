
import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone

from info import LOG_CHANNEL, URL
from database.ia_filterdb import db2, get_file_details
from dreamxbotz.Bot import dreamxbotz
from dreamxbotz.util.file_properties import (
    get_hash,
    get_name,
    get_media_file_size,
)

logger = logging.getLogger(__name__)

TEMP_COLLECTION = db2["CHITROBARI_TEMP_LINKS"]

LINK_VALIDITY_SECONDS = 5 * 60 * 60
CLEANUP_INTERVAL_SECONDS = 60
RECORD_RETENTION_SECONDS = 24 * 60 * 60

_cleanup_task = None


async def ensure_temp_link_indexes():
    """Create MongoDB indexes for temporary links."""

    await TEMP_COLLECTION.create_index(
        "token",
        unique=True,
        name="chitrobari_temp_token_unique"
    )

    await TEMP_COLLECTION.create_index(
        "delete_at",
        expireAfterSeconds=0,
        name="chitrobari_temp_ttl"
    )

    await TEMP_COLLECTION.create_index(
        [
            ("expires_at", 1),
            ("cleanup_done", 1)
        ],
        name="chitrobari_temp_cleanup"
    )


async def create_temporary_link(file_id: str, action: str):
    """
    Find the selected file in the existing Auto-Filter MongoDB
    and send a temporary copy to LOG_CHANNEL.
    """

    if not isinstance(file_id, str):
        raise ValueError("Invalid file ID.")

    file_id = file_id.strip()

    if not file_id or len(file_id) > 500:
        raise ValueError("Invalid file ID.")

    if action not in ("stream", "download"):
        raise ValueError("Invalid action.")

    if not LOG_CHANNEL:
        raise RuntimeError("LOG_CHANNEL is not configured.")

    if not URL:
        raise RuntimeError("Bot URL is not configured.")

    # Search using the existing Auto-Filter retrieval function.
    # This checks the configured Primary/Secondary MongoDB setup.
    files = await get_file_details(file_id)

    if not files:
        raise FileNotFoundError(
            "Selected file was not found in MongoDB."
        )

    selected = files[0]

    stored_file_id = getattr(selected, "file_id", None)

    if not stored_file_id:
        raise ValueError("Stored Telegram file ID is missing.")

    await ensure_temp_link_indexes()

    # Same method already used by the existing Auto-Filter
    # Stream Link feature in plugins/pmfilter.py.
    copied_message = await dreamxbotz.send_cached_media(
        chat_id=LOG_CHANNEL,
        file_id=stored_file_id
    )

    if not copied_message or not copied_message.id:
        raise RuntimeError(
            "Could not send media to LOG_CHANNEL."
        )

    secure_hash = get_hash(copied_message)

    if not secure_hash:
        try:
            await dreamxbotz.delete_messages(
                LOG_CHANNEL,
                copied_message.id
            )
        except Exception:
            logger.exception(
                "Failed to delete temporary copy after hash error."
            )

        raise RuntimeError(
            "Could not generate media hash."
        )

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(
        seconds=LINK_VALIDITY_SECONDS
    )
    delete_at = expires_at + timedelta(
        seconds=RECORD_RETENTION_SECONDS
    )

    file_name = (
        get_name(copied_message)
        or getattr(selected, "file_name", None)
        or "ChitroBari Media"
    )

    file_size = get_media_file_size(copied_message)

    token = secrets.token_urlsafe(32)

    document = {
        "token": token,
        "file_id": str(stored_file_id),
        "action": action,
        "chat_id": int(LOG_CHANNEL),
        "message_id": int(copied_message.id),
        "file_name": file_name,
        "file_size": int(file_size or 0),
        "secure_hash": secure_hash,
        "created_at": now,
        "expires_at": expires_at,
        "delete_at": delete_at,
        "cleanup_done": False,
    }

    try:
        await TEMP_COLLECTION.insert_one(document)

    except Exception:
        logger.exception(
            "Failed to save temporary link record."
        )

        try:
            await dreamxbotz.delete_messages(
                LOG_CHANNEL,
                copied_message.id
            )
        except Exception:
            logger.exception(
                "Failed to delete orphaned LOG_CHANNEL message."
            )

        raise RuntimeError(
            "Could not save temporary link in MongoDB."
        )

    generated_url = (
        f"{URL.rstrip('/')}/temp/{token}"
    )

    return {
        "url": generated_url,
        "action": action,
        "fileName": file_name,
        "expiresAt": expires_at.isoformat(),
        "validForSeconds": LINK_VALIDITY_SECONDS,
    }


async def get_temporary_link(token: str):
    """Return a temporary link only while it is valid."""

    if not token or len(token) > 200:
        return None

    now = datetime.now(timezone.utc)

    return await TEMP_COLLECTION.find_one({
        "token": token,
        "expires_at": {
            "$gt": now
        }
    })


async def cleanup_expired_temp_links():
    """
    Remove expired temporary copies from LOG_CHANNEL.
    MongoDB TTL removes their records later.
    """

    while True:
        try:
            now = datetime.now(timezone.utc)

            cursor = TEMP_COLLECTION.find({
                "expires_at": {
                    "$lte": now
                },
                "cleanup_done": {
                    "$ne": True
                }
            }).limit(100)

            async for record in cursor:
                chat_id = record.get("chat_id")
                message_id = record.get("message_id")

                try:
                    if chat_id and message_id:
                        await dreamxbotz.delete_messages(
                            int(chat_id),
                            int(message_id)
                        )

                    await TEMP_COLLECTION.update_one(
                        {"_id": record["_id"]},
                        {
                            "$set": {
                                "cleanup_done": True,
                                "cleaned_at": datetime.now(
                                    timezone.utc
                                )
                            }
                        }
                    )

                    logger.info(
                        "Temporary media deleted: %s",
                        message_id
                    )

                except Exception:
                    logger.exception(
                        "Temporary media cleanup failed: %s",
                        message_id
                    )

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception(
                "Temporary link cleanup worker error."
            )

        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


def start_temp_link_cleanup():
    """Start the cleanup worker once."""

    global _cleanup_task

    if _cleanup_task and not _cleanup_task.done():
        return _cleanup_task

    _cleanup_task = asyncio.create_task(
        cleanup_expired_temp_links()
    )

    return _cleanup_task
