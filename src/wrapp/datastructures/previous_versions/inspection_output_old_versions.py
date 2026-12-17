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

from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    WithJsonSchema,
)

from wrapp.datastructures.inspection_file_model import InspectionFileModel
from wrapp.datastructures.wrapp_file_model import (
    WRAPPModelVersion,
    all_old_file_model_classes,
)

InspectionFormatVersion_v1_0 = Annotated[
    WRAPPModelVersion,
    WithJsonSchema(
        {
            "type": "object",
            "properties": {"version_string": {"type": "string", "pattern": r"^[0-9]+(\.[0-9]+)?$(?![\s\S])"}},
            "required": ["version_string"],
        }
    ),
]


class RepositoryPackageEntry_v1_0(BaseModel):
    """A repository package and its opaque version strings in inspection JSON."""

    model_config = ConfigDict(extra="allow")
    package_url: str
    versions: list[str]


class DependencyPinEntry_v1_0(BaseModel):
    """The recorded requirement, independent of the installed package version."""

    model_config = ConfigDict(extra="allow")
    package: str
    version: str
    relative_destination: str
    repository: str


class InstalledPackageEntry_v1_0(BaseModel):
    """Discovered installed metadata, with explicitly projected dependency pins."""

    model_config = ConfigDict(extra="allow")
    name: str
    version: str
    wrapp_file_url: str
    install_location: str
    repository: str | None
    num_items: int
    dependencies: list[DependencyPinEntry_v1_0]


class WorkspaceStatusEntry_v1_0(BaseModel):
    """A stable projection of an issue, independent of internal status models."""

    model_config = ConfigDict(extra="allow")
    package_name: str
    absolute_wrapp_file_path: str
    status_message: str
    status_item_type: str


class RepositoryListOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by list-repo --output-format json."""

    format_version: InspectionFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    packages: list[RepositoryPackageEntry_v1_0]


class WorkspaceStatusOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by status --output-format json."""

    format_version: InspectionFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    clean: bool
    dirty_packages: list[str]
    issues: list[WorkspaceStatusEntry_v1_0]


class InstalledPackageListOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by installed-package-list --output-format json."""

    format_version: InspectionFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    packages: list[InstalledPackageEntry_v1_0]
    dependencies: list[DependencyPinEntry_v1_0]


# Finalized compatibility snapshots are append-only. Add new versions rather
# than changing these classes or registry entries.
all_old_file_model_classes[("RepositoryListOutput", WRAPPModelVersion(version_string="1.0"))] = RepositoryListOutput_v1_0
all_old_file_model_classes[("WorkspaceStatusOutput", WRAPPModelVersion(version_string="1.0"))] = WorkspaceStatusOutput_v1_0
all_old_file_model_classes[("InstalledPackageListOutput", WRAPPModelVersion(version_string="1.0"))] = InstalledPackageListOutput_v1_0
