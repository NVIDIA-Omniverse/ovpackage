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

import logging
from contextlib import contextmanager
from typing import (
    Dict,
    List,
    Optional,
    Union,
)

import rich
import typer

from wrapp.app import (
    app,
    measure_time,
    print_stats,
)
from wrapp.commands.case_insensitive_paths import (
    raise_if_case_insensitive_path_conflicts,
    warn_if_case_insensitive_path_conflicts,
)
from wrapp.commands.catalog import (
    CatalogBuilder,
    ContentHashAlgorithm,
    catalog_with_content_hashes,
)
from wrapp.commands.freeze import (
    freeze_catalog,
    freeze_file_tree_as_subtask,
)
from wrapp.commands.publish_redirect import (
    create_metadata_redirect,
    create_redirect_package_for_single,
)
from wrapp.datastructures.authentication import capture_auth
from wrapp.datastructures.catalog import (
    Catalog,
    CatalogItem,
)
from wrapp.datastructures.command_context import (
    CommandParameters,
    SchedulerContext,
    WrappSchedulerCLI,
    context_from_params,
    log_exception_and_raise_exit,
)
from wrapp.datastructures.dependency_graph import (
    collect_dependencies_in_tree,
    collect_recursive_dependencies,
)
from wrapp.datastructures.ignore import (
    IgnoreEvaluator,
    create_ignore_eval_from_params,
    item_is_ignored,
)
from wrapp.datastructures.loaded_package import LoadedPackage
from wrapp.datastructures.package import (
    Dependency,
    PackageInfo,
    _write_package_info,
    apply_source_policy,
    load_package_setup,
    validate_package_and_version,
    wrapp_file_in_repo,
    wrapp_file_name,
    wrapp_file_path,
    write_package_info,
)
from wrapp.datastructures.package_standard import (
    is_package_standard_sidecar_path,
    read_package_standard_definition,
    write_package_standard_sidecars,
)
from wrapp.datastructures.workspace_analysis import (
    check_dirty_state,
    collect_workspace_info,
)
from wrapp.options import (
    AllowDirtySubpackagesFlag,
    AuthOption,
    CanonicalSourceOption,
    CatalogOptionFlag,
    CheckSubpackages,
    CreatePackageStandardOption,
    DebugLevelFlag,
    FileTransferJobsNumber,
    IgnoreFileOption,
    InteractiveAuthFlag,
    JobsNumber,
    JsonLoggingFlag,
    LogFileOption,
    NewVersionOption,
    PackageFileOption,
    ProgressReportOption,
    RepoOption,
    StatsFlag,
    StripSourceFlag,
    TaggingJobsNumber,
    TagsFlag,
    TimeFlag,
    VerboseFlag,
)
from wrapp.repo.repository import Repository
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.cli_progress_printer import ProgressReportVerbosity
from wrapp.utils.coro import (
    async_typer,
    force_wrapp_thread,
)
from wrapp.utils.ensure_scheduler import ensure_scheduler
from wrapp.utils.nucleus_hash import calc_nucleus_hash_from_stream
from wrapp.utils.storage import (
    wrapp_capture_file_observation,
    wrapp_materialize,
    wrapp_require_writable,
    wrapp_resource_version_for_reference,
    wrapp_url_exists,
)
from wrapp.utils.storage_interface import (
    ResourceAddress,
    SerializedResourceIdentity,
)
from wrapp.utils.task_throttler import CPUThrottler
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    get_base_directory_from_url,
    join_paths,
    join_url_path,
    normalize_url,
    validate_non_empty_string,
)
from wrapp.utils.wrapp_init_for_cmd import wrapp_init_for_cmd

from ..utils.logging import log_args

logger = logging.getLogger("omni.wrapp")

_REFERENCE_CLI_GUIDANCE = "Explicit file version unable to be found, please use create without --reference to create a standard package."


class ReferenceVersionUnavailable(FailedCommand):
    def __init__(self, source: str, cause: Exception):
        self.detail = f"Explicit file version unable to be found for {source}: {cause}"
        super().__init__(f"{self.detail}. Omit reference=True or use reference=False to create a standard package.")


@contextmanager
def _reference_validation(source: str):
    try:
        yield
    except ReferenceVersionUnavailable:
        raise
    except Exception as cause:
        raise ReferenceVersionUnavailable(source, cause) from cause


