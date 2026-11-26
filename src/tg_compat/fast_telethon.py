"""
FastTelethon: how the bot uploads files to Telegram.

Telethon uploads a file in parts, one after the other, through the one connection that the bot has
to Telegram, and it doesn't send a part until Telegram has answered for the one before. For a big
file that is a lot of waiting: what a connection gives is limited by the time that a part takes to
go and come back, and by how much Telegram lets one connection do.

FastTelethon (https://gist.github.com/painor/7e74de80ae0c819d3e9abcf9989a8dd6, which is based on
the parallel_file_transfer.py of mautrix-telegram) opens more connections to the same data center,
with the authorization key that the bot has already, and sends the parts of the file through all of
them at the same time, one part at a time on each. How many: the gist's 20 for 100 MiB, which is
one for every 5 MiB of the file, up to a maximum. This is an implementation of that technique that
is made to be safe for a bot that does a lot of other things on its connection:

- Everything but the sending of the parts is Telethon's own upload_file (the reading of the file,
  the name and the extension, the md5 of the small files, the size checks, the InputFile that comes
  out), which is called with the biggest parts that Telegram takes (512 KB): a file that is not
  bigger than that, like a bounty poster, is a single request. The part requests are taken from it
  and sent through the connections
- A file of 5 MiB or less is not sent through new connections: making them takes longer than what
  they would save. It goes through the connection of the bot, the way it did before
- The connection of the bot sends parts while the new ones are being made, and then leaves them to
  the new ones, so that what the bot does for the other players (answers, edits...) is not queued
  behind the parts of a video
- The new connections are a help and nothing else. If one fails (it can't be made, it goes silent,
  it is closed), its part is sent through another one, and the connection of the bot is the last
  one, which fails the upload with the very error that Telethon would have given. A flood wait,
  which is about the account and not about a connection, is given as it is. If the new connections
  don't work for a few uploads in a row they are not tried for a while
- An upload that is cancelled (or times out) closes its connections before it ends

This only changes how the parts get to Telegram; what the callers get is what Telethon gives.
"""

import asyncio
import collections
import contextlib
import contextvars
import copy
import dataclasses
import logging
import math
import os
import time
from typing import Any, Callable

from telethon import TelegramClient, errors
from telethon.network import MTProtoSender
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER

logger = logging.getLogger(__name__)

# The size of the parts of a file, in KB: the biggest that Telegram takes. A file that is not
# bigger than this is a single request (a bounty poster is around a half of it)
PART_SIZE_KB = 512

# How much of a file each connection is for: one for every 5 MiB (the 20 for 100 MiB of the gist)
BYTES_PER_CONNECTION = 5 * 1024 * 1024

# The most connections, besides the one of the bot, that are open at the same time for all the
# uploads of the client (the 20 of the gist). Telegram answers with flood waits to too many
DEFAULT_MAX_CONNECTIONS = 20

# The seconds that making a connection may take. The upload goes on through the others meanwhile
CONNECT_TIMEOUT_SECONDS = 10

# The seconds that a part may take to go through one of the new connections. Telethon pings the
# connection of the bot to find out whether it is still there, and these are not pinged, so one
# that went silent would never be noticed otherwise
PART_TIMEOUT_SECONDS = 45

# The seconds that closing the connections may take
CLOSE_TIMEOUT_SECONDS = 5

# How many parts wait for a connection to be free, for each one: what is read of the file doesn't
# go far ahead of what is sent
QUEUED_PARTS_PER_CONNECTION = 2

# If the new connections don't do anything for this many uploads in a row (Telegram doesn't take
# them, the network doesn't let them through...), they are left out for PAUSE_SECONDS, and the
# uploads go the way that Telethon does them
FAILED_UPLOADS_TO_PAUSE = 3
PAUSE_SECONDS = 10 * 60

# The requests that carry the parts of a file
_PART_REQUESTS = (functions.upload.SaveFilePartRequest, functions.upload.SaveBigFilePartRequest)

# What Telegram answers when a connection didn't say which app it is from (see _send_new)
_NOT_INITED_ERRORS = tuple(
    getattr(errors, name) for name in ("ConnectionNotInitedError",) if hasattr(errors, name)
)

# Telegram's answers that are about the account, and not about the connection that got them
_FLOOD_ERRORS = tuple(
    getattr(errors, name)
    for name in (
        "FloodWaitError",
        "FloodPremiumWaitError",
        "SlowModeWaitError",
        "FloodTestPhoneWaitError",
    )
    if hasattr(errors, name)
)


