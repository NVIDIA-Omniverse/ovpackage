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

import io
import tarfile

from wrapp import (
    diff,
    export_package,
    import_package,
)
from wrapp.commands.import_ import read_package_standard_metadata_from_package
from wrapp.datastructures.catalog import (
    Catalog,
    CatalogItem,
)
from wrapp.datastructures.package import (
    PackageInfo,
    load_package_setup,
    wrapp_file_in_repo,
)
from wrapp.repo.repository import Repository
from wrapp.utils.storage import (
    Result,
    wrapp_url_exists,
)
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    make_relative_url,
    normalize_url,
)

from .common import *


@pytest.mark.asyncio
async def test_import(cli_runner, test_folder_url, authenticator, local_tmp_folder, storage_backend):
    source_package = await storage_backend.create_source_package(join_paths(test_folder_url, "package_source"))
    repo_folder = join_paths(test_folder_url, ".package_cache")
    export_file_name = os.path.join(local_tmp_folder, "import_test.1.tar")
    run_wrapp(cli_runner, ["create", "import_test", "1", source_package, "--repo", repo_folder])
    run_wrapp(cli_runner, ["export", "import_test", "1", "--repo", repo_folder, "--overwrite", "--output", export_file_name])

    # now import it into a different place
    import_repo = join_paths(test_folder_url, ".second_package")
    run_wrapp(cli_runner, ["import", export_file_name, "--repo", import_repo])

    assert await wrapp_url_exists(join_paths(import_repo, ".packages", "import_test", "1"))
    import_source_name = os.path.join(local_tmp_folder, "import_source.json")
    run_wrapp(cli_runner, ["catalog", join_paths(repo_folder, ".packages"), import_source_name, "--overwrite"])
    import_result_name = os.path.join(local_tmp_folder, "import_result.json")
    import_result_path = join_paths(import_repo, ".packages")
    run_wrapp(cli_runner, ["catalog", import_result_path, import_result_name, "--overwrite"])
    unique_to_a, unique_to_b, diffs = await diff(import_source_name, import_result_name, ignore_tags=True)
    assert len(unique_to_a) == 0
    assert len(unique_to_b) == 0
    assert len(diffs) == 1
    assert diffs[0][0]["relative_path"] == f"import_test/1/.import_test.wrapp"

    # Now check all source_paths in the imported package point into the imported package
    imported_catalog = await Catalog.load(import_result_name)
    for item in imported_catalog.items:
        assert make_relative_url(import_result_path, item.source_path) != item.source_path

    os.remove(export_file_name)
    os.remove(import_result_name)
    os.remove(import_source_name)


@pytest.mark.asyncio
async def test_import_canonical_source(cli_runner, test_folder_url, authenticator, local_tmp_folder, storage_backend):
    """--canonical-source records a public base URL as the provenance of the imported .wrapp file (OMPE-51673)."""
    source_package = await storage_backend.create_source_package(join_paths(test_folder_url, "package_source"))
    repo_folder = join_paths(test_folder_url, ".package_cache")
    export_file_name = os.path.join(local_tmp_folder, "import_canonical.1.tar")
    run_wrapp(cli_runner, ["create", "import_test", "1", source_package, "--repo", repo_folder])
    run_wrapp(cli_runner, ["export", "import_test", "1", "--repo", repo_folder, "--overwrite", "--output", export_file_name])

    import_repo = join_paths(test_folder_url, ".second_package")
    canonical = "https://simready.nvidia.com"
    run_wrapp(cli_runner, ["import", export_file_name, "--repo", import_repo, "--canonical-source", canonical])

    imported = await load_package_setup(wrapp_file_in_repo(Repository(repo_url=import_repo), "import_test", "1"))
    assert imported.source == normalize_url(canonical)
    assert imported.repository == normalize_url(canonical)
    os.remove(export_file_name)


