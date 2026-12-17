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

"""``wrapp std list``: list the packages of an index."""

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
from wrapp.std.commands._cli import (
    StdOutputFormat,
    StdOutputFormatOption,
    run_cli,
    std_app,
)
from wrapp.std.model import PackagePin
from wrapp.std.output import index_list_output
from wrapp.std.repository import (
    read_source_index,
    unique_pins,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd


@std_app.command(name="list")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_list_command(
    repo: str = typer.Argument(..., help="Index file, folder holding one, or package folder"),
    output_format: StdOutputFormat = StdOutputFormatOption,
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    List the packages of an index (one line per package: id, hash; or one JSON document).
    """
    context, _ = context_from_params()
    pins = await run_cli(f"std list '{repo}'", context, std_list(repo, context=context))
    if output_format == StdOutputFormat.json:
        print(index_list_output(pins).model_dump_json())
        return
    for pin in pins:
        print("\t".join([pin.package_id, pin.package_hash]))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_list(repo_url: str, *, context: CommandParameters = CommandParameters()) -> List[PackagePin]:
    """
    Read the index ``com.nvidia.simready.packaging.repository.jsonl`` of ``repo_url``.

    :param repo_url: Index file URL, folder URL holding an index, or package folder URL (read as an index with that
        one package; an index wins). A missing index is empty.
    :param context: Optionally, global configuration parameters.
    :return: The pins listed in the index, in index order (duplicate lines once).
    :raises FailedCommand: When the index cannot be parsed.
    :raises StorageOperationError: When storage operations fail.
    """
    return unique_pins(await read_source_index(repo_url))
