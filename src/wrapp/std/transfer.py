# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hashing and copying the content files of standard packages with WRAPP's transfer machinery.

Content files are never held in memory, here or in the commands that use this module:

* **Hashing** (:func:`digest_file`) streams a local lease of the file (``wrapp_materialize``: the file itself on
  local storage, a Hub cache file for Nucleus, a throttled download into a ``TempFileManager`` staging file
  otherwise) through the package standard's hashes on the CPU thread pool (``CPUThrottler``), like the legacy catalog
  hashes files. A remote lease that can't be opened, or is not the size storage reports, is replaced by a private
  download with ``wrapp_copy_address``.
* **Copying** (:func:`copy_files`) goes through ``wrapp_copy_address_optimized``, like the legacy apply-patch and
  freeze copies: a server-side copy within one storage, an upload or a download between local and remote storage, a
  download and upload through a staging file otherwise, a plain file copy (never a link) on local storage, and
  create-with-hash on targets that deduplicate by WRAPP hash.
* **Scheduling**: every batch of files runs as tasks of a ``SchedulerTaskGroupNode`` under a ``WrappScheduler``
  configured with the ``ThrottlingParameters`` WRAPP was initialized with, so the storage backends' throttlers bound
  the transfers exactly as for the legacy commands.

Every verified copy is checked at its destination after copying: a destination whose storage reports a WRAPP hash is
checked against the WRAPP hash taken while the source was verified, any other destination is hashed again. A copy
whose destination does not match is deleted and reported.
"""

import asyncio
import logging
import os
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import (
    AsyncIterator,
    Awaitable,
    BinaryIO,
    Dict,
    List,
    Optional,
    Sequence,
    TypeVar,
)

from wrapp.datastructures.command_context import (
    CommandParameters,
    SchedulerContext,
    SchedulingParameters,
    WrappScheduler,
)
from wrapp.std.stream_hash import calc_package_standard_hashes_from_stream
from wrapp.utils.nucleus_hash import IncrementalNucleusHasher
from wrapp.utils.router import Router
from wrapp.utils.storage import (
    wrapp_copy_address,
    wrapp_copy_address_optimized,
    wrapp_delete_item,
    wrapp_materialize,
    wrapp_stat,
)
from wrapp.utils.storage_interface import (
    ListEntry,
    ResourceAddress,
    Result,
)
from wrapp.utils.task_throttler import CPUThrottler
from wrapp.utils.temp_file_manager import TempFileManager
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    file_url_to_path,
    is_file_url,
)

logger = logging.getLogger("omni.wrapp")

T = TypeVar("T")

#: Tasks created in a row before yielding to the event loop (as the legacy freeze does for large catalogs).
_YIELD_EVERY = 50


@dataclass(frozen=True)
class ContentDigest:
    """The hashes of a file's bytes: its BOM hashes (``sha256``, plus ``sha256-first1m`` above 1 MiB), its size and,
    when asked for, its WRAPP (Nucleus) hash, which storage may report without reading the file."""

    hashes: Dict[str, str]
    size: int
    wrapp_hash: Optional[str] = None

    @property
    def sha256(self) -> str:
        return self.hashes["sha256"]


class _TeeReader:
    """A binary stream that feeds what is read from ``stream`` to a WRAPP hasher too (one read, both hashes)."""

    def __init__(self, stream: BinaryIO, hasher: IncrementalNucleusHasher) -> None:
        self._stream = stream
        self._hasher = hasher

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        self._hasher.update(chunk)
        return chunk


def _digest_stream(stream: BinaryIO, wrapp_hash: bool) -> ContentDigest:
    if not wrapp_hash:
        hashes, size = calc_package_standard_hashes_from_stream(stream)
        return ContentDigest(hashes=hashes, size=size)
    hasher = IncrementalNucleusHasher()
    hashes, size = calc_package_standard_hashes_from_stream(_TeeReader(stream, hasher))  # type: ignore[arg-type]
    nucleus, _size = hasher.finalize()
    return ContentDigest(hashes=hashes, size=size, wrapp_hash=nucleus)


def _digest_local_file(path: str, wrapp_hash: bool) -> ContentDigest:
    with open(path, "rb") as f:
        return _digest_stream(f, wrapp_hash)


def _digest_leased_file(path: str, wrapp_hash: bool, size: Optional[int]) -> Optional[ContentDigest]:
    """:func:`_digest_local_file` for the lease of a remote file; None when the lease can't be used: there is no
    file at ``path``, or it is not ``size`` bytes (None when storage reports no size)."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return None
    with f:
        if size is not None and os.fstat(f.fileno()).st_size != size:
            return None
        return _digest_stream(f, wrapp_hash)


