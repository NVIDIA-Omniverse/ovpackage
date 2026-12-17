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

"""Versioned JSON documents of ``wrapp std list``, ``installed``, ``status`` and ``verify`` (``--output-format json``).

They follow the inspection JSON contract of the legacy commands (``wrapp.datastructures.inspection_output``): an
explicit ``format_version``, unknown fields tolerated and preserved, and compatibility snapshots in
``wrapp.datastructures.previous_versions.std_output_old_versions``.
"""

from typing import (
    Iterable,
    List,
)

from pydantic import (
    BaseModel,
    ConfigDict,
)

from wrapp.datastructures.inspection_file_model import InspectionFileModel
from wrapp.datastructures.inspection_output import InspectionFormatVersion
from wrapp.datastructures.previous_versions import (  # noqa: F401
    std_output_old_versions as _std_output_old_versions,
)
from wrapp.datastructures.wrapp_file_model import WRAPPModelVersion
from wrapp.std.model import (
    CLEAN_KINDS,
    InstalledPackage,
    PackagePin,
    StatusItem,
)


class StdPinEntry(BaseModel):
    """A package of an index."""

    model_config = ConfigDict(extra="allow")
    package_id: str
    package_hash: str


class StdInstalledEntry(BaseModel):
    """An installed package instance; ``effective_path`` is ``""`` for a package root itself."""

    model_config = ConfigDict(extra="allow")
    effective_path: str
    package_id: str
    package_hash: str
    revision: str | None
    parents: list[str]


class StdStatusEntry(BaseModel):
    """A finding. ``kind`` is an open set: readers must handle kinds they don't know."""

    model_config = ConfigDict(extra="allow")
    kind: str
    path: str
    package_id: str | None
    message: str


class StdIndexListOutput(InspectionFileModel):
    """Versioned JSON emitted by std list --output-format json."""

    format_version: InspectionFormatVersion = WRAPPModelVersion(version_string="1.0")
    packages: list[StdPinEntry]


class StdInstalledOutput(InspectionFileModel):
    """Versioned JSON emitted by std installed --output-format json."""

    format_version: InspectionFormatVersion = WRAPPModelVersion(version_string="1.0")
    packages: list[StdInstalledEntry]


class StdStatusOutput(InspectionFileModel):
    """Versioned JSON emitted by std status --output-format json."""

    format_version: InspectionFormatVersion = WRAPPModelVersion(version_string="1.0")
    clean: bool
    items: list[StdStatusEntry]


class StdVerifyOutput(InspectionFileModel):
    """Versioned JSON emitted by std verify --output-format json."""

    format_version: InspectionFormatVersion = WRAPPModelVersion(version_string="1.0")
    valid: bool
    items: list[StdStatusEntry]


def index_list_output(pins: Iterable[PackagePin]) -> StdIndexListOutput:
    return StdIndexListOutput(packages=[StdPinEntry(package_id=pin.package_id, package_hash=pin.package_hash) for pin in pins])


def installed_output(packages: Iterable[InstalledPackage]) -> StdInstalledOutput:
    return StdInstalledOutput(
        packages=[
            StdInstalledEntry(
                effective_path=p.effective_path,
                package_id=p.pin.package_id,
                package_hash=p.pin.package_hash,
                revision=p.revision,
                parents=list(p.parents),
            )
            for p in packages
        ]
    )


def status_entries(items: Iterable[StatusItem]) -> List[StdStatusEntry]:
    return [StdStatusEntry(kind=i.kind, path=i.path, package_id=i.package_id, message=i.message) for i in items]


def status_output(items: List[StatusItem]) -> StdStatusOutput:
    return StdStatusOutput(clean=is_clean(items), items=status_entries(items))


def verify_output(items: List[StatusItem]) -> StdVerifyOutput:
    return StdVerifyOutput(valid=is_clean(items), items=status_entries(items))


def is_clean(items: Iterable[StatusItem]) -> bool:
    """True when every finding is own content or a warning (``CLEAN_KINDS``): a clean tree or a valid package."""
    return all(item.kind in CLEAN_KINDS for item in items)
