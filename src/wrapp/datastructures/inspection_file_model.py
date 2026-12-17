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

import re
from typing import Any

from pydantic import (
    ConfigDict,
    ValidationInfo,
    model_validator,
)

from wrapp.datastructures.wrapp_file_model import (
    WRAPPFileModel,
    WRAPPModelVersion,
)


def _require_version_in_schema(schema: dict[str, Any]) -> None:
    schema.setdefault("required", []).insert(0, "format_version")


class InspectionFileModel(WRAPPFileModel):
    """Inspection readers require a version; writer constructors supply one."""

    model_config = ConfigDict(json_schema_extra=_require_version_in_schema)

    @classmethod
    def _from_file_content(cls, parsed_content: Any):
        return cls.model_validate(parsed_content, context={"inspection_file_input": True})

    @model_validator(mode="before")
    @classmethod
    def call_migrate_major_version(cls, data: Any, info: ValidationInfo) -> Any:
        reading = info.mode == "json" or (info.context and info.context.get("inspection_file_input"))
        if reading and isinstance(data, dict) and "format_version" not in data:
            raise ValueError("Inspection JSON requires an explicit 'format_version' field")
        return super().call_migrate_major_version(data, info)

    @classmethod
    def _coerce_format_version(cls, format_version: Any) -> WRAPPModelVersion:
        if not isinstance(format_version, (dict, WRAPPModelVersion)):
            raise ValueError("Inspection JSON requires a 'format_version' object")
        version = super()._coerce_format_version(format_version)
        if re.fullmatch(r"[0-9]+(\.[0-9]+)?", version.version_string) is None:
            raise ValueError("Inspection JSON format_version must contain a numeric version string")
        return version