async def stat_file(url: str) -> Optional[ListEntry]:
    """The storage entry of the file at ``url``; None when there is no file (missing, or a folder).
    StorageOperationError on other failures."""
    result, entry = await wrapp_stat(url)
    if result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
        return None
    if result != Result.OK:
        raise StorageOperationError(f"Can't stat {url}: {result}", result)
    return None if entry is None or entry.is_folder else entry


@asynccontextmanager
async def _private_download(url: str) -> AsyncIterator[str]:
    """The path of a download of the remote file at ``url`` into a ``TempFileManager`` staging file, valid inside
    the context.

    :raises StorageOperationError: When the file can't be read.
    """
    async with TempFileManager.me().create_temp_file() as tmp:
        result = await wrapp_copy_address(ResourceAddress(url), ResourceAddress(tmp.url), overwrite=True)
        if result != Result.OK:
            raise StorageOperationError(f"Can't read {url}: {result}", result)
        tmp.write_completed()
        yield tmp.path


async def digest_file(url: str, *, wrapp_hash: bool = False) -> Optional[ContentDigest]:
    """Hash the file at ``url`` without holding it in memory; None when there is no file. With ``wrapp_hash``, its
    WRAPP hash is taken in the same pass. StorageOperationError when storage fails.

    The lease of a remote file is used only when it opens and has the size storage reports; the file is downloaded
    privately otherwise. Hub keeps one cache file per content, named with the extension of the first address that
    had it, and for the same content at an address with another extension it hands out a path that does not exist.
    """
    entry = await stat_file(url)
    if entry is None:
        return None
    cpu = CPUThrottler.me()
    collected: List[Optional[ContentDigest]] = []
    async with wrapp_materialize(ResourceAddress(url)) as lease:
        if is_file_url(url):
            await cpu.process_local_task_multi_threaded(collected.append, _digest_local_file, lease.local_path(), wrapp_hash)
        else:
            await cpu.process_local_task_multi_threaded(collected.append, _digest_leased_file, lease.local_path(), wrapp_hash, entry.size)
    if collected[0] is None:
        logger.debug(f"Can't use the local lease of '{url}', hashing a private download instead")
        async with _private_download(url) as path:
            await cpu.process_local_task_multi_threaded(collected.append, _digest_local_file, path, wrapp_hash)
    return collected[-1]


@asynccontextmanager
async def std_scheduler() -> AsyncIterator[SchedulerContext]:
    """A scheduler configured with the throttling parameters WRAPP was initialized with (so starting it never
    reconfigures the storage backends' throttlers)."""
    throttling = Router.me().get_throttling_params()
    params = SchedulingParameters(
        jobs=throttling.jobs, tagging_jobs=throttling.tagging_jobs, file_transfer_jobs=throttling.file_transfer_jobs, job_name="wrapp std"
    )
    async with WrappScheduler(params=params) as scheduler:
        yield scheduler


async def run_scheduled(description: str, coros: Sequence[Awaitable[T]], *, task_name: str) -> List[T]:
    """Run ``coros`` as tasks of one scheduler task group and return their results in order. The first exception
    a task raises cancels the others and is raised."""
    if not coros:
        return []
    tasks: List["asyncio.Task[T]"] = []
    async with std_scheduler() as scheduler:
        async with scheduler.parent_task_node().create_task_group_node(description, expected_num_sub_jobs=len(coros)) as node:
            for count, coro in enumerate(coros, start=1):
                tasks.append(node.create_task(coro, name=task_name))  # type: ignore[arg-type]
                if count % _YIELD_EVERY == 0:
                    await asyncio.sleep(0)
    return [task.result() for task in tasks]


async def digest_files(urls: Sequence[str], *, wrapp_hash: bool = False) -> List[Optional[ContentDigest]]:
    """:func:`digest_file` for every URL (None for a missing file), scheduled and throttled, in order."""
    return await run_scheduled(
        f"Hashing {len(urls)} file(s)", [digest_file(url, wrapp_hash=wrapp_hash) for url in urls], task_name="Hash file"
    )