async def create_exported_package(storage_backend, test_folder, local_tmp_folder) -> str:
    source_package = await storage_backend.create_source_package(join_paths(test_folder, "package_source"))
    package_name = "import_test"
    version = "1"
    await create(package_name, version, source_package, catalog=False, repo=test_folder)
    package_file = join_paths(local_tmp_folder, "export_test.tar")
    await export_package(catalog=None, repo=test_folder, package_name=package_name, version=version, output=package_file)
    return package_file


@pytest.mark.skip(reason="This runs into the 2 minute timeout of client library, needs to be fixed")
@pytest.mark.asyncio
async def test_import_into_non_existing_server(cli_runner, test_folder_url, authenticator, local_tmp_folder, storage_backend):
    package_file = await create_exported_package(storage_backend, test_folder_url, local_tmp_folder)
    # Now import into a non-existing server
    run_wrapp(cli_runner, ["import", package_file, "--repo", "omniverse://server_that_doesnt_exist.local"], expected_exit_code=2)


@pytest.mark.asyncio
async def test_import_into_lazily_created_repo(cli_runner, test_folder_url, authenticator, local_tmp_folder, storage_backend):
    package_file = await create_exported_package(storage_backend, test_folder_url, local_tmp_folder)
    # Now import into a non-existing repo
    run_wrapp(cli_runner, ["import", package_file, "--repo", join_paths(test_folder_url, "remote_doesnt_exist")])


@pytest.mark.asyncio
async def test_import_fails_with_empty_tar(test_folder_url, authenticator, local_tmp_folder):
    output = join_paths(local_tmp_folder, "empty.tar")
    with tarfile.open(name=output, mode="w") as tar:
        pass
    with pytest.raises(FailedCommand) as e:
        await import_package(output, test_folder_url)


@pytest.mark.asyncio
async def test_import_fails_with_more_than_one_wrapp_file_in_tar(test_folder_url, authenticator, local_tmp_folder):
    output = join_paths(local_tmp_folder, "too_many_wrapps.tar")
    testdata = join_paths(local_tmp_folder, "testdata.txt")
    with open(testdata, "wt") as test:
        test.write("{}\n")
    with tarfile.open(name=output, mode="w") as tar:
        tar.add(testdata, ".first.wrapp")
        tar.add(testdata, ".second.wrapp")
    with pytest.raises(FailedCommand) as e:
        await import_package(output, test_folder_url)


@pytest.mark.asyncio
async def test_import_fails_when_tar_entry_missing(test_folder_url, authenticator, local_tmp_folder):
    """Test that import raises an error when a catalog item references a file missing from the tar."""
    output = join_paths(local_tmp_folder, "bad_entry.tar")
    # Build a valid .wrapp package whose catalog references a file that does not exist in the tar
    package_info = PackageInfo(
        name="test_pkg",
        version="1",
        catalog=Catalog(
            root="file:/dummy",
            items=[CatalogItem(source_path="file:/dummy/missing.txt", relative_path="missing.txt", hash="abc123", size=0)],
        ),
    )
    wrapp_content = package_info.model_dump_json(indent=2).encode("utf-8")
    with tarfile.open(name=output, mode="w") as tar:
        info = tarfile.TarInfo(name=".test_pkg.wrapp")
        info.size = len(wrapp_content)
        tar.addfile(info, io.BytesIO(wrapp_content))
    with pytest.raises(StorageOperationError, match="Failed to extract"):
        await import_package(output, test_folder_url)


