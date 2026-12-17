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

"""``wrapp std verify``: full verification of a package found through an index."""

from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Dict,
    FrozenSet,
    List,
    Optional,
    Set,
    Tuple,
)
from urllib.parse import urlsplit

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.datastructures.package_standard import (
    guard_package_standard_metadata_relative_path,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.closure import (
    PackageFolder,
    Root,
    compute_closure,
    join_relative,
    read_package_folder,
    read_store,
)
from wrapp.std.commands._cli import (
    StdOutputFormat,
    StdOutputFormatOption,
    run_cli,
    std_app,
)
from wrapp.std.commands.install import list_tree
from wrapp.std.hashing import (
    FIRST1M_HASH,
    recompute_package_hash,
)
from wrapp.std.model import (
    CLEAN_KINDS,
    DEFINITION_FILE,
    STATUS_LINK,
    STATUS_MISSING,
    STATUS_MODIFIED,
    STATUS_PIN_MISMATCH,
    STATUS_UNLISTED,
    RepositoryIndexLine,
    StatusItem,
    carried_folder_relative_path,
    is_excluded_from_content,
)
from wrapp.std.output import (
    is_clean,
    verify_output,
)
from wrapp.std.paths import find_links
from wrapp.std.repository import (
    find_by_hash,
    find_by_package_id,
    index_url_for,
    read_source_index,
    resolve_line_folder,
    resolve_line_url,
)
from wrapp.std.transfer import (
    ContentDigest,
    digest_files,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.utils import (
    FailedCommand,
    join_url_path,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd


@std_app.command(name="verify")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_verify_command(
    package_id: str = typer.Argument(..., help="package_id to verify"),
    repo: str = typer.Argument(..., help="Index file, folder holding one, or package folder"),
    package_hash: Optional[str] = typer.Option(None, "--hash", help="SHA-256 package_hash to select one candidate"),
    allow_incomplete: bool = typer.Option(
        False, "--allow-incomplete", help="Accept missing registered metadata files other than BOM and index (reported as warnings)"
    ),
    recursive: bool = typer.Option(
        True, "--recursive/--no-recursive", help="Also verify the dependencies in the same index (default), or only the package"
    ),
    output_format: StdOutputFormat = StdOutputFormatOption,
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Fully verify PACKAGE_ID in REPO, including content and its dependencies. Exit code 1 when invalid, also with a JSON document.
    """
    context, _ = context_from_params()
    items = await run_cli(
        f"std verify '{package_id}'",
        context,
        std_verify(package_id, repo, package_hash=package_hash, allow_incomplete=allow_incomplete, recursive=recursive, context=context),
    )
    if output_format == StdOutputFormat.json:
        print(verify_output(items).model_dump_json())
    else:
        for item in items:
            print(f"{item.kind}\t{item.path}\t{item.message}")
    if not is_clean(items):
        raise typer.Exit(1)
    if output_format == StdOutputFormat.normal:
        print("valid")


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_verify(
    package_id: str,
    repo_url: str,
    *,
    package_hash: Optional[str] = None,
    allow_incomplete: bool = False,
    recursive: bool = True,
    context: CommandParameters = CommandParameters(),
) -> List[StatusItem]:
    """
    Full verification of ``package_id`` found through the index of ``repo_url`` (definition,
    registered metadata, content hash, content files, and recursively its dependencies, which must be listed in the
    same index). Unregistered (post-creation) files in ``.metadata/`` are covered by no hash and are not checked. A
    symbolic link inside a package folder is a ``link`` finding: a package holds regular files only. A file that
    its BOM doesn't list, and a carried folder that none of its indexes reach, are ``unlisted`` findings.

    Without ``recursive``, only the package itself is verified: its definition, registered metadata, content hash,
    content files and folder, and its carried metadata offline (carried definitions recompute to their pins, carried
    registered metadata match, conflicts); the dependency packages are never looked up or read.

    :param package_id: ``package_id`` (case-sensitive).
    :param repo_url: Index file URL, folder URL holding an index, or package folder URL (read as an index with that
        one package; an index wins).
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param allow_incomplete: Report registered metadata files other than the BOM and the dependency index that are
        missing as ``metadata_missing`` warnings instead of ``metadata_mismatch`` findings.
    :param recursive: Also verify every dependency found in the same index (default); False verifies the package and
        its carried metadata only.
    :param context: Optionally, global configuration parameters.
    :return: The findings; an empty list means valid. With ``allow_incomplete``, a list of ``metadata_missing``
        warnings only means valid but incomplete.
    :raises FailedCommand: When the package is not found or ambiguous.
    :raises StorageOperationError: When storage operations fail.
    """
    lines = await read_source_index(repo_url)
    line = select_candidate(lines, package_id, package_hash, repo_url)
    result = await verify_in_repository(repo_url, lines, line, allow_incomplete=allow_incomplete, recursive=recursive)
    return result.items


def select_candidate(lines: List[RepositoryIndexLine], package_id: str, package_hash: Optional[str], repo_url: str) -> RepositoryIndexLine:
    """The index line for ``package_id`` (narrowed by ``package_hash``).

    FailedCommand when no line matches or, without ``package_hash``, when lines with several hashes match.
    """
    candidates = find_by_package_id(lines, package_id, package_hash)
    if not candidates:
        wanted = f"'{package_id}'" + (f" with package_hash {package_hash}" if package_hash else "")
        raise FailedCommand(f"Package {wanted} not found in '{repo_url}'")
    hashes = sorted({c.package_hash_hex for c in candidates})
    if len(hashes) > 1:
        described = "; ".join(f"{c.package_hash_hex}" + (f" (revision {c.revision})" if c.revision else "") for c in candidates)
        raise FailedCommand(f"Package '{package_id}' is ambiguous in '{repo_url}': {described}. Pass a package_hash to select one")
    return candidates[0]


@dataclass
class VerifiedPackage:
    """A package of a verified closure: its index line, its folder (as a root with its carried store), its location
    relative to the index's folder, the URL of its definition, and the digests its content files had while they were
    verified (relative path -> digest; content is never held in memory)."""

    line: RepositoryIndexLine
    folder: PackageFolder
    root: Root
    location: str
    definition_url: str
    content: Dict[str, ContentDigest] = field(default_factory=dict)


@dataclass
class RepositoryVerification:
    """Result of verifying a package and its closure in a repository.

    ``items`` are the findings (empty when valid; only ``metadata_missing`` warnings when valid but accepted as
    incomplete); ``packages`` are the packages read, dependencies first, each once.
    """

    items: List[StatusItem] = field(default_factory=list)
    packages: List[VerifiedPackage] = field(default_factory=list)

    @property
    def problems(self) -> List[StatusItem]:
        """The findings that make the closure invalid (everything but ``metadata_missing`` warnings)."""
        return [i for i in self.items if i.kind not in CLEAN_KINDS]


def line_location(line: RepositoryIndexLine, folder_url: str) -> str:
    """Location of a line's package folder for messages: relative to the index's folder, else its URL."""
    suffix = "/" + DEFINITION_FILE
    if line.url == DEFINITION_FILE:
        return ""  # a package folder read as a source
    if line.url.endswith(suffix) and not urlsplit(line.url).scheme and not line.url.startswith("/"):
        return line.url[: -len(suffix)].strip("/")
    return folder_url


@dataclass(frozen=True)
class _Options:
    allow_incomplete: bool
    recursive: bool
    present: FrozenSet[str]
    wrapp_hash: bool
    read_content: bool


async def verify_in_repository(
    repo_url: str,
    lines: List[RepositoryIndexLine],
    line: RepositoryIndexLine,
    *,
    allow_incomplete: bool = False,
    recursive: bool = True,
    present: Optional[Set[str]] = None,
    wrapp_hash: bool = False,
    read_content: bool = True,
) -> RepositoryVerification:
    """Full verification (SDD steps 1 to 5) of the package ``line`` names and, recursively, of its dependencies, which
    must be listed in the same repository index (looked up by ``package_hash``). With ``allow_incomplete``, missing
    registered metadata other than BOM and index is a ``metadata_missing`` warning. Without ``recursive``, the
    dependencies are checked only offline, through the package's carried metadata, and never looked up. Dependencies
    whose ``package_hash`` is in ``present`` (e.g. already in a mirror's target) are not looked up either.

    Content files are hashed streaming, never held in memory; with ``wrapp_hash``, their WRAPP hashes are taken in the
    same pass (for copying them, see :mod:`wrapp.std.transfer`). Without ``read_content`` step 4 is left out: no
    content file is read, and the digests of the packages are their BOM entries."""
    result = RepositoryVerification()
    options = _Options(
        allow_incomplete=allow_incomplete,
        recursive=recursive,
        present=frozenset(present or ()),
        wrapp_hash=wrapp_hash,
        read_content=read_content,
    )
    await _verify_package(repo_url, lines, line, result, set(), options)
    return result


async def _verify_package(
    repo_url: str,
    lines: List[RepositoryIndexLine],
    line: RepositoryIndexLine,
    result: RepositoryVerification,
    visited: Set[str],
    options: _Options,
) -> None:
    if line.package_hash_hex in visited:
        return
    visited.add(line.package_hash_hex)
    items = result.items
    folder_url = resolve_line_folder(index_url_for(repo_url), line)
    location = line_location(line, folder_url)
    definition_path = join_relative(location, DEFINITION_FILE)

    def _problem(kind: str, path: str, message: str) -> None:
        items.append(StatusItem(kind=kind, path=path, package_id=line.package_id, message=message))

    try:
        folder = await read_package_folder(folder_url)
    except FailedCommand as e:
        _problem(STATUS_PIN_MISMATCH, definition_path, str(e))
        return
    if folder is None:
        _problem(STATUS_MISSING, definition_path, f"definition of '{line.package_id}' is missing at '{definition_path}'")
        return

    # Step 1: identity and package_hash against the pin.
    definition = folder.definition
    if definition.package_id != line.package_id:
        _problem(
            STATUS_PIN_MISMATCH,
            definition_path,
            f"'{definition_path}' has package_id '{definition.package_id}', but the index lists '{line.package_id}'",
        )
    recomputed = recompute_package_hash(definition)
    if recomputed != line.package_hash_hex:
        _problem(
            STATUS_PIN_MISMATCH,
            definition_path,
            f"'{definition_path}' hashes to {recomputed}, but the index pins package_hash {line.package_hash_hex}",
        )

    # Steps 2 and 3 for the package itself, and offline verification of its carried metadata (pins, registered
    # metadata, conflicts in its closure).
    root = Root(url=folder_url, package=folder, index=folder.index, index_bytes=folder.index_bytes)
    try:
        await read_store(root)
        closure = compute_closure(root, standalone=True, allow_incomplete=options.allow_incomplete)
    except FailedCommand as e:
        _problem(STATUS_PIN_MISMATCH, definition_path, str(e))
        return
    items.extend(_relocated(closure.problems, location))
    items.extend(_relocated(closure.warnings, location))
    items.extend(_relocated(closure.conflict_items(), location))
    for name in root.unreachable:
        path = join_relative(location, carried_folder_relative_path(name))
        _problem(STATUS_UNLISTED, path, f"carried folder '{path}' of '{definition.package_id}' is not reached by any of its indexes")

    # A package holds regular files only (local storage is the only one with links), and its BOM lists all of them.
    links = await find_links(folder_url)
    for link in links:
        path = join_relative(location, link.path)
        _problem(STATUS_LINK, path, f"'{path}' in '{definition.package_id}' is a symbolic link; a package holds regular files only")
    items.extend(await _check_unlisted(folder, location, definition.package_id, [link.path for link in links]))

    # Step 4: every content file against its BOM entry.
    content_items, content = await _check_content(folder, location, definition.package_id, options.wrapp_hash, options.read_content)
    items.extend(content_items)

    # Step 5: recurse into the dependencies, which must be listed in the same index (unless only the package itself is
    # verified, or the dependency is already present where it is needed).
    for pin in closure.all_pins() if options.recursive else []:
        if pin.package_hash in options.present:
            continue
        found = [c for c in find_by_hash(lines, pin.package_hash) if c.package_id == pin.package_id]
        if not found:
            _problem(
                STATUS_MISSING,
                join_relative(location, carried_folder_relative_path(pin.package_hash)),
                f"dependency '{pin.package_id}' (package_hash {pin.package_hash}) of '{definition.package_id}' is not in the index",
            )
            continue
        await _verify_package(repo_url, lines, found[0], result, visited, options)

    result.packages.append(
        VerifiedPackage(
            line=line,
            folder=folder,
            root=root,
            location=location,
            definition_url=resolve_line_url(index_url_for(repo_url), line),
            content=content,
        )
    )


def _relocated(found: List[StatusItem], location: str) -> List[StatusItem]:
    """Findings with paths relative to the index's folder instead of the package folder."""
    return [StatusItem(kind=i.kind, path=join_relative(location, i.path), package_id=i.package_id, message=i.message) for i in found]


async def _check_unlisted(folder: PackageFolder, location: str, package_id: str, links: List[str]) -> List[StatusItem]:
    """Files in the package folder that are neither its BOM's content, nor its definition or ``.metadata/``, nor
    links (reported separately). Storage that can't list folders is not checked."""
    listed = await list_tree(folder.url)
    if listed is None:
        return []
    bom_paths = {item.relative_path for item in folder.bom.items} if folder.bom is not None else set()
    found: List[StatusItem] = []
    for relative_path in listed:
        if relative_path in bom_paths or is_excluded_from_content(relative_path):
            continue
        if any(relative_path == link or relative_path.startswith(link + "/") for link in links):
            continue
        path = join_relative(location, relative_path)
        found.append(
            StatusItem(
                kind=STATUS_UNLISTED,
                path=path,
                package_id=package_id,
                message=f"'{path}' is in the folder of '{package_id}' but its BOM doesn't list it",
            )
        )
    return found


async def _check_content(
    folder: PackageFolder, location: str, package_id: str, wrapp_hash: bool = False, read: bool = True
) -> Tuple[List[StatusItem], Dict[str, ContentDigest]]:
    """Findings for the content files of ``folder`` against its BOM (in BOM order), and the digests of those that
    match (by relative path). The files are hashed streaming as scheduled, throttled tasks; without ``read`` they
    are not read, and their digests are their BOM entries."""
    bom = folder.bom
    if bom is None:
        return [], {}
    urls: Dict[str, str] = {}
    for item in bom.items:
        try:
            safe = guard_package_standard_metadata_relative_path(item.relative_path)
        except ValueError:
            continue
        if not is_excluded_from_content(safe):
            urls[item.relative_path] = join_url_path(folder.url, *safe.split("/"))
    digests: Dict[str, Optional[ContentDigest]] = {
        item.relative_path: ContentDigest(hashes=dict(item.hash or {}), size=item.size) for item in bom.items
    }
    if read:
        digests = dict(zip(urls, await digest_files(list(urls.values()), wrapp_hash=wrapp_hash)))
    found: List[StatusItem] = []
    content: Dict[str, ContentDigest] = {}
    for item in bom.items:
        path = join_relative(location, item.relative_path)

        def _finding(kind: str, message: str) -> None:
            found.append(StatusItem(kind=kind, path=path, package_id=package_id, message=message))

        if item.relative_path not in urls:
            try:
                guard_package_standard_metadata_relative_path(item.relative_path)
            except ValueError as e:
                _finding(STATUS_PIN_MISMATCH, f"BOM of '{package_id}': {e}")
            continue  # an excluded path is reported as a reserved-path conflict by the closure
        digest = digests[item.relative_path]
        expected = (item.hash or {})["sha256"]
        first1m = (item.hash or {}).get(FIRST1M_HASH)
        if digest is None:
            _finding(STATUS_MISSING, f"content file '{path}' of '{package_id}' is missing")
        elif (item.size is not None and digest.size != item.size) or digest.sha256 != expected:
            _finding(
                STATUS_MODIFIED,
                f"content file '{path}' of '{package_id}' does not match its BOM entry (expected sha256 {expected}, got {digest.sha256})",
            )
        elif first1m is not None and digest.hashes.get(FIRST1M_HASH) != first1m:
            _finding(STATUS_MODIFIED, f"content file '{path}' of '{package_id}' does not match the {FIRST1M_HASH} of its BOM entry")
        else:
            content[item.relative_path] = digest
    return found, content