@dataclass(frozen=True)
class ContentCopy:
    """A file to copy from ``source_url`` to ``target_url``.

    A verified copy names the ``digest`` its bytes must have (its BOM entry): the destination is checked after
    copying, deleted when it doesn't match, and ``mismatch`` is the message reported then. Without ``digest`` the
    file is copied as it is (files that no hash covers, e.g. post-creation metadata). With ``missing``, a source
    file that is not there is reported with that message, like a copy that doesn't match, and not as a failure of
    storage.
    """

    source_url: str
    target_url: str
    digest: Optional[ContentDigest] = None
    mismatch: str = ""
    missing: str = ""


async def _destination_matches(url: str, expected: ContentDigest) -> bool:
    """True when the file at ``url`` holds the bytes ``expected`` describes: by the WRAPP hash its storage reports,
    else by hashing it again."""
    entry = await stat_file(url)
    if entry is None:
        return False
    if entry.size is not None and entry.size != expected.size:
        return False
    if expected.wrapp_hash and entry.nucleus_hash:
        return entry.nucleus_hash == expected.wrapp_hash
    actual = await digest_file(url)
    return actual is not None and actual.size == expected.size and actual.hashes.get("sha256") == expected.sha256


@dataclass(frozen=True)
class _CopyFailure:
    message: str
    mismatch: bool


def _make_writable(url: str) -> None:
    """Let the owner write the local file at ``url``. A copy between local files keeps the mode of its source, and
    a file copied from a read-only package could not be edited in a working folder, nor replaced by a later run."""
    path = file_url_to_path(url)
    mode = os.stat(path).st_mode
    if not mode & stat.S_IWUSR:
        os.chmod(path, mode | stat.S_IWUSR)


async def _copy_one(context: CommandParameters, copy: ContentCopy) -> Optional[_CopyFailure]:
    """Copy one file; why it failed, or None. A verified copy that doesn't match is deleted again."""
    expected = copy.digest
    result = await wrapp_copy_address_optimized(
        context,
        ResourceAddress(copy.source_url),
        ResourceAddress(copy.target_url),
        expected.wrapp_hash if expected is not None else None,
        overwrite=True,
        force_upload=False,
    )
    if result == Result.ERROR_NOT_FOUND and copy.missing:
        return _CopyFailure(copy.missing, mismatch=True)
    if result != Result.OK:
        return _CopyFailure(f"Can't copy '{copy.source_url}' to '{copy.target_url}': {result}", mismatch=False)
    if context.dry_run:
        return None
    if is_file_url(copy.target_url):
        _make_writable(copy.target_url)
    if expected is None:
        return None
    if await _destination_matches(copy.target_url, expected):
        return None
    deleted = await wrapp_delete_item(context, copy.target_url)
    if deleted not in (Result.OK, Result.ERROR_NOT_FOUND):
        logger.error(f"Can't delete '{copy.target_url}', which does not match its expected content: {deleted}")
    return _CopyFailure(copy.mismatch or f"'{copy.target_url}' does not match '{copy.source_url}' after copying", mismatch=True)


async def copy_files(context: CommandParameters, copies: Sequence[ContentCopy], what: str) -> None:
    """Copy every file of ``copies`` (see :class:`ContentCopy`), scheduled and throttled; all copies run, and the
    failures are reported together afterwards.

    :raises FailedCommand: When a verified copy does not match (with the first such copy's ``mismatch``), or a
        source file named with ``missing`` is not there.
    :raises StorageOperationError: When storage fails to copy a file.
    """
    results = await run_scheduled(f"{what}: copying {len(copies)} file(s)", [_copy_one(context, c) for c in copies], task_name="Copy file")
    mismatches = [r.message for r in results if r is not None and r.mismatch]
    failures = [r.message for r in results if r is not None and not r.mismatch]
    for error in mismatches[1:] + failures[1:]:
        logger.error(error)
    if mismatches:
        more = f" ({len(mismatches) - 1} more file(s) did not match either)" if len(mismatches) > 1 else ""
        raise FailedCommand(mismatches[0] + more)
    if failures:
        more = f" ({len(failures) - 1} more copy failure(s) logged)" if len(failures) > 1 else ""
        raise StorageOperationError(f"{failures[0]}{more} ({what})")


def missing_or_mismatching(digest: Optional[ContentDigest], sha256: str, size: Optional[int]) -> bool:
    """True when ``digest`` (None for a missing file) doesn't describe a file with ``sha256`` and ``size``."""
    return digest is None or digest.sha256 != sha256 or (size is not None and digest.size != size)
