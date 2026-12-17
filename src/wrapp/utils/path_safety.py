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

"""Validate package-relative paths and inspect existing local destination links."""

import asyncio
import os
import stat
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
)

from wrapp.utils.utils import (
    FailedCommand,
    file_url_to_path,
    is_file_url,
)


def validate_relative_file_path(value: str, what: str = "path") -> str:
    """Validate a file path relative to a package root (BOM items) or to ``.metadata/`` (metadata names): POSIX
    separators, no backslashes or NUL characters, not absolute, no drive letter, no empty, ``.`` or ``..``
    components. Raises ``ValueError``; such paths are never followed."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")
    if "\\" in value or "\0" in value:
        raise ValueError(f"{what} {value!r} must not contain backslashes or NUL characters")
    if value.startswith("/") or (len(value) >= 2 and value[1] == ":"):
        raise ValueError(f"{what} {value!r} must be relative")
    if any(component in ("", ".", "..") for component in value.split("/")):
        raise ValueError(f"{what} {value!r} must not contain empty, '.' or '..' components")
    return value


def local_path(url: str) -> Optional[str]:
    """The local file system path of ``url``, or None for other storage."""
    if not is_file_url(url):
        return None
    return os.path.normpath(file_url_to_path(url))


# The reparse tag of a Windows junction (the stat module defines it on Windows only).
IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def is_link(path: str) -> bool:
    """True when the local ``path`` is a symbolic link or a Windows junction."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+
    if isjunction is not None:
        return bool(isjunction(path))
    # Python 3.11: a junction is a mount point reparse point (st_reparse_tag exists on Windows only).
    try:
        reparse_tag = getattr(os.lstat(path), "st_reparse_tag", 0)
    except OSError:
        return False
    return reparse_tag == IO_REPARSE_TAG_MOUNT_POINT


def _linked_prefixes_sync(root: str, relative_paths: Iterable[str]) -> List[str]:
    checked: Dict[str, bool] = {}
    found: List[str] = []
    for relative_path in relative_paths:
        parts = [p for p in relative_path.split("/") if p]
        for count in range(1, len(parts) + 1):
            prefix = "/".join(parts[:count])
            if prefix not in checked:
                checked[prefix] = is_link(os.path.join(root, *parts[:count]))
                if checked[prefix]:
                    found.append(prefix)
            if checked[prefix]:
                break
    return sorted(found)


async def linked_prefixes(folder_url: str, relative_paths: Iterable[str]) -> List[str]:
    """The paths (relative to ``folder_url``) of symbolic links or junctions that writing or deleting
    ``relative_paths`` would go through or replace: any existing path component that is a link. Empty for storage
    other than the local file system."""
    if not is_file_url(folder_url):
        return []
    # Keep the same path spelling used by the backend. Normalizing '..' before
    # filesystem lookup can change its meaning when an earlier component is a link.
    root = file_url_to_path(folder_url)
    paths = list(relative_paths)
    return await asyncio.to_thread(_linked_prefixes_sync, root, paths)


async def require_safe_destination_paths(root: str, relative_paths: Iterable[str], *, subdirectory: str = "") -> None:
    """Reject unsafe file paths before scheduling writes under a caller-selected root."""
    paths = list(relative_paths)
    try:
        if subdirectory:
            validate_relative_file_path(subdirectory, "package directory")
        for path in paths:
            validate_relative_file_path(path, "destination path")
    except ValueError as error:
        raise FailedCommand(f"Unsafe {error}") from error

    destination_paths = [f"{subdirectory}/{path}" for path in paths] if subdirectory else paths
    if os.name == "nt" and is_file_url(root):
        for path in destination_paths:
            if any(":" in part or part.endswith((" ", ".")) for part in path.split("/")):
                raise FailedCommand(f"Unsafe Windows destination path {path!r}")
    links = await linked_prefixes(root, destination_paths)
    if links:
        raise FailedCommand(f"Unsafe destination under {root!r}: {links[0]!r} is a symbolic link or junction")