async def _check_source_tree_case_conflicts(
    source: str,
    destination: str,
    ignore_rules: Optional[IgnoreEvaluator],
    skip_files: Optional[set[str]],
    context: CommandParameters,
    scheduler: SchedulerContext,
) -> None:
    # Validate source paths before insensitive storage can collapse them. The
    # builder's paths-only mode enumerates metadata without reading contents.
    with CatalogBuilder(scheduler.parent_task_node(), command_params=context, paths_only=True) as builder:
        items = await builder.catalog_file_tree(source, ignore_rules=ignore_rules)
    if skip_files:
        items = [item for item in items if item.source_path not in skip_files]
    raise_if_case_insensitive_path_conflicts(Catalog(root=source, items=items), destination)


@app.command(name="create")
@measure_time
@print_stats
@wrapp_init_for_cmd
@capture_auth
@async_typer
async def create_command(
    ctx: typer.Context,
    package_name: str = typer.Argument(None, help="Specify the name of the package to create"),
    version: str = typer.Argument(None, help="Specify the version of the package [any string]"),
    source: str = typer.Argument(None, help="A source URL or catalog to freeze"),
    package: str = PackageFileOption.better_help(
        "Alternatively specify the URL to a .wrapp file for the package for which to create a new version"
    ),
    new_version: str = NewVersionOption,
    catalog: bool = CatalogOptionFlag,
    reference: bool = typer.Option(
        False, "--reference", help="Publish metadata referencing existing file identities without copying payload"
    ),
    tags: bool = TagsFlag.default_help(),
    ignore_file: str = IgnoreFileOption,
    create_package_standard_license: Optional[str] = CreatePackageStandardOption,
    auth: Optional[List[str]] = AuthOption,
    interactive_auth: bool = InteractiveAuthFlag,
    check_subpackage: bool = CheckSubpackages,
    allow_dirty_subpackages: bool = AllowDirtySubpackagesFlag,
    jobs: int = JobsNumber,
    tagging_jobs: int = TaggingJobsNumber,
    file_transfer_jobs: int = FileTransferJobsNumber,
    stats: bool = StatsFlag,
    verbose: bool = VerboseFlag,
    progress_report: ProgressReportVerbosity = ProgressReportOption,
    log_file: str = LogFileOption,
    debug: bool = DebugLevelFlag,
    json_logging: bool = JsonLoggingFlag,
    repo: str = RepoOption,
    publish_redirect: Optional[str] = typer.Option(
        None,
        "--publish-redirect",
        "--pr-redirect",
        help="Also create a redirect package in the specified redirect repository URL",
    ),
    external_url: Optional[str] = typer.Option(
        None,
        "--external-url",
        "--eu",
        help="External base URL for redirect package storage_map (used with --publish-redirect)",
    ),
    strip_source: bool = StripSourceFlag,
    canonical_source: Optional[str] = CanonicalSourceOption,
    time: bool = TimeFlag,
) -> None:
    """
    The create command catalogs a subtree and creates a frozen version. The destination directory for the freeze operation always is a package cache directory,
    which by default is in /.packages on the same network location as the source data. Change the location of this by specifying the repo option.
    """

    context, scheduler_params = context_from_params()
    try:
        async with WrappSchedulerCLI(params=scheduler_params) as scheduler:
            if package is not None:
                if package_name is not None:
                    raise FailedCommand(
                        f"Both package name was specified as '{package_name}' and a package URL was given as {package}: Please use either or"
                    )
                if catalog:
                    raise FailedCommand(f"A package URL was given as {package}: Don't specify --catalog")
                if version is not None:
                    raise FailedCommand(
                        f"Both package version was specified as '{version}' and a package URL was given as {package}: Please use either or"
                    )
                package_setup = await load_package_setup(package)
                if package_setup is None:
                    raise FailedCommand(f"Failed to load package file {package}")
                if new_version is not None:
                    package_setup.version = new_version
                source = get_base_directory_from_url(package)
                package_name = package_setup.name
                version = package_setup.version
            else:
                if new_version is not None:
                    raise FailedCommand(f"A new_version was specified, but this can only be used in conjunction with the --package switch")
                if package_name is None or version is None or source is None:
                    raise FailedCommand(
                        "Please specify package name, version, and source, or the --package parameter pointing at an existing package file."
                    )

            await create(
                package_name,
                version,
                source,
                catalog,
                tags,
                ignore_file,
                repo,
                check_subpackage=check_subpackage,
                skip_dirty_check=allow_dirty_subpackages,
                reference=reference,
                publish_redirect=publish_redirect,
                external_url=external_url,
                create_package_standard_license=create_package_standard_license,
                strip_source=strip_source,
                canonical_source=canonical_source,
                context=context,
                scheduler=scheduler,
            )
    except ReferenceVersionUnavailable as e:
        logger.error(e.detail)
        typer.echo(_REFERENCE_CLI_GUIDANCE, err=True)
        raise typer.Exit(1)
    except FailedCommand as e:
        # Instead of the usage, we could also print the full help: But that would be strange in the shell mode
        # app(["create", "--help"])
        rich.print(ctx.get_usage() + "\n")
        logger.error(f"Failed creating package: {e}")
        raise typer.Exit(1)
    except StorageOperationError as e:
        logger.error(f"Error while creating package '{package_name}' version '{version}', operation incomplete: {e}")
        raise typer.Exit(2)
    except Exception as e:
        log_exception_and_raise_exit(e, context)


