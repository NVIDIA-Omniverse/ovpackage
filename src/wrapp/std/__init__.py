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

"""Standard-only package dependencies (``wrapp std``).

Implements part A of the SDD "Package Dependencies with the SimReady Packaging Standard" using only the standard's
files (definition, ``.metadata/`` BOM, dependency index, carried dependency metadata, workspace file) and part B's
index. It never reads or writes ``.wrapp`` files.

This package is the public API: the ``std_*`` commands and their result types; a planning function for each
command that writes (``std_plan_install``, ``std_plan_uninstall``, ``std_plan_create``, ``std_plan_mirror``), which
returns a ``Plan`` with a patch and writes nothing, and ``std_apply_patch``, which applies such a patch on WRAPP's
storage backends; and the helpers for reading the standard's files and for hashing (file names, file models,
parsing, hashes, content rules). The helpers are models and functions without storage access; they have no CLI
command, because they work on data the caller already holds. Import everything from here; the submodules are
internal.
"""

from .commands import (
    std_apply_patch,
    std_content_bom,
    std_create,
    std_import,
    std_index,
    std_init,
    std_install,
    std_installed,
    std_list,
    std_mirror,
    std_plan_create,
    std_plan_install,
    std_plan_mirror,
    std_plan_uninstall,
    std_remove,
    std_status,
    std_uninstall,
    std_verify,
)
from .hashing import (
    content_hash_hex,
    recompute_package_hash,
)
from .model import (
    BOM_FILE,
    CARRIED_DIR,
    DEFINITION_FILE,
    DEPENDENCIES_FILE,
    METADATA_DIR,
    REPOSITORY_INDEX_FILE,
    REVISION_FILE,
    STANDARD_FILES,
    WORKSPACE_FILE,
    Bom,
    DependencyIndex,
    InstalledPackage,
    MetadataFile,
    PackageDefinition,
    PackagePin,
    Plan,
    RevisionFile,
    StatusItem,
    is_excluded_from_content,
    parse_definition,
    parse_model,
    validate_metadata_name,
)
from .paths import ExcludePatterns
from .stream_hash import calc_package_standard_hashes_from_stream

__all__ = [
    "BOM_FILE",
    "CARRIED_DIR",
    "DEFINITION_FILE",
    "DEPENDENCIES_FILE",
    "METADATA_DIR",
    "REPOSITORY_INDEX_FILE",
    "REVISION_FILE",
    "STANDARD_FILES",
    "WORKSPACE_FILE",
    "Bom",
    "DependencyIndex",
    "ExcludePatterns",
    "InstalledPackage",
    "MetadataFile",
    "PackageDefinition",
    "PackagePin",
    "Plan",
    "RevisionFile",
    "StatusItem",
    "calc_package_standard_hashes_from_stream",
    "content_hash_hex",
    "is_excluded_from_content",
    "parse_definition",
    "parse_model",
    "recompute_package_hash",
    "std_apply_patch",
    "std_content_bom",
    "std_create",
    "std_index",
    "std_import",
    "std_init",
    "std_install",
    "std_installed",
    "std_list",
    "std_mirror",
    "std_plan_create",
    "std_plan_install",
    "std_plan_mirror",
    "std_plan_uninstall",
    "std_remove",
    "std_status",
    "std_uninstall",
    "std_verify",
    "validate_metadata_name",
]
