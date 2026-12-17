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

"""``wrapp std mirror``: copy a package and its closure from one storage location to another."""

import logging
from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.datastructures.patch import (
    ItemType,
    Patch,
    PatchOpAppendFile,
    PatchOpCopy,
    PatchOpCreateFile,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.case import (
    check_case_only_ids,
    check_case_only_paths,
)
from wrapp.std.closure import (
    metadata_url,
    read_optional_file,
    snapshot_files,
)
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.apply_patch import apply_std_patch
from wrapp.std.commands.install import (
    file_url,
    list_tree,
    reachable_hashes,
)
from wrapp.std.commands.verify import (
    VerifiedPackage,
    select_candidate,
    verify_in_repository,
)
from wrapp.std.model import (
    DEFINITION_FILE,
    METADATA_DIR,
    PackagePin,
    Plan,
    carried_folder_relative_path,
    is_excluded_from_content,
    parse_definition,
)
from wrapp.std.repository import (
    closure_folder_hashes,
    find_by_hash,
    index_folder_url,
    index_line_bytes,
    index_url_for,
    is_hf_repository,
    make_index_line,
    package_definition_relative_url,
    package_relative_location,
    parse_repository_index,
    read_source_index,
)
from wrapp.std.transfer import ContentDigest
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

logger = logging.getLogger("omni.wrapp")


@std_app.command(name="mirror")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_mirror_command(
    package_id: str = typer.Argument(..., help="package_id to mirror"),
    source_repo: str = typer.Argument(..., help="Source index file, folder holding one, or package folder"),
    target_repo: str = typer.Argument(..., help="Target storage location (folder or hf://datasets/... URL)"),
    package_hash: Optional[str] = typer.Option(None, "--hash", help="SHA-256 package_hash to select one candidate"),
    allow_incomplete: bool = typer.Option(
        False, "--allow-incomplete", help="Mirror packages whose registered metadata files other than BOM and index are missing"
    ),
    closure_folder: Optional[List[str]] = typer.Option(
        None, "--closure-folder", help="Package folder of a dependency that counts as present in TARGET_REPO; repeatable"
    ),
    no_index: bool = typer.Option(False, "--no-index", help="Don't append the lines of the copied packages to TARGET_REPO's index"),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Copy PACKAGE_ID and its whole closure from SOURCE_REPO to TARGET_REPO, verifying each package.
    """
    context, _ = context_from_params()
    pins = await run_cli(
        f"std mirror '{package_id}'",
        context,
        std_mirror(
            package_id,
            source_repo,
            target_repo,
            package_hash=package_hash,
            allow_incomplete=allow_incomplete,
            closure_folders=closure_folder or None,
            write_index=not no_index,
            context=context,
        ),
    )
    for pin in pins:
        print("\t".join([pin.package_id, pin.package_hash]))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_mirror(
    package_id: str,
    source_repo_url: str,
    target_repo_url: str,
    *,
    package_hash: Optional[str] = None,
    allow_incomplete: bool = False,
    closure_folders: Optional[Sequence[str]] = None,
    write_index: bool = True,
    context: CommandParameters = CommandParameters(),
) -> List[PackagePin]:
    """
    Copy ``package_id`` and its whole closure, found through the index of ``source_repo_url``, to
    ``target_repo_url`` at ``<package_id>/<package_hash>/``, verifying each package, and append index lines there with
    ``mirror_source``. Packages already indexed in the target are skipped, and need not be in the source: a dependency
    the target already lists (by ``package_hash``) is neither looked up nor verified in the source. A Hugging Face target gets one package
    commit and one index commit per copied package, dependencies first (see ``std_create``).

    A caller that keeps its own record of packages needs no index in the target: it names the package folders of
    the dependencies it already has in ``closure_folders`` and passes ``write_index=False``. A dependency found in
    one of these folders is treated like one the target lists: it is neither looked up nor verified in the source,
    and it is not copied. Only the definition of each closure folder is read and checked against its own
    ``package_hash``. Without the index, a package that was copied before is copied again.

    This is ``std_plan_mirror`` with ``verify=True``, followed by ``std_apply_patch``: the content of every package
    is hashed in the source before anything is copied, and each copy is checked at its destination again. All
    packages are copied before the first of them gets its definition and its index line.

    Every file in a package's ``.metadata/`` is copied, registered or not (post-creation files as found). Packages
    with missing registered metadata files are refused, unless ``allow_incomplete``: then packages whose content
    verifies are copied as they are although registered metadata files other than the BOM and the dependency index
    are missing; each missing file is logged as a warning. Package ids that differ only in case from each other or
    from ids in the target's index are refused, and so are content paths that differ only in case when the target
    is case-insensitive.

    :param package_id: ``package_id`` (case-sensitive).
    :param source_repo_url: Source index file URL, folder URL holding an index, or package folder URL (read as an
        index with that one package; an index wins).
    :param target_repo_url: Target storage location URL.
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param allow_incomplete: Accept packages with missing registered metadata files other than BOM and index.
    :param closure_folders: Folder URLs of packages, wherever they are stored, that count as present in the target.
    :param write_index: Append the line of each copied package to the target's index (default). False leaves the
        index as it is; a Hugging Face target then gets the package commits only.
    :param context: Optionally, global configuration parameters.
    :return: The pins copied, dependencies first.
    :raises FailedCommand: When a package is not found, ambiguous or does not verify, or a closure folder holds no
        valid package definition.
    :raises StorageOperationError: When storage operations fail.
    """
    planned = await plan_mirror(
        package_id,
        source_repo_url,
        target_repo_url,
        package_hash=package_hash,
        allow_incomplete=allow_incomplete,
        closure_folders=closure_folders,
        write_index=write_index,
        verify=True,
    )
    await apply_std_patch(
        context, planned.plan.patch, f"Mirroring '{package_id}'", hugging_face_heads=planned.heads, mismatches=planned.mismatches
    )
    return planned.plan.result


# No CLI command: the planning functions are a Python API in this release (a decided exception to the rule that every
# public function has a command).
@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_plan_mirror(
    package_id: str,
    source_repo_url: str,
    target_repo_url: str,
    *,
    package_hash: Optional[str] = None,
    allow_incomplete: bool = False,
    closure_folders: Optional[Sequence[str]] = None,
    write_index: bool = True,
    verify: bool = False,
    context: CommandParameters = CommandParameters(),
) -> Plan[List[PackagePin]]:
    """
    Plan what ``std_mirror`` with the same arguments would do, and write nothing. The result holds the pins
    ``std_mirror`` would return, dependencies first, and the patch that copies them; ``std_apply_patch`` applies the
    patch on WRAPP's storage backends, and a caller with storage of its own applies it itself.

    Only small files are read: the indexes of the source and of the target, and the definition and the
    ``.metadata/`` files of each package in the source. The definition, the BOM and the other registered metadata
    of each package are verified. Its content is not read, so the source need not hold it, unless ``verify``: then
    every content file is hashed in the source and checked against its BOM entry, as ``std_mirror`` does.

    For each package that the target does not list, the patch holds:

    - a copy operation for every content file, from the package's folder in the source (``src``) into
      ``<package_id>/<package_hash>/`` of the target (``dst``), naming the ``hashes`` and ``size`` of its BOM entry
      and, with ``verify``, the WRAPP hash of the file;
    - a copy operation without ``hashes`` for every other file in the package's ``.metadata/`` (post-creation
      metadata, covered by no hash);
    - create-file operations for the verified definition, BOM, dependency index, other registered metadata and
      carried metadata;
    - an append-file operation for the package's line in the target's index, unless ``write_index`` is False.

    :param package_id: ``package_id`` (case-sensitive).
    :param source_repo_url: Source index file URL, folder URL holding an index, or package folder URL.
    :param target_repo_url: Target storage location URL.
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param allow_incomplete: Accept packages with missing registered metadata files other than BOM and index.
    :param closure_folders: Folder URLs of packages that count as present in the target, as for ``std_mirror``.
    :param write_index: False leaves the append-file operations for the target's index out.
    :param verify: Hash the content of every package in the source and refuse a closure whose content does not
        match its BOMs.
    :param context: Optionally, global configuration parameters.
    :return: The pins the patch copies, dependencies first, and the patch. The patch is empty when the target lists
        them all.
    :raises FailedCommand: When a package is not found, ambiguous or does not verify, or a closure folder holds no
        valid package definition.
    :raises StorageOperationError: When storage operations fail.
    """
    planned = await plan_mirror(
        package_id,
        source_repo_url,
        target_repo_url,
        package_hash=package_hash,
        allow_incomplete=allow_incomplete,
        closure_folders=closure_folders,
        write_index=write_index,
        verify=verify,
    )
    return planned.plan


@dataclass
class PlannedMirror:
    """A planned mirror: the public plan, and what the executing command needs besides. ``heads`` maps a Hugging
    Face target to the branch head its index was read at, on top of which the first package is committed.
    ``mismatches`` maps the destination of each content copy to mirror's message for a copy that does not match."""

    plan: Plan[List[PackagePin]]
    heads: Dict[str, str] = field(default_factory=dict)
    mismatches: Dict[str, str] = field(default_factory=dict)


async def plan_mirror(
    package_id: str,
    source_repo_url: str,
    target_repo_url: str,
    *,
    package_hash: Optional[str],
    allow_incomplete: bool,
    closure_folders: Optional[Sequence[str]],
    write_index: bool,
    verify: bool,
) -> PlannedMirror:
    """What :func:`std_plan_mirror` returns, with what :func:`std_mirror` needs to publish to Hugging Face."""
    source_lines = await read_source_index(source_repo_url)
    line = select_candidate(source_lines, package_id, package_hash, source_repo_url)

    # Check the target before planning any copy. A Hugging Face target is read at its branch head, which the first
    # package commit has as its parent.
    index_url = index_url_for(target_repo_url)
    location = index_folder_url(index_url)
    heads: Dict[str, str] = {}
    if is_hf_repository(target_repo_url):
        # Imported lazily: `import wrapp` must not load native storage backends.
        from wrapp.std.hf import HfRepositoryWriter

        writer = HfRepositoryWriter(target_repo_url)
        heads[location] = await writer.head()
        index_bytes, target_lines = await writer.read_index(heads[location])
    else:
        index_bytes = await read_optional_file(index_url)
        target_lines = parse_repository_index(index_bytes, index_url) if index_bytes is not None else []
    # Dependencies the target already lists, or that the caller named a package folder for, need not be in the source.
    present = {target_line.package_hash_hex for target_line in target_lines} | await closure_folder_hashes(closure_folders)
    verification = await verify_in_repository(
        source_repo_url, source_lines, line, allow_incomplete=allow_incomplete, present=present, wrapp_hash=True, read_content=verify
    )
    if verification.problems:
        described = "; ".join(f"{i.kind} {i.path}: {i.message}" for i in verification.problems)
        raise FailedCommand(f"Package '{line.package_id}' does not verify in '{source_repo_url}', nothing was mirrored: {described}")
    for warning in verification.items:
        logger.warning(f"Incomplete package accepted: {warning.path}: {warning.message}")

    packages: List[Tuple[VerifiedPackage, PackagePin]] = []
    for package in verification.packages:
        pin = package.folder.pin()
        if find_by_hash(target_lines, pin.package_hash):
            continue
        if not heads:
            await _check_target_location(target_repo_url, pin)
        packages.append((package, pin))

    check_case_only_ids(
        [pin.package_id for _package, pin in packages],
        [line.package_id for line in target_lines],
        target_repo_url,
        f"Mirroring '{line.package_id}'",
    )
    if not heads:
        for package, pin in packages:
            items = package.folder.bom.items if package.folder.bom is not None else []
            check_case_only_paths(location, [item.relative_path for item in items], f"Mirroring '{pin.package_id}'")

    patch = Patch()
    planned = PlannedMirror(plan=Plan(result=[pin for _package, pin in packages], patch=patch), heads=heads)
    for package, pin in packages:
        target = _target_folder(target_repo_url, pin)
        files = await _package_files(package, pin)
        for rel, data in sorted(files.data.items()):
            patch.add(PatchOpCreateFile(dst=file_url(target, rel), data=data))
        for rel, (source_url, digest) in sorted(files.copies.items()):
            if digest is None:
                explanation = f"Post-creation metadata file '{rel}' of '{pin.package_id}'"
                patch.add(PatchOpCopy(src=source_url, dst=file_url(target, rel), item_type=ItemType.file, explanation=explanation))
                continue
            planned.mismatches[file_url(target, rel)] = (
                f"Content file '{rel}' of '{pin.package_id}' in the source no longer matches its BOM "
                "(it changed after verification); the package was not completely mirrored"
            )
            patch.add(
                PatchOpCopy(
                    src=source_url,
                    dst=file_url(target, rel),
                    hash=digest.wrapp_hash,
                    hashes=dict(digest.hashes),
                    size=digest.size,
                    item_type=ItemType.file,
                    explanation=f"Content file '{rel}' of '{pin.package_id}'",
                )
            )
        if write_index:
            line_out = make_index_line(
                pin,
                package_definition_relative_url(pin),
                revision=package.line.revision or package.folder.revision,
                revision_derived=package.line.revision_derived if package.line.revision else None,
                description=package.line.description,
                mirror_source=package.definition_url,
            )
            patch.add(PatchOpAppendFile(dst=index_url, data=index_line_bytes(line_out)))
    return planned


def _target_folder(target_repo_url: str, pin: PackagePin) -> str:
    return join_url_path(index_folder_url(index_url_for(target_repo_url)), *package_relative_location(pin).split("/"))


async def _check_target_location(target_repo_url: str, pin: PackagePin) -> None:
    """Refuse when the target location already holds a different package that the index does not list."""
    url = join_url_path(_target_folder(target_repo_url, pin), DEFINITION_FILE)
    data = await read_optional_file(url)
    if data is None:
        return
    existing = parse_definition(data, url)
    if existing.package_hash_hex != pin.package_hash:
        raise FailedCommand(
            f"Target location '{url}' already holds a different package definition than '{pin.package_id}' "
            f"({pin.package_hash}); nothing was mirrored"
        )


@dataclass
class _PackageFiles:
    """All files of a verified package, relative to its folder: ``data`` from memory (the verified snapshot of the
    package and of its carried folders), ``copies`` copied from the source (relative path -> source URL and the
    digest the content had while verified, None for post-creation metadata that no hash covers)."""

    data: Dict[str, bytes] = field(default_factory=dict)
    copies: Dict[str, Tuple[str, Optional[ContentDigest]]] = field(default_factory=dict)


async def _package_files(package: VerifiedPackage, pin: PackagePin) -> _PackageFiles:
    """All files of a verified package: the verified snapshot of the package and of every carried folder (from
    memory), the remaining post-creation files of its ``.metadata/`` as found, and the content files, which are
    checked against their BOM entries when they are copied."""
    folder = package.folder
    files = _PackageFiles(data=snapshot_files(folder))
    for package_hash in sorted(reachable_hashes(package.root)):
        carried = package.root.store.get(package_hash)
        if carried is not None:
            prefix = carried_folder_relative_path(package_hash)
            files.data.update({f"{prefix}/{rel}": data for rel, data in snapshot_files(carried).items()})
    for rel in await list_tree(metadata_url(folder.url)) or []:
        path = f"{METADATA_DIR}/{rel}"
        if path not in files.data:
            files.copies[path] = (file_url(folder.url, path), None)
    for item in folder.bom.items if folder.bom is not None else []:
        if is_excluded_from_content(item.relative_path):
            continue
        sha256 = (item.hash or {}).get("sha256")
        if not sha256:
            raise FailedCommand(f"BOM entry '{item.relative_path}' of '{pin.package_id}' has no sha256; nothing more was mirrored")
        digest = package.content.get(item.relative_path)
        if digest is None or digest.sha256 != sha256:
            raise FailedCommand(f"Content file '{item.relative_path}' of '{pin.package_id}' was not verified; nothing more was mirrored")
        files.copies[item.relative_path] = (file_url(folder.url, item.relative_path), digest)
    return files
