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

"""Paths below a working folder or package that are not plain content: exclude patterns and symbolic links.

Exclude patterns are globs on POSIX paths relative to the working folder's root: ``*`` and ``?`` match within one
folder, ``**`` spans folders (``**/`` also matches no folder at all), and a pattern matches the whole path.

A package holds regular files only. Symbolic links (and Windows junctions) exist only on local storage; they are
found by walking the local folder without following linked folders. Other storage has no links.
"""

import asyncio
import os
import re
from dataclasses import dataclass
from typing import (
    Iterable,
    List,
    Optional,
    Pattern,
    Sequence,
    Tuple,
)

from wrapp.std.model import is_excluded_from_content
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.path_safety import (
    is_link,
    local_path,
)
from wrapp.utils.utils import FailedCommand

# ---------------------------------------------------------------------------------------------------------------------
# Exclude patterns
# ---------------------------------------------------------------------------------------------------------------------


def exclude_pattern_regex(pattern: str) -> Pattern[str]:
    """The anchored regular expression of an exclude glob: ``**/`` -> ``(?:.*/)?``, ``**`` -> ``.*``,
    ``*`` -> ``[^/]*``, ``?`` -> ``[^/]``, everything else literal."""
    parts: List[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(parts), re.DOTALL)


@wrapp_public_api
@dataclass(frozen=True)
class ExcludePatterns:
    """Compiled exclude globs, as ``std_create``, ``std_content_bom`` and ``std_status`` take them in ``exclude``.

    A glob is matched against a whole POSIX path relative to the working folder's root: ``*`` and ``?`` match within
    one folder, ``**`` spans folders, and ``**/`` also matches no folder at all. Build an instance with
    ``ExcludePatterns.compile``; it is empty (and false) when no globs were given.
    """

    patterns: Tuple[str, ...] = ()
    regexes: Tuple[Pattern[str], ...] = ()

    @classmethod
    def compile(cls, patterns: Optional[Sequence[str]]) -> "ExcludePatterns":
        """Compile ``patterns``; FailedCommand for a pattern that is not a non-empty string."""
        if patterns is None:
            return cls()
        if isinstance(patterns, str):
            raise FailedCommand(f"Exclude patterns must be a list of globs, got the string {patterns!r}")
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern:
                raise FailedCommand(f"Invalid exclude pattern {pattern!r}: it must be a non-empty glob")
        return cls(patterns=tuple(patterns), regexes=tuple(exclude_pattern_regex(p) for p in patterns))

    def __bool__(self) -> bool:
        return bool(self.patterns)

    def matches(self, relative_path: str) -> bool:
        """True when a pattern matches the POSIX path ``relative_path`` (relative to the working folder's root)."""
        return any(regex.fullmatch(relative_path) for regex in self.regexes)

    def matches_link(self, link: "Link") -> bool:
        """True when ``link`` is excluded: its path matches, or, for a linked folder, its path with a trailing ``/``
        (so ``cache/**`` excludes a linked folder ``cache``)."""
        return self.matches(link.path) or (link.is_folder and self.matches(link.path + "/"))


# ---------------------------------------------------------------------------------------------------------------------
# Symbolic links
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """A symbolic link or junction at ``path`` (POSIX, relative to the folder that was walked); ``is_folder`` when it
    points to a folder (a linked folder is never walked)."""

    path: str
    is_folder: bool


def _find_links_sync(root: str) -> List[Link]:
    found: List[Link] = []
    for base, dirs, files in os.walk(root, followlinks=False):
        relative_base = os.path.relpath(base, root)
        prefix = "" if relative_base == "." else relative_base.replace(os.sep, "/") + "/"
        kept = []
        for name in dirs:
            if is_link(os.path.join(base, name)):
                found.append(Link(path=prefix + name, is_folder=True))
            else:
                kept.append(name)
        dirs[:] = kept  # never walk a linked folder
        for name in files:
            if is_link(os.path.join(base, name)):
                found.append(Link(path=prefix + name, is_folder=os.path.isdir(os.path.join(base, name))))
    return sorted(found, key=lambda link: link.path)


async def find_links(folder_url: str) -> List[Link]:
    """Every symbolic link and junction below the folder ``folder_url``, ``.metadata/`` included; linked folders are
    reported and not walked. Empty for a missing folder and for storage other than the local file system."""
    root = local_path(folder_url)
    if root is None or not os.path.isdir(root):
        return []
    return await asyncio.to_thread(_find_links_sync, root)


def describe_paths(links: Sequence[str], limit: int = 10) -> str:
    """``'a', 'b', ...`` for messages."""
    shown = ", ".join(f"'{p}'" for p in links[:limit])
    return shown + (f", ... ({len(links)} in all)" if len(links) > limit else "")


def links_that_count(links: Sequence[Link], excludes: ExcludePatterns, dependency_files: Iterable[str]) -> List[Link]:
    """The links a working folder may not hold: every link, unless an exclude pattern covers it. Excludes never
    cover a link inside a ``.metadata/`` folder, a definition file, or a dependency file (or a linked folder that
    dependency files are resolved below)."""
    dependency = set(dependency_files)
    result: List[Link] = []
    for link in links:
        if is_excluded_from_content(link.path) or not excludes.matches_link(link):
            result.append(link)
        elif link.path in dependency or (link.is_folder and any(p.startswith(link.path + "/") for p in dependency)):
            result.append(link)
    return result
