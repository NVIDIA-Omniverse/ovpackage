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

import os

import pytest

from tests.local_file_system_test_helper import _file_url_to_path


def _as_os_path(path: str) -> str:
    return os.path.normpath(path.replace("/", os.sep))


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("file:///tmp/data%20dir", _as_os_path("/tmp/data dir")),
        ("file://localhost/tmp/data", _as_os_path("/tmp/data")),
        ("file://server/share/data", _as_os_path("//server/share/data")),
        ("file:///C:/tmp/data", _as_os_path("C:/tmp/data")),
        ("file://C:/tmp/data", _as_os_path("C:/tmp/data")),
    ],
)
def test_file_url_to_path(url: str, expected: str):
    assert _file_url_to_path(url) == expected


def test_file_url_to_path_rejects_non_file_scheme():
    with pytest.raises(ValueError, match="Expected a file:// URL"):
        _file_url_to_path("s3://bucket/path")
