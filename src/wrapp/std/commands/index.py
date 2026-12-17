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

"""``wrapp std index``: build an index from package lists (e.g. SimReady Central's) and folder trees."""

import json
import logging
from typing import (
    Dict,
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
from wrapp.std.commands.create import gather_limited
from wrapp.std.commands.install import (
    file_url,
    list_tree,
    write_file,
)
from wrapp.std.model import (
    DEFINITION_FILE,
    METADATA_DIR,
    PackagePin,
    RepositoryIndexLine,
    parse_definition,
)
from wrapp.std.repository import (
    index_folder_url,
    index_url_for,
    make_index_line,
    normalized_url,
    read_repository_index,
    readable_url,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.logging import log_args
from wrapp.utils.storage import wrapp_url_is_folder
from wrapp.utils.utils import FailedCommand
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

logger = logging.getLogger("omni.wrapp")


@std_app.command(name="index")
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def std_index_command(
    index: str = typer.Argument(..., help="Index file to write, or folder to write it into"),
    source: List[str] = typer.Option(..., "--source", help="Package list file (one definition URL per line) or folder tree; repeatable"),
    match: Optional[List[str]] = typer.Option(None, "--match", help="Keep only list URLs containing this text; repeatable"),
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    verbose: bool = VerboseFlag,
    debug: bool = DebugLevelFlag,
    log_file: str = LogFileOption,
    json_logging: bool = JsonLoggingFlag,
) -> None:
    """
    Write an index of the packages that the sources name.
    """
    context, _ = context_from_params()
    pins = await run_cli(f"std index '{index}'", context, std_index(index, sources=source, match=match, context=context))
    for pin in pins:
        print("\t".join([pin.package_id, pin.package_hash]))


@force_wrapp_thread
@wrapp_public_api
@log_args
async def std_index(
    index_url: str,
    *,
    sources: List[str],
    match: Optional[List[str]] = None,
    context: CommandParameters = CommandParameters(),
) -> List[PackagePin]:
    """
    Build the index at ``index_url`` from ``sources``, replacing its content.

    A source that is a file is a package list: one definition URL per line (a line holding a JSON object with ``url``
    is read the same way; blank lines and lines starting with ``#`` are skipped), such as SimReady Central's
    submission lists. The URLs must be immutable (e.g. commit-pinned); they are written to the index unchanged.
    ``match`` keeps only the URLs that contain one of its texts. A source that is a folder is walked for package
    definitions; their URLs are written relative to the index's folder when they are below it.

    Lines of the existing index whose URL a source names again are kept without fetching the definition again, so a
    rebuild only reads new packages. The generic builders derive no revisions.

    :param index_url: Index file URL, or folder URL to write the index into.
    :param sources: Package list files and folder URLs.
    :param match: Texts that list URLs must contain.
    :param context: Optionally, global configuration parameters.
    :return: The pins indexed, in index order.
    :raises FailedCommand: When a definition can't be read or has no package_hash.
    :raises StorageOperationError: When storage operations fail.
    """
    target = index_url_for(index_url)
    known: Dict[str, RepositoryIndexLine] = {line.url: line for line in await read_repository_index(target)}
    lines: List[RepositoryIndexLine] = []
    for source in sources:
        if await wrapp_url_is_folder(source):
            lines.extend(await _index_tree(source, target, known))
        else:
            lines.extend(await _index_list(source, match or [], known))
    seen = set()
    unique: List[RepositoryIndexLine] = []
    for line in lines:
        key = (line.url, line.package_hash_hex)
        if key not in seen:
            seen.add(key)
            unique.append(line)
    content = "".join(line.to_json_line() + "\n" for line in unique).encode("utf-8")
    await write_file(context, target, content)
    logger.info(f"Wrote {len(unique)} lines to '{target}'")
    return [line.to_pin() for line in unique]


def read_package_list(text: str) -> List[str]:
    """The definition URLs of a package list: one URL per line, or a JSON object with ``url``."""
    urls: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("url"):
                urls.append(str(obj["url"]))
            continue
        urls.append(line)
    return urls


async def _line_for(url: str, read_url: str, known: Dict[str, RepositoryIndexLine]) -> RepositoryIndexLine:
    if url in known:
        return known[url]
    data = await read_optional_file(read_url)
    if data is None:
        raise FailedCommand(f"Package definition '{url}' could not be read")
    definition = parse_definition(data, url)
    description = definition.model_extra.get("description") if definition.model_extra else None
    return make_index_line(definition.pin(), url, description=description if isinstance(description, str) else None)


async def _index_list(source: str, match: List[str], known: Dict[str, RepositoryIndexLine]) -> List[RepositoryIndexLine]:
    data = await read_optional_file(source)
    if data is None:
        raise FailedCommand(f"Package list '{source}' could not be read")
    urls = [normalized_url(url) for url in read_package_list(data.decode("utf-8"))]
    if match:
        urls = [u for u in urls if any(m in u for m in match)]
    logger.info(f"Indexing {len(urls)} packages listed in '{source}'")
    return await gather_limited(_line_for(url, readable_url(url), known) for url in urls)


async def _index_tree(folder: str, target: str, known: Dict[str, RepositoryIndexLine]) -> List[RepositoryIndexLine]:
    paths = await list_tree(folder)
    if paths is None:
        raise FailedCommand(f"Folder '{folder}' can't be listed")
    definitions = sorted(p for p in paths if p.split("/")[-1] == DEFINITION_FILE and METADATA_DIR not in p.split("/"))
    base = index_folder_url(target).rstrip("/") + "/"
    lines: List[RepositoryIndexLine] = []
    for rel in definitions:
        url = file_url(folder, rel)
        index_relative = url[len(base) :] if url.startswith(base) else url
        lines.append(await _line_for(index_relative, url, known))
    return lines
