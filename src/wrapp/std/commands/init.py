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

"""``wrapp std init``: make a folder a working folder."""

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
from wrapp.std.closure import (
    compute_closure,
    metadata_url,
    read_root,
    read_workspace_file,
)
from wrapp.std.commands._cli import (
    run_cli,
    std_app,
)
from wrapp.std.commands.install import (
    carried_copy_files,
    delete_files,
    file_url,
    list_tree,
    write_carried_copy,
    write_file,
)
from wrapp.std.model import (
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    WORKSPACE_FILE,
    PinObject,
    WorkspaceFile,
    carried_folder_relative_path,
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


@std_app.command(name="init")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_init_command(
    workspace: str = typer.Argument(..., help="Folder URL of the new working folder"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="Default package_id for create"),
    license: Optional[str] = typer.Option(None, "--license", help="Default license (SPDX identifier) for create"),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Make WORKSPACE a working folder. A folder holding a package becomes a working folder based on it.
    """
    context, _ = context_from_params()
    await run_cli(f"std init '{workspace}'", context, std_init(workspace, package_id=package_id, license=license, context=context))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_init(
    workspace_url: str,
    *,
    package_id: Optional[str] = None,
    license: Optional[str] = None,
    context: CommandParameters = CommandParameters(),
) -> None:
    """
    Make ``workspace_url`` a working folder by writing ``.metadata/com.nvidia.simready.packaging.workspace.json``.

    Files already in the folder become the working folder's own content. A folder that holds a package (a local copy,
    not a storage location) becomes a working folder based on that package, after it verifies: the package's
    definition and ``.metadata/`` move into the carried folder ``.metadata/dependencies/<package_hash>/``, and its
    dependency index stays as the working folder's index.

    :param workspace_url: Folder URL.
    :param package_id: Default ``package_id`` for create.
    :param license: Default license for create.
    :param context: Optionally, global configuration parameters.
    :raises FailedCommand: When the folder already is a working folder, or holds a package that doesn't verify.
    :raises StorageOperationError: When storage operations fail.
    """
    workspace_existing, _ = await read_workspace_file(workspace_url)
    if workspace_existing is not None:
        raise FailedCommand(f"'{workspace_url}' already is a working folder ('{METADATA_DIR}/{WORKSPACE_FILE}' exists)")
    try:
        workspace = WorkspaceFile(package_id=package_id, license=license)
    except ValueError as e:
        raise FailedCommand(f"Invalid working folder defaults for '{workspace_url}': {e}") from e

    root = await read_root(workspace_url)
    if root is not None and root.package is not None:
        closure = compute_closure(root)
        if closure.problems or closure.conflicts:
            details = "; ".join([p.message for p in closure.problems] + [c.message for c in closure.conflicts])
            raise FailedCommand(f"The package in '{workspace_url}' does not verify: {details}")
        package = root.package
        pin = package.pin()
        prefix = carried_folder_relative_path(pin.package_hash)
        carried = await carried_copy_files(package)
        await write_carried_copy(context, carried, file_url(workspace_url, prefix), f"Carrying '{pin.package_id}'")
        # Remove the package's definition and metadata from the root; its index stays as the working folder's.
        moved = [rel for rel in carried.paths() if rel != f"{METADATA_DIR}/{DEPENDENCIES_FILE}"]
        await delete_files(context, workspace_url, moved)
        workspace = workspace.model_copy(update={"base_package": PinObject.from_pin(pin)})
        logger.info(f"'{workspace_url}' is now a working folder based on '{pin.package_id}' ({pin.package_hash})")
    elif await list_tree(metadata_url(workspace_url)):
        raise FailedCommand(f"'{workspace_url}' has a '{METADATA_DIR}/' folder but no '{DEFINITION_FILE}' or workspace file")
    await write_file(context, metadata_url(workspace_url, WORKSPACE_FILE), workspace.to_json_bytes())
    logger.info(f"Initialized working folder '{workspace_url}'")