def get_connection_count(size: int | None, max_connections: int = DEFAULT_MAX_CONNECTIONS) -> int:
    """
    Gets through how many connections a file is sent: one for every 5 MiB of it (20 for 100 MiB,
    the formula of the gist), at most max_connections
    :param size: The size of the file in bytes, None if it is not known
    :param max_connections: The most connections
    :return: The connections, 1 if the file is sent through the connection of the bot only
    """

    if not size or size <= 0:
        return 1

    return max(1, min(max_connections, math.ceil(size / BYTES_PER_CONNECTION)))


class _UpdatesSink:
    """
    What the new connections have as the queue of updates. They never ask for updates (they only
    send parts), but if Telegram sent one, Telethon would raise an error for every one of them on a
    queue that is not there. This takes it and throws it away
    """

    def put_nowait(self, item: Any) -> None:
        pass


_UPDATES_SINK = _UpdatesSink()


class _ConnectionBudget:
    """How many new connections may be open at the same time, for all the uploads of a client"""

    def __init__(self, maximum: int):
        self._maximum = max(0, maximum)
        self._used = 0

    def take(self, wanted: int) -> int:
        """
        Takes connections from the budget
        :param wanted: How many are wanted
        :return: How many were given (all of them, or what is left)
        """

        granted = max(0, min(wanted, self._maximum - self._used))
        self._used += granted
        return granted

    def give_back(self, count: int) -> None:
        """Gives connections back, when they are closed"""

        self._used = max(0, self._used - count)


