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

"""Publishing standard packages to Hugging Face dataset repositories (``wrapp std`` only).

A Hugging Face storage location ``hf://datasets/<owner>/<dataset>[@<branch>][/<subfolder>]`` holds each package at
``<location>/<package_id>/<package_hash>/``, a folder that is never overwritten, next to the index
``<location>/com.nvidia.simready.packaging.repository.jsonl``. Publishing one package is two commits on the branch,
so that a concurrent change makes it fail:

1. the package commit (parent: the branch head that was read) adds the package's folder;
2. the index commit (parent: the package commit) appends the package's line to the index.

The generic storage backend for ``hf://`` stays read-only; this writer is used only by ``std_apply_patch``, for the
patches of ``std_create`` and ``std_mirror``, and by their planning to read the branch head and the index. Planning
the package commit (:func:`plan_package_commit`) is a pure function. A package can also be published without an index
line, as its package commit alone, for a caller that keeps its own record of packages.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Tuple,
    TypeVar,
    Union,
)
from urllib.parse import unquote

from wrapp.std.closure import read_optional_file
from wrapp.std.model import (
    REPOSITORY_INDEX_FILE,
    PackagePin,
    RepositoryIndexLine,
)
from wrapp.std.repository import (
    appended_index_bytes,
    package_relative_location,
    parse_repository_index,
)
from wrapp.utils.storage_impls.huggingface_storage import (
    HF_DATASET_REPO_TYPE,
    HF_ENDPOINT_ENV_VARS,
    HF_TOKEN_ENV_VARS,
    ParsedHuggingFaceUrl,
    _first_env_value,
    parse_huggingface_url,
)
from wrapp.utils.storage_interface import Result
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
)

logger = logging.getLogger("omni.wrapp")

DEFAULT_BRANCH = "main"

#: A staged file: its bytes, or the path of a local file holding them.
StagedSource = Union[bytes, str]

T = TypeVar("T")


# ---------------------------------------------------------------------------------------------------------------------
# Repository location and pure planning
# ---------------------------------------------------------------------------------------------------------------------


def _is_commit_id(value: str) -> bool:
    return len(value) == 40 and all(c in "0123456789abcdef" for c in value)


@dataclass(frozen=True)
class HfRepository:
    """A standard repository in a Hugging Face dataset: ``repo_id``, the repository root ``subfolder`` inside the
    dataset (``""`` for the dataset root) and the ``branch`` that publishing commits to."""

    repo_id: str
    subfolder: str
    branch: str

    @classmethod
    def from_url(cls, repo_url: str) -> "HfRepository":
        """Parse ``hf://datasets/<owner>/<dataset>[@<branch>][/<subfolder>]``; the branch defaults to ``main``.

        FailedCommand when the URL is not a Hugging Face dataset URL or pins a commit (commits can't be published to).
        """
        try:
            parsed = parse_huggingface_url(repo_url)
        except ValueError as e:
            raise FailedCommand(f"'{repo_url}' is not a Hugging Face dataset repository URL: {e}") from e
        branch = parsed.revision or DEFAULT_BRANCH
        if _is_commit_id(branch):
            raise FailedCommand(f"Can't publish to '{repo_url}': it is pinned to commit {branch}; publish to a branch instead")
        return cls(repo_id=parsed.repo_id, subfolder=parsed.path_in_repo.strip("/"), branch=branch)

    def path_in_repo(self, relative: str) -> str:
        """Path inside the dataset of ``relative`` (relative to the repository root)."""
        return "/".join(p for p in (self.subfolder, relative.strip("/")) if p)

    @property
    def index_path_in_repo(self) -> str:
        """Path inside the dataset of the repository index."""
        return self.path_in_repo(REPOSITORY_INDEX_FILE)

    def package_folder_in_repo(self, pin: PackagePin) -> str:
        """Path inside the dataset of the package folder ``<location>/<package_id>/<package_hash>``."""
        return self.path_in_repo(package_relative_location(pin))

    @property
    def server_url(self) -> str:
        """``hf://datasets/<owner>/<dataset>`` (credentials lookup key of the read backend)."""
        return ParsedHuggingFaceUrl(repo_id=self.repo_id, path_in_repo="").server_url

    def url_at(self, revision: str, relative: str = "") -> str:
        """``hf://datasets/<owner>/<dataset>@<revision>/<subfolder>/<relative>``."""
        path = "/".join(p for p in (self.subfolder, relative.strip("/")) if p)
        return ParsedHuggingFaceUrl(repo_id=self.repo_id, path_in_repo=path, revision=revision).to_url()

    def url_on_branch(self, relative: str = "") -> str:
        """``hf://datasets/<owner>/<dataset>@<branch>/<subfolder>/<relative>``."""
        return self.url_at(self.branch, relative)


@dataclass(frozen=True)
class PackageCommitPlan:
    """The operations of a package commit: files to add (path in the dataset -> source) and to delete."""

    additions: Dict[str, StagedSource]
    deletions: List[str]


def _check_staged_path(relative: str) -> str:
    if not relative or relative.startswith("/") or "\\" in relative or "\0" in relative:
        raise ValueError(f"staged path {relative!r} must be a relative POSIX path")
    if any(part in ("", ".", "..") for part in relative.split("/")):
        raise ValueError(f"staged path {relative!r} must not have empty, '.' or '..' components")
    return relative


def staged_path_from_url(relative: str) -> str:
    """Decode an escaped package-relative URL into a logical commit path exactly once."""
    _check_staged_path(relative)
    components = [unquote(component, errors="strict") for component in relative.split("/")]
    if any("/" in component for component in components):
        raise ValueError(f"staged URL path {relative!r} contains an encoded path separator")
    return _check_staged_path("/".join(components))


def plan_package_commit(package_folder: str, staged: Mapping[str, StagedSource], remote_files: Iterable[str]) -> PackageCommitPlan:
    """Plan the commit that makes ``package_folder`` (path in the dataset) hold exactly the ``staged`` files.

    :param package_folder: The package folder inside the dataset, e.g. ``runs/x/leaf``.
    :param staged: The package's files, relative to the package folder, with their bytes or a local file path.
    :param remote_files: Paths inside the dataset of the files currently in the branch (paths outside the package
        folder are ignored).
    :return: One addition per staged file and one deletion per remote file of the folder that is not staged.
    :raises ValueError: For an empty package, an empty folder or unusable staged paths.
    """
    folder = package_folder.strip("/")
    if not folder:
        raise ValueError("package folder must not be the dataset root")
    if not staged:
        raise ValueError("a package commit needs at least one file")
    additions = {f"{folder}/{_check_staged_path(relative)}": source for relative, source in sorted(staged.items())}
    prefix = folder + "/"
    deletions = sorted({path for path in remote_files if path.startswith(prefix) and path not in additions})
    return PackageCommitPlan(additions=additions, deletions=deletions)


# ---------------------------------------------------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishedCommits:
    """Result of publishing one package: its package and index commits, the index line written and the index content
    after the index commit. Without an index line there is no index commit: ``index_commit`` is the package commit,
    the branch head afterwards, and ``index_bytes`` the index as it was."""

    package_commit: str
    index_commit: str
    line: Optional[RepositoryIndexLine]
    index_bytes: bytes


def _credentials(repo: HfRepository) -> Tuple[Optional[str], Optional[str]]:
    """Token and endpoint as the read backend resolves them (``--auth``, ``WRAPP_HUGGINGFACE_TOKEN``/``HF_TOKEN``);
    a None token lets ``huggingface_hub`` use its default token (e.g. ``~/.cache/huggingface/token``)."""
    from wrapp.utils.router import Router
    from wrapp.utils.storage_impls.huggingface_storage import HuggingFaceStorage

    try:
        storage = Router.me().storage_for_read(repo.server_url)
    except StorageOperationError:
        storage = None
    if isinstance(storage, HuggingFaceStorage):
        return storage._credentials_for(repo.server_url)
    endpoint = _first_env_value(HF_ENDPOINT_ENV_VARS)
    return _first_env_value(HF_TOKEN_ENV_VARS), endpoint.rstrip("/") if endpoint else None


class ConcurrentChangeError(FailedCommand):
    """The branch moved between reading it and committing on top of it (HTTP 409/412)."""


_INDEX_COMMIT_ATTEMPTS = 3


def _status_code(e: Exception) -> Optional[int]:
    response = getattr(e, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


class HfRepositoryWriter:
    """Publishes packages into a Hugging Face repository (see the module docstring)."""

    def __init__(self, repo_url: str) -> None:
        self.repo_url = repo_url
        self.repo = HfRepository.from_url(repo_url)
        try:
            from huggingface_hub import HfApi
        except ImportError as e:
            raise FailedCommand(
                "Publishing to Hugging Face needs the huggingface_hub package (pip install ovpackage[huggingface])"
            ) from e
        self._token, endpoint = _credentials(self.repo)
        self._api = HfApi(endpoint=endpoint) if endpoint else HfApi()

    async def _call(self, what: str, func: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(func)
        except Exception as e:  # map huggingface_hub/httpx errors to wrapp errors
            if isinstance(e, (FailedCommand, StorageOperationError)):
                raise
            code = _status_code(e)
            where = f"Hugging Face dataset '{self.repo.repo_id}' (branch '{self.repo.branch}')"
            if code in (401, 403):
                raise StorageOperationError(
                    f"{what} failed: no write access to {where} (HTTP {code}). Check that your Hugging Face token has "
                    f"write permission for this dataset: {e}",
                    Result.ERROR_ACCESS_DENIED,
                ) from e
            if code in (409, 412):
                raise ConcurrentChangeError(f"{what} failed: {where} changed concurrently (HTTP {code}); run the command again: {e}") from e
            if code == 404:
                raise StorageOperationError(f"{what} failed: {where} not found (HTTP 404): {e}", Result.ERROR_NOT_FOUND) from e
            raise StorageOperationError(f"{what} failed for {where}: {e}", Result.ERROR) from e

    async def head(self) -> str:
        """The commit the branch currently points at."""

        def _info() -> Any:
            return self._api.dataset_info(self.repo.repo_id, revision=self.repo.branch, token=self._token)

        info = await self._call("Reading the branch head", _info)
        sha = getattr(info, "sha", None)
        if not sha:
            raise StorageOperationError(
                f"Hugging Face dataset '{self.repo.repo_id}' returned no commit for '{self.repo.branch}'", Result.ERROR
            )
        return str(sha)

    async def read_index(self, revision: str) -> Tuple[Optional[bytes], List[RepositoryIndexLine]]:
        """The repository index at ``revision``: its bytes (None when missing) and its lines."""
        url = self.repo.url_at(revision, REPOSITORY_INDEX_FILE)
        data = await read_optional_file(url)
        return data, ([] if data is None else parse_repository_index(data, url))

    async def list_files(self, folder_in_repo: str, revision: str) -> List[str]:
        """Paths inside the dataset of all files below ``folder_in_repo`` at ``revision``; empty when it is missing."""
        from huggingface_hub import RepoFile

        def _list() -> List[str]:
            from huggingface_hub.errors import EntryNotFoundError

            try:
                entries = self._api.list_repo_tree(
                    self.repo.repo_id,
                    path_in_repo=folder_in_repo,
                    recursive=True,
                    revision=revision,
                    repo_type=HF_DATASET_REPO_TYPE,
                    token=self._token,
                )
                return [entry.path for entry in entries if isinstance(entry, RepoFile)]
            except EntryNotFoundError:
                return []

        return await self._call(f"Listing '{folder_in_repo}'", _list)

    async def _commit(self, operations: List[Any], message: str, parent: str) -> str:
        def _create() -> Any:
            return self._api.create_commit(
                self.repo.repo_id,
                operations=operations,
                commit_message=message,
                repo_type=HF_DATASET_REPO_TYPE,
                revision=self.repo.branch,
                parent_commit=parent,
                token=self._token,
            )

        info = await self._call(f"Commit '{message}'", _create)
        oid = getattr(info, "oid", None)
        if not oid:
            raise StorageOperationError(f"Commit '{message}' returned no commit id", Result.ERROR)
        return str(oid)

    async def publish_package(
        self,
        *,
        pin: PackagePin,
        staged: Mapping[str, StagedSource],
        line: Optional[RepositoryIndexLine],
        parent: str,
        index_bytes: Optional[bytes],
        dry_run: bool = False,
    ) -> PublishedCommits:
        """Publish one package: the package commit adding ``<package_id>/<package_hash>/`` (``parent_commit=parent``),
        then the index commit appending ``line`` (``parent_commit`` = the package commit).

        :param pin: The package's pin; it names the package folder.
        :param staged: The package's files relative to its folder (bytes or local file paths).
        :param line: The index line to append; its ``url`` must point at the definition in the package folder. None
            publishes the package without an index commit, for a caller that keeps its own record of packages.
        :param parent: The commit the branch is expected to point at (the one the caller read the index at).
        :param index_bytes: The index content at ``parent`` (None when there is no index yet).
        :param dry_run: Plan and log the commits without making them; the result then reports ``parent`` as both
            commits.

        If another writer commits between the package commit and the index commit, the index commit is retried on top
        of the new head. Package folders are never overwritten, so the line stays correct.
        """
        from huggingface_hub import (
            CommitOperationAdd,
            CommitOperationDelete,
        )

        folder = self.repo.package_folder_in_repo(pin)
        remote = await self.list_files(folder, parent)
        try:
            plan = plan_package_commit(folder, staged, remote)
        except ValueError as e:
            raise FailedCommand(f"Can't publish '{pin.package_id}' to '{self.repo_url}': {e}") from e
        label = f"{pin.package_id} ({pin.package_hash[:12]})"
        where = self.repo.subfolder or self.repo.repo_id
        if dry_run:
            # Before building the operations: a dry run doesn't stage files, and CommitOperationAdd needs them.
            logger.info(
                f"Dry run: would commit package {label} to '{self.repo_url}' ({len(plan.additions)} additions, "
                f"{len(plan.deletions)} deletions)" + (" and then index it" if line is not None else "")
            )
            return PublishedCommits(package_commit=parent, index_commit=parent, line=line, index_bytes=index_bytes or b"")
        operations: List[Any] = [CommitOperationAdd(path_in_repo=path, path_or_fileobj=source) for path, source in plan.additions.items()]
        operations += [CommitOperationDelete(path_in_repo=path) for path in plan.deletions]
        package_commit = await self._commit(operations, f"wrapp std: publish {label} to {where}", parent)
        logger.info(f"Committed package {label} to '{self.repo_url}' as {package_commit}")
        if line is None:
            return PublishedCommits(package_commit=package_commit, index_commit=package_commit, line=None, index_bytes=index_bytes or b"")

        index_parent, current_index = package_commit, index_bytes
        for attempt in range(1, _INDEX_COMMIT_ATTEMPTS + 1):
            new_index = appended_index_bytes(current_index, line)
            try:
                index_commit = await self._commit(
                    [CommitOperationAdd(path_in_repo=self.repo.index_path_in_repo, path_or_fileobj=new_index)],
                    f"wrapp std: index {label} in {where}",
                    index_parent,
                )
                break
            except ConcurrentChangeError:
                if attempt == _INDEX_COMMIT_ATTEMPTS:
                    raise
                # Someone committed on top of the package commit: append the line to the index at the new head.
                index_parent = await self.head()
                current_index, current_lines = await self.read_index(index_parent)
                logger.warning(f"'{self.repo_url}' moved to {index_parent} before {label} was indexed; retrying the index commit")
                already = [e for e in current_lines if e.package_hash_hex == pin.package_hash]
                if already:
                    # Another writer published the same package meanwhile; its line resolves to the same bytes.
                    logger.info(f"{label} was indexed concurrently in '{self.repo_url}'; keeping that index line")
                    return PublishedCommits(
                        package_commit=package_commit, index_commit=index_parent, line=already[0], index_bytes=current_index or b""
                    )
        logger.info(f"Indexed {label} in '{self.repo_url}' as {index_commit}")
        return PublishedCommits(package_commit=package_commit, index_commit=index_commit, line=line, index_bytes=new_index)
