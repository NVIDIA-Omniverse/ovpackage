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

"""``wrapp std installed``: the resolved closure of a workspace."""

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
    check_closure,
    load_closure,
)
from wrapp.std.commands._cli import (
    StdOutputFormat,
    StdOutputFormatOption,
    run_cli,
    std_app,
)
from wrapp.std.model import InstalledPackage
from wrapp.std.output import installed_output
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd


@std_app.command(name="installed")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_installed_command(
    workspace: str = typer.Argument(..., help="Folder URL of the composition root (workspace or installed package)"),
    check: bool = typer.Option(False, "--check", help="Fail when the carried metadata doesn't verify against its pins, or on conflicts"),
    allow_incomplete: bool = typer.Option(
        False,
        "--allow-incomplete",
        help="With --check, accept packages whose registered metadata files other than BOM and index are missing",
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
    List the installed package instances of a working folder (effective path, id, hash, revision; or one
    JSON document).
    """
    context, _ = context_from_params()
    packages = await run_cli(
        f"std installed '{workspace}'", context, std_installed(workspace, check=check, allow_incomplete=allow_incomplete, context=context)
    )
    if output_format == StdOutputFormat.json:
        print(installed_output(packages).model_dump_json())
        return
    for p in packages:
        print(
            "\t".join(
                [
                    p.effective_path or ".",
                    p.pin.package_id,
                    p.pin.package_hash,
                    p.revision or "",
                ]
            )
        )


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_installed(
    workspace_url: str,
    *,
    check: bool = False,
    allow_incomplete: bool = False,
    context: CommandParameters = CommandParameters(),
) -> List[InstalledPackage]:
    """
    The resolved closure of the working folder (or package) at ``workspace_url``, read from the
    standard files only (workspace file or definition, dependency index and carried metadata). One entry per
    installed instance (shared instances once), ordered by effective path. A package root is listed as the instance
    at ``""``; a working folder's base package is not an instance, its files are the working folder's own content.
    A dependency that a package root declares next to itself (``../``) is listed at a path starting with ``..``.

    The closure is listed as it is found, whether or not it verifies. With ``check``, a closure that can't be
    installed is refused instead: one whose carried metadata doesn't verify against its pins (a carried definition
    that doesn't hash to its pin, a missing carried folder, registered metadata that is missing or doesn't match),
    or one with conflicts. No content file is read for that.

    :param workspace_url: Folder URL of the composition root.
    :param check: Refuse a closure whose carried metadata doesn't verify or that has conflicts.
    :param allow_incomplete: With ``check``, accept packages whose registered metadata files other than the BOM and
        the dependency index are missing. Packages that a working folder records as installed incomplete are always
        accepted.
    :param context: Optionally, global configuration parameters.
    :raises FailedCommand: When the folder is neither a working folder nor a package, the metadata cannot be parsed,
        or, with ``check``, the closure doesn't verify or has conflicts.
    :raises StorageOperationError: When storage operations fail.
    """
    closure = await load_closure(workspace_url, stored_package=True, allow_incomplete=allow_incomplete)
    if check:
        check_closure(closure, closure.root.label)
    return closure.installed_packages()
