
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
MEDIA_CACHE_COLLECTION = db2["CHITROBARI_TEMP_MEDIA_CACHE"]

LINK_VALIDITY_SECONDS = 5 * 60 * 60
CACHE_VALIDITY_SECONDS = 5 * 60 * 60
CLEANUP_INTERVAL_SECONDS = 60
RECORD_RETENTION_SECONDS = 24 * 60 * 60

_cleanup_task = None
_file_locks = {}


async def ensure_temp_link_indexes():
    """Create required MongoDB indexes."""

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
        [("expires_at", 1), ("cleanup_done", 1)],
        name="chitrobari_temp_cleanup"
    )

    await MEDIA_CACHE_COLLECTION.create_index(
        "expires_at",
        name="chitrobari_media_cache_expiry"
    )


def get_file_lock(file_id):
    """Prevent duplicate copies for simultaneous requests."""

    if file_id not in _file_locks:
        _file_locks[file_id] = asyncio.Lock()

    return _file_locks[file_id]


async def delete_telegram_message(chat_id, message_id):
    """Delete a Telegram message safely."""

    if not chat_id or not message_id:
        return

    try:
        await dreamxbotz.delete_messages(
            int(chat_id),
            int(message_id)
        )
    except Exception as error:
        # Telegram may report that an already-deleted message
        # cannot be found. Log it and let cleanup continue.
        logger.warning(
            "Telegram message deletion issue (%s): %s",
            message_id,
            error
        )


async def get_or_create_media_copy(file_id, selected):
    """
    Reuse the existing LOG_CHANNEL copy for five hours.
    Create a new copy only if the previous cache has expired
    or its Telegram message is no longer available.
    """

    now = datetime.now(timezone.utc)

    cached = await MEDIA_CACHE_COLLECTION.find_one({
        "_id": file_id
    })

    if cached:
        cache_expiry = cached.get("expires_at")

        if cache_expiry and cache_expiry > now:
            try:
                message = await dreamxbotz.get_messages(
                    chat_id=LOG_CHANNEL,
                    message_ids=int(cached["message_id"])
                )

                if message and not getattr(message, "empty", False):
                    return {
                        "chat_id": int(LOG_CHANNEL),
                        "message_id": int(message.id),
                        "secure_hash": cached["secure_hash"],
                        "file_name": (
                            cached.get("file_name")
                            or get_name(message)
                            or getattr(selected, "file_name", None)
                            or "ChitroBari Media"
                        ),
                        "file_size": int(
                            cached.get("file_size")
                            or get_media_file_size(message)
                            or 0
                        )
                    }

            except Exception as error:
                logger.exception(
                    "Could not verify cached Telegram media."
                )

                raise RuntimeError(
                    "Could not verify cached Telegram media. "
                    "Please retry."
                ) from error

        # The cache expired or its Telegram message disappeared.
        # Remove the old copy before creating another one.
        await delete_telegram_message(
            cached.get("chat_id"),
            cached.get("message_id")
        )

        await MEDIA_CACHE_COLLECTION.delete_one({
            "_id": file_id
        })

    stored_file_id = getattr(selected, "file_id", None)

    if not stored_file_id:
        raise ValueError("Stored Telegram file ID is missing.")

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
        await delete_telegram_message(
            LOG_CHANNEL,
            copied_message.id
        )

        raise RuntimeError(
            "Could not generate media hash."
        )

    file_name = (
        get_name(copied_message)
        or getattr(selected, "file_name", None)
        or "ChitroBari Media"
    )

    file_size = int(
        get_media_file_size(copied_message) or 0
    )

    # Fixed expiry: five hours from the first copy creation.
    expires_at = now + timedelta(
        seconds=CACHE_VALIDITY_SECONDS
    )

    cache_document = {
        "_id": file_id,
        "chat_id": int(LOG_CHANNEL),
        "message_id": int(copied_message.id),
        "secure_hash": secure_hash,
        "file_name": file_name,
        "file_size": file_size,
        "created_at": now,
        "updated_at": now,
        "expires_at": expires_at,
    }

    await MEDIA_CACHE_COLLECTION.replace_one(
        {"_id": file_id},
        cache_document,
        upsert=True
    )

    return {
        "chat_id": int(LOG_CHANNEL),
        "message_id": int(copied_message.id),
        "secure_hash": secure_hash,
        "file_name": file_name,
        "file_size": file_size
    }


