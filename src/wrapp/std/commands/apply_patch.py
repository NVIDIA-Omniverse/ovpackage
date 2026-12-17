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

"""``std_apply_patch``: the executor for the patches of the std commands on WRAPP's storage backends.

A patch states a result: files copied, small files written, lines appended, files deleted. The order in which that
happens, how it is scheduled and what is cleaned up after a failure are decided here, not in the patch.

There is no ``wrapp std apply-patch`` command yet: the planning functions have no CLI in this release, so there is
no patch file to apply (a decided exception to the rule that every public function has a command).
"""

import logging
import os
import tempfile
from typing import (
    TYPE_CHECKING,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from wrapp.datastructures.command_context import CommandParameters
from wrapp.datastructures.patch import (
    ItemType,
    Patch,
    PatchOpAppendFile,
    PatchOpBase,
    PatchOpCopy,
    PatchOpCreateFile,
    PatchOpDelete,
)
from wrapp.std.closure import read_optional_file
from wrapp.std.model import (
    CARRIED_DIR,
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    REPOSITORY_INDEX_FILE,
    WORKSPACE_FILE,
    PackagePin,
    RepositoryIndexLine,
    parse_definition,
)
from wrapp.std.repository import (
    appended_lines,
    is_hf_repository,
    parse_repository_index,
)
from wrapp.std.transfer import (
    ContentCopy,
    ContentDigest,
    copy_files,
    run_scheduled,
    stat_file,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import force_wrapp_thread
from wrapp.utils.logging import log_args
from wrapp.utils.storage import (
    Result,
    wrapp_delete_item,
    wrapp_list_directory,
    wrapp_list_directory_supported,
    wrapp_url_is_folder,
    wrapp_write_file_bytes,
)
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
)

if TYPE_CHECKING:
    from wrapp.std.hf import StagedSource

logger = logging.getLogger("omni.wrapp")

#: The files that record what a folder holds, in the order they are written: a dependency index, a package's
#: definition (the last file of a package), a repository index (the line of a complete package) and, last, a workspace
#: file (the marker of a working folder).
_RECORD_FILES = (DEPENDENCIES_FILE, DEFINITION_FILE, REPOSITORY_INDEX_FILE, WORKSPACE_FILE)


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_apply_patch(patch: Patch, *, context: CommandParameters = CommandParameters()) -> None:
    """
    Apply a patch that a planning function of ``wrapp.std`` returned (``std_plan_install``, ``std_plan_uninstall``,
    ``std_plan_create``, ``std_plan_mirror``) on WRAPP's storage backends. ``std_install``, ``std_uninstall``,
    ``std_create`` and ``std_mirror`` are their planning function followed by this.

    After a successful run every operation is applied, and each copied file has the SHA-256 and size its operation
    names. After a failed run, no record file (a dependency index, a package's definition, a repository index, a
    workspace file) names content the run did not write completely: a repository index has no line for a package
    that is not completely there. A record file that names content the patch deletes is changed only after that
    content is deleted: when a deletion fails, the record is as it was, and the command that planned the patch can
    be run again.

    How the patch is applied:

    1. Files that are in the way of a new file are deleted: a file where a folder is needed, or the reverse.
    2. The copy operations run as scheduled, throttled tasks through WRAPP's copy machinery (server-side copies
       within one storage, uploads, downloads). All of them run. A copy whose operation names ``hashes`` is checked
       at its destination: by the WRAPP hash when the operation names one and storage reports one, else by hashing
       the copied file again. A copy that does not match is deleted again. When a copy failed, did not match or
       had no source file, the run stops here: nothing else is written, and no record file was touched. The files
       this run created are deleted again, with the folders that leaves empty and the folder of the patch's
       destinations itself when the run created it. A file that was there before stays as the copy left it.
    3. The create-file operations for everything but record files are written (carried metadata).
    4. The remaining delete operations run, except those for carried metadata (the files below
       ``.metadata/dependencies/``), and then the folders they left empty are removed, best effort. The folder
       that holds every destination of the patch, and anything above it, is never removed.
    5. The record files are written, appended to or deleted, one after the other: dependency indexes, definitions
       (the last file of a package), repository indexes, workspace files. An append reads the file and writes it
       again with the operation's lines added. They start on a line of their own: when the file does not end with
       a newline, one is written first, whatever the file held when the patch was planned.
    6. The delete operations for carried metadata run, and the folders they left empty are removed like in step 4.
       They run last because the record files name the carried metadata until step 5, and the commands refuse to
       plan from a working folder whose base package has incomplete carried metadata.

    A failure in steps 3 to 5 stops the run where it is. The copied files stay; running the command that planned
    the patch again plans the rest. A failure in step 6 leaves carried metadata that no record file names any more;
    the commands ignore it with a warning.

    Operations for a Hugging Face location (``hf://datasets/...``) are applied before all others, package by
    package. A package is the folder of a definition the patch creates; the patch may only hold whole packages and
    the lines of their repository index there: an append operation there must be for the repository index next to
    the packages and hold only lines of packages the patch creates. This is checked before the first commit. Each
    package is published as WRAPP always publishes to Hugging Face: its copies are made into a local temporary
    folder and checked there, one commit adds the package folder, and a second commit appends its index line, by
    reading the index and writing it again in that commit, on a line of its own like any append. Packages are
    published in the order of their index lines. A package without an index line gets the package commit only. The
    branch head is read when the patch is applied.

    The patch must hold only copy operations for files, create-file, append-file and delete operations. A copy
    operation that names ``hashes`` must name ``sha256`` and ``size``. The data of an append-file operation must be
    complete lines: it must end with a newline. Copy operations with a ``resource_identity_v2`` are not supported
    yet.

    :param patch: The patch to apply.
    :param context: Optionally, global configuration parameters.
    :raises FailedCommand: When the patch holds an operation this executor does not apply, a copied file does not
        match the content its operation names, or a source file is missing.
    :raises StorageOperationError: When storage operations fail.
    """
    await apply_std_patch(context, patch, "Applying patch")


def _is_hugging_face(operation: PatchOpBase) -> bool:
    return is_hf_repository(_destination(operation))


def _folder_of(url: str) -> str:
    """The folder a file URL is in (``""`` at the top)."""
    trimmed = url.replace("\\", "/").rstrip("/")
    return trimmed.rsplit("/", 1)[0] if "/" in trimmed else ""


def _is_record(url: str) -> Optional[int]:
    """The place of ``url`` in the order record files are written, or None when it is not a record file. The files
    of a carried copy (below ``.metadata/dependencies/``) are metadata of another package, not records."""
    name = url.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if name not in _RECORD_FILES or _is_carried(url):
        return None
    return _RECORD_FILES.index(name)


def _is_carried(url: str) -> bool:
    """True for a file of a carried copy (below ``.metadata/dependencies/``)."""
    parts = url.replace("\\", "/").rstrip("/").split("/")
    return any(parts[i] == METADATA_DIR and parts[i + 1] == CARRIED_DIR for i in range(len(parts) - 2))


def _destination(operation: PatchOpBase) -> str:
    return operation.url if isinstance(operation, PatchOpDelete) else operation.dst  # type: ignore[attr-defined]


def _check_operations(patch: Patch) -> None:
    """FailedCommand when the patch holds an operation this executor does not apply."""
    problems: List[str] = []
    for operation in patch.ops.operations:
        if isinstance(operation, PatchOpCopy):
            if operation.item_type != ItemType.file:
                problems.append(f"{operation!r}: only files are copied")
            elif operation.resource_identity_v2 is not None:
                problems.append(f"{operation!r}: copies by resource identity are not supported yet")
            elif operation.hashes is not None and ("sha256" not in operation.hashes or operation.size is None):
                problems.append(f"{operation!r}: a copy that names hashes must name sha256 and size")
        elif isinstance(operation, PatchOpAppendFile):
            if not operation.data.endswith(b"\n"):
                problems.append(f"{operation!r}: an append holds complete lines, so its data must end with a newline")
        elif not isinstance(operation, (PatchOpCreateFile, PatchOpDelete)):
            problems.append(f"{operation!r}: not an operation of the std commands")
    if problems:
        raise FailedCommand("std_apply_patch can't apply this patch: " + "; ".join(problems))


def _content_copy(operation: PatchOpCopy, mismatches: Optional[Dict[str, str]] = None) -> ContentCopy:
    """The copy an operation asks for. ``mismatches`` maps destinations to the message of the command that planned
    the patch for a copy that does not match."""
    what = operation.explanation or f"The file to copy to '{operation.dst}'"
    missing = f"{what} is missing: there is no file at '{operation.src}'"
    if operation.hashes is None:
        return ContentCopy(source_url=operation.src, target_url=operation.dst, missing=missing)
    assert operation.size is not None  # checked by _check_operations
    digest = ContentDigest(hashes=dict(operation.hashes), size=operation.size, wrapp_hash=operation.hash)
    return ContentCopy(
        source_url=operation.src,
        target_url=operation.dst,
        digest=digest,
        mismatch=(mismatches or {}).get(operation.dst)
        or (
            f"{what} does not match its expected content (sha256 {digest.sha256}, {digest.size} bytes) after copying "
            f"'{operation.src}' to '{operation.dst}'; the copy was deleted again"
        ),
        missing=missing,
    )


async def _write(context: CommandParameters, url: str, data: bytes) -> None:
    result = await wrapp_write_file_bytes(context, url, data)
    if result != Result.OK:
        raise StorageOperationError(f"Can't write {url}: {result}", result)


async def _is_empty_folder(url: str) -> Optional[bool]:
    """True when the folder at ``url`` holds nothing, False when it holds something or is not there; None when its
    storage can't list folders."""
    if not wrapp_list_directory_supported(url):
        return None
    try:
        async for _entry in wrapp_list_directory(url):
            return False
    except StorageOperationError as e:
        if e.result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
            return False
        raise
    except FileNotFoundError:
        return False
    return True


async def _delete(context: CommandParameters, urls: Sequence[str], floor: str) -> None:
    """Delete the files at ``urls`` (a missing file is fine) and then, best effort and deepest first, the folders
    this left empty, but only folders below ``floor``. When a file can't be deleted, the folders the files before it
    left empty are still removed: a repeated run plans no deletion for a file that is gone, so it would leave them."""
    try:
        for url in urls:
            result = await wrapp_delete_item(context, url)
            if result not in (Result.OK, Result.ERROR_NOT_FOUND):
                raise StorageOperationError(f"Can't delete {url}: {result}", result)
    except StorageOperationError:
        try:
            await _remove_emptied_folders(context, urls, floor)
        except StorageOperationError as e:
            logger.error(f"Can't remove the folders left empty before the failure: {e}")
        raise
    await _remove_emptied_folders(context, urls, floor)


async def _remove_emptied_folders(context: CommandParameters, urls: Sequence[str], floor: str) -> None:
    """Remove, best effort and deepest first, the folders of ``urls`` that are empty, but only folders below
    ``floor``."""
    folders: Set[str] = set()
    for url in urls if floor else []:
        folder = _folder_of(url)
        while folder and folder != floor and folder.startswith(floor + "/"):
            folders.add(folder)
            folder = _folder_of(folder)
    for folder in sorted(folders, key=lambda f: (-f.count("/"), f)):
        empty = await _is_empty_folder(folder)
        if empty is None:
            return
        if empty:
            # Fails harmlessly when the folder is already gone.
            await wrapp_delete_item(context, folder)


def _common_folder(urls: Sequence[str]) -> str:
    """The deepest folder that holds every file of ``urls``."""
    folders = [_folder_of(url).split("/") for url in urls]
    common = folders[0]
    for parts in folders[1:]:
        length = 0
        while length < min(len(common), len(parts)) and common[length] == parts[length]:
            length += 1
        common = common[:length]
    return "/".join(common)


def _in_the_way(deleted: Sequence[str], written: Sequence[str]) -> Tuple[List[str], List[str]]:
    """``deleted`` split into the files that are in the way of a file of ``written`` (a file where a folder is
    needed, or a file inside what becomes a file) and the others."""
    files = {url.replace("\\", "/") for url in written}
    folders: Set[str] = set()
    for url in files:
        folder = _folder_of(url)
        while folder and folder not in folders:
            folders.add(folder)
            folder = _folder_of(folder)
    first: List[str] = []
    later: List[str] = []
    for url in deleted:
        normalized = url.replace("\\", "/")
        blocked = normalized in folders
        folder = _folder_of(normalized)
        while not blocked and folder:
            blocked = folder in files
            folder = _folder_of(folder)
        (first if blocked else later).append(url)
    return first, later


async def _copy(
    context: CommandParameters, copies: Sequence[PatchOpCopy], floor: str, what: str, mismatches: Optional[Dict[str, str]]
) -> None:
    """Run the copy operations. When one fails or does not match, delete the files this run created again, with
    the folders that leaves empty and ``floor`` itself when it was not there before, and raise."""
    if not copies:
        return
    destinations = [operation.dst for operation in copies]
    new_floor = bool(floor) and not await wrapp_url_is_folder(floor)
    before = await run_scheduled(
        f"{what}: checking {len(copies)} destination(s)", [stat_file(url) for url in destinations], task_name="Stat file"
    )
    try:
        await copy_files(context, [_content_copy(operation, mismatches) for operation in copies], what)
    except (FailedCommand, StorageOperationError):
        try:
            await _delete(context, [url for url, entry in zip(destinations, before) if entry is None], floor)
            if new_floor and await _is_empty_folder(floor):
                await wrapp_delete_item(context, floor)
        except StorageOperationError as e:
            logger.error(f"Can't remove the files copied before the failure: {e}")
        raise


async def _publish_to_hugging_face(
    context: CommandParameters, operations: Sequence[PatchOpBase], what: str, heads: Dict[str, str], mismatches: Optional[Dict[str, str]]
) -> Dict[str, str]:
    """Publish the packages that ``operations`` (all for Hugging Face locations) describe, as
    :func:`std_apply_patch` documents. Returns the package commit of each package by the URL of its definition."""
    definitions = [
        op for op in operations if isinstance(op, PatchOpCreateFile) and _is_record(op.dst) == _RECORD_FILES.index(DEFINITION_FILE)
    ]
    appends = [op for op in operations if isinstance(op, PatchOpAppendFile)]
    folders = [_folder_of(op.dst) + "/" for op in definitions]
    stray = [
        op
        for op in operations
        if isinstance(op, PatchOpDelete)
        or not (isinstance(op, PatchOpAppendFile) or any(_destination(op).startswith(folder) for folder in folders))
    ]
    # A package folder is <location>/<package_id>/<package_hash>/, next to the index of its location.
    packages: Dict[str, Dict[PackagePin, PatchOpCreateFile]] = {}
    for definition in definitions:
        location = _folder_of(_folder_of(_folder_of(definition.dst)))
        packages.setdefault(location, {})[parse_definition(definition.data, definition.dst).pin()] = definition
    # An append is the index line of a package: publishing a package is what writes it. Any other append would
    # not be applied at all, so it is refused here, before the first commit.
    lines: Dict[str, Dict[str, RepositoryIndexLine]] = {}
    for append in appends:
        location = _folder_of(append.dst)
        created = {pin.package_hash for pin in packages.get(location, {})}
        is_index = append.dst.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] == REPOSITORY_INDEX_FILE
        appended = parse_repository_index(append.data, append.dst) if is_index else []
        written = sum(1 for raw in append.data.splitlines() if raw.strip())
        if not appended or len(appended) != written or any(line.package_hash_hex not in created for line in appended):
            stray.append(append)
        else:
            lines.setdefault(location, {}).update({line.package_hash_hex: line for line in appended})
    if stray:
        raise FailedCommand(
            "std_apply_patch publishes whole packages to Hugging Face, and these operations belong to no package the patch "
            "creates: " + "; ".join(repr(op) for op in stray)
        )
    # Imported lazily: `import wrapp` must not load native storage backends.
    from wrapp.std.hf import (
        HfRepositoryWriter,
        staged_path_from_url,
    )

    published: Dict[str, str] = {}
    for location, created_packages in packages.items():
        writer = HfRepositoryWriter(location)
        head = heads.get(location) or await writer.head()
        index_bytes, _lines = await writer.read_index(head)
        index_lines = lines.get(location, {})
        order = {package_hash: position for position, package_hash in enumerate(index_lines)}
        for pin, definition in sorted(
            created_packages.items(), key=lambda item: (order.get(item[0].package_hash, len(order)), item[1].dst)
        ):
            folder = _folder_of(definition.dst) + "/"
            members = [op for op in operations if not isinstance(op, PatchOpAppendFile) and _destination(op).startswith(folder)]
            with tempfile.TemporaryDirectory(prefix="wrapp-std-") as staging:
                staged: Dict[str, "StagedSource"] = {}
                copies: List[ContentCopy] = []
                for member in members:
                    relative = staged_path_from_url(_destination(member)[len(folder) :])
                    if isinstance(member, PatchOpCopy):
                        staged[relative] = os.path.join(staging, *relative.split("/"))
                        copy = _content_copy(member, mismatches)
                        copies.append(ContentCopy(copy.source_url, str(staged[relative]), copy.digest, copy.mismatch, copy.missing))
                    else:
                        assert isinstance(member, PatchOpCreateFile)
                        staged[relative] = member.data
                await copy_files(context, copies, what)
                commits = await writer.publish_package(
                    pin=pin,
                    staged=staged,
                    line=index_lines.get(pin.package_hash),
                    parent=head,
                    index_bytes=index_bytes,
                    dry_run=context.dry_run,
                )
            head = commits.index_commit
            if commits.line is not None:
                index_bytes = commits.index_bytes
            published[definition.dst] = commits.package_commit
    return published


