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

"""Exercise actual OS pipes: CliRunner's progress suppression hides this regression."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import validate


def inspection_result(result, model_name):
    """Check real CLI bytes against the committed, versioned format contract."""
    payload = json.loads(result.stdout)
    assert payload["format_version"] == {"version_string": "1.0"}
    schema_file = Path(__file__).parent / "test_data" / "previous_versions" / f"{model_name}_v1.0_schema.json"
    validate(payload, json.loads(schema_file.read_text()))
    return payload


@pytest.fixture
def local_cli(tmp_path):
    def invoke(*args, expected=0):
        env = os.environ.copy()
        # These process/serialization checks intentionally need only the local backend.
        for backend in ("NUCLEUS", "AWS", "AZURE", "GCS", "STORAGE_API", "HUGGINGFACE"):
            env[f"WRAPP_DISABLE_{backend}"] = "True"
        source = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = source + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run(
            [sys.executable, "-c", "from wrapp.cli import run; run()", *map(str, args)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        return result

    return invoke


@pytest.fixture
def installed_workspace(local_cli, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "asset.txt").write_text("original asset")
    repo = tmp_path / "repo"
    local_cli("create", "asset", "1", source, "--repo", repo)
    workspace = tmp_path / "workspace"
    local_cli("new", "workspace", "1", workspace)
    pin_file = workspace / ".workspace.wrapp"
    local_cli("install", "asset", "1", workspace / "asset", "--repo", repo, "--package", pin_file)
    return repo, workspace, pin_file


def test_list_repo_json_versions_OMPE_121593(local_cli, installed_workspace):
    repo, _, _ = installed_workspace
    result = local_cli("list-repo", repo, "--output-format", "json", "--stats", "--time", "--verbose")
    packages = inspection_result(result, "RepositoryListOutput")["packages"]
    assert len(packages) == 1
    assert packages[0]["package_url"].endswith("/.packages/asset")
    assert packages[0]["versions"] == ["1"]
    assert "Statistics:" in result.stderr
    assert "elapsed" in result.stderr


def test_installed_json_preserves_dependency_pins_OMPE_121593(local_cli, installed_workspace):
    _, workspace, pin_file = installed_workspace
    payload = inspection_result(local_cli("installed-package-list", pin_file, "--of", "json"), "InstalledPackageListOutput")
    assert payload["dependencies"][0]["package"] == "asset"
    assert payload["dependencies"][0]["version"] == "1"
    assert payload["packages"][0]["name"] == "asset"
    assert payload["packages"][0]["version"] == "1"
    assert payload["packages"][0]["num_items"] == 1
    installed_file = workspace / "asset" / ".asset.wrapp"
    metadata = json.loads(installed_file.read_text())
    metadata["version"] = "2"
    installed_file.write_text(json.dumps(metadata))
    drifted = inspection_result(local_cli("installed-package-list", pin_file, "--of", "json"), "InstalledPackageListOutput")
    assert drifted["dependencies"][0]["version"] == "1"
    assert drifted["packages"][0]["version"] == "2"
    status = inspection_result(local_cli("status", pin_file, "--of", "json", expected=1), "WorkspaceStatusOutput")
    assert any(issue["status_item_type"] == "package_version_mismatch" for issue in status["issues"])


def test_installed_tsv_pipe_has_only_data_OMPE_121593(local_cli, installed_workspace):
    _, _, pin_file = installed_workspace
    result = local_cli("installed-package-list", pin_file, "--of", "tsv")
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert lines[0].split("\t")[:2] == ["asset", "1"]
    assert all(len(line.split("\t")) == 6 for line in lines)


def test_status_json_clean_and_modified_OMPE_121593(local_cli, installed_workspace):
    _, workspace, _ = installed_workspace
    package_file = workspace / "asset" / ".asset.wrapp"
    clean = inspection_result(local_cli("status", package_file, "--of", "json"), "WorkspaceStatusOutput")
    assert clean == {"format_version": {"version_string": "1.0"}, "clean": True, "dirty_packages": [], "issues": []}
    (workspace / "asset" / "asset.txt").write_text("changed asset with another size")
    modified = inspection_result(local_cli("status", package_file, "--of", "json", expected=1), "WorkspaceStatusOutput")
    assert modified["clean"] is False
    assert modified["dirty_packages"]
    assert any(item["status_item_type"] == "item_differs" for item in modified["issues"])
    normal = local_cli("status", package_file, "--of", "normal", expected=1)
    assert "asset" in normal.stdout
    assert "Modification summary" in normal.stdout


def test_json_empty_results_and_errors_OMPE_121593(local_cli, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".packages").mkdir(parents=True)
    assert inspection_result(local_cli("list-repo", repo, "--of", "json"), "RepositoryListOutput") == {
        "format_version": {"version_string": "1.0"},
        "packages": [],
    }
    local_cli("new", "empty", "1", tmp_path / "empty")
    pin_file = tmp_path / "empty" / ".empty.wrapp"
    assert inspection_result(
        local_cli("installed-package-list", pin_file, "--direct-only", "--of", "json"), "InstalledPackageListOutput"
    ) == {
        "format_version": {"version_string": "1.0"},
        "packages": [],
        "dependencies": [],
    }
    for command in ("list-repo", "status", "installed-package-list"):
        result = local_cli(command, tmp_path / "missing", "--of", "json", expected=1)
        assert result.stdout == ""
        assert result.stderr


def test_new_leaves_no_unterminated_progress_OMPE_121593(local_cli, tmp_path):
    result = local_cli("new", "empty", "1", tmp_path / "empty")
    assert "Starting" not in result.stdout
    assert not result.stderr or result.stderr.endswith("\n")


def test_installed_json_reuses_original_root_after_discovery_OMPE_121593(local_cli, installed_workspace, cli_runner, monkeypatch):
    from tests.common import run_wrapp
    from wrapp.commands import package_list

    repo, workspace, pin_file = installed_workspace
    local_cli("install", "asset", "1", workspace / "stray", "--repo", repo)
    recorded_pins = [
        {key: pin[key] for key in ("package", "version", "relative_destination", "repository")}
        for pin in json.loads(pin_file.read_text())["dependencies"]
    ]
    collect_dependencies = package_list.collect_dependencies_in_tree

    async def remove_root_after_discovery(*args, **kwargs):
        discovered = await collect_dependencies(*args, **kwargs)
        # Real discovery sees an additional installed package absent from recorded pins.
        assert len(discovered[0].dependencies) == len(recorded_pins) + 1
        pin_file.unlink()
        return discovered

    monkeypatch.setattr(package_list, "collect_dependencies_in_tree", remove_root_after_discovery)
    result = run_wrapp(cli_runner, ["installed-package-list", str(pin_file), "--of", "json"])
    payload = inspection_result(result, "InstalledPackageListOutput")
    assert not pin_file.exists()
    assert payload["dependencies"] == recorded_pins
    assert len(payload["packages"]) == 3
    assert {package["install_location"] for package in payload["packages"]} == {"", "asset", "stray"}