async def create_temporary_link(file_id: str, action: str):
    """Generate a temporary Stream or Download link."""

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

    await ensure_temp_link_indexes()

    files = await get_file_details(file_id)

    if not files:
        raise FileNotFoundError(
            "Selected file was not found in MongoDB."
        )

    selected = files[0]

    async with get_file_lock(file_id):
        media = await get_or_create_media_copy(
            file_id,
            selected
        )

    now = datetime.now(timezone.utc)

    expires_at = now + timedelta(
        seconds=LINK_VALIDITY_SECONDS
    )

    delete_at = expires_at + timedelta(
        seconds=RECORD_RETENTION_SECONDS
    )

    token = secrets.token_urlsafe(32)

    document = {
        "token": token,
        "file_id": file_id,
        "action": action,
        "chat_id": media["chat_id"],
        "message_id": media["message_id"],
        "secure_hash": media["secure_hash"],
        "file_name": media["file_name"],
        "file_size": media["file_size"],
        "created_at": now,
        "expires_at": expires_at,
        "delete_at": delete_at,
        "cleanup_done": False,
        "cache_managed": True,
    }

    await TEMP_COLLECTION.insert_one(document)

    generated_url = (
        f"{URL.rstrip('/')}/temp/{token}"
    )

    return {
        "url": generated_url,
        "action": action,
        "fileName": media["file_name"],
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
    Delete expired shared cache copies.
    Clean old individual copies without deleting
    messages still used by the shared cache.
    """

    while True:
        try:
            now = datetime.now(timezone.utc)

            # 1. Clean expired shared media cache.
            cursor = MEDIA_CACHE_COLLECTION.find({
                "expires_at": {
                    "$lte": now
                }
            }).limit(100)

            async for record in cursor:
                file_id = record.get("_id")
                chat_id = record.get("chat_id")
                message_id = record.get("message_id")

                try:
                    await delete_telegram_message(
                        chat_id,
                        message_id
                    )

                    await MEDIA_CACHE_COLLECTION.delete_one({
                        "_id": file_id,
                        "expires_at": {
                            "$lte": now
                        }
                    })

                    logger.info(
                        "Expired cached media cleaned: %s",
                        message_id
                    )

                except Exception:
                    logger.exception(
                        "Cached media cleanup failed: %s",
                        message_id
                    )

            # 2. Clean expired temporary-link records.
            # New cache-managed records must never delete
            # their shared Telegram message individually.
            old_cursor = TEMP_COLLECTION.find({
                "expires_at": {
                    "$lte": now
                },
                "cleanup_done": {
                    "$ne": True
                },
                "cache_managed": {
                    "$ne": True
                }
            }).limit(100)

            async for record in old_cursor:
                chat_id = record.get("chat_id")
                message_id = record.get("message_id")
                file_id = record.get("file_id")

                try:
                    # Some records created by the previous
                    # cache version may not have the marker.
                    # Check whether their message is still
                    # being used by the shared cache.
                    shared_cache = None

                    if file_id:
                        shared_cache = await MEDIA_CACHE_COLLECTION.find_one({
                            "_id": file_id,
                            "chat_id": chat_id,
                            "message_id": message_id
                        })

                    if not shared_cache:
                        await delete_telegram_message(
                            chat_id,
                            message_id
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

                except Exception:
                    logger.exception(
                        "Old temporary media cleanup failed: %s",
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