async def _remove_non_existing_top_level_dependencies(extended_setup: PackageInfo, source: str, scheduler_context: SchedulerContext):
    """Pre-pass: Make sure all top-level dependencies exist. Else remove them before continuing"""
    if extended_setup.dependencies:
        missing_deps: set[str] = set()
        async with scheduler_context.parent_task_node().create_task_group_node("Checking top level dependencies") as task_node:
            # Make sure extended_setup is not None before using it
            for dep in extended_setup.dependencies:
                task_node.create_task(_check_if_wrapp_file_exists(dep, source, missing_deps))
        cleaned_deps = [
            dep
            for dep in extended_setup.dependencies
            if wrapp_file_path(join_url_path(source, dep.relative_destination), dep.package) not in missing_deps
        ]
        extended_setup.dependencies = cleaned_deps


async def _check_if_wrapp_file_exists(dep: Dependency, source, missing_deps: set[str]):
    sub_wrapp_file_path = wrapp_file_path(join_url_path(source, dep.relative_destination), dep.package)
    if not await wrapp_url_exists(sub_wrapp_file_path):
        missing_deps.add(sub_wrapp_file_path)


@force_wrapp_thread
@ensure_scheduler
@wrapp_public_api
@log_args
async def create(
    package_name: str,
    version: str,
    source: str,
    catalog: bool,
    tags: bool = False,
    ignores: Optional[Union[str, IgnoreEvaluator]] = None,
    repo: Optional[str] = None,
    check_subpackage: bool = False,
    skip_dirty_check: bool = False,
    publish_redirect: Optional[str] = None,
    external_url: Optional[str] = None,
    *,
    reference: bool = False,
    ignore_file: Optional[str] = None,
    create_package_standard_license: Optional[str] = None,
    strip_source: bool = False,
    canonical_source: Optional[str] = None,
    context: CommandParameters = CommandParameters(),
    scheduler: Optional[SchedulerContext] = None,
) -> None:
    """
    Takes package name and version plus either a catalog or a root directory, creates a new package in the repository.

    The create command catalogs a subtree and creates a frozen version. The destination directory for the freeze operation
    always is a package cache directory, which by default is in /.packages on the same network location as the source data.
    Change the location of this by specifying the repo option. With reference=True, publish redirect metadata
    for captured source identities instead of freezing payload into that repository.

    WRAPP does not capture folders in a package, only files. On creation, wrapp will scan the source tree for other wrapp files,
    and record all files found as subpackages, and store a dependency instead of the subpackage content itself. Those
    subpackages must not be "new" packages without a catalog, because then it would not be clear which files are part of the
    subpackage and which files are part of the top level package, as the top level package also will collect all files
    not already claimed by any subpackage regardless of their location in the source tree.

    :param package_name: Name of the package to create
    :param version:  Version of the package to create, can be any string identifier
    :param source: Root directory of source content (or a catalog file when catalog=True)
    :param reference: Publish an identity-preserving redirect package without copying source payload.
    :param catalog: Flag to indicate source points to a catalog file instead of a root directory
    :param tags: Set this to additionally query the tagging service and make tags part of the catalog
    :param ignores: Specify the name of an ignore file containing rules for ignoring items, or an IgnoreEvaluator object
    :param repo: Specify the URL of the repository where to create the package. If not specified, will use the root of the server of the source directory
    :param check_subpackage: Set this to true to add a final pass checking that all subpackages also exist in the target repository
    :param skip_dirty_check: Set this to true to skip checking if the package is in dirty state. The check is default when there is a top level wrapp file. This allows creating a package even if subpackages are dirty (modified or removed files).
    :param publish_redirect: Specify a redirect repository URL to also create a redirect package in that repository
    :param external_url: External base URL for redirect package storage_map (used with publish_redirect).
                        If specified, storage_map URLs will use this base instead of the source repo URL.
    :param strip_source: Clear source provenance (and repository for copied packages). Reference publication preserves the metadata repository. Mutually exclusive with canonical_source.
    :param canonical_source: Record this nonempty canonical source provenance instead of the internal address. Reference publication preserves the metadata repository. Mutually exclusive with strip_source.
    :param ignore_file: Deprecated, use ignores instead. Specify the name of an ignore file containing rules for ignoring items
    :param context: Global configuration parameters
    :param scheduler: Optionally pre-constructed SchedulerContext. When calling many functions in a row make sure to pre-construct the scheduler.

    :raises FailedCommand: When prerequisites not matched
    :raises StorageOperationError: Raised when network or file operations fail
    """
    validate_non_empty_string("package_name", package_name)
    validate_non_empty_string("version", version)
    validate_non_empty_string("source", source)
    if canonical_source is not None:
        validate_non_empty_string("canonical_source", canonical_source)
    if strip_source and canonical_source is not None:
        raise FailedCommand("Use either --strip-source or --canonical-source, not both.")

    if scheduler is None:
        raise RuntimeError("No scheduler present and ensure_scheduler malfunctioned, program error!")

    validate_package_and_version(package_name, version)
    repo_object = Repository(repo_url=repo, fallback_base=source)
    target_base_url = repo_object.package_url(package_name, version)
    wrapp_require_writable(target_base_url)
    if publish_redirect:
        wrapp_require_writable(publish_redirect)

    package_file_name = f".{package_name}.wrapp"

    # First make room for the package to be created
    if await wrapp_url_exists(wrapp_file_in_repo(repo_object, package_name, version)):
        raise FailedCommand(f"Package already exists at: '{target_base_url}'")

    # Check that the source exists
    try:
        if not await wrapp_url_exists(source):
            raise FailedCommand(f"Cannot find source '{source}'")
    except Exception as cause:
        if reference:
            raise ReferenceVersionUnavailable(source, cause) from cause
        raise

    # Resolve ignores (handles deprecated ignore_file parameter)
    ignore_rules = await create_ignore_eval_from_params(ignores, source, ignore_file=ignore_file)

    # Task structure of catalog == True:
    #  freeze
    #  create catalog for new package
    # else
    #  analysing source folder
    #  freeze
    #  create catalog for new package
    expected_num_sub_jobs = 2 if catalog else 3
    if check_subpackage:
        expected_num_sub_jobs += 1
    scheduler = scheduler.create_sub_context_and_node(f"Create '{package_name}' '{version}'", expected_num_sub_jobs=expected_num_sub_jobs)

    # Now freeze the package
    extended_setup = None
    catalog_package_setup = None
    skip_files: Optional[set[str]] = None
    if catalog:
        catalog_content = await Catalog.load(source)
        effective_catalog = Catalog(
            root=catalog_content.root,
            items=[item for item in catalog_content.items if not item_is_ignored(catalog_content.root, item.relative_path, ignore_rules)],
            storage_map=catalog_content.storage_map,
        )
        if reference and len({item.relative_path for item in effective_catalog.items}) != len(effective_catalog.items):
            raise FailedCommand("Reference catalog contains duplicate relative paths")
        raise_if_case_insensitive_path_conflicts(effective_catalog, target_base_url)
        if not reference:
            await freeze_catalog(
                source_catalog=source,
                catalog_root=catalog_content.root,
                catalog_items=catalog_content.items,
                dest_dir=target_base_url,
                overwrite=False,
                copy_tags=tags,
                ignores=ignore_rules,
                context=context,
                scheduler=scheduler.create_sub_context_and_node(f"Copying {len(catalog_content.items)} files in catalog"),
            )
    else:
        # Check if the package is a named package, i.e. there is a .package.wrapp file that might contain dependencies
        named_package_file = wrapp_file_path(source, package_name)
        named_package_setup: LoadedPackage

        named_package_file_exists = await wrapp_url_exists(named_package_file)
        # Task structure if named_package_file_exists and skip_dirty_check:
        #  collect_workspace_info
        #  check_dirty_state
        # else
        #  collect_dependencies_in_tree
        expected_num_sub_jobs = 2 if named_package_file_exists and not skip_dirty_check else 1
        scheduler_analyse_source = scheduler.create_sub_context_and_node(
            "Analysing source folder", expected_num_sub_jobs=expected_num_sub_jobs
        )

        if named_package_file_exists:
            # Check that the package is not dirty
            if not skip_dirty_check:
                # Get workspace info (which we'll need later anyway)
                package, workspace_catalog, package_info, sub_package_list, extra_files = await collect_workspace_info(
                    named_package_file, ignore_rules, context=context, scheduler=scheduler_analyse_source
                )

                # Check for dirty state
                dirty_packages, dirty_map = await check_dirty_state(
                    package,
                    workspace_catalog,
                    sub_package_list,
                    extra_files,
                    get_base_directory_from_url(named_package_file),
                    ignore_rules,
                    scheduler=scheduler_analyse_source,
                )

                if len(dirty_packages) > 0:
                    all_errors = ""
                    for pkg in dirty_packages:
                        if pkg != named_package_file:
                            all_errors += "\n".join(str(error) for error in dirty_map[pkg])
                    if all_errors != "":
                        raise FailedCommand(f"Detected dirty content: {all_errors}")

                # Reuse the already loaded package and collected information
                named_package_setup = package
                extended_setup = package_info
            else:
                # This is a named package, load the dependency information
                named_package_loaded = await load_package_setup(named_package_file)
                if named_package_loaded is None:
                    raise FailedCommand(f"Could not load {named_package_file}")
                else:
                    named_package_setup = LoadedPackage(named_package_file, named_package_loaded)
        else:
            # Create an intermediate package, because we're working in an unnamed package
            named_package_setup = LoadedPackage(
                named_package_file,
                PackageInfo(name=package_name, version=version, catalog=None, dependencies=None, repository=repo_object.base_url()),
            )

        # If we didn't already collect dependencies in the dirty check, do it now
        if skip_dirty_check or not named_package_file_exists:
            # We have to traverse the source tree to find any non-declared dependencies aka .wrapp files
            extended_setup, _, _ = await collect_dependencies_in_tree(
                context,
                named_package_setup,
                source,
                task_node=scheduler_analyse_source.parent_task_node().create_tree_node("Analysing source folder for subpackages"),
            )

        # Pre-pass: Make sure all top-level dependencies exist. Else remove them before continuing
        # Make sure extended_setup is not None before using it
        if extended_setup is None:
            raise RuntimeError("Program error, extended_setup is None")
        await _remove_non_existing_top_level_dependencies(
            extended_setup, source, scheduler_analyse_source.create_sub_context_and_node("Remove no longer available top-level subpackages")
        )

        # Now load all files that should not be part of our created package because they are part of a dependency discovered
        skip_files = None
        async with scheduler_analyse_source.parent_task_node().create_task_group_node("Collect all dependencies") as task_node:
            list_of_sets = await collect_recursive_dependencies(
                task_node,
                LoadedPackage(named_package_file, extended_setup),
                from_repo=False,
                dependency_upgrade_allowed=True,
                check_deps_exist_in_repo=repo_object if check_subpackage and not reference else None,
            )
        if len(list_of_sets) > 0:
            skip_files = set.union({named_package_file}, *list_of_sets)

        await _check_source_tree_case_conflicts(source, target_base_url, ignore_rules, skip_files, context, scheduler)

        # Copy the non skipped files - those are part of the top level package
        if not reference:
            await freeze_file_tree_as_subtask(
                scheduler.parent_task_node().create_tree_node("Copying files to repository"),
                source,
                target_base_url,
                ignore_rules,
                overwrite=False,
                copy_tags=tags,
                skip_files=skip_files,
                context=context,
            )

    # Pick up a package-standard definition seed left in the source directory (e.g. by `wrapp new --cps`)
    # so its license flows into the generated sidecars without re-specifying --cps. An explicit --cps wins.
    effective_package_standard_license = create_package_standard_license
    if effective_package_standard_license is None and not catalog:
        source_seed = await read_package_standard_definition(join_url_path(source, package_file_name))
        if source_seed is not None and source_seed.license and source_seed.license.strip():
            effective_package_standard_license = source_seed.license.strip()

    # Catalog after freeze
    logger.info("Cataloging source identities..." if reference else "Finished copying, now cataloging result...")

    scheduler_create_package = scheduler.create_sub_context_and_node("Creating catalog for new package")
    # When creating package-standard sidecars, compute their content hashes in the same catalog pass so the
    # payload is read once (the catalog already hashes every file for the WRAPP nucleus hash).
    package_standard_content_hashes: Dict[str, Dict[str, str]] = {}
    if reference:
        content_hashes = [ContentHashAlgorithm.PACKAGE_STANDARD] if effective_package_standard_license is not None else None
        with _reference_validation(source):
            destination_catalog, catalog_package_setup, package_standard_content_hashes = await _prepare_reference_catalog(
                source,
                package_file_name,
                source_catalog=effective_catalog if catalog else None,
                skip_files=skip_files,
                ignore_rules=ignore_rules,
                tags=tags,
                content_hashes=content_hashes,
                context=context,
                scheduler=scheduler_create_package,
            )
        raise_if_case_insensitive_path_conflicts(destination_catalog, target_base_url)
    elif await wrapp_url_exists(target_base_url):
        content_hashes = [ContentHashAlgorithm.PACKAGE_STANDARD] if effective_package_standard_license is not None else None
        destination_catalog, package_standard_content_hashes = await catalog_with_content_hashes(
            root_dir=target_base_url,
            tags=tags,
            ignores=ignore_rules,
            content_hashes=content_hashes,
            context=context,
            scheduler=scheduler_create_package,
        )
    else:
        # Create an empty catalog
        destination_catalog = Catalog(root=target_base_url, items=[])

    # Remove the top level package file from the catalog, because it will be wrongly referenced in there as we generate a new version now
    for item in destination_catalog.items:
        if item.relative_path == package_file_name:
            destination_catalog.items.remove(item)
            break

    # In catalog mode, we need to update or create the wrapp file
    package_target_file = join_paths(target_base_url, package_file_name)
    if reference:
        package_source = (catalog_package_setup if catalog else extended_setup) or PackageInfo()
        package_source = package_source.model_copy(
            update={"name": package_name, "version": version, "source": normalize_url(source), "catalog": destination_catalog}
        )
        # The same metadata relocation as publish-redirect, but dependencies stay
        # in their original repositories: no dependency metadata was republished.
        package_source = create_metadata_redirect(package_source, repo_object.base_url())
        apply_source_policy(package_source, strip_source=strip_source, canonical_source=canonical_source, include_repository=False)
        if effective_package_standard_license is not None and not context.dry_run:
            await write_package_standard_sidecars(
                package_target_file, package_source, context, effective_package_standard_license, package_standard_content_hashes
            )
        # New reference packages become visible only after their sidecars succeed.
        await write_package_info(package_target_file, package_source, context)
    elif catalog:
        existing_package = await load_package_setup(package_target_file)
        if existing_package is not None:
            # Exists, update the package
            existing_package.catalog = destination_catalog
            existing_package.version = version
            existing_package.name = (
                package_name  # This could actually rename a package, as the source might have been called differently. Feature or bug?
            )
            existing_package.repository = repo_object.base_url()
            apply_source_policy(existing_package, strip_source=strip_source, canonical_source=canonical_source)
            await write_package_info(
                package_target_file,
                existing_package,
                context,
                create_package_standard_license=effective_package_standard_license,
                package_standard_content_hashes=package_standard_content_hashes,
            )
        else:
            # This is a raw package without its own wrapp file, now it needs to get one
            package_source = PackageInfo(
                name=package_name, version=version, catalog=destination_catalog, dependencies=None, repository=repo_object.base_url()
            )
            apply_source_policy(package_source, strip_source=strip_source, canonical_source=canonical_source)
            await write_package_info(
                package_target_file,
                package_source,
                context,
                create_package_standard_license=effective_package_standard_license,
                package_standard_content_hashes=package_standard_content_hashes,
            )
    elif extended_setup is not None:
        # In dependency mode, we just write the extended package setup
        extended_setup.version = version
        extended_setup.name = (
            package_name  # This could actually rename a package, as the source might have been called differently. Feature or bug?
        )
        extended_setup.repository = repo_object.base_url()
        extended_setup.catalog = destination_catalog
        extended_setup.source = normalize_url(source)
        apply_source_policy(extended_setup, strip_source=strip_source, canonical_source=canonical_source)
        await write_package_info(
            package_target_file,
            extended_setup,
            context,
            create_package_standard_license=effective_package_standard_license,
            package_standard_content_hashes=package_standard_content_hashes,
        )
    else:
        raise RuntimeError("Program error, neither catalog nor extended_setup defined")

    warn_if_case_insensitive_path_conflicts(destination_catalog, target_base_url)

    if check_subpackage:
        created_package: Optional[PackageInfo] = await load_package_setup(package_target_file)
        if created_package:
            # Final verification - we must make sure that all packages referenced by the package_target_file exist
            # Run another verification step
            async with scheduler.parent_task_node().create_task_group_node("Verify subpackages exist") as task_node:
                await collect_recursive_dependencies(
                    task_node,
                    LoadedPackage(package_target_file, created_package),
                    from_repo=True,
                    dependency_upgrade_allowed=False,
                    check_deps_exist_in_repo=repo_object if check_subpackage and not reference else None,
                )
        else:
            raise FailedCommand(f"Cannot load package file written to target repository for final subpackage check: {package_target_file}")

    # Create redirect package if requested
    if publish_redirect:
        logger.info(f"Creating redirect package in {publish_redirect}...")
        created_package = await load_package_setup(package_target_file)
        if created_package:
            redirect_repo = Repository(repo_url=publish_redirect)
            redirect_package = create_redirect_package_for_single(
                source_package=created_package,
                source_repo_url=repo_object.base_url(),
                redirect_repo_url=publish_redirect,
                external_url=external_url,
            )
            redirect_wrapp_url = join_paths(redirect_repo.package_url(package_name, version), wrapp_file_name(package_name))
            # Carry any package-standard sidecars from the just-created package into the redirect repo.
            await _write_package_info(
                redirect_wrapp_url,
                redirect_package,
                context,
                package_standard_seed_url=package_target_file,
            )
        else:
            raise FailedCommand(f"Cannot load package file written to target repository for redirect creation: {package_target_file}")


