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

import hashlib
import os
import re

import pytest

import wrapp.commands
from tests.assert_backwards_forwards_compatibility import (
    assert_backwards_forwards_compatibility,
    previous_version_class_name_regex_str,
)
from wrapp.datastructures.catalog import Catalog
from wrapp.datastructures.command_context import CommandParameters
from wrapp.datastructures.hash_cache import HashCacheFile
from wrapp.datastructures.inspection_output import (
    InstalledPackageListOutput,
    RepositoryListOutput,
    WorkspaceStatusOutput,
)
from wrapp.datastructures.manifest import Manifest
from wrapp.datastructures.package import (
    Dependency,
    DependencySet,
    PackageInfo,
)
from wrapp.datastructures.package_standard import (
    PackageStandardBom,
    PackageStandardDefinition,
)
from wrapp.datastructures.patch import (
    ItemType,
    PatchOpCopy,
    PatchOpCreateFile,
    PatchOpDelete,
    PatchOpList,
)
from wrapp.datastructures.previous_versions.catalog_old_versions import Catalog_V6_0
from wrapp.datastructures.previous_versions.package_info_old_versions import (
    PackageInfo_V6_0,
)
from wrapp.datastructures.previous_versions.patch_old_versions import PatchOpList_V3_0
from wrapp.datastructures.wrapp_file_model import (
    VersionedFileModelBase,
    all_old_file_model_classes,
)
from wrapp.std.output import (
    StdIndexListOutput,
    StdInstalledOutput,
    StdStatusOutput,
    StdVerifyOutput,
)
from wrapp.utils.utils import FailedCommand


@pytest.mark.parametrize(
    "test_class",
    [
        Catalog,
        Dependency,
        DependencySet,
        HashCacheFile,
        PatchOpList,
        PackageInfo,
        PackageStandardDefinition,
        PackageStandardBom,
        Manifest,
        RepositoryListOutput,
        WorkspaceStatusOutput,
        InstalledPackageListOutput,
        StdIndexListOutput,
        StdInstalledOutput,
        StdStatusOutput,
        StdVerifyOutput,
        # CollectedReferences, This has not been in the hands of users yet - and right now it is hard to produce data for it (would have to re-enable the verify/collect functionality)
    ],
)
@pytest.mark.asyncio
async def test_file_format_compatibility(wrapp_init, local_tmp_folder, test_class):
    # Make sure all classes for old versions have names matching the expected regex in _get_model_schema
    old_version_class_name_regex = re.compile(previous_version_class_name_regex_str)
    for k, old_version_class in all_old_file_model_classes.items():
        name, version = k
        old_version_class_name = old_version_class.__name__
        # Pre-VersionedFileModelBase classes are still used for importing old data.
        if not issubclass(old_version_class, VersionedFileModelBase):
            continue
        assert old_version_class_name_regex.match(
            old_version_class_name
        ), f"Class for backwards compatibility {old_version_class_name} must follow the naming scheme Class_vMajor_Hash. In this case it should be {name}_v{version.major()}_{version.minor()}"
    await assert_backwards_forwards_compatibility(test_class, local_tmp_folder)


@pytest.mark.parametrize(
    "current_class, old_class, items_of",
    [
        (Catalog, Catalog_V6_0, lambda catalog: catalog.items),
        (PackageInfo, PackageInfo_V6_0, lambda package: package.catalog.items),
    ],
)
@pytest.mark.asyncio
async def test_older_release_drops_catalog_item_hashes(wrapp_init, local_tmp_folder, current_class, old_class, items_of):
    # The decided exception to VFM-2 for CatalogItem.hashes (format 6.1): a 6.0 release reads a 6.1 file, and when it
    # writes it again every item has lost its hashes and nothing else. The std commands refuse a catalog without them.
    fixture_path = os.path.join(os.path.dirname(__file__), "test_data", "previous_versions", f"{current_class.__name__}_v6.1.json")
    current = await current_class.load(fixture_path)
    for item in items_of(current):
        item.hashes = {"sha256": hashlib.sha256(item.relative_path.encode()).hexdigest()}
    data_path = os.path.join(local_tmp_folder, "written_by_6_1.json")
    await current.save(CommandParameters(), data_path)

    rewritten_path = os.path.join(local_tmp_folder, "rewritten_by_6_0.json")
    await (await old_class.load(data_path)).save(CommandParameters(), rewritten_path)
    rewritten = await current_class.load(rewritten_path)

    assert [item.hashes for item in items_of(rewritten)] == [None] * len(items_of(current))
    for item in items_of(rewritten):
        item.hashes = next(i for i in items_of(current) if i.relative_path == item.relative_path).hashes
    assert rewritten.model_dump() == current.model_dump()


