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

"""Catalogs as input of the std commands.

A std command that needs to know which files are in a folder accepts a ``Catalog`` of that folder from its caller.
With it, the command reads the definition and the ``.metadata/`` files of the folder and no content file.

The catalog lists every content file below the folder's root by ``relative_path``, each with its ``size`` and its
SHA-256 in ``hashes["sha256"]``. A ``relative_path`` is a path below the folder with POSIX separators, as a BOM
writes it: a catalog with a path that is absolute or has a ``..`` component is refused. A file it doesn't list
reads as a missing file. Entries for definition files and inside ``.metadata/`` folders are optional and never
used: the commands read those files themselves. ``root``, ``source_path`` and the WRAPP hash in ``hash`` are not
read either.

A catalog is trusted: it says what is in the folder now. Its hashes are computed again only when the caller asks
(``verify``); then the catalog still says which files exist, and each of them is hashed where it is.
"""

import logging
from dataclasses import dataclass
from typing import (
    Dict,
    Optional,
)

from wrapp.datastructures.catalog import Catalog
from wrapp.std.model import (
    is_excluded_from_content,
    validate_relative_file_path,
    validate_sha256,
)
from wrapp.std.paths import describe_paths
from wrapp.std.transfer import digest_files
from wrapp.utils.utils import (
    FailedCommand,
    join_url_path,
)

logger = logging.getLogger("omni.wrapp")


@dataclass(frozen=True)
class ListedFile:
    """A file in a folder as a catalog lists it, or as it was hashed: its SHA-256 (hex) and its size (None when a
    catalog gives none)."""

    sha256: str
    size: Optional[int]


def listed_files(catalog: Catalog, folder_url: str) -> Dict[str, ListedFile]:
    """The content files that ``catalog`` lists for the folder ``folder_url``, by relative path.

    FailedCommand when a content file is listed twice, has no valid ``sha256`` or has a path that is not a relative
    path below the folder (absolute, or with a ``..`` component); the message names the fix.
    """
    files: Dict[str, ListedFile] = {}
    for item in catalog.items:
        path = item.relative_path
        if is_excluded_from_content(path):
            continue
        try:
            # Never followed: such a path could name a file outside the folder.
            validate_relative_file_path(path, "relative_path")
        except ValueError as e:
            raise FailedCommand(f"The catalog given for '{folder_url}' is not valid: {e}") from e
        if path in files:
            raise FailedCommand(f"The catalog given for '{folder_url}' lists '{path}' twice")
        sha256 = (item.hashes or {}).get("sha256")
        if sha256 is None:
            raise FailedCommand(
                f"The catalog given for '{folder_url}' lists '{path}' without a sha256 in its hashes. The std commands need "
                "the SHA-256 of every file a catalog lists: build the catalog with content hashes, or pass no catalog to "
                "have the files hashed"
            )
        try:
            validate_sha256(sha256, f"sha256 of '{path}'")
        except ValueError as e:
            raise FailedCommand(f"The catalog given for '{folder_url}' is not valid: {e}") from e
        files[path] = ListedFile(sha256=sha256, size=item.size)
    return files


async def verified_files(folder_url: str, listed: Dict[str, ListedFile]) -> Dict[str, ListedFile]:
    """The files of ``listed`` as they are in the folder ``folder_url`` now: each one is hashed where it is (streamed),
    and a listed file that is not there is left out. Files that differ from the catalog are logged as one warning."""
    paths = sorted(listed)
    digests = await digest_files([join_url_path(folder_url, *[p for p in path.split("/") if p]) for path in paths])
    found: Dict[str, ListedFile] = {}
    stale = []
    for path, digest in zip(paths, digests):
        if digest is not None:
            found[path] = ListedFile(sha256=digest.sha256, size=digest.size)
        expected = listed[path]
        if digest is None or digest.sha256 != expected.sha256 or (expected.size is not None and digest.size != expected.size):
            stale.append(path)
    if stale:
        logger.warning(f"The catalog given for '{folder_url}' does not match the folder: {describe_paths(stale)}")
    return found
