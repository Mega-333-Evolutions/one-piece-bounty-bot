"""
The speed-ups that the bot gets from packages that are installed next to it, and that it works
without (so they are looked for here, and not imported by the files that use them):

- cryptg: Telethon encrypts and decrypts every message that the bot sends and receives, and every
  part of every file. With cryptg that is done in compiled code, without it in Python (or with
  libssl, if the system has it). Telethon uses it by itself when it is installed; what this module
  does is to say, when the bot starts, which one it found
- uvloop: an event loop that is faster than the one of Python, which makes everything the bot does
  with the network (every message it sends, every update it gets) a bit faster. The bot is run on
  it when it is installed (see run)
- FastTelethon: see fast_telethon.py
"""

import asyncio
import importlib.metadata
import logging
import sys
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)


def _get_version(package: str) -> str | None:
    """
    Gets the version that is installed of a package
    :param package: The name of the package
    :return: The version, None if it is not installed
    """

    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def get_aes_backend() -> tuple[str, str | None]:
    """
    Gets what Telethon encrypts and decrypts with
    :return: The name of it: cryptg, libssl or pyaes (which is the slow one, in Python), or unknown
    if Telethon doesn't say. And its version, if it has one
    """

    try:
        from telethon.crypto import aes
    except ImportError:
        return "unknown", None

    if getattr(aes, "cryptg", None) is not None:
        return "cryptg", _get_version("cryptg")

    libssl = getattr(aes, "libssl", None)
    if libssl is not None and libssl.encrypt_ige and libssl.decrypt_ige:
        return "libssl", None

    return "pyaes", _get_version("pyaes")


def _get_uvloop() -> Any | None:
    """
    Gets the uvloop module
    :return: The module, None if it is not installed (it has no version for Windows)
    """

    try:
        import uvloop
    except ImportError:
        return None

    return uvloop


def run(main: Coroutine, use_uvloop: bool = True) -> Any:
    """
    Runs the main coroutine of the bot in a new event loop: the one of uvloop if it is wanted and
    installed, the one of asyncio if not (the same as asyncio.run)
    :param main: The coroutine
    :param use_uvloop: Whether to use uvloop, if it is installed
    :return: What the coroutine returns
    """

    if use_uvloop:
        uvloop = _get_uvloop()
        if uvloop is not None:
            uvloop_run = getattr(uvloop, "run", None)
            if uvloop_run is not None:
                return uvloop_run(main)

            # Older versions of uvloop
            uvloop.install()

    return asyncio.run(main)


def log_status(use_uvloop: bool, fast_upload: bool, max_connections: int) -> None:
    """
    Says what the bot runs with: the event loop, the encryption and the way files are uploaded, and
    what is missing and would make it faster. To be called from inside the event loop
    :param use_uvloop: Whether uvloop is wanted (ENABLE_UVLOOP)
    :param fast_upload: Whether FastTelethon is wanted (ENABLE_FAST_UPLOAD)
    :param max_connections: The most new connections of FastTelethon (FAST_UPLOAD_MAX_CONNECTIONS)
    """

    loop_package = type(asyncio.get_running_loop()).__module__.split(".")[0]
    if loop_package == "uvloop":
        logger.info(f"Event loop: uvloop {_get_version('uvloop') or ''}".strip())
    elif not use_uvloop:
        logger.info("Event loop: asyncio (uvloop is turned off with ENABLE_UVLOOP)")
    elif sys.platform == "win32":
        logger.info("Event loop: asyncio (uvloop doesn't exist for Windows)")
    else:
        logger.warning(
            "Event loop: asyncio. uvloop is not installed (pip install uvloop), "
            "and it is faster"
        )

    backend, version = get_aes_backend()
    if backend == "cryptg":
        logger.info(f"Encryption: cryptg {version or ''}".strip())
    elif backend == "libssl":
        logger.warning(
            "Encryption: libssl. cryptg is not installed (pip install cryptg), and it is faster"
        )
    elif backend == "pyaes":
        logger.warning(
            "Encryption: pyaes, which is Python code and slow. Install cryptg "
            "(pip install cryptg): everything that is sent and received is encrypted"
        )

    if fast_upload and max_connections > 1:
        logger.info(f"Uploads: FastTelethon, with up to {max_connections} connections")
    elif fast_upload:
        logger.info("Uploads: FastTelethon, through the connection of the bot only")
    else:
        logger.info("Uploads: Telethon's own (FastTelethon is turned off with ENABLE_FAST_UPLOAD)")