@pytest.mark.asyncio
async def test_older_release_and_the_3_1_patch_format(wrapp_init, local_tmp_folder):
    # The decided exception to VFM-2 for PatchOpList 3.1. A 3.0 release reads a patch of the operations it knows,
    # and when it writes it again the copy operations have lost hashes and size and nothing else. It cannot read a
    # patch that holds an operation 3.1 added: nothing of such a patch is applied.
    copy = PatchOpCopy(
        src="file:///source/a.txt", dst="file:///installed/a.txt", item_type=ItemType.file, hashes={"sha256": "0" * 64}, size=3
    )
    delete = PatchOpDelete(url="file:///installed/b.txt")
    known = os.path.join(local_tmp_folder, "known_operations.json")
    await PatchOpList(operations=[copy, delete]).save(CommandParameters(), known)

    rewritten_path = os.path.join(local_tmp_folder, "rewritten_by_3_0.json")
    await (await PatchOpList_V3_0.load(known)).save(CommandParameters(), rewritten_path)
    rewritten = await PatchOpList.load(rewritten_path)
    assert rewritten.operations == [copy.model_copy(update={"hashes": None, "size": None}), delete]

    new = os.path.join(local_tmp_folder, "new_operations.json")
    await PatchOpList(operations=[copy, PatchOpCreateFile(dst="file:///installed/c.json", data=b"{}")]).save(CommandParameters(), new)
    with pytest.raises(FailedCommand, match="create_file"):
        await PatchOpList_V3_0.load(new)


