
import logging
from datetime import datetime, timezone

from database.ia_filterdb import db2, unpack_new_file_id

logger = logging.getLogger(__name__)

MAPPING_COLLECTION = db2["CHITROBARI_TELEGRAM_MAPPINGS"]


async def ensure_mapping_indexes():
    """
    Create indexes for Telegram source message mappings.
    """

    await MAPPING_COLLECTION.create_index(
        "file_id",
        unique=True,
        name="chitrobari_mapping_file_id"
    )

    await MAPPING_COLLECTION.create_index(
        [
            ("chat_id", 1),
            ("message_id", 1)
        ],
        name="chitrobari_mapping_message"
    )


async def save_message_mapping(
    telegram_file_id: str,
    chat_id: int,
    message_id: int
) -> bool:
    """
    Save the original Telegram chat and message IDs
    against the compact ChitroBari file ID.
    """

    if not telegram_file_id:
        logger.warning("Mapping skipped: Telegram file ID is missing.")
        return False

    if not chat_id or not message_id:
        logger.warning("Mapping skipped: chat_id or message_id is missing.")
        return False

    try:
        compact_file_id, _ = unpack_new_file_id(
            telegram_file_id
        )

        document = {
            "file_id": compact_file_id,
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "updated_at": datetime.now(timezone.utc),
        }

        await MAPPING_COLLECTION.update_one(
            {
                "file_id": compact_file_id
            },
            {
                "$set": document,
                "$setOnInsert": {
                    "created_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

        return True

    except Exception:
        logger.exception(
            "Could not save Telegram message mapping."
        )
        return False


async def get_message_mapping(file_id: str):
    """
    Find original Telegram message information
    using the compact ChitroBari file ID.
    """

    if not file_id:
        return None

    try:
        return await MAPPING_COLLECTION.find_one(
            {
                "file_id": str(file_id)
            },
            {
                "_id": 0,
                "file_id": 1,
                "chat_id": 1,
                "message_id": 1,
                "created_at": 1,
                "updated_at": 1,
            }
        )

    except Exception:
        logger.exception(
            "Could not retrieve Telegram message mapping."
        )
        return None
