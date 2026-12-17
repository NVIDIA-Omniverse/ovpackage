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

"""``wrapp std remove``: remove a package from a storage location (its index lines and its folder)."""

import json
import logging
from typing import (
    List,
    Optional,
)

import typer

from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.command_context import (
    CommandParameters,
    context_from_params,
)
from wrapp.options import (
    AuthOption,
    DebugLevelFlag,
    InteractiveAuthFlag,
    JsonLoggingFlag,
    LogFileOption,
    VerboseFlag,
)
from wrapp.std.closure import read_optional_file
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.install import (
    delete_files,
    file_url,
    list_tree,
    write_file,
)
from wrapp.std.commands.verify import select_candidate
from wrapp.std.model import PackagePin
from wrapp.std.repository import (
    index_folder_url,
    index_url_for,
    is_hf_repository,
    package_definition_relative_url,
    package_relative_location,
    parse_repository_index,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.utils import FailedCommand
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

logger = logging.getLogger("omni.wrapp")


@std_app.command(name="remove")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_remove_command(
    package_id: str = typer.Argument(..., help="package_id to remove"),
    repo: str = typer.Argument(..., help="Index file, or folder holding one"),
    package_hash: Optional[str] = typer.Option(None, "--hash", help="SHA-256 package_hash to select one candidate"),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Remove PACKAGE_ID from the storage location REPO: its index lines and its folder.
    """
    context, _ = context_from_params()
    pin = await run_cli(f"std remove '{package_id}'", context, std_remove(package_id, repo, package_hash=package_hash, context=context))
    print("\t".join([pin.package_id, pin.package_hash]))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_remove(
    package_id: str,
    repo_url: str,
    *,
    package_hash: Optional[str] = None,
    context: CommandParameters = CommandParameters(),
) -> PackagePin:
    """
    Remove the package ``package_id`` (narrowed by ``package_hash``) from the storage location
    ``repo_url``. Every index line with its pin is removed, other lines stay byte for byte;
    then its folder ``<package_id>/<package_hash>/`` is deleted when a removed line points at it. Packages stored
    elsewhere (absolute URLs) only lose their index lines. Dependents of the package in the same location are not
    checked.

    :param package_id: ``package_id`` (case-sensitive).
    :param repo_url: Index file URL, or folder URL holding an index.
    :param package_hash: SHA-256 hex ``package_hash`` selecting one candidate.
    :param context: Optionally, global configuration parameters.
    :return: The removed pin.
    :raises FailedCommand: When the location is a Hugging Face repository, or the package is not in its index or is
        ambiguous.
    :raises StorageOperationError: When storage operations fail.
    """
    index_url = index_url_for(repo_url)
    if is_hf_repository(index_url):
        raise FailedCommand(f"'{repo_url}' is a Hugging Face repository; std remove does not support it")
    data = await read_optional_file(index_url)
    lines = parse_repository_index(data, index_url) if data is not None else []
    line = select_candidate(lines, package_id, package_hash, repo_url)
    pin = line.to_pin()
    assert data is not None

    kept: List[bytes] = []
    removed: List[str] = []
    for raw in data.decode("utf-8").splitlines(keepends=True):
        if _names_pin(raw, pin):
            removed.append(json.loads(raw)["url"])
        else:
            kept.append(raw.encode("utf-8"))
    own_url = package_definition_relative_url(pin)
    location = package_relative_location(pin)
    folder_files = await list_tree(file_url(index_folder_url(index_url), location)) if own_url in removed else []

    if context.dry_run:
        return pin
    # The index first, so no line ever points at a half-deleted folder.
    await write_file(context, index_url, b"".join(kept))
    if folder_files:
        await delete_files(context, index_folder_url(index_url), [f"{location}/{rel}" for rel in folder_files])
    elif own_url in removed:
        logger.warning(f"The folder '{location}' of '{pin.package_id}' was already missing in '{repo_url}'")
    others = [url for url in removed if url != own_url]
    if others:
        logger.info(f"Removed index lines of '{pin.package_id}' pointing outside its folder in '{repo_url}' (kept): {', '.join(others)}")
    logger.info(f"Removed '{pin.package_id}' ({pin.package_hash}) from '{repo_url}'")
    return pin


def _names_pin(raw: str, pin: PackagePin) -> bool:
    """True when the raw index line is a package line (with ``url``) for ``pin``."""
    if not raw.strip():
        return False
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(obj, dict) or "url" not in obj:
        return False
    package_hash = obj.get("package_hash")
    sha256 = package_hash.get("sha256") if isinstance(package_hash, dict) else None
    return obj.get("package_id") == pin.package_id and isinstance(sha256, str) and sha256.lower() == pin.package_hash