class _ConnectionBreaker:
    """
    Leaves the new connections out when they don't work: a connection that Telegram doesn't take
    (or that the network of the host doesn't let through) would be made for every big upload, for
    nothing
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._failed_in_a_row = 0
        self._paused_until: float | None = None

    def is_paused(self) -> bool:
        """Whether the new connections are left out now"""

        if self._paused_until is None:
            return False

        if self._clock() < self._paused_until:
            return True

        # The pause is over: they are tried again, and if they fail once more it starts again
        self._paused_until = None
        self._failed_in_a_row = FAILED_UPLOADS_TO_PAUSE - 1
        return False

    def worked(self) -> None:
        """An upload sent parts through the new connections"""

        self._failed_in_a_row = 0
        self._paused_until = None

    def failed(self, reason: str) -> None:
        """An upload could not send any part through the new connections"""

        self._failed_in_a_row += 1
        if self._failed_in_a_row >= FAILED_UPLOADS_TO_PAUSE and self._paused_until is None:
            self._paused_until = self._clock() + PAUSE_SECONDS
            logger.warning(
                f"FastTelethon: the new connections failed {self._failed_in_a_row} uploads in a "
                f"row ({reason}). Files go through the connection of the bot only for the next "
                f"{PAUSE_SECONDS // 60} minutes"
            )


@dataclasses.dataclass(eq=False)
class _Part:
    """A part of a file that is to be sent"""

    request: Any
    index: int
    size: int


@dataclasses.dataclass(eq=False)
class _Lane:
    """
    One of the connections that parts go through: the one of the bot (number 0, with no sender of
    its own: Telethon sends through it), or one of the new ones
    """

    number: int
    is_main: bool
    sender: MTProtoSender | None = None
    task: asyncio.Task | None = None
    parts: int = 0
    lost: bool = False
    disconnected: bool = False
    # Whether the requests that it sends say which app they are from (see _send_new)
    says_app: bool = False


# The upload that the code that runs now is part of, if it is one that goes through connections
_active_pipeline: contextvars.ContextVar["_PartPipeline | None"] = contextvars.ContextVar(
    "fast_telethon_pipeline", default=None
)

# What is closing connections that nobody waits for (an upload that was cancelled). A reference, so
# that they are not collected before they are done
_background_tasks: set[asyncio.Task] = set()


async def _disconnect(sender: MTProtoSender) -> None:
    """Closes a connection. It never raises"""

    with contextlib.suppress(Exception):
        await sender.disconnect()


def _disconnect_later(sender: MTProtoSender | None) -> None:
    """Closes a connection without waiting for it: for where waiting is not possible (cancelled)"""

    if sender is None:
        return

    task = asyncio.ensure_future(_disconnect(sender))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _is_cancelling() -> bool:
    """Whether the task that runs now was asked to cancel (Python 3.11 and later can tell)"""

    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return cancelling is not None and cancelling() > 0


class _PartPipeline:
    """
    The parts of one upload on their way to Telegram through several connections.

    upload_file of Telethon makes the part requests one after the other, and each of them is given
    here (submit) instead of being sent. A part waits until a connection is free, and the upload
    goes on reading the file while the connections send: the request only waits when more parts
    than the connections can hold are waiting. When the file has no more parts, finish waits until
    all of them were sent.

    Everything runs on the event loop, so no state needs a lock: the changes are made between two
    awaits. Whoever waits for something to change does it with _wait_changed, and whoever changes
    something says so with _wake; the one that waits checks again what it was waiting for
    """

    def __init__(
        self,
        client: "FastTelegramClient",
        size_hint: int | None,
        budget: _ConnectionBudget,
        breaker: _ConnectionBreaker,
        max_connections: int,
    ):
        self._client = client
        self._size_hint = size_hint
        self._budget = budget
        self._breaker = breaker
        self._max_connections = max_connections

        # Whether it is known if the upload goes through new connections (when the first part
        # comes), and whether it does
        self._decided = False
        self._active = False

        self._queue: collections.deque[_Part] = collections.deque()
        self._in_flight = 0
        self._window = 1
        self._bytes = 0

        # The file has no more parts / the upload is over (or was cancelled) / what failed it
        self._finishing = False
        self._closed = False
        self._error: BaseException | None = None

        self._lanes: list[_Lane] = []
        self._granted = 0
        self._extra_connecting = 0
        self._extra_active = 0
        self._lost: list[BaseException] = []
        self._waiters: list[asyncio.Future] = []
        self._started_at = 0.0
        self._shut_down = False

    # ---------------------------------------------------------------------------------------------
    # What the client calls
    # ---------------------------------------------------------------------------------------------

    def accepts(self, request: Any) -> bool:
        """
        Says whether a part request goes through this pipeline. The first one decides whether the
        upload goes through new connections: if it doesn't, nothing here is used, and the requests
        are sent the way Telethon always does
        :param request: A part request
        :return: True if submit has to take it
        """

        if not self._decided:
            self._decided = True
            self._start(request)

        return self._active and not self._closed

    async def submit(self, request: Any) -> bool:
        """
        Takes a part request, which is sent through the first connection that is free. Waits only
        if too many parts are waiting already
        :param request: A part request
        :return: True, as the answer to a part that was saved
        :raises Exception: What made the upload fail (the part of before)
        """

        while True:
            if self._error is not None:
                raise self._error

            if len(self._queue) + self._in_flight < self._window:
                break

            await self._wait_changed()

        part = _Part(request, request.file_part, len(request.bytes))
        self._queue.append(part)
        self._bytes += part.size
        self._wake()
        return True

    async def finish(self) -> None:
        """
        Waits until every part was sent, and closes the connections
        :raises Exception: What made the upload fail
        """

        if not self._active:
            return

        self._finishing = True
        self._wake()
        while self._error is None and (self._queue or self._in_flight):
            await self._wait_changed()

        if self._error is not None:
            raise self._error

        await self._shut_down_connections()
        self._log_summary()

    async def abort(self) -> None:
        """Stops the upload and closes the connections: it failed, or it was cancelled"""

        if not self._active:
            return

        await self._shut_down_connections()

    # ---------------------------------------------------------------------------------------------
    # Starting
    # ---------------------------------------------------------------------------------------------

    def _start(self, first_request: Any) -> None:
        """
        Decides how the upload goes and, if it is through new connections, starts them. They
        connect in the background: the connection of the bot sends parts meanwhile
        :param first_request: The first part request of the upload
        """

        size = self._size_hint
        if isinstance(first_request, functions.upload.SaveBigFilePartRequest):
            # Big files say how many parts they have, and the first part is a whole one
            size = first_request.file_total_parts * len(first_request.bytes)

        wanted = get_connection_count(size, self._max_connections)
        if wanted <= 1:
            return

        if self._breaker.is_paused():
            logger.debug("FastTelethon: the new connections are left out for now")
            return

        granted = self._budget.take(wanted)
        if granted <= 0:
            logger.debug("FastTelethon: the other uploads have all the new connections")
            return

        self._granted = granted
        self._active = True
        self._started_at = time.monotonic()
        self._window = QUEUED_PARTS_PER_CONNECTION * (granted + 1)
        self._extra_connecting = granted

        logger.debug(f"FastTelethon: {size} bytes, {granted} new connection(s) are made")

        loop = asyncio.get_running_loop()
        main = _Lane(0, True)
        main.task = loop.create_task(self._guarded(self._work(main)))
        self._lanes.append(main)
        for number in range(1, granted + 1):
            lane = _Lane(number, False)
            lane.task = loop.create_task(self._guarded(self._run_new(lane)))
            self._lanes.append(lane)

    async def _connect_sender(self) -> MTProtoSender:
        """
        Makes a new connection to the data center that the bot is connected to, with the same
        authorization key (the way that the gist does it: Telegram takes any number of connections
        for a key)
        :return: The connected sender
        """

        client = self._client
        main = client._sender
        sender = MTProtoSender(
            main.auth_key,
            loggers=client._log,
            # No tries, no reconnecting: a connection that fails is given up, and the part that it
            # had goes through another one
            retries=0,
            delay=0,
            auto_reconnect=False,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            updates_queue=_UPDATES_SINK,
        )

        # What the connection of the bot knows of the clock and the salt of Telegram: the first
        # request doesn't need a round trip to be told. If they were wrong Telegram would say so,
        # and Telethon would send the request again
        with contextlib.suppress(AttributeError):
            sender._state.salt = main._state.salt
            sender._state.time_offset = main._state.time_offset

        connection = client._connection(
            client.session.server_address,
            client.session.port,
            client.session.dc_id,
            loggers=client._log,
            proxy=client._proxy,
            local_addr=client._local_addr,
        )

        try:
            await asyncio.wait_for(sender.connect(connection), CONNECT_TIMEOUT_SECONDS + 5)
        except BaseException:
            _disconnect_later(sender)
            raise

        return sender

    # ---------------------------------------------------------------------------------------------
    # The connections
    # ---------------------------------------------------------------------------------------------

    async def _guarded(self, coroutine: Any) -> None:
        """Runs what a connection does. What it didn't expect fails the upload, it is not lost"""

        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("FastTelethon: unexpected error")
            self._fail(error)

    async def _run_new(self, lane: _Lane) -> None:
        """Makes a new connection, and sends parts through it until there are no more"""

        try:
            lane.sender = await self._connect_sender()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            lane.lost = True
            self._extra_connecting -= 1
            self._lost.append(error)
            logger.debug(
                f"FastTelethon: connection {lane.number} could not be made: "
                f"{type(error).__name__}: {error}"
            )
            self._wake()
            return

        if self._closed:
            # The upload ended while it was being made
            lane.disconnected = True
            _disconnect_later(lane.sender)
            return

        self._extra_connecting -= 1
        self._extra_active += 1
        self._wake()
        await self._work(lane)

    def _may_work(self, lane: _Lane) -> bool:
        """
        Whether a connection takes parts. The new ones always do. The one of the bot only does it
        while there is no new one to do it (they are being made, or none is left), because it is
        also the connection that everything else the bot does goes through
        """

        if not lane.is_main:
            return True

        return self._extra_active == 0 or self._extra_connecting > 0

    async def _take(self, lane: _Lane) -> _Part | None:
        """
        Waits for a part for a connection
        :return: The part, None if the connection has nothing more to do
        """

        while True:
            if self._closed or self._error is not None or lane.lost:
                return None

            if self._queue and self._may_work(lane):
                part = self._queue.popleft()
                self._in_flight += 1
                return part

            # Nothing more is coming and nothing is on its way (a part that fails goes back to the
            # queue, so while one is on its way it may have work again)
            if self._finishing and not self._queue and self._in_flight == 0:
                return None

            await self._wait_changed()

    async def _work(self, lane: _Lane) -> None:
        """Sends parts through a connection, one after the other, until there are no more"""

        # What this sends doesn't go back to the pipeline
        _active_pipeline.set(None)

        while True:
            part = await self._take(lane)
            if part is None:
                return

            try:
                await self._send(lane, part)
            except asyncio.CancelledError:
                if self._closed or _is_cancelling():
                    raise

                # What a connection has on its way is cancelled when the connection is closed
                # under it: the part was not sent
                error = ConnectionError("The connection was closed while the part was on its way")
                self._handle_failure(lane, part, error)
                return
            except Exception as error:
                self._handle_failure(lane, part, error)
                return
            else:
                self._in_flight -= 1
                lane.parts += 1
                self._wake()

    async def _send(self, lane: _Lane, part: _Part) -> None:
        """
        Sends a part through a connection
        :raises Exception: What went wrong
        """

        if lane.is_main:
            # The way Telethon sends everything else: the flood waits, the internal errors of
            # Telegram that it repeats, the change of data center...
            result = await TelegramClient.__call__(self._client, part.request)
        else:
            result = await self._send_new(lane, part)

        if not result:
            raise RuntimeError(f"Failed to upload file part {part.index}.")

    async def _send_new(self, lane: _Lane, part: _Part) -> Any:
        """
        Sends a part through a new connection, which has the authorization key of the bot and
        nothing else: the request is sent as it is, like the gist does it. If Telegram answers that
        the connection did not say which app it is from (it is what every client does first on a
        connection, and not all that is known of how Telegram treats a connection that has a key of
        an app that did), the connection is told, the way Telethon tells a new one (the layer and
        the init of the connection around the request), and the part is sent again
        :return: What Telegram answers to the part
        """

        request = self._wrap_in_init(part.request) if lane.says_app else part.request
        try:
            result = await asyncio.wait_for(lane.sender.send(request), PART_TIMEOUT_SECONDS)
        except _NOT_INITED_ERRORS:
            if lane.says_app:
                raise

            lane.says_app = True
            request = self._wrap_in_init(part.request)
            result = await asyncio.wait_for(lane.sender.send(request), PART_TIMEOUT_SECONDS)

        # Telegram has taken the connection: what it sends next doesn't need to say it again
        lane.says_app = False
        return result

    def _wrap_in_init(self, request: Any) -> Any:
        """
        Puts the request inside the init of the connection, as Telethon does for the connections
        that it makes to other data centers (a copy of its init request, so that it is not changed)
        """

        init_request = copy.copy(self._client._init_request)
        init_request.query = request
        return functions.InvokeWithLayerRequest(LAYER, init_request)

    def _handle_failure(self, lane: _Lane, part: _Part, error: BaseException) -> None:
        """
        What is done when a part could not be sent through a connection. A flood wait fails the
        upload, as it is about the account. So does an error of the connection of the bot, which is
        the error that Telethon would have given. A new connection is a help: it is given up, and
        its part goes through another
        """

        if isinstance(error, _FLOOD_ERRORS):
            self._remember_flood(part.request, error)
            self._fail(error)
        elif lane.is_main:
            self._fail(error)
        else:
            lane.lost = True
            lane.disconnected = True
            self._extra_active -= 1
            self._lost.append(error)
            self._in_flight -= 1
            self._queue.appendleft(part)
            logger.debug(
                f"FastTelethon: connection {lane.number} is given up "
                f"({type(error).__name__}: {error}), part {part.index} goes through another one"
            )
            _disconnect_later(lane.sender)

        self._wake()

    def _remember_flood(self, request: Any, error: BaseException) -> None:
        """Does what Telethon does when a flood wait comes: the requests of that kind are not tried
        again until it is over (the connection of the bot would have done it itself)"""

        seconds = getattr(error, "seconds", None)
        if seconds is None:
            return

        with contextlib.suppress(Exception):
            self._client._flood_waited_requests[request.CONSTRUCTOR_ID] = time.time() + seconds

    def _fail(self, error: BaseException) -> None:
        """The upload failed: the next part (or the end of the upload) raises the first error"""

        if self._error is None:
            self._error = error

        self._wake()

    # ---------------------------------------------------------------------------------------------
    # Waiting
    # ---------------------------------------------------------------------------------------------

    async def _wait_changed(self) -> None:
        """Waits until something is changed (see _wake)"""

        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        finally:
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)

    def _wake(self) -> None:
        """Tells everyone that waits for something to change that it did"""

        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    # ---------------------------------------------------------------------------------------------
    # Ending
    # ---------------------------------------------------------------------------------------------

    async def _shut_down_connections(self) -> None:
        """Stops the connections, closes the new ones and gives them back. Done once only"""

        if self._shut_down:
            return

        self._shut_down = True
        self._closed = True
        self._wake()

        try:
            tasks = [lane.task for lane in self._lanes if lane.task and not lane.task.done()]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            senders = [
                lane.sender
                for lane in self._lanes
                if lane.sender is not None and not lane.disconnected
            ]
            for lane in self._lanes:
                lane.disconnected = True

            if senders:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*(_disconnect(sender) for sender in senders)),
                        CLOSE_TIMEOUT_SECONDS,
                    )
        finally:
            # If this was cancelled before the connections were closed, they are closed anyway
            for lane in self._lanes:
                if lane.sender is not None and not lane.disconnected:
                    lane.disconnected = True
                    _disconnect_later(lane.sender)

            self._budget.give_back(self._granted)
            self._count_in_breaker()

    def _count_in_breaker(self) -> None:
        """Tells what this upload showed about the new connections"""

        new_parts = sum(lane.parts for lane in self._lanes if not lane.is_main)
        if new_parts > 0:
            self._breaker.worked()
        elif self._lost and self._error is None:
            # Not one part went through them, and they were given up (a flood wait or a failure of
            # the connection of the bot says nothing about them)
            self._breaker.failed(f"{type(self._lost[0]).__name__}: {self._lost[0]}")

    def _log_summary(self) -> None:
        """Says how the upload went"""

        seconds = max(time.monotonic() - self._started_at, 0.001)
        used = sum(1 for lane in self._lanes if lane.parts > 0)
        logger.info(
            f"FastTelethon: {self._bytes / (1024 * 1024):.1f} MB uploaded in {seconds:.1f} s "
            f"({self._bytes / (1024 * 1024) / seconds:.1f} MB/s) through {used} connection(s)"
        )
        if self._lost:
            logger.warning(
                f"FastTelethon: {len(self._lost)} of {self._granted} new connections were given "
                f"up (the first: {type(self._lost[0]).__name__}: {self._lost[0]}), the file went "
                f"through the others"
            )