def _tar_with_members(local_tmp_folder, name, members):
    output = join_paths(local_tmp_folder, name)
    with tarfile.open(name=output, mode="w") as tar:
        for member_name, data in members.items():
            info = tarfile.TarInfo(name=member_name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return output


def test_read_package_standard_metadata_from_package_rejects_traversal(local_tmp_folder):
    # A crafted archive member ".metadata/../../evil.json" keys to rel_path "../../evil.json";
    # tar member names are attacker-controlled and join_paths does not collapse "..", so it must be
    # rejected before any write URL is constructed instead of escaping the package .metadata folder.
    output = _tar_with_members(local_tmp_folder, "malicious_metadata.tar", {".metadata/../../evil.json": b"pwned"})
    with tarfile.open(output, "r") as tar:
        with pytest.raises(FailedCommand, match="Unsafe package-standard .metadata"):
            read_package_standard_metadata_from_package(tar)


def test_read_package_standard_metadata_from_package_accepts_nested(local_tmp_folder):
    # Legitimate flat and nested .metadata sidecars still read, keyed relative to the .metadata folder.
    output = _tar_with_members(
        local_tmp_folder,
        "good_metadata.tar",
        {".metadata/extra.json": b'{"k": 1}', ".metadata/sub/deep.json": b'{"deep": true}'},
    )
    with tarfile.open(output, "r") as tar:
        assert read_package_standard_metadata_from_package(tar) == {
            "extra.json": b'{"k": 1}',
            "sub/deep.json": b'{"deep": true}',
        }


@pytest.mark.parametrize("path_kind", ["parent", "absolute", "symlink", "archive_metadata", "version", "encoded_version"])
def test_import_rejects_escaping_paths_OMPE124137(cli_runner, tmp_path, path_kind):
    repo = tmp_path / "repo"
    version_root = repo / ".packages" / "test_pkg" / "1"
    version_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "marker.txt"
    unsafe_path = "nested/marker.txt"
    metadata_path = ".test_pkg.wrapp"
    version = "1"
    if path_kind == "parent":
        unsafe_path = "../../../../outside/marker.txt"
    elif path_kind == "absolute":
        unsafe_path = marker.as_posix()
    elif path_kind == "symlink":
        try:
            (version_root / "nested").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"Cannot create a directory symlink: {error}")
    elif path_kind == "archive_metadata":
        metadata_path = "../../../../outside/.test_pkg.wrapp"
    elif path_kind == "version":
        version = ".."
    else:
        version = "%2e%2e"

    package_info = PackageInfo(
        name="test_pkg",
        version=version,
        catalog=Catalog(
            root="file:/unused",
            items=[
                CatalogItem(source_path="file:/unused/normal.txt", relative_path="normal.txt"),
                CatalogItem(source_path="file:/unused/marker.txt", relative_path=unsafe_path),
            ],
        ),
    )
    archive = _tar_with_members(
        tmp_path,
        "package.tar",
        {metadata_path: package_info.model_dump_json().encode(), "normal.txt": b"normal", unsafe_path: b"marker"},
    )
    repo_address = repo.as_uri() if path_kind == "encoded_version" else str(repo)
    run_wrapp(cli_runner, ["import", archive, "--repo", repo_address, "--overwrite"], expected_exit_code=1)
    assert not list(outside.iterdir())
    assert not (version_root / "normal.txt").exists()


def test_import_file_url_preserves_encoded_version_lookup_OMPE124137(cli_runner, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "asset.txt").write_bytes(b"asset")
    source_repo = (tmp_path / "source-repo").as_uri()
    target_repo = (tmp_path / "target-repo").as_uri()
    archive = str(tmp_path / "package.tar")
    destination = tmp_path / "installed"

    run_wrapp(cli_runner, ["create", "test_pkg", "v%25", str(source), "--repo", source_repo])
    run_wrapp(cli_runner, ["export", "test_pkg", "v%25", "--repo", source_repo, "--output", archive])
    run_wrapp(cli_runner, ["import", archive, "--repo", target_repo])
    run_wrapp(cli_runner, ["import", archive, "--repo", target_repo], expected_exit_code=1)
    run_wrapp(cli_runner, ["install", "test_pkg", "v%25", str(destination), "--repo", target_repo])

    assert (destination / "asset.txt").read_bytes() == b"asset"
