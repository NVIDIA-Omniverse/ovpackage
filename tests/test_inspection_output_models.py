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

"""Contracts for reading and evolving the inspection JSON file formats."""

import json
from pathlib import Path

import pytest
from jsonschema import ValidationError as SchemaValidationError
from jsonschema import validate
from pydantic import ValidationError

from wrapp.datastructures.inspection_output import (
    InstalledPackageListOutput,
    RepositoryListOutput,
    WorkspaceStatusOutput,
)
from wrapp.datastructures.wrapp_file_model import (
    WRAPPFileModel,
    WRAPPModelVersion,
    all_old_file_model_classes,
)
from wrapp.utils.utils import FileParseException

MODELS = [RepositoryListOutput, WorkspaceStatusOutput, InstalledPackageListOutput]


def fixture_payload(model):
    path = Path(__file__).parent / "test_data" / "previous_versions" / f"{model.__name__}_v1.0.json"
    return json.loads(path.read_text())


def fixture_schema(model):
    path = Path(__file__).parent / "test_data" / "previous_versions" / f"{model.__name__}_v1.0_schema.json"
    return json.loads(path.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
async def test_inspection_readers_require_version_but_writers_supply_default(model, tmp_path, wrapp_init):
    payload = fixture_payload(model)
    writer_fields = {key: value for key, value in payload.items() if key != "format_version"}
    assert json.loads(model(**writer_fields).model_dump_json()) == payload
    assert model.model_validate_json(json.dumps(payload)).model_dump() == payload
    path = tmp_path / "inspection.json"
    path.write_text(json.dumps(payload))
    assert (await model.load(str(path))).model_dump() == payload
    for reader in (model, all_old_file_model_classes[(model.__name__, model.verify_format_version_field())]):
        with pytest.raises(ValidationError, match="format_version"):
            reader.model_validate_json(json.dumps(writer_fields))
    path.write_text(json.dumps(writer_fields))
    with pytest.raises(FileParseException, match="format_version"):
        await model.load(str(path))
    with pytest.raises(SchemaValidationError, match="format_version"):
        validate(writer_fields, fixture_schema(model))


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("version", ["prefix1.0suffix", "1.0suffix", "1.0\n", "1.0.0", ""])
async def test_inspection_readers_and_schemas_reject_malformed_versions(model, version, tmp_path, wrapp_init):
    payload = fixture_payload(model)
    payload["format_version"]["version_string"] = version
    with pytest.raises(ValidationError, match="version"):
        model.model_validate_json(json.dumps(payload))
    path = tmp_path / "inspection.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(FileParseException, match="version"):
        await model.load(str(path))
    with pytest.raises(SchemaValidationError):
        validate(payload, fixture_schema(model))


@pytest.mark.asyncio
async def test_legacy_file_reader_still_allows_omitted_version(tmp_path, wrapp_init):
    class LegacyOutput(WRAPPFileModel):
        format_version: WRAPPModelVersion = WRAPPModelVersion(version_string="1.0")
        value: str

    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"value": "unchanged"}))
    restored = await LegacyOutput.load(str(path))
    assert restored.value == "unchanged"
    assert restored.format_version.version_string == "1.0"


@pytest.mark.parametrize("model", MODELS)
def test_inspection_format_rejects_unsupported_major(model):
    payload = fixture_payload(model)
    payload["format_version"]["version_string"] = "2.0"
    with pytest.raises(ValidationError, match="cannot read version 2.0"):
        model.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("model", MODELS)
def test_inspection_format_preserves_future_minor_fields_through_snapshot(model):
    payload = fixture_payload(model)
    payload["format_version"]["version_string"] = "1.1"
    payload["future_root"] = {"metadata": [1, "two"]}
    entries = payload["issues"] if model is WorkspaceStatusOutput else payload["packages"]
    entries[0]["future_entry"] = {"value": "preserved"}
    if model is InstalledPackageListOutput:
        entries[0]["dependencies"][0]["future_pin"] = True
    validate(payload, fixture_schema(model))
    current = model.model_validate_json(json.dumps(payload))
    snapshot = all_old_file_model_classes[(model.__name__, model.verify_format_version_field())]
    assert snapshot is not model
    restored = model.model_validate_json(snapshot.model_validate_json(current.model_dump_json()).model_dump_json())
    # Same-major readers normalize to their own version, while retaining data
    # unknown to both the live class and the shipped compatibility snapshot.
    payload["format_version"]["version_string"] = "1.0"
    assert restored.model_dump() == payload


@pytest.mark.parametrize("model", MODELS)
def test_inspection_format_validates_nested_fields(model):
    payload = fixture_payload(model)
    if model is RepositoryListOutput:
        payload["packages"][0]["versions"] = 123
    elif model is WorkspaceStatusOutput:
        payload["issues"][0]["status_item_type"] = {}
    else:
        payload["packages"][0]["num_items"] = "not-an-integer"
    with pytest.raises(ValidationError):
        model.model_validate_json(json.dumps(payload))
