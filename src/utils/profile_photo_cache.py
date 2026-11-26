import asyncio
import logging
import os
import re
import shutil
import tempfile
import uuid
from collections import OrderedDict
from typing import Awaitable, Callable

import resources.Environment as Env

# Where the photos are kept. Not the temp folder of the bot (constants.TEMP_DIR): the cleanup of
# that one deletes everything that is in it every time it runs
PROFILE_PHOTO_CACHE_DIR = os.path.join(
    tempfile.gettempdir(), "one_piece_bounty_bot_profile_photos"
)

# The photos that the cache keeps when Env.PROFILE_PHOTO_CACHE_SIZE isn't set. A photo is around
# 100 KB, so this is some 20 MB of disk
DEFAULT_MAX_ENTRIES = 200

# The name of the file of a cached photo: user id, photo id
_CACHED_FILE_NAME = re.compile(r"(\d+)_(\d+)\.jpg")


class ProfilePhotoCache:
    """
    A small cache, on disk, of the profile photos that were downloaded to draw the bounty posters.

    The poster of a user needs the profile photo of the user, and getting it from Telegram takes
    requests that are made one after the other (the photo is asked for in pieces, from the data
    center that has it, which can be another one than the bot's). A photo has an id that is a new
    one for every photo that the user sets, so a photo that is in the cache is never an old one:
    the second poster of a user (/status again, someone who replies to the same player with
    /status) is drawn from the file that is already here, without a single request.

    Not thread safe: it is used by the thread of the event loop only, like the bot's handlers.
    Keeps up to max_entries photos, the ones that were used the longest ago are deleted first.
    A max_entries of 0 is a cache that keeps nothing (the photos are downloaded every time)
    """

    def __init__(self, directory: str = PROFILE_PHOTO_CACHE_DIR, max_entries: int = None):
        self._directory = directory
        self._max_entries = DEFAULT_MAX_ENTRIES if max_entries is None else max_entries
        # (user id, photo id) -> path of the file; the one used the longest ago is the first
        self._entries: OrderedDict[tuple[int, int], str] = OrderedDict()
        # (user id, photo id) -> the download that is running, shared by the posters that need it
        self._downloads: dict[tuple[int, int], asyncio.Future] = {}
        self._loaded = False
        self._disabled = self._max_entries <= 0

    async def fetch_copy(
        self,
        user_id: int,
        photo_id: int,
        destination: str,
        download: Callable[[str], Awaitable[str | None]],
    ) -> tuple[str | None, bool]:
        """
        Puts a copy of a profile photo at a path: the one of the cache if the photo is in it,
        otherwise the one that is downloaded for that (and kept for the next time). A copy, so that
        what is done with the file (the poster library, the cleanup of the temp folder) can never
        take the photo away from the cache
        :param user_id: The id of the user that the photo is of
        :param photo_id: The id of the photo, as the user has it on Telegram
        :param destination: The path of the file to put the photo in
        :param download: Downloads the photo to the path it is given (not to be called by two at
        once for the same photo) and returns the path of the file, or None if there is no photo
        :return: The path of the file with the photo (the destination) or None if there is none,
        and whether it came from the cache, without a download
        :raises Exception: What the download raises
        """

        if self._disabled:
            return await download(destination), False

        self._load()
        if self._disabled:
            return await download(destination), False

        key = (user_id, photo_id)
        if self._copy_cached(key, destination):
            return destination, True

        # Not in the cache: someone else needing this very photo may be downloading it already
        download_task = self._downloads.get(key)
        if download_task is None:
            download_task = asyncio.ensure_future(self._download_and_keep(key, download))
            self._downloads[key] = download_task
            download_task.add_done_callback(
                lambda task, key=key: self._download_finished(key, task)
            )

        # Shielded: the download is shared, so the one that started it giving up (the handler that
        # was cancelled) must not take it from the others
        kept_path = await asyncio.shield(download_task)
        if kept_path is None:
            return None, False

        if self._copy_cached(key, destination):
            return destination, False

        # Taken out of the cache between the download and now (by the cleanup of the temp folder
        # of another bot using the same disk, say): the photo is downloaded once more, for this one
        return await download(destination), False

    def copy_cached(self, user_id: int, photo_id: int, destination: str) -> bool:
        """
        Puts a copy of a profile photo at a path, only if it is in the cache already (it is
        never downloaded here): what a poster can do while Telegram doesn't take any more
        requests of the bot (a flood wait)
        :param user_id: The id of the user that the photo is of
        :param photo_id: The id of the photo, as the user has it on Telegram
        :param destination: The path of the file to put the photo in
        :return: True if the photo was in the cache and is at the destination
        """

        if self._disabled:
            return False

        self._load()
        if self._disabled:
            return False

        return self._copy_cached((user_id, photo_id), destination)

    def _load(self) -> None:
        """
        Takes in what an earlier run of the bot left in the folder (the container may have
        been restarted, the folder with it not), and deletes the rest of what is there: the
        downloads that were not finished
        """

        if self._loaded:
            return

        self._loaded = True
        try:
            os.makedirs(self._directory, exist_ok=True)
            names = os.listdir(self._directory)
        except OSError as e:
            logging.warning(f"The profile photo cache is off, its folder isn't usable: {e}")
            self._disabled = True
            return

        found: list[tuple[float, tuple[int, int], str]] = []
        for name in names:
            path = os.path.join(self._directory, name)
            match = _CACHED_FILE_NAME.fullmatch(name)
            try:
                if match is None:
                    os.unlink(path)
                    continue

                found.append((os.stat(path).st_mtime, (int(match[1]), int(match[2])), path))
            except OSError:
                continue

        for _, key, path in sorted(found):
            self._entries[key] = path

        self._evict()

    def _copy_cached(self, key: tuple[int, int], destination: str) -> bool:
        """
        Copies a photo that is in the cache to a path
        :return: False if it is not there (it's forgotten if the file was taken away)
        """

        cached_path = self._entries.get(key)
        if cached_path is None:
            return False

        try:
            shutil.copyfile(cached_path, destination)
            # The use of the photo counts for the order the photos are deleted in, also for a
            # next run of the bot that finds them in the folder
            os.utime(cached_path)
        except FileNotFoundError:
            self._entries.pop(key, None)
            return False
        except OSError as e:
            logging.warning(f"Could not copy the cached profile photo {cached_path}: {e}")
            return False

        self._entries.move_to_end(key)
        return True

    async def _download_and_keep(
        self, key: tuple[int, int], download: Callable[[str], Awaitable[str | None]]
    ) -> str | None:
        """
        Downloads a photo into the folder of the cache and keeps it
        :return: The path of the photo in the cache, None if the download didn't give a photo
        """

        final_path = os.path.join(self._directory, f"{key[0]}_{key[1]}.jpg")
        partial_path = f"{final_path}.{uuid.uuid4().hex}.part"
        try:
            downloaded_path = await download(partial_path)
            if (
                downloaded_path is None
                or not os.path.isfile(downloaded_path)
                or os.path.getsize(downloaded_path) == 0
            ):
                return None

            os.replace(downloaded_path, final_path)
            self._entries[key] = final_path
            self._entries.move_to_end(key)
            self._evict()
            return final_path
        finally:
            # What is left of the download if it failed (nothing, if it was moved to its place)
            try:
                os.unlink(partial_path)
            except OSError:
                pass

    def _download_finished(self, key: tuple[int, int], task: asyncio.Future) -> None:
        self._downloads.pop(key, None)

        # Nobody may be waiting for it any more: its error is not "never retrieved" then
        if not task.cancelled():
            task.exception()

    def _evict(self) -> None:
        """Deletes the photos that were used the longest ago, over the maximum of the cache"""

        while len(self._entries) > self._max_entries:
            _, path = self._entries.popitem(last=False)
            try:
                os.unlink(path)
            except OSError:
                pass


_profile_photo_cache: ProfilePhotoCache | None = None


def get_profile_photo_cache() -> ProfilePhotoCache:
    """
    Gets the cache of the profile photos of the bot (see Env.PROFILE_PHOTO_CACHE_SIZE)
    :return: The cache
    """

    global _profile_photo_cache

    if _profile_photo_cache is None:
        try:
            max_entries = Env.PROFILE_PHOTO_CACHE_SIZE.get_int()
        except ValueError:
            logging.warning(
                f"PROFILE_PHOTO_CACHE_SIZE is not a number: using {DEFAULT_MAX_ENTRIES} photos"
            )
            max_entries = DEFAULT_MAX_ENTRIES

        _profile_photo_cache = ProfilePhotoCache(max_entries=max_entries)

    return _profile_photo_cache
