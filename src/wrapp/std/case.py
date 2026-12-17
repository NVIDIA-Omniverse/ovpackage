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

"""Names that differ only in case (SDD "package_id is case-sensitive").

Package ids that differ only in case must not occur in one working folder or in one storage location, wherever it
is: an id becomes a folder name, and trees must stay usable on case-insensitive file systems. File paths that differ
only in case can't both be written to a case-insensitive destination; they are refused there, as WRAPP's own
commands do. Names are compared like WRAPP's catalog check (``str.lower``).
"""

import logging
from typing import (
    Dict,
    Iterable,
    List,
    Set,
)

from wrapp.commands.case_insensitive_paths import is_case_insensitive_destination
from wrapp.utils.utils import FailedCommand

logger = logging.getLogger("omni.wrapp")


def case_variants(names: Iterable[str]) -> List[List[str]]:
    """Groups of distinct names that are equal ignoring case, each sorted, sorted."""
    groups: Dict[str, Set[str]] = {}
    for name in names:
        groups.setdefault(name.lower(), set()).add(name)
    return sorted(sorted(group) for group in groups.values() if len(group) > 1)


def describe_case_variants(groups: List[List[str]]) -> str:
    """``'A' / 'a'; 'B' / 'b'``."""
    return "; ".join(" / ".join(f"'{name}'" for name in group) for group in groups)


def check_case_only_ids(new_ids: Iterable[str], existing_ids: Iterable[str], location: str, what: str) -> None:
    """FailedCommand when one of ``new_ids`` differs only in case from another id going to ``location``."""
    new = set(new_ids)
    clashes = [group for group in case_variants(new | set(existing_ids)) if new.intersection(group)]
    if clashes:
        raise FailedCommand(
            f"{what} is refused: package ids that differ only in case can't share '{location}' ({describe_case_variants(clashes)})"
        )


def check_case_only_paths(destination_url: str, paths: Iterable[str], what: str) -> None:
    """FailedCommand when ``paths`` (relative to ``destination_url``) differ only in case and the destination is
    case-insensitive, or its case sensitivity can't be determined. Nothing is checked without such paths."""
    groups = case_variants(paths)
    if groups and is_case_insensitive_destination(destination_url):
        raise FailedCommand(
            f"{what} is refused: '{destination_url}' is case-insensitive, and these paths differ only in case: "
            f"{describe_case_variants(groups)}. Rename them in the package"
        )


def warn_case_only_paths(paths: Iterable[str], what: str) -> None:
    """Log a warning when ``paths`` differ only in case: they can't be installed on case-insensitive file systems."""
    groups = case_variants(paths)
    if groups:
        logger.warning(
            f"{what}: these paths differ only in case and can't be installed on case-insensitive file systems: {describe_case_variants(groups)}"
        )
