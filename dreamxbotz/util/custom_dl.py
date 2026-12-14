
# Thanks @dreamxbotz for helping in this journey

import asyncio
import logging
from info import BIN_CHANNEL
from typing import Dict, Union

from dreamxbotz.Bot import work_loads
from pyrogram import Client, utils, raw
from .file_properties import get_file_ids
from pyrogram.session import Session, Auth
from pyrogram.errors import AuthBytesInvalid
from dreamxbotz.server.exceptions import FIleNotFound
from pyrogram.file_id import FileId, FileType, ThumbnailSource

logger = logging.getLogger(__name__)


class ByteStreamer:
    def __init__(
        self,
        client: Client,
        chat_id: int = None
    ):
        """
        A custom class that streams Telegram media.

        Args:
            client: Telegram client used for streaming.
            chat_id: Channel containing the media messages.
                     Defaults to BIN_CHANNEL.

        Existing usage remains compatible:
            ByteStreamer(client)

        Temporary channel usage:
            ByteStreamer(client, LOG_CHANNEL)
        """

        self.clean_timer = 30 * 60
        self.client: Client = client

        self.chat_id = (
            int(chat_id)
            if chat_id is not None
            else int(BIN_CHANNEL)
        )

        self.cached_file_ids: Dict[int, FileId] = {}

        asyncio.create_task(self.clean_cache())

    async def get_file_properties(self, id: int) -> FileId:
        """
        Return cached file properties or generate them
        from the selected Telegram channel.
        """

        if id not in self.cached_file_ids:
            await self.generate_file_properties(id)

            logger.debug(
                "Cached file properties for message ID %s in channel %s",
                id,
                self.chat_id
            )

        return self.cached_file_ids[id]

    async def generate_file_properties(self, id: int) -> FileId:
        """
        Generate Telegram FileId properties from
        the configured channel and message ID.
        """

        file_id = await get_file_ids(
            self.client,
            self.chat_id,
            id
        )

        logger.debug(
            "Generated file properties for message ID %s in channel %s",
            id,
            self.chat_id
        )

        if not file_id:
            logger.debug(
                "Message ID %s not found in channel %s",
                id,
                self.chat_id
            )
            raise FIleNotFound

        self.cached_file_ids[id] = file_id

        return self.cached_file_ids[id]

    async def generate_media_session(
        self,
        client: Client,
        file_id: FileId
    ) -> Session:
        """
        Generate the media session for the DC
        containing the Telegram media file.
        """

        media_session = client.media_sessions.get(
            file_id.dc_id,
            None
        )

        if media_session is None:

            if file_id.dc_id != await client.storage.dc_id():

                media_session = Session(
                    client,
                    file_id.dc_id,
                    await Auth(
                        client,
                        file_id.dc_id,
                        await client.storage.test_mode()
                    ).create(),
                    await client.storage.test_mode(),
                    is_media=True,
                )

                await media_session.start()

                for _ in range(6):

                    exported_auth = await client.invoke(
                        raw.functions.auth.ExportAuthorization(
                            dc_id=file_id.dc_id
                        )
                    )

                    try:
                        await media_session.send(
                            raw.functions.auth.ImportAuthorization(
                                id=exported_auth.id,
                                bytes=exported_auth.bytes
                            )
                        )
                        break

                    except AuthBytesInvalid:
                        logger.debug(
                            "Invalid authorization bytes for DC %s",
                            file_id.dc_id
                        )
                        continue

                else:
                    await media_session.stop()
                    raise AuthBytesInvalid

            else:

                media_session = Session(
                    client,
                    file_id.dc_id,
                    await client.storage.auth_key(),
                    await client.storage.test_mode(),
                    is_media=True,
                )

                await media_session.start()

            logger.debug(
                "Created media session for DC %s",
                file_id.dc_id
            )

            client.media_sessions[file_id.dc_id] = media_session

        else:
            logger.debug(
                "Using cached media session for DC %s",
                file_id.dc_id
            )

        return media_session

    @staticmethod
    async def get_location(
        file_id: FileId
    ) -> Union[
        raw.types.InputPhotoFileLocation,
        raw.types.InputDocumentFileLocation,
        raw.types.InputPeerPhotoFileLocation,
    ]:
        """
        Return the Telegram file location.
        """

        file_type = file_id.file_type

        if file_type == FileType.CHAT_PHOTO:

            if file_id.chat_id > 0:

                peer = raw.types.InputPeerUser(
                    user_id=file_id.chat_id,
                    access_hash=file_id.chat_access_hash
                )

            else:

                if file_id.chat_access_hash == 0:

                    peer = raw.types.InputPeerChat(
                        chat_id=-file_id.chat_id
                    )

                else:

                    peer = raw.types.InputPeerChannel(
                        channel_id=utils.get_channel_id(
                            file_id.chat_id
                        ),
                        access_hash=file_id.chat_access_hash,
                    )

            location = raw.types.InputPeerPhotoFileLocation(
                peer=peer,
                photo_id=file_id.media_id,
                big=(
                    file_id.thumbnail_source
                    == ThumbnailSource.CHAT_PHOTO_BIG
                ),
            )

        elif file_type == FileType.PHOTO:

            location = raw.types.InputPhotoFileLocation(
                id=file_id.media_id,
                access_hash=file_id.access_hash,
                file_reference=file_id.file_reference,
                thumb_size=file_id.thumbnail_size,
            )

        else:

            location = raw.types.InputDocumentFileLocation(
                id=file_id.media_id,
                access_hash=file_id.access_hash,
                file_reference=file_id.file_reference,
                thumb_size=file_id.thumbnail_size,
            )

        return location

    async def yield_file(
        self,
        file_id: FileId,
        index: int,
        offset: int,
        first_part_cut: int,
        last_part_cut: int,
        part_count: int,
        chunk_size: int,
    ):
        """
        Stream the requested file in chunks.
        """

        client = self.client

        work_loads[index] += 1

        logger.debug(
            "Starting file streaming with client %s",
            index
        )

        chunk_offset = offset // chunk_size

        try:

            current_part = 1

            async for chunk in client.stream_media(
                file_id.file_id,
                limit=part_count,
                offset=chunk_offset
            ):

                if part_count == 1:

                    yield chunk[
                        first_part_cut:last_part_cut
                    ]

                elif current_part == 1:

                    yield chunk[first_part_cut:]

                elif current_part == part_count:

                    yield chunk[:last_part_cut]

                else:

                    yield chunk

                current_part += 1

                if current_part > part_count:
                    break

        except (TimeoutError, AttributeError):
            pass

        except Exception as e:
            logger.error(
                "Exception in stream_media: %s",
                e,
                exc_info=True
            )
            pass

        finally:

            logger.debug(
                "Finished yielding file with %s parts.",
                current_part
            )

            work_loads[index] -= 1

    async def clean_cache(self) -> None:
        """
        Periodically clear cached file properties.
        """

        while True:

            await asyncio.sleep(self.clean_timer)

            self.cached_file_ids.clear()

            logger.debug(
                "Cleaned file properties cache for channel %s",
                self.chat_id
            )
