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

"""``wrapp std install``: install a package and its closure, found through indexes, into a working folder."""

import logging
import posixpath
from dataclasses import (
    dataclass,
    field,
    replace,
)
from typing import (
    Dict,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.catalog import Catalog
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.datastructures.patch import (
    ItemType,
    Patch,
    PatchOpCopy,
    PatchOpCreateFile,
    PatchOpDelete,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.case import check_case_only_paths
from wrapp.std.catalogs import (
    ListedFile,
    listed_files,
    verified_files,
)
from wrapp.std.closure import (
    Closure,
    PackageFolder,
    Root,
    carried_folder_url,
    compute_closure,
    definition_url,
    is_carried_store_path,
    metadata_url,
    missing_optional_metadata,
    read_package_folder,
    read_root,
    read_store,
    snapshot_files,
    with_index,
)
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.apply_patch import apply_std_patch
from wrapp.std.model import (
    DEPENDENCIES_FILE,
    METADATA_DIR,
    WORKSPACE_FILE,
    DependencyEntry,
    DependencyIndex,
    PackagePin,
    PinObject,
    Plan,
    RepositoryIndexLine,
    WorkspaceFile,
    carried_folder_relative_path,
    validate_install_path,
    validate_sha256,
)
from wrapp.std.paths import (
    describe_paths,
    is_link,
    local_path,
)
from wrapp.std.repository import (
    find_by_hash,
    find_by_package_id,
    index_url_for,
    read_source_index,
    resolve_line_folder,
    resolve_line_url,
    unique_pins,
)
from wrapp.std.transfer import (
    ContentCopy,
    ContentDigest,
    copy_files,
    digest_files,
    missing_or_mismatching,
    stat_file,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.path_safety import linked_prefixes
from wrapp.utils.storage import (
    Result,
    wrapp_delete_item,
    wrapp_list_directory,
    wrapp_list_directory_supported,
    wrapp_write_file_bytes,
)
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    is_folder,
    join_url_path,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

logger = logging.getLogger("omni.wrapp")


@std_app.command(name="install")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_install_command(
    package_id: str = typer.Argument(..., help="package_id to install"),
    destination: str = typer.Argument(..., help="Destination folder URL (an empty folder or a working folder)"),
    source: List[str] = typer.Option(
        ..., "--source", help="Index file, folder holding one, or package folder; repeat to search several, in order"
    ),
    package_hash: Optional[str] = typer.Option(None, "--hash", help="SHA-256 package_hash to select one candidate"),
    path: Optional[str] = typer.Option(None, "--path", help="Install path in the working folder (default: the package_id)"),
    allow_incomplete: bool = typer.Option(
        False, "--allow-incomplete", help="Accept packages whose registered metadata files other than BOM and index are missing"
    ),
    catalog: Optional[str] = typer.Option(
        None, "--catalog", help="File name of a catalog of DESTINATION with the SHA-256 of every file; its files are then not hashed"
    ),
    verify: bool = typer.Option(
        False,
        "--verify",
        help="Hash the content of every package in its source before anything is installed, and skip sources that don't verify; "
        "with --catalog, hash the files the catalog lists again",
    ),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Install PACKAGE_ID and its whole closure into DESTINATION.
    """
    context, _ = context_from_params()

    async def _install_from_cli() -> PackagePin:
        return await std_install(
            package_id,
            destination,
            sources=source,
            package_hash=package_hash,
            path=path,
            allow_incomplete=allow_incomplete,
            catalog=await Catalog.load(catalog) if catalog else None,
            verify=verify,
            context=context,
        )

    pin = await run_cli(f"std install '{package_id}'", context, _install_from_cli())
    print("\t".join([pin.package_id, pin.package_hash]))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_install(
    package_id: str,
    destination_url: str,
    *,
    sources: List[str],
    package_hash: Optional[str] = None,
    path: Optional[str] = None,
    allow_incomplete: bool = False,
    catalog: Optional[Catalog] = None,
    verify: bool = False,
    context: CommandParameters = CommandParameters(),
) -> PackagePin:
    """
    Resolve ``package_id`` (narrowed by ``package_hash``) through the indexes of ``sources`` and install
    it with its whole closure into ``destination_url``. This is ``std_plan_install`` followed by ``std_apply_patch``.

    Into an empty folder, the package becomes the base package of a new working folder, with its content at the
    root (``path`` must not be given). Into a working folder, it becomes a dependency at ``path``, relative to the
    working folder's root (default: the ``package_id``); a dependency with the same ``package_id`` and path is
    updated.

    A package is taken from the first source that holds a valid definition of it with valid metadata: the definition
    hashes to the pin, and the BOM and the other registered metadata files match the definition. Its content is not
    read before the install. Each content file is checked against its BOM entry at its destination after it was
    copied; a file that does not match is deleted again and the install fails, before the dependency index or the
    workspace file records the package. With ``verify``, the content of every package is hashed in its source
    before anything is installed, and a source whose content does not match is skipped for the next one.

    Packages whose registered metadata files are missing are refused, unless ``allow_incomplete``: then a package
    is accepted although registered metadata files other than the BOM and the dependency index are missing. Each
    missing file is logged as a warning, and the working folder's workspace file records the package as incomplete,
    so ``std_status`` reports its missing files as ``metadata_missing`` warnings.

    To protect local edits, the files of the destination that the install would change are hashed first. A
    ``catalog`` of the destination is trusted in their place (see ``std_status``): then no content file of the
    destination is read before the install.

    Nothing is written through a symbolic link: a link on a path the install writes or deletes is refused. Package
    ids that differ only in case are refused in one working folder, and file paths that differ only in case are
    refused when the destination is case-insensitive.

    :param package_id: ``package_id`` to install (case-sensitive).
    :param destination_url: Destination folder URL.
    :param sources: Index file URLs, folder URLs holding an index, or package folder URLs (read as an index with
        that one package; an index wins), searched in order.
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param path: Install path in a working folder.
    :param allow_incomplete: Accept packages with missing registered metadata files other than BOM and index.
    :param catalog: A catalog of the destination, trusted in place of hashing its files.
    :param verify: Hash the content of every package in its source before planning, and skip sources whose content
        does not match their BOM. With ``catalog``, also hash the files it lists again where they are.
    :param context: Optionally, global configuration parameters.
    :return: The installed pin.
    :raises FailedCommand: On ambiguous or missing packages, verification failures, conflicts, local modifications,
        or a copied file that does not match its BOM entry.
    :raises StorageOperationError: When storage operations fail.
    """
    plan = await plan_install(
        package_id,
        destination_url,
        sources=sources,
        package_hash=package_hash,
        path=path,
        allow_incomplete=allow_incomplete,
        catalog=catalog,
        verify=verify,
    )
    if plan.patch.ops.operations:
        await apply_std_patch(context, plan.patch, "Installing content")
        logger.info(f"Installed '{plan.result.package_id}' ({plan.result.package_hash}) into '{destination_url}'")
    return plan.result


# No CLI command: the planning functions are a Python API in this release (a decided exception to the rule that every
# public function has a command).
@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_plan_install(
    package_id: str,
    destination_url: str,
    *,
    sources: List[str],
    package_hash: Optional[str] = None,
    path: Optional[str] = None,
    allow_incomplete: bool = False,
    catalog: Optional[Catalog] = None,
    verify: bool = False,
    context: CommandParameters = CommandParameters(),
) -> Plan[PackagePin]:
    """
    Plan what ``std_install`` with the same arguments would do, and write nothing. The result holds the pin
    ``std_install`` would return and the patch that installs it; ``std_apply_patch`` applies the patch on WRAPP's
    storage backends, and a caller with storage of its own applies it itself.

    Only small files are read. In each source: the index, and the definition and the ``.metadata/`` files of the
    packages of the closure. Their content is not read, so a source need not hold it: a folder with a package's
    definition and ``.metadata/`` is enough. At the destination: its ``.metadata/`` files and, to protect local
    edits, the content files the install would change. Those are hashed where they are, unless ``catalog`` says
    what is in the destination: then no content file is read there either.

    The patch holds:

    - a copy operation for every content file that is new or changed, from its file in the source folder of its
      package (``src``) to its place in the destination (``dst``). It names the ``hashes`` and ``size`` of the BOM
      entry, which the copy must have, and with ``verify`` the WRAPP hash of the source file;
    - a copy operation without ``hashes`` for every file in the ``.metadata/`` of a newly carried package that its
      definition does not register (post-creation metadata, covered by no hash);
    - create-file operations for the carried metadata of the packages that are new in the closure (definition, BOM,
      dependency index and the other registered metadata, as verified), for the new dependency index and, when it
      changes, for the workspace file;
    - delete operations for the content no package of the new closure needs any more and for the carried metadata
      that is no longer reachable.

    :param package_id: ``package_id`` to install (case-sensitive).
    :param destination_url: Destination folder URL: an empty or missing folder, or a working folder. Its definition
        and ``.metadata/`` files must be readable there.
    :param sources: Index file URLs, folder URLs holding an index, or package folder URLs, searched in order.
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param path: Install path in a working folder.
    :param allow_incomplete: Accept packages with missing registered metadata files other than BOM and index.
    :param catalog: A catalog of the destination, trusted in place of hashing its files (see ``std_status``). A
        destination that is not a working folder yet needs none.
    :param verify: Hash the content of every package in its source before planning and skip sources whose content
        does not match (the sources must hold the content then), and hash the files a ``catalog`` lists again where
        they are.
    :param context: Optionally, global configuration parameters.
    :return: The pin and the patch. The patch is empty when the package is already installed.
    :raises FailedCommand: On ambiguous or missing packages, verification failures, conflicts or local modifications.
    :raises StorageOperationError: When storage operations fail.
    """
    return await plan_install(
        package_id,
        destination_url,
        sources=sources,
        package_hash=package_hash,
        path=path,
        allow_incomplete=allow_incomplete,
        catalog=catalog,
        verify=verify,
    )


async def plan_install(
    package_id: str,
    destination_url: str,
    *,
    sources: List[str],
    package_hash: Optional[str],
    path: Optional[str],
    allow_incomplete: bool,
    catalog: Optional[Catalog],
    verify: bool,
) -> Plan[PackagePin]:
    """What :func:`std_plan_install` returns."""
    if path is not None:
        try:
            validate_install_path(path)
        except ValueError as e:
            raise FailedCommand(f"Invalid install of '{package_id}' into '{destination_url}': {e}") from e
    if not sources:
        raise FailedCommand(f"No source given to install '{package_id}' from")
    folder = listed_files(catalog, destination_url) if catalog is not None else None
    if folder is not None and verify:
        folder = await verified_files(destination_url, folder)

    resolver = Resolver(sources, allow_incomplete=allow_incomplete, verify=verify)
    top = await resolver.resolve(package_id, package_hash)
    fetched = await resolver.fetch_closure(top)
    incomplete = [p.pin for _h, p in sorted(fetched.items()) if p.missing_metadata]

    root = await read_root(destination_url)
    if root is not None and root.package is not None:
        raise FailedCommand(
            f"'{destination_url}' holds the package '{root.package.definition.package_id}'; packages are immutable. "
            "Run 'wrapp std init' on it to turn it into a working folder first"
        )
    if root is None:
        if path is not None:
            raise FailedCommand(
                f"'{destination_url}' is not a working folder, so '{top.pin.package_id}' would become its base package at "
                "the root; an install path needs a working folder (see std init)"
            )
        changes: Optional[Changes] = await _plan_into_empty(destination_url, top, fetched, incomplete, folder)
    else:
        changes = _plan_into_working_folder(root, top, fetched, path, incomplete)
    if changes is None:
        logger.info(f"'{top.pin.package_id}' ({top.pin.package_hash}) is already installed in '{destination_url}'")
        return Plan(result=top.pin, patch=Patch())

    check_planned_closure(changes.new_closure, top.pin.package_id)
    check_case_only_paths(destination_url, set(changes.new_closure.files) | set(changes.base_writes), f"Installing '{top.pin.package_id}'")
    await check_no_links(destination_url, planned_paths(changes), f"Installing '{top.pin.package_id}'")
    writes, deletes = await plan_content_changes(
        destination_url, changes.old_closure, changes.new_closure, content_sources(fetched), folder
    )
    writes.update(changes.base_writes)
    return Plan(result=top.pin, patch=await patch_for(destination_url, changes, writes, deletes, fetched))


# ---------------------------------------------------------------------------------------------------------------------
# Resolving and verifying packages through indexes
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ContentSource:
    """Where the bytes of a content file are: the file of ``package_id`` at ``relative_path`` in its source folder
    (``url``), and the ``digest`` they must have: its BOM entry, with the WRAPP hash too when the file was hashed
    while verifying the source. Content is never held in memory: it is copied from ``url`` when it is installed, and
    the copy is checked against ``digest``."""

    url: str
    digest: ContentDigest
    package_id: str
    relative_path: str


@dataclass
class FetchedPackage:
    """A package fetched through an index and verified against its pin: its definition, its BOM and its other
    registered metadata (SDD steps 1-3), and with ``verify`` its content too (step 4).

    ``folder`` is the package as read from its storage location, ``root`` the same package as a composition root
    with its carried store, ``contents`` maps the SHA-256 of every content file to its source, and
    ``definition_url`` is the URL of the definition as the index names it. ``missing_metadata`` names the
    registered metadata files the package lacks, accepted with the incomplete-metadata opt-in.
    """

    pin: PackagePin
    folder: PackageFolder
    root: Root
    contents: Dict[str, ContentSource]
    definition_url: str
    missing_metadata: List[str] = field(default_factory=list)


def content_sources(fetched: Mapping[str, FetchedPackage]) -> Dict[str, ContentSource]:
    """The sources of the content files of all ``fetched`` packages, by SHA-256."""
    sources: Dict[str, ContentSource] = {}
    for package in fetched.values():
        sources.update(package.contents)
    return sources


class Resolver:
    """Looks pins up in the indexes of the sources (in order) and fetches verified packages, cached by hash.
    ``allow_incomplete`` accepts packages with missing registered metadata other than BOM and index. ``verify``
    hashes the content of a candidate too, so that a source with content that does not match is skipped."""

    def __init__(self, sources: List[str], *, allow_incomplete: bool = False, verify: bool = False) -> None:
        self._sources = list(sources)
        self._allow_incomplete = allow_incomplete
        self._verify = verify
        self._lines: Dict[str, List[RepositoryIndexLine]] = {}
        self._fetched: Dict[str, FetchedPackage] = {}

    async def lines(self, source: str) -> List[RepositoryIndexLine]:
        """The index lines of ``source`` (read once)."""
        if source not in self._lines:
            self._lines[source] = await read_source_index(source)
        return self._lines[source]

    async def resolve(self, package_id: str, package_hash: Optional[str]) -> FetchedPackage:
        """Find ``package_id`` (narrowed by ``package_hash``) through the indexes and fetch it.

        FailedCommand when nothing matches or when several hashes match and no ``package_hash`` was given.
        """
        if package_hash is not None:
            try:
                package_hash = validate_sha256(package_hash.lower(), "package_hash")
            except ValueError as e:
                raise FailedCommand(f"Invalid package_hash for '{package_id}': {e}") from e
        candidates: List[RepositoryIndexLine] = []
        for source in self._sources:
            candidates.extend(find_by_package_id(await self.lines(source), package_id, package_hash))
        pins = unique_pins(candidates)
        if not pins:
            narrowed = f" with package_hash {package_hash}" if package_hash else ""
            raise FailedCommand(f"Package '{package_id}'{narrowed} was not found in sources {', '.join(self._sources)}")
        if len(pins) > 1:
            revisions = {line.package_hash_hex: line.revision for line in candidates if line.revision}
            described = "; ".join(
                f"{p.package_hash}" + (f" (revision {revisions[p.package_hash]})" if p.package_hash in revisions else "") for p in pins
            )
            raise FailedCommand(
                f"Package id '{package_id}' is ambiguous in sources {', '.join(self._sources)}: {described}. "
                "Select one with its package_hash."
            )
        return await self.fetch(pins[0])

    async def fetch(self, pin: PackagePin) -> FetchedPackage:
        """Fetch and verify the package ``pin`` names from the first source holding a valid copy. Candidates that don't
        verify are skipped with a warning."""
        cached = self._fetched.get(pin.package_hash)
        if cached is not None:
            if cached.pin.package_id != pin.package_id:
                raise FailedCommand(
                    f"Pin '{pin.package_id}' ({pin.package_hash}) names a package whose package_id is '{cached.pin.package_id}'"
                )
            return cached
        failures: List[str] = []
        for source in self._sources:
            for line in find_by_hash(await self.lines(source), pin.package_hash):
                try:
                    package = await fetch_candidate(
                        index_url_for(source), line, pin, allow_incomplete=self._allow_incomplete, verify=self._verify
                    )
                except FailedCommand as e:
                    logger.warning(f"Skipping candidate for '{pin.package_id}' in '{source}': {e}")
                    failures.append(f"{source}: {e}")
                    continue
                self._fetched[pin.package_hash] = package
                return package
        if failures:
            raise FailedCommand(f"No valid copy of '{pin.package_id}' ({pin.package_hash}) found: " + "; ".join(failures))
        raise FailedCommand(f"Package '{pin.package_id}' ({pin.package_hash}) was not found in sources {', '.join(self._sources)}")

    async def fetch_closure(self, top: FetchedPackage) -> Dict[str, FetchedPackage]:
        """``top`` and every package of its closure, fetched by hash through the same sources."""
        result: Dict[str, FetchedPackage] = {top.pin.package_hash: top}
        pending = [e.to_pin() for e in top.folder.dependencies()]
        while pending:
            pin = pending.pop()
            if pin.package_hash in result:
                continue
            package = await self.fetch(pin)
            result[pin.package_hash] = package
            pending.extend(e.to_pin() for e in package.folder.dependencies())
        return result


async def fetch_candidate(
    index_url: str, line: RepositoryIndexLine, pin: PackagePin, *, allow_incomplete: bool = False, verify: bool = False
) -> FetchedPackage:
    """Read and verify the package a line names: its definition against the pin, its BOM and its other registered
    metadata against the definition, and its carried metadata offline (steps 1 to 3). Its content is not read, and
    need not be there, unless ``verify``: then every content file is hashed and checked against its BOM entry (step
    4).

    With ``allow_incomplete``, missing registered metadata files other than the BOM and the dependency index (of the
    package and of its carried folders) are logged as warnings instead of refusing the package.
    """
    folder_url = resolve_line_folder(index_url, line)
    folder = await read_package_folder(folder_url)
    if folder is None:
        raise FailedCommand(f"'{definition_url(folder_url)}' does not exist")
    definition = folder.definition
    if definition.package_id != pin.package_id:
        raise FailedCommand(f"'{definition_url(folder_url)}' has package_id '{definition.package_id}', expected '{pin.package_id}'")
    if definition.package_hash_hex != pin.package_hash:
        raise FailedCommand(f"'{definition_url(folder_url)}' has package_hash {definition.package_hash_hex}, expected {pin.package_hash}")
    root = Root(url=folder_url, package=folder, index=folder.index, index_bytes=folder.index_bytes)
    await read_store(root)
    closure = compute_closure(root, standalone=True, allow_incomplete=allow_incomplete)
    if closure.problems:
        raise FailedCommand(f"'{pin.package_id}' does not verify: " + "; ".join(p.message for p in closure.problems))
    for warning in closure.warnings:
        logger.warning(f"Incomplete package accepted: {warning.message}")
    assert folder.bom is not None  # a missing BOM is a problem above
    items = folder.bom.items
    urls = [file_url(folder_url, item.relative_path) for item in items]
    # Step 4, streamed and only with verify: every content file is hashed from a local file holding it (never read
    # into memory). Otherwise the BOM entry says what the file must be, and the copy is checked against it.
    digests: List[Optional[ContentDigest]] = [ContentDigest(hashes=dict(item.hash or {}), size=item.size) for item in items]
    if verify:
        digests = await digest_files(urls, wrapp_hash=True)
    contents: Dict[str, ContentSource] = {}
    for item, url, digest in zip(items, urls, digests):
        expected = (item.hash or {})["sha256"]
        if digest is None:
            raise FailedCommand(f"Content file '{item.relative_path}' of '{pin.package_id}' is missing in '{folder_url}'")
        if missing_or_mismatching(digest, expected, item.size):
            raise FailedCommand(
                f"Content file '{item.relative_path}' of '{pin.package_id}' in '{folder_url}' does not match its BOM entry "
                f"(expected {expected}, got {digest.sha256})"
            )
        contents[expected] = ContentSource(url=url, digest=digest, package_id=pin.package_id, relative_path=item.relative_path)
    source_url = resolve_line_url(index_url, line)
    return FetchedPackage(
        pin=pin, folder=folder, root=root, contents=contents, definition_url=source_url, missing_metadata=missing_optional_metadata(folder)
    )


# ---------------------------------------------------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class Changes:
    """What an install, update or uninstall changes in a working folder, before it becomes a patch.

    ``store_writes`` are the hashes whose carried folders are written, ``store_deletes`` those removed.
    ``base_writes`` are the base package's content files (relative path -> SHA-256) for a new working folder.
    ``index_bytes`` is the new index (``b""`` removes it), ``workspace_bytes`` the new workspace file.
    """

    old_closure: Optional[Closure]
    new_closure: Closure
    store_writes: List[str] = field(default_factory=list)
    store_deletes: List[str] = field(default_factory=list)
    base_writes: Dict[str, str] = field(default_factory=dict)
    index_bytes: Optional[bytes] = None
    workspace_bytes: Optional[bytes] = None


def relocate(folder: PackageFolder, root_url: str) -> PackageFolder:
    """``folder`` as a carried folder below ``root_url`` (pure)."""
    package_hash = folder.definition.package_hash_hex
    return replace(folder, url=carried_folder_url(root_url, package_hash), location=carried_folder_relative_path(package_hash))


def reachable_hashes(root: Root) -> Set[str]:
    """The hashes of the carried folders the root's indexes and base package reach (in memory)."""
    found: Set[str] = set()
    pending = [e.package_hash_hex for e in root.dependencies()]
    if root.base_pin is not None:
        pending.append(root.base_pin.package_hash)
    while pending:
        package_hash = pending.pop()
        if package_hash in found:
            continue
        found.add(package_hash)
        folder = root.store.get(package_hash)
        if folder is not None:
            pending.extend(e.package_hash_hex for e in folder.dependencies())
    return found


def store_changes(old: Optional[Root], new: Root) -> Tuple[List[str], List[str]]:
    """Carried folders to write (reachable now, not before) and to delete (reachable before, not now)."""
    before = reachable_hashes(old) if old is not None else set()
    after = reachable_hashes(new)
    return sorted(after - before), sorted(before - after)


def _carried_store(root_url: str, fetched: Dict[str, FetchedPackage]) -> Dict[str, Optional[PackageFolder]]:
    return {h: relocate(p.folder, root_url) for h, p in fetched.items()}


def with_incomplete(workspace: WorkspaceFile, incomplete: List[PackagePin]) -> WorkspaceFile:
    """``workspace`` recording the ``incomplete`` packages too (unchanged when it already records them all)."""
    known = workspace.incomplete_hashes()
    added = [PinObject.from_pin(pin) for pin in incomplete if pin.package_hash not in known]
    if not added:
        return workspace
    return workspace.model_copy(update={"incomplete_packages": list(workspace.incomplete_packages or []) + added})


async def _plan_into_empty(
    destination_url: str,
    top: FetchedPackage,
    fetched: Dict[str, FetchedPackage],
    incomplete: List[PackagePin],
    folder: Optional[Dict[str, ListedFile]],
) -> "Changes":
    if any(e.resolved_install_path.startswith("..") for e in top.folder.dependencies()):
        raise FailedCommand(
            f"'{top.pin.package_id}' declares dependencies next to itself ('../'), so it can't be the base package at the "
            f"root of '{destination_url}'; install it into a working folder at a path instead"
        )
    base_writes = {item.relative_path: (item.hash or {})["sha256"] for item in (top.folder.bom.items if top.folder.bom else [])}
    await check_destination_is_empty(destination_url, sorted(base_writes), folder)
    workspace = with_incomplete(WorkspaceFile(base_package=PinObject.from_pin(top.pin), install_source=top.definition_url), incomplete)
    root = Root(
        url=destination_url,
        workspace=workspace,
        workspace_bytes=workspace.to_json_bytes(),
        index=top.folder.index,
        index_bytes=top.folder.index_bytes,
        store=_carried_store(destination_url, fetched),
    )
    new_closure = compute_closure(root)
    clashes = [rel for rel, owners in new_closure.files.items() if rel in base_writes and base_writes[rel] != owners[0].sha256]
    if clashes:
        raise FailedCommand(
            f"'{top.pin.package_id}' and its dependencies list different content for {', '.join(repr(c) for c in sorted(clashes))}"
        )
    writes, _deletes = store_changes(None, root)
    return Changes(
        old_closure=None,
        new_closure=new_closure,
        store_writes=writes,
        base_writes=base_writes,
        index_bytes=top.folder.index_bytes,
        workspace_bytes=root.workspace_bytes,
    )


def with_entry(index: Optional[DependencyIndex], entry: DependencyEntry) -> DependencyIndex:
    """A copy of ``index`` where ``entry`` replaces the entry with the same ``package_id`` and install path (in
    place) or is appended."""
    current = index.dependencies if index is not None else []
    entries = [entry if e.key == entry.key else e for e in current]
    if not any(e.key == entry.key for e in current):
        entries.append(entry)
    if index is None:
        return DependencyIndex(dependencies=entries)
    return index.model_copy(update={"dependencies": entries})


def _plan_into_working_folder(
    root: Root, top: FetchedPackage, fetched: Dict[str, FetchedPackage], path: Optional[str], incomplete: List[PackagePin]
) -> Optional["Changes"]:
    entry = DependencyEntry(package_id=top.pin.package_id, package_hash=top.pin.package_hash_object(), install_path=path)
    existing = next((e for e in root.dependencies() if e.key == entry.key), None)
    if existing is not None and existing.package_hash_hex == top.pin.package_hash and existing.install_path == path:
        return None
    if existing is not None:
        # Replaced in place: the entry keeps its publish_location and unknown fields (PKG.META.003).
        entry = existing.model_copy(update={"package_hash": entry.package_hash, "install_path": path})
    new_index = with_entry(root.index, entry)
    store = {h: f for h, f in _carried_store(root.url, fetched).items() if h not in root.store or root.store[h] is None}
    new_root = with_index(root, new_index, store)
    workspace_bytes: Optional[bytes] = None
    if root.workspace is not None:
        workspace = with_incomplete(root.workspace, incomplete)
        if workspace is not root.workspace:
            workspace_bytes = workspace.to_json_bytes()
            new_root = replace(new_root, workspace=workspace, workspace_bytes=workspace_bytes)
    writes, deletes = store_changes(root, new_root)
    return Changes(
        old_closure=compute_closure(root),
        new_closure=compute_closure(new_root),
        store_writes=writes,
        store_deletes=deletes,
        index_bytes=new_root.index_bytes,
        workspace_bytes=workspace_bytes,
    )


def planned_paths(plan: Changes) -> List[str]:
    """Every path (relative to the working folder) a plan may read, write or delete: the files of the old and new
    closures, the base package's files, the carried folders written or removed, the index and the workspace file."""
    paths: Set[str] = set(plan.new_closure.files) | set(plan.base_writes)
    if plan.old_closure is not None:
        paths |= set(plan.old_closure.files)
    paths |= {carried_folder_relative_path(h) for h in plan.store_writes + plan.store_deletes}
    paths |= {f"{METADATA_DIR}/{DEPENDENCIES_FILE}", f"{METADATA_DIR}/{WORKSPACE_FILE}"}
    return sorted(paths)


async def check_no_links(root_url: str, relative_paths: List[str], what: str) -> None:
    """FailedCommand when writing or deleting ``relative_paths`` below ``root_url`` would go through or replace a
    symbolic link (or junction): nothing is ever written through a link."""
    links = await linked_prefixes(root_url, relative_paths)
    if links:
        raise FailedCommand(
            f"{what} is refused: {describe_paths(links)} in '{root_url}' "
            f"{'is a symbolic link' if len(links) == 1 else 'are symbolic links'}, and nothing is written through links. "
            "Replace them with folders or files"
        )


def check_planned_closure(closure: Closure, package_id: str) -> None:
    """FailedCommand when the planned closure has conflicts or does not verify."""
    if closure.conflicts:
        raise FailedCommand(f"Installing '{package_id}' is refused: " + "; ".join(c.message for c in closure.conflicts))
    if closure.problems:
        raise FailedCommand(
            f"Installing '{package_id}' is refused, the resulting closure does not verify: "
            + "; ".join(f"{p.path}: {p.message}" for p in closure.problems)
        )


async def plan_content_changes(
    root_url: str,
    old: Optional[Closure],
    new: Closure,
    contents: Mapping[str, ContentSource],
    folder: Optional[Dict[str, ListedFile]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """Three-way content change from the ``old`` to the ``new`` closure with the files on disk as local state.

    Returns the files to write (relative path -> SHA-256, each available in ``contents``) and the files to delete.
    The files on disk are hashed streaming, never read into memory; or they are those of ``folder``, when the
    caller's catalog says what is in the folder.
    Files whose expected hash doesn't change are left as they are on disk (local edits survive). FailedCommand when a
    file the change would overwrite or delete is locally modified, or when a new file would overwrite a different
    file that no BOM lists (e.g. the working folder's own content).
    """
    old_files = old.expected_files() if old is not None else {}
    new_files = new.expected_files()
    paths = sorted([p for p, sha in new_files.items() if old_files.get(p) != sha] + [p for p in old_files if p not in new_files])
    if folder is not None:
        on_disk: List[Optional[str]] = [folder[p].sha256 if p in folder else None for p in paths]
    else:
        on_disk = [None if d is None else d.sha256 for d in await digest_files([file_url(root_url, p) for p in paths])]
    writes: Dict[str, str] = {}
    deletes: List[str] = []
    refused: List[str] = []
    for rel, local in zip(paths, on_disk):
        base = old_files.get(rel)
        target = new_files.get(rel)
        owners = new.owners(rel) or (old.owners(rel) if old is not None else [])
        owner_ids = ", ".join(sorted({o.instance.pin.package_id for o in owners}))
        if target is None:
            if local is None:
                continue
            if local != base:
                refused.append(f"'{rel}' ({owner_ids}) is locally modified and would be removed")
                continue
            deletes.append(rel)
            continue
        if local == target:
            continue
        if local is not None and local != base:
            if base is None:
                refused.append(f"'{rel}' already exists with different content and would be overwritten by {owner_ids}")
            else:
                refused.append(f"'{rel}' ({owner_ids}) is locally modified and would be changed")
            continue
        if target not in contents:
            raise FailedCommand(f"Content for '{rel}' ({owner_ids}, sha256 {target}) is not available")
        writes[rel] = target
    if refused:
        raise FailedCommand("Refused to change local files: " + "; ".join(refused))
    return writes, deletes


# ---------------------------------------------------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------------------------------------------------


def file_url(root_url: str, relative_path: str) -> str:
    """URL of a file given relative to ``root_url``."""
    parts = [p for p in relative_path.split("/") if p]
    return join_url_path(root_url, *parts) if parts else root_url


async def list_tree(url: str) -> Optional[List[str]]:
    """Relative POSIX paths of all files below folder ``url``; ``[]`` for a missing folder, None without listing.

    A linked local folder is one path and is never walked: storage lists a symbolic link to a folder as a file, but a
    Windows junction as a folder, and a junction to an ancestor would be walked forever.
    """
    if not wrapp_list_directory_supported(url):
        return None
    found: List[str] = []

    async def walk(folder_url: str, prefix: str) -> None:
        try:
            entries = [entry async for entry in wrapp_list_directory(folder_url)]
        except StorageOperationError as e:
            if e.result in (Result.ERROR_NOT_FOUND, Result.ERROR_WRONG_TYPE):
                return
            raise
        except FileNotFoundError:
            return
        for entry in entries:
            entry_name = entry.relative_path.replace("\\", "/").rstrip("/").split("/")[-1]
            if not entry_name:
                continue
            child_url = join_url_path(folder_url, entry_name)
            child_path = local_path(child_url)
            if is_folder(entry) and not (child_path is not None and is_link(child_path)):
                await walk(child_url, f"{prefix}{entry_name}/")
            else:
                found.append(f"{prefix}{entry_name}")

    await walk(url, "")
    return sorted(found)


@dataclass
class CarriedCopy:
    """The files of a carried copy of a package folder, relative to the copy. ``files`` is the verified snapshot
    (definition, BOM, index, registered metadata) as read and verified; ``extra`` maps the post-creation files of its
    ``.metadata/``, which no hash covers, to their URLs: they are copied as they are, never read into memory."""

    files: Dict[str, bytes]
    extra: Dict[str, str] = field(default_factory=dict)

    def paths(self) -> List[str]:
        """Every relative path of the copy."""
        return sorted(set(self.files) | set(self.extra))


async def carried_copy_files(folder: PackageFolder) -> CarriedCopy:
    """The files of a carried copy of ``folder``: the verified snapshot plus, where storage can list, the
    post-creation files of its ``.metadata/``. Nothing from its own carried store ``.metadata/dependencies/`` is
    included."""
    files = snapshot_files(folder)
    extra: Dict[str, str] = {}
    listed = await list_tree(metadata_url(folder.url))
    for rel in listed or []:
        path = f"{METADATA_DIR}/{rel}"
        if path in files or is_carried_store_path(rel):
            continue
        extra[path] = file_url(folder.url, path)
    return CarriedCopy(files=files, extra=extra)


async def write_carried_copy(context: CommandParameters, carried: CarriedCopy, target_url: str, what: str) -> None:
    """Write a carried copy below ``target_url``: the snapshot from memory, the post-creation files copied."""
    for rel, data in sorted(carried.files.items()):
        await write_file(context, file_url(target_url, rel), data)
    await copy_files(context, [ContentCopy(url, file_url(target_url, rel)) for rel, url in sorted(carried.extra.items())], what)


async def check_destination_is_empty(destination_url: str, planned: List[str], folder: Optional[Dict[str, ListedFile]] = None) -> None:
    """FailedCommand when ``destination_url`` holds any file, ``.metadata/`` included. A missing folder is empty.
    Without listing support, only the ``planned`` files are checked. The content files of ``folder`` count too, when
    the caller's catalog says what is in the folder."""
    existing = await list_tree(destination_url)
    if existing is None:
        existing = [rel for rel in planned if await stat_file(file_url(destination_url, rel)) is not None]
    existing = sorted(set(existing) | set(folder or ()))
    if existing:
        shown = ", ".join(f"'{rel}'" for rel in existing[:5]) + (", ..." if len(existing) > 5 else "")
        raise FailedCommand(
            f"'{destination_url}' is not a working folder but is not empty ({shown}). "
            "Run 'wrapp std init' on it first to make it a working folder, or install into an empty folder"
        )


async def write_file(context: CommandParameters, url: str, data: bytes) -> None:
    """Write ``data`` to ``url``; StorageOperationError on failure."""
    result = await wrapp_write_file_bytes(context, url, data)
    if result != Result.OK:
        raise StorageOperationError(f"Can't write {url}: {result}", result)


async def delete_file(context: CommandParameters, url: str) -> None:
    """Delete the file at ``url`` (a missing file is fine); StorageOperationError on failure."""
    result = await wrapp_delete_item(context, url)
    if result not in (Result.OK, Result.ERROR_NOT_FOUND):
        raise StorageOperationError(f"Can't delete {url}: {result}", result)


async def delete_files(context: CommandParameters, root_url: str, relative_paths: List[str]) -> None:
    """Delete files below ``root_url`` and then, best effort, the folders this left empty (never ``root_url``)."""
    for rel in relative_paths:
        await delete_file(context, file_url(root_url, rel))
    candidates = set()
    for rel in relative_paths:
        folder = posixpath.dirname(rel)
        while folder:
            candidates.add(folder)
            folder = posixpath.dirname(folder)
    for folder in sorted(candidates, key=lambda f: (-f.count("/"), f)):
        url = file_url(root_url, folder)
        remaining = await list_tree(url)
        if remaining is None:
            return
        if not remaining:
            # Fails harmlessly when the folder still holds (empty) subfolders or is already gone.
            await wrapp_delete_item(context, url)


async def delete_carried_folder(context: CommandParameters, root_url: str, package_hash: str) -> None:
    """Delete every file of the carried folder of ``package_hash`` below ``root_url``."""
    prefix = carried_folder_relative_path(package_hash)
    listed = await list_tree(file_url(root_url, prefix))
    if listed is None:
        raise FailedCommand(f"Can't remove carried folder '{prefix}': storage of '{root_url}' does not support listing")
    await delete_files(context, root_url, [f"{prefix}/{rel}" for rel in listed])


async def patch_for(
    root_url: str,
    changes: Changes,
    writes: Dict[str, str],
    deletes: List[str],
    fetched: Dict[str, FetchedPackage],
) -> Patch:
    """The patch that makes ``changes`` in the working folder at ``root_url``. Nothing is written.

    ``writes`` maps relative paths to the SHA-256 of the content to copy there, from the sources of the ``fetched``
    packages; ``deletes`` are the content files to delete. The carried folders that are written and removed are
    listed here: the post-creation metadata of a new one is copied as it is, and every file of a removed one is
    deleted.
    """
    patch = Patch()
    sources = content_sources(fetched)
    missing = sorted(rel for rel, sha256 in writes.items() if sha256 not in sources)
    if missing:
        raise FailedCommand(f"Content for {', '.join(repr(rel) for rel in missing)} is not available")
    for rel, sha256 in sorted(writes.items()):
        source = sources[sha256]
        patch.add(
            PatchOpCopy(
                src=source.url,
                dst=file_url(root_url, rel),
                hash=source.digest.wrapp_hash,
                hashes=dict(source.digest.hashes),
                size=source.digest.size,
                item_type=ItemType.file,
                explanation=f"Content file '{source.relative_path}' of '{source.package_id}'",
            )
        )
    for rel in deletes:
        patch.add(PatchOpDelete(url=file_url(root_url, rel)))
    for package_hash in changes.store_deletes:
        prefix = carried_folder_relative_path(package_hash)
        listed = await list_tree(file_url(root_url, prefix))
        if listed is None:
            raise FailedCommand(f"Can't remove carried folder '{prefix}': storage of '{root_url}' does not support listing")
        for rel in listed:
            patch.add(PatchOpDelete(url=file_url(root_url, f"{prefix}/{rel}")))
    for package_hash in changes.store_writes:
        package = fetched.get(package_hash)
        if package is None:
            continue  # already carried
        prefix = carried_folder_relative_path(package_hash)
        carried = await carried_copy_files(package.folder)
        for rel, data in sorted(carried.files.items()):
            patch.add(PatchOpCreateFile(dst=file_url(root_url, f"{prefix}/{rel}"), data=data))
        for rel, url in sorted(carried.extra.items()):
            patch.add(
                PatchOpCopy(
                    src=url,
                    dst=file_url(root_url, f"{prefix}/{rel}"),
                    item_type=ItemType.file,
                    explanation=f"Post-creation metadata file '{rel}' of '{package.pin.package_id}'",
                )
            )
    if changes.index_bytes is not None:
        index_url = metadata_url(root_url, DEPENDENCIES_FILE)
        if changes.index_bytes:
            patch.add(PatchOpCreateFile(dst=index_url, data=changes.index_bytes))
        else:
            patch.add(PatchOpDelete(url=index_url))
    if changes.workspace_bytes is not None:
        patch.add(PatchOpCreateFile(dst=metadata_url(root_url, WORKSPACE_FILE), data=changes.workspace_bytes))
    return patch
