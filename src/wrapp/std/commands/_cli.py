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

"""Shared plumbing for the ``wrapp std`` CLI: the typer sub-app and error-to-exit-code mapping.

Each command module registers its CLI wrapper on ``std_app``. ``std_app`` is added to the main app here, on import,
so that ``import wrapp`` registers ``wrapp std`` like the legacy commands (tests invoke ``wrapp.app.app`` directly).
"""

import logging
from enum import Enum
from typing import (
    Awaitable,
    TypeVar,
)

import typer

from wrapp.app import app
from wrapp.datastructures.command_context import (
    CommandParameters,
    log_exception_and_raise_exit,
)
from wrapp.options import LogFileOption
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
)

logger = logging.getLogger("omni.wrapp")

T = TypeVar("T")


class StdOutputFormat(str, Enum):
    """Output of the std commands that report: tab-separated lines (``normal``), or one versioned JSON document."""

    normal = "normal"
    json = "json"


StdOutputFormatOption = typer.Option(
    StdOutputFormat.normal, "--output-format", "--of", case_sensitive=False, help="Output format; JSON writes data only to stdout"
)

std_app = typer.Typer(
    name="std",
    help="Standard-only package dependencies (SimReady packaging standard files, no .wrapp files).",
    context_settings={"help_option_names": ["--help", "-h"]},
    no_args_is_help=True,
)


app.add_typer(std_app, name="std")


@std_app.callback()
def std_callback(
    log_file: str = LogFileOption,
) -> None:
    """
    Standard-only package dependencies. Commands read and write only SimReady packaging
    standard files. Pass logging and auth options to the subcommands.
    """
    # The group accepts --log-file only so that every top-level command accepts it; the subcommands configure logging.


async def run_cli(what: str, context: CommandParameters, coro: Awaitable[T]) -> T:
    """Await an API call and map errors to exit codes: FailedCommand -> 1, StorageOperationError -> 2, other -> 3."""
    try:
        return await coro
    except typer.Exit:
        raise
    except FailedCommand as e:
        logger.error(f"{what} failed: {e}")
        raise typer.Exit(1)
    except StorageOperationError as e:
        logger.error(f"Storage error during {what}: {e}")
        raise typer.Exit(2)
    except Exception as e:
        log_exception_and_raise_exit(e, context)
        raise  # unreachable, log_exception_and_raise_exit always raises