async def apply_std_patch(
    context: CommandParameters,
    patch: Patch,
    what: str,
    *,
    hugging_face_heads: Optional[Dict[str, str]] = None,
    mismatches: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Apply ``patch`` as :func:`std_apply_patch` describes; ``what`` names the command for progress and errors.

    ``mismatches`` maps destinations of copy operations to the message a command reports when that copy does not
    match, in place of the general one.
    ``hugging_face_heads`` maps a Hugging Face location to the branch head its packages are committed on top of: the
    head a command read that location's index at while it planned, so that a concurrent change makes the commit
    fail. Returns the package commit of each package published to Hugging Face, by the URL of its definition.
    """
    _check_operations(patch)
    published: Dict[str, str] = {}
    remote = [operation for operation in patch.ops.operations if _is_hugging_face(operation)]
    if remote:
        heads = {location.rstrip("/"): head for location, head in (hugging_face_heads or {}).items()}
        published = await _publish_to_hugging_face(context, remote, what, heads, mismatches)
    operations = [operation for operation in patch.ops.operations if not _is_hugging_face(operation)]
    if not operations:
        return published
    records: Dict[int, List[PatchOpBase]] = {}
    copies: List[PatchOpCopy] = []
    creates: List[PatchOpCreateFile] = []
    deletes: List[str] = []
    for operation in operations:
        if isinstance(operation, PatchOpCopy):
            copies.append(operation)
            continue
        rank = _is_record(_destination(operation))
        if rank is None and isinstance(operation, PatchOpAppendFile):
            rank = len(_RECORD_FILES)  # an append to any other file is written with the records, after them
        if rank is not None:
            records.setdefault(rank, []).append(operation)
        elif isinstance(operation, PatchOpDelete):
            deletes.append(operation.url)
        else:
            assert isinstance(operation, PatchOpCreateFile)
            creates.append(operation)
    floor = _common_folder([_destination(op) for op in operations])
    written = [_destination(op) for op in operations if not isinstance(op, PatchOpDelete)]
    in_the_way, remaining = _in_the_way(deletes, written)

    await _delete(context, in_the_way, floor)
    await _copy(context, copies, floor, what, mismatches)
    for create in creates:
        await _write(context, create.dst, create.data)
    # Before the records, which still name what is deleted here: when a deletion fails, the command that planned the
    # patch finds the same work again.
    await _delete(context, [url for url in remaining if not _is_carried(url)], floor)
    for record in [op for _rank, ops in sorted(records.items()) for op in ops]:
        if isinstance(record, PatchOpDelete):
            await _delete(context, [record.url], floor)
        elif isinstance(record, PatchOpAppendFile):
            await _write(context, record.dst, appended_lines(await read_optional_file(record.dst), record.data))
        else:
            assert isinstance(record, PatchOpCreateFile)
            await _write(context, record.dst, record.data)
    # After the records, which no longer name this carried metadata: std_create refuses to plan from a working
    # folder whose base package has incomplete carried metadata.
    await _delete(context, [url for url in remaining if _is_carried(url)], floor)
    return published
