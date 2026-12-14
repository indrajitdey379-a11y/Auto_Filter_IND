
import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone

from info import LOG_CHANNEL, URL
from database.ia_filterdb import db2, get_file_details
from dreamxbotz.Bot import dreamxbotz
from dreamxbotz.util.file_properties import get_hash, get_name


logger = logging.getLogger(__name__)

TEMP_COLLECTION = db2["CHITROBARI_TEMP_LINKS"]

LINK_VALIDITY_SECONDS = 5 * 60 * 60
CLEANUP_INTERVAL_SECONDS = 60
RECORD_RETENTION_SECONDS = 24 * 60 * 60

_cleanup_task = None


async def ensure_temp_link_indexes():
    """
    Create indexes for temporary link records.
    """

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


async def create_temporary_link(
    file_id: str,
    action: str
):
    """
    Copy a MongoDB indexed file into LOG_CHANNEL
    and create a five-hour temporary URL.
    """

    if not isinstance(file_id, str):
        raise ValueError("Invalid file ID.")

    file_id = file_id.strip()

    if not file_id or len(file_id) > 500:
        raise ValueError("Invalid file ID.")

    if action not in ("stream", "download"):
        raise ValueError("Invalid link action.")

    if not LOG_CHANNEL:
        raise RuntimeError("LOG_CHANNEL is not configured.")

    if not URL:
        raise RuntimeError("Bot public URL is not configured.")

    await ensure_temp_link_indexes()

    # Search both Primary and Secondary databases
    # through the existing database retrieval function.
    files = await get_file_details(file_id)

    if not files:
        raise FileNotFoundError(
            "The requested file was not found in MongoDB."
        )

    selected = files[0]

    stored_file_id = getattr(
        selected,
        "file_id",
        None
    )

    if not stored_file_id:
        raise ValueError(
            "MongoDB file ID is missing."
        )

    # Use the same cached-media method already used
    # by the existing Auto-Filter stream-link feature.
    copied_message = await dreamxbotz.send_cached_media(
        chat_id=LOG_CHANNEL,
        file_id=stored_file_id
    )

    if not copied_message or not copied_message.id:
        raise RuntimeError(
            "Could not copy the file into LOG_CHANNEL."
        )

    token = secrets.token_urlsafe(32)

    now = datetime.now(timezone.utc)

    expires_at = now + timedelta(
        seconds=LINK_VALIDITY_SECONDS
    )

    delete_at = expires_at + timedelta(
        seconds=RECORD_RETENTION_SECONDS
    )

    file_name = get_name(copied_message) or getattr(
        selected,
        "file_name",
        "ChitroBari Media"
    )

    secure_hash = get_hash(copied_message)

    if not secure_hash:
        try:
            await dreamxbotz.delete_messages(
                LOG_CHANNEL,
                [copied_message.id]
            )
        except Exception:
            logger.exception(
                "Could not delete temporary message after hash failure."
            )

        raise RuntimeError(
            "Could not identify the copied Telegram media."
        )

    document = {
        "token": token,
        "file_id": str(stored_file_id),
        "action": action,
        "chat_id": int(LOG_CHANNEL),
        "message_id": int(copied_message.id),
        "file_name": file_name,
        "secure_hash": secure_hash,
        "file_size": int(
            getattr(copied_message, "document", None).file_size
            if getattr(copied_message, "document", None)
            else getattr(
                getattr(copied_message, "video", None),
                "file_size",
                0
            ) or 0
        ),
        "created_at": now,
        "expires_at": expires_at,
        "delete_at": delete_at,
        "cleanup_done": False,
    }

    try:
        await TEMP_COLLECTION.insert_one(document)

    except Exception:
        logger.exception(
            "Could not save temporary link record."
        )

        try:
            await dreamxbotz.delete_messages(
                LOG_CHANNEL,
                [copied_message.id]
            )
        except Exception:
            logger.exception(
                "Could not remove orphaned LOG_CHANNEL message."
            )

        raise RuntimeError(
            "Could not save the temporary link."
        )

    base_url = URL.rstrip("/")

    generated_url = (
        f"{base_url}/temp/{token}"
    )

    return {
        "url": generated_url,
        "action": action,
        "fileName": file_name,
        "expiresAt": expires_at.isoformat(),
        "validForSeconds": LINK_VALIDITY_SECONDS,
    }


async def get_temporary_link(token: str):
    """
    Retrieve an active temporary link record.
    Expired records are never served.
    """

    if not token or len(token) > 200:
        return None

    now = datetime.now(timezone.utc)

    record = await TEMP_COLLECTION.find_one({
        "token": token,
        "expires_at": {
            "$gt": now
        }
    })

    return record


async def cleanup_expired_temp_links():
    """
    Delete expired Telegram copies from LOG_CHANNEL.

    MongoDB TTL deletion is delayed by 24 hours
    so this worker gets time to remove channel messages.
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
                            [int(message_id)]
                        )

                    await TEMP_COLLECTION.update_one(
                        {
                            "_id": record["_id"]
                        },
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
                        "Temporary Telegram message cleaned: %s",
                        message_id
                    )

                except Exception:
                    logger.exception(
                        "Temporary message cleanup failed: %s",
                        message_id
                    )

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception(
                "Temporary link cleanup worker failed."
            )

        await asyncio.sleep(
            CLEANUP_INTERVAL_SECONDS
        )


def start_temp_link_cleanup():
    """
    Start the cleanup worker once.
    """

    global _cleanup_task

    if _cleanup_task and not _cleanup_task.done():
        return _cleanup_task

    _cleanup_task = asyncio.create_task(
        cleanup_expired_temp_links()
    )

    return _cleanup_task
