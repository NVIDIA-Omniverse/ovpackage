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

StdOutputFormatVersion_v1_0 = Annotated[
    WRAPPModelVersion,
    WithJsonSchema(
        {
            "type": "object",
            "properties": {"version_string": {"type": "string", "pattern": r"^[0-9]+(\.[0-9]+)?$(?![\s\S])"}},
            "required": ["version_string"],
        }
    ),
]


class StdPinEntry_v1_0(BaseModel):
    """A package of an index."""

    model_config = ConfigDict(extra="allow")
    package_id: str
    package_hash: str


class StdInstalledEntry_v1_0(BaseModel):
    """An installed package instance; ``effective_path`` is ``""`` for a package root itself."""

    model_config = ConfigDict(extra="allow")
    effective_path: str
    package_id: str
    package_hash: str
    revision: str | None
    parents: list[str]


class StdStatusEntry_v1_0(BaseModel):
    """A finding. ``kind`` is an open set: readers must handle kinds they don't know."""

    model_config = ConfigDict(extra="allow")
    kind: str
    path: str
    package_id: str | None
    message: str


class StdIndexListOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by std list --output-format json."""

    format_version: StdOutputFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    packages: list[StdPinEntry_v1_0]


class StdInstalledOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by std installed --output-format json."""

    format_version: StdOutputFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    packages: list[StdInstalledEntry_v1_0]


class StdStatusOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by std status --output-format json."""

    format_version: StdOutputFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    clean: bool
    items: list[StdStatusEntry_v1_0]


class StdVerifyOutput_v1_0(InspectionFileModel):
    """Versioned JSON emitted by std verify --output-format json."""

    format_version: StdOutputFormatVersion_v1_0 = WRAPPModelVersion(version_string="1.0")
    valid: bool
    items: list[StdStatusEntry_v1_0]


# Finalized compatibility snapshots are append-only. Add new versions rather
# than changing these classes or registry entries.
all_old_file_model_classes[("StdIndexListOutput", WRAPPModelVersion(version_string="1.0"))] = StdIndexListOutput_v1_0
all_old_file_model_classes[("StdInstalledOutput", WRAPPModelVersion(version_string="1.0"))] = StdInstalledOutput_v1_0
all_old_file_model_classes[("StdStatusOutput", WRAPPModelVersion(version_string="1.0"))] = StdStatusOutput_v1_0
all_old_file_model_classes[("StdVerifyOutput", WRAPPModelVersion(version_string="1.0"))] = StdVerifyOutput_v1_0
