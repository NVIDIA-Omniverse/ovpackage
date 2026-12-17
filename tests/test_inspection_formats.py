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

"""Exercise the CLI's advertised rendering matrix against a real local workspace."""

from inspect import unwrap
from typing import get_type_hints

import pytest

from wrapp.cli import app
from wrapp.commands.package_list import installed_package_list_command
from wrapp.commands.status import status_command


@pytest.mark.parametrize("command", ["status", "installed-package-list"])
@pytest.mark.parametrize("modified", [False, True])
def test_advertised_inspection_formats_OMPE_121595(command, modified, tmp_path, cli_runner):
    def invoke(args):
        return cli_runner.invoke(app, args + ["--progress-report", "off", "--log-file", str(tmp_path / "cli.log")])

    source = tmp_path / "source"
    source.mkdir()
    (source / "asset.txt").write_text("original content")
    repo = tmp_path / "repo"
    result = invoke(["create", "asset", "1", str(source), "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    workspace = tmp_path / "workspace"
    result = invoke(["new", "workspace", "1", str(workspace)])
    assert result.exit_code == 0, result.output
    package = workspace / ".workspace.wrapp"
    result = invoke(["install", "asset", "1", str(workspace / "asset"), "--repo", str(repo), "--package", str(package)])
    assert result.exit_code == 0, result.output
    result = invoke(["create", "workspace", "2", str(workspace), "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    workspace = tmp_path / "installed"
    result = invoke(["install", "workspace", "2", str(workspace), "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    package = workspace / ".workspace.wrapp"
    if modified:
        (workspace / "asset" / "asset.txt").write_text("modified content")

    callbacks = {"status": status_command, "installed-package-list": installed_package_list_command}
    format_enum = get_type_hints(unwrap(callbacks[command]))["output_format"]
    formats = [item.value for item in format_enum]
    help_result = cli_runner.invoke(app, [command, "--help"], terminal_width=220)
    assert help_result.exit_code == 0
    for output_format in formats:
        assert output_format in help_result.output
        result = invoke([command, str(package), "--output-format", output_format])
        expected_exit = 1 if command == "status" and modified else 0
        assert result.exit_code == expected_exit, (output_format, result.output, result.exception)
        assert "Traceback" not in result.output
        if output_format == "long-tsv":
            if command == "installed-package-list":
                lines = result.stdout.splitlines()
                assert lines[0].split("\t") == ["Name", "Version", "Wrapp file URL", "Install path", "Repository", "Num items"]
                row = next(line.split("\t") for line in lines[1:] if line.startswith("asset\t"))
                assert row[1] == "1"
                assert len(row) == 6
            elif modified:
                assert "Package\tError Type\tDescription\tWrapp file URL" in result.stdout
                assert "asset" in result.stdout