async def _prepare_reference_catalog(
    source: str,
    package_file_name: str,
    *,
    source_catalog: Optional[Catalog],
    skip_files: Optional[set[str]],
    ignore_rules: Optional[IgnoreEvaluator],
    tags: bool,
    content_hashes: Optional[List[ContentHashAlgorithm]],
    context: CommandParameters,
    scheduler: SchedulerContext,
) -> tuple[Catalog, Optional[PackageInfo], Dict[str, Dict[str, str]]]:
    """Prepare captured content, saved package setup, and optional sidecar hashes."""
    catalog_package_setup = None
    package_standard_content_hashes: Dict[str, Dict[str, str]] = {}
    if source_catalog is not None:
        # A saved catalog is authoritative. Read package setup through its
        # captured token too, before deciding ownership of dependency files.
        for item in source_catalog.items:
            if item.relative_path == package_file_name:
                with _reference_validation(source_catalog.get_source_url_for_item(item)):
                    if not item.resource_identity_v2 and not item.hash:
                        raise FailedCommand(
                            f"Reference catalog package setup requires a resource identity or content hash: {item.source_path}"
                        )
                    if item.resource_identity_v2:
                        await wrapp_resource_version_for_reference(
                            SerializedResourceIdentity(item.resource_identity_v2), expected_hash=item.hash
                        )
                    async with wrapp_materialize(
                        ResourceAddress(source_catalog.get_source_url_for_item(item)),
                        resource_identity=SerializedResourceIdentity(item.resource_identity_v2) if item.resource_identity_v2 else None,
                        expected_hash=item.hash,
                    ) as local:
                        await _validate_reference_bytes(item, local.local_path())
                        catalog_package_setup = await load_package_setup(local.local_path())
                break
        dependency_paths = set()
        if catalog_package_setup is not None and catalog_package_setup.dependencies:
            setup = catalog_package_setup.model_copy(update={"catalog": Catalog(root=source_catalog.root, items=[])})
            package_setup_url = join_paths(source_catalog.root, package_file_name)
            dependencies = await LoadedPackage(package_setup_url, setup).calculate_catalog_including_deps(
                use_repo_path=True, add_subpackage_wrapp_files=True, task_node=scheduler.parent_task_node()
            )
            dependency_paths = {item.relative_path for item in dependencies.items}
        selected = [
            item
            for item in source_catalog.items
            if item.relative_path != package_file_name
            and item.relative_path not in dependency_paths
            and not is_package_standard_sidecar_path(item.relative_path)
        ]
        destination_catalog = Catalog(root=source_catalog.root, items=[], storage_map=source_catalog.storage_map)
        for item in selected:
            read_address = source_catalog.get_source_url_for_item(item)
            if not item.resource_identity_v2:
                with _reference_validation(read_address):
                    observation = await wrapp_capture_file_observation(
                        read_address, item.relative_path, expected_hash=item.hash, expected_size=item.size
                    )
                item = item.model_copy(
                    update={
                        "resource_identity_v2": observation.resource_identity,
                        "hash": observation.hash,
                        "size": observation.size,
                        "modified_time": observation.modified_time,
                    }
                )
            destination_catalog.items.append(item)
    else:
        # Reuse ordinary cataloging, excluding metadata and dependency-owned
        # files before any content reads. No second identity implementation.
        with CatalogBuilder(scheduler.parent_task_node(), command_params=context, paths_only=True) as builder:
            selected = await builder.catalog_file_tree(source, ignore_rules=ignore_rules)
        excluded = (skip_files or set()) | {join_paths(source, package_file_name)}
        destination_catalog, package_standard_content_hashes = await catalog_with_content_hashes(
            root_dir=source,
            file_list=[
                (source, item.source_path)
                for item in selected
                if item.source_path not in excluded and not is_package_standard_sidecar_path(item.relative_path)
            ],
            tags=tags,
            content_hashes=content_hashes,
            context=context,
            scheduler=scheduler,
        )
    # Cataloging may have used a server-provided or cached hash. Independently
    # prove every persisted selector is an explicit, currently readable version.
    verified_items = []
    for item in destination_catalog.items:
        read_address = destination_catalog.get_source_url_for_item(item)
        with _reference_validation(read_address):
            identity = _require_reference_identity(item)
            await wrapp_resource_version_for_reference(identity, expected_hash=item.hash)
            async with wrapp_materialize(ResourceAddress(read_address), resource_identity=identity, expected_hash=item.hash) as local:
                verified_hash, size, sidecar_hashes = await _validate_reference_bytes(
                    item,
                    local.local_path(),
                    include_package_standard_hashes=ContentHashAlgorithm.PACKAGE_STANDARD in (content_hashes or []),
                )
            if sidecar_hashes:
                package_standard_content_hashes[item.relative_path] = sidecar_hashes
            verified_items.append(item.model_copy(update={"hash": verified_hash, "size": size}))
    destination_catalog.items = verified_items
    return destination_catalog, catalog_package_setup, package_standard_content_hashes


