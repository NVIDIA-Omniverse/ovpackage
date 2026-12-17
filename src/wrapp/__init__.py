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

from . import _compat
from ._version import __version__

_compat.apply_ovpackage_env_aliases()
from .api import *
from .commands import *
from .commands.check import CheckResult
from .commands.traceback import (
    PackageLocationType,
    TracebackNode,
)
from .datastructures.authentication import AuthInfo  # deprecated
from .datastructures.authentication import (
    AuthManager,
    StorageAuthInfo,
)
from .datastructures.catalog import (
    Catalog,
    CatalogItem,
    StorageMap,
)
from .datastructures.command_context import (
    CommandParameters,
    SchedulerContext,
    SchedulingParameters,
    ThrottlingParameters,
    WrappScheduler,
)
from .datastructures.ignore import (
    IgnoreEvaluator,
    IgnoreFilePredicate,
    IgnorePredicate,
)
from .datastructures.installed_package import InstalledPackage
from .datastructures.manifest import (
    Manifest,
    ManifestFileEntry,
    ManifestMinimalFileEntry,
    ManifestResourceInfo,
)
from .datastructures.package import (
    Dependency,
    DependencySet,
    PackageInfo,
    UniquePackageLocation,
    read_package_info,
    write_package_info,
)
from .datastructures.patch import (
    Patch,
    PatchOpAppendFile,
    PatchOpBase,
    PatchOpCopy,
    PatchOpCreateFile,
    PatchOpDelete,
    PatchOperationType,
)
from .datastructures.workspace_analysis import (
    PackageStatusItem,
    PackageStatusItemType,
)
from .options import LsOutputFormat

# Standard-only package dependencies (``wrapp std``). Names that would be ambiguous here get a ``Std``/``std_`` prefix;
# ``wrapp.std`` has them under their own names, next to the file-name constants.
from .std import Bom as StdBom
from .std import DependencyIndex as StdDependencyIndex
from .std import ExcludePatterns as StdExcludePatterns
from .std import InstalledPackage as StdInstalledPackage
from .std import MetadataFile as StdMetadataFile
from .std import PackageDefinition as StdPackageDefinition
from .std import PackagePin as StdPackagePin
from .std import Plan as StdPlan
from .std import RevisionFile as StdRevisionFile
from .std import StatusItem as StdStatusItem
from .std import (
    calc_package_standard_hashes_from_stream,
)
from .std import content_hash_hex as std_content_hash_hex
from .std import is_excluded_from_content as std_is_excluded_from_content
from .std import parse_definition as std_parse_definition
from .std import parse_model as std_parse_model
from .std import recompute_package_hash as std_recompute_package_hash
from .std import (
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
from .std import validate_metadata_name as std_validate_metadata_name
from .utils.cli_progress_printer import ProgressReportVerbosity
from .utils.progress_report import ProgressReport
from .utils.utils import (
    FailedCommand,
    FailedCommandValueError,
    FailedPatchCommand,
    FileParseException,
    InvalidConfigurationError,
    StorageOperationError,
)