def _get_size_hint(file: Any, file_size: int | None) -> int | None:
    """
    Gets the size of a file before it is opened, when that is cheap to find out
    :param file: What upload_file is given
    :param file_size: The size that it is given, if any
    :return: The size in bytes, None if it is not known without reading the file
    """

    if file_size is not None:
        return file_size

    try:
        if isinstance(file, bytes):
            return len(file)

        if isinstance(file, (str, os.PathLike)):
            return os.path.getsize(file)
    except (OSError, TypeError, ValueError):
        pass

    return None


class FastTelegramClient(TelegramClient):
    """
    The client of the bot: Telethon's, with an upload_file that sends the parts of a big file
    through several connections (see the top of this file). Everything else is Telethon's own, and
    with fast_upload=False so is the upload
    """

    def __init__(
        self,
        *args,
        fast_upload: bool = True,
        fast_upload_max_connections: int = DEFAULT_MAX_CONNECTIONS,
        **kwargs,
    ):
        """
        :param fast_upload: Whether to upload the way this file does it (False: Telethon's way)
        :param fast_upload_max_connections: The most new connections that are open at the same
        time, for all the uploads. 1 or less sends everything through the connection of the bot
        """

        super().__init__(*args, **kwargs)
        self._fast_upload = fast_upload
        self._fast_max_connections = fast_upload_max_connections
        self._fast_budget = _ConnectionBudget(fast_upload_max_connections)
        self._fast_breaker = _ConnectionBreaker()

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        # The part requests of an upload that goes through several connections are taken by it
        pipeline = _active_pipeline.get()
        if (
            pipeline is not None
            and isinstance(request, _PART_REQUESTS)
            and pipeline.accepts(request)
        ):
            return await pipeline.submit(request)

        return await super().__call__(
            request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold
        )

    async def upload_file(self, file, *, part_size_kb=None, **kwargs):
        """
        Uploads a file the way Telethon does, with the biggest parts that Telegram takes, and
        sending them through several connections if the file is big (see the top of this file).
        The progress callback gets the bytes that were read and sent on their way, not the ones
        that arrived
        """

        if not self._fast_upload or isinstance(file, (types.InputFile, types.InputFileBig)):
            return await super().upload_file(file, part_size_kb=part_size_kb, **kwargs)

        pipeline = _PartPipeline(
            self,
            _get_size_hint(file, kwargs.get("file_size")),
            self._fast_budget,
            self._fast_breaker,
            self._fast_max_connections,
        )

        token = _active_pipeline.set(pipeline)
        try:
            uploaded = await super().upload_file(
                file, part_size_kb=part_size_kb or PART_SIZE_KB, **kwargs
            )
            await pipeline.finish()
            return uploaded
        except BaseException:
            await pipeline.abort()
            raise
        finally:
            _active_pipeline.reset(token)
