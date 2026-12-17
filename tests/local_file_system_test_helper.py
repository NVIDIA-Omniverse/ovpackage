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

"""StorageTestHelper implementation for the local filesystem (file:// URLs).

This helper lets the test suite run LOCAL_DIR scenarios without requiring
omni.client / Nucleus; the local_file_storage backend handles file:// URLs using
only Python stdlib + aiofiles.
"""

import os
import pathlib
from contextlib import contextmanager
from typing import (
    Generator,
    List,
)
from urllib.parse import (
    unquote,
    urlparse,
)

import pytest

from tests.storage_test_helpers import (
    StorageBackendForTests,
    StorageTestHelper,
    random_bytes,
)
from wrapp.datastructures.authentication import StorageAuthInfo


def _file_url_to_path(url: str) -> str:
    """Convert a ``file://`` URL to an absolute local path."""
    parsed = urlparse(url)
    if parsed.scheme and parsed.scheme != "file":
        raise ValueError(f"Expected a file:// URL, got {url!r}")

    netloc = unquote(parsed.netloc)
    path = unquote(parsed.path)

    if len(netloc) == 2 and netloc[1] == ":" and netloc[0].isalpha():
        path = netloc + path
    elif netloc and netloc.lower() != "localhost":
        path = f"//{netloc}{path}"

    path = path.replace("/", os.sep)
    if len(path) >= 3 and path[0] == os.sep and path[1].isalpha() and path[2] == ":":
        path = path[1:]

    return os.path.normpath(path)


class LocalFileSystemTestHelper(StorageTestHelper):
    """StorageTestHelper that stores all test data on the local filesystem.

    The test_host fixture yields a temporary directory path (no file:// prefix).
    session_test_folder_url builds ``file://<test_host>/tests/<timestamp>/``.
    This helper creates/reads files using plain pathlib, with no omni.client dependency.
    """

    def storage_type(self) -> StorageBackendForTests:
        return StorageBackendForTests.LOCAL_DIR

    def session_initialization(self, test_hosts: List[str]) -> Generator["LocalFileSystemTestHelper", None, None]:
        # Ensure each test_host directory actually exists
        for host in test_hosts:
            pathlib.Path(host).mkdir(parents=True, exist_ok=True)
        yield self

    @contextmanager
    def clear_credentials_for_external_process(self, url: str):
        # Local FS needs no credentials
        yield

    def cli_auth_param(self, auth_info: StorageAuthInfo) -> str:
        return ""

    def env_auth_dict(self, auth_info: StorageAuthInfo) -> dict[str, str]:
        return {}

    def cli_invalid_auth_data_and_interactive_flag(self, auth_info: StorageAuthInfo) -> list[tuple[str, bool]]:
        return []

    def env_invalid_auth_data(self, auth_info: StorageAuthInfo) -> list[tuple[dict[str, str], bool]]:
        return []

    def skip_if_remote_server_down(self, auth, explicit_server_url: str):
        pass

    async def is_versioned(self, url: str) -> bool:
        return False

    async def create_source_package(self, url: str, tags: bool = False, prefix: str = "", large: bool = False) -> str:
        """Create a minimal source tree at *url* and return the inner source-package URL."""
        if large:
            pytest.skip("Large source packages not supported for LOCAL_DIR in this helper.")

        source_package_url = url.rstrip("/") + f"/{prefix}source_package"
        root = pathlib.Path(_file_url_to_path(source_package_url))
        root.mkdir(parents=True, exist_ok=True)

        (root / f"{prefix}testfile.txt").write_bytes(random_bytes())

        subfolder = root / f"{prefix}subfolder"
        subfolder.mkdir(exist_ok=True)
        (subfolder / f"{prefix}file_in_folder.txt").write_bytes(random_bytes())

        subsubfolder = subfolder / f"{prefix}subsubfolder"
        subsubfolder.mkdir(exist_ok=True)
        (subsubfolder / "file_in_subsubfolder.txt").write_bytes(random_bytes())

        # Mirror the 'overlapping' pattern from S3TestHelper for consistency
        overlapping_dir = pathlib.Path(_file_url_to_path(url)) / "overlapping"
        overlapping_dir.mkdir(parents=True, exist_ok=True)
        (overlapping_dir / "file_in_overlapping.txt").write_bytes(b"overlapping but same content")

        return source_package_url