def _require_reference_identity(item: CatalogItem) -> SerializedResourceIdentity:
    if not item.resource_identity_v2 or item.size is None or item.modified_time is None:
        raise FailedCommand(
            f"Reference publication requires a resource identity with captured size and modification time: {item.source_path}"
        )

    return SerializedResourceIdentity(item.resource_identity_v2)


async def _validate_reference_bytes(
    item: CatalogItem, path: str, *, include_package_standard_hashes: bool = False
) -> tuple[str, int, Dict[str, str]]:
    def calculate():
        # Imported here, not at the top: ``wrapp.std`` imports the std commands, which import ``wrapp.commands``.
        from wrapp.std.stream_hash import calc_package_standard_hashes_from_stream

        with open(path, "rb") as stream:
            content_hash, size = calc_nucleus_hash_from_stream(stream)
            sidecar_hashes = {}
            if include_package_standard_hashes:
                stream.seek(0)
                sidecar_hashes, _ = calc_package_standard_hashes_from_stream(stream)
            return content_hash, size, sidecar_hashes

    results: list[tuple[str, int, Dict[str, str]]] = []
    await CPUThrottler.me().process_local_task_multi_threaded(results.append, calculate)
    content_hash, size, sidecar_hashes = results[0]
    if (item.hash is not None and item.hash != content_hash) or (item.size is not None and item.size != size):
        raise FailedCommand(f"Captured content does not match catalog metadata: {item.source_path}")
    return content_hash, size, sidecar_hashes