@pytest.mark.asyncio
async def test_empty_folder_handling(wrapp_init, local_tmp_folder):
    # WRAPP 1.x supported empty folders in the catalog.
    # WRAPP 2.0.0-pre1 created .empty dummy files for each folder in the catalog, but had a bug when installing the
    #   WRAPP 1.x packages which lead to the .empty dummy files turning into no-longer folders (the source folder was copied
    #   into the ".empty" path).
    # WRAPP 2.0.0-a1 creates .wrapp_keep_empty_folder files in empty folders only for WRAPP 1.x packages.
    # This tests that this all works as expected.
    test_data_path = os.path.join(os.path.dirname(__file__), "test_data/empty_folder_compatibility")
    source_folder = os.path.join(test_data_path, "source")
    # We cannot add the expected empty folders in gitlab, so re-add them here
    os.makedirs(os.path.join(source_folder, "empty_1"), exist_ok=True)
    os.makedirs(os.path.join(source_folder, "empty_2", "empty_2_1"), exist_ok=True)
    os.makedirs(os.path.join(source_folder, "f", "f_empty"), exist_ok=True)

    src_repo_path = os.path.join(test_data_path, "repo")
    dst_repo_path = os.path.join(local_tmp_folder, "dstrepo")

    def verify_installed_content(folder: str, empty_folders_expected: bool, dummy_files_expected: bool):
        assert os.path.isdir(folder)
        if empty_folders_expected:
            expected_folders = {"empty_1", "empty_2", "f", "f_2", "empty_2/empty_2_1", "f/f_empty", "f_2/f_2_1"}
        else:
            expected_folders = {"f", "f_2", "f_2/f_2_1"}

        if dummy_files_expected:
            expected_files = {
                "X.txt",
                "empty_1/.wrapp_preserve_empty_folder",
                "f/f_X.txt",
                "empty_2/empty_2_1/.wrapp_preserve_empty_folder",
                "f/f_empty/.wrapp_preserve_empty_folder",
                "f_2/f_2_1/f_2_1_X.txt",
            }
        else:
            expected_files = {"X.txt", "f/f_X.txt", "f_2/f_2_1/f_2_1_X.txt"}

        # Get actual folders and files
        actual_folders = set()
        actual_files = set()
        for root, dirs, files in os.walk(folder):
            rel_path = os.path.relpath(root, folder)
            if rel_path == ".":
                rel_path = ""
            for d in dirs:
                actual_folders.add(os.path.join(rel_path, d).replace("\\", "/"))
            for f in files:
                # Ignore the .wrapp file
                if not f.endswith(".wrapp"):
                    actual_files.add(os.path.join(rel_path, f).replace("\\", "/"))

        # Verify folders match expected
        assert actual_folders == expected_folders, f"Folders don't match. Expected: {expected_folders}, Got: {actual_folders}"

        # Verify files match expected
        assert actual_files == expected_files, f"Files don't match. Expected: {expected_files}, Got: {actual_files}"

    verify_installed_content(source_folder, True, False)

    # Check creation/installation from source - no empty folders are taken into account
    installed_folder_from_source = os.path.join(local_tmp_folder, "install_from_source")
    await wrapp.commands.create("empty_folders", "2.0.0-a1_from_source", source_folder, False, repo=dst_repo_path)
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_source", installed_folder_from_source, repo=dst_repo_path)
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_source", installed_folder_from_source, repo=dst_repo_path)
    verify_installed_content(installed_folder_from_source, False, False)

    # Check installation/creation/installation from WRAPP 1.1.2 package - empty folders stored in the package are recreated with dummy files
    installed_folder_from_1_1_2 = os.path.join(local_tmp_folder, "install_from_1.1.2")
    await wrapp.commands.install("empty_folders", "1.1.2", installed_folder_from_1_1_2, repo=src_repo_path)
    verify_installed_content(installed_folder_from_1_1_2, True, True)
    await wrapp.commands.create("empty_folders", "2.0.0-a1_from_1.1.2", installed_folder_from_1_1_2, False, repo=dst_repo_path)
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_1.1.2", installed_folder_from_1_1_2, repo=dst_repo_path)
    verify_installed_content(installed_folder_from_1_1_2, True, True)
    # Repeated install should work without conflicts.
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_1.1.2", installed_folder_from_1_1_2, repo=dst_repo_path)
    verify_installed_content(installed_folder_from_1_1_2, True, True)

    # Check installation/creation/installation from WRAPP 2.0.0-pre1 package created from 1.1.2 package.
    # WRAPP 2.0.0-pre1 lost the useful .empty files, but instead created plenty of .empty folders, with the contents
    # of the original folder duplicated.
    # Those extraneous .empty folders are removed, and the original empty folders are lost.
    installed_folder_from_2_0_0_pre1 = os.path.join(local_tmp_folder, "install_from_2.0.0-pre1")
    await wrapp.commands.install("empty_folders", "2.0.0-pre1", installed_folder_from_2_0_0_pre1, repo=src_repo_path)
    verify_installed_content(installed_folder_from_2_0_0_pre1, False, False)
    await wrapp.commands.create("empty_folders", "2.0.0-a1_from_2.0.0-pre1", installed_folder_from_2_0_0_pre1, False, repo=dst_repo_path)
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_2.0.0-pre1", installed_folder_from_2_0_0_pre1, repo=dst_repo_path)
    verify_installed_content(installed_folder_from_2_0_0_pre1, False, False)
    # Repeated install should work without conflicts.
    await wrapp.commands.install("empty_folders", "2.0.0-a1_from_1.1.2", installed_folder_from_1_1_2, repo=dst_repo_path)
    verify_installed_content(installed_folder_from_1_1_2, True, True)
