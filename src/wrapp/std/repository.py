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

"""Indexes and storage locations: read and append index lines, resolve their URLs, look pins up.

An index is a file ``com.nvidia.simready.packaging.repository.jsonl`` (one JSON object per line) that maps pins to
immutable definition URLs. A source is given either as the URL of an index file or as a folder URL, which means the
index file in that folder; a missing index means an empty source. Relative ``url`` values resolve against the
index's folder; absolute URLs are used as they are, and Hugging Face ``https://huggingface.co/datasets/.../resolve/
<commit>/...`` URLs are read through the ``hf://`` backend.

A source to read packages from (not a target to write to) may also be a single package folder, one holding a
definition at its root and no index: it reads as an index with one line for that package. When a folder holds both,
the index wins.

Packages that ``wrapp std`` writes live at ``<folder>/<package_id>/<package_hash>/`` next to the index; such folders
are never overwritten, so relative URLs into them stay immutable.

A caller that keeps its own record of packages can do without the index of a target: it names the package folders of
a new package's dependencies itself (:func:`closure_folder_hashes`) and has no index line written.
"""

import json
import re
from typing import (
    List,
    Optional,
    Sequence,
    Set,
)
from urllib.parse import (
    unquote,
    urlsplit,
)

from wrapp.datastructures.command_context import CommandParameters
from wrapp.std.closure import read_optional_file
from wrapp.std.hashing import check_definition_hash
from wrapp.std.model import (
    DEFINITION_FILE,
    REPOSITORY_INDEX_FILE,
    PackagePin,
    RepositoryIndexLine,
    parse_definition,
    parse_model,
)
from wrapp.utils.storage import (
    Result,
    wrapp_write_file_bytes,
)
from wrapp.utils.utils import (
    FailedCommand,
    StorageOperationError,
    is_windows_path,
    join_url_path,
)

_HF_RESOLVE_RE = re.compile(r"^https://huggingface\.co/datasets/(?P<repo_id>[^/]+/[^/]+)/resolve/(?P<revision>[^/]+)/(?P<path>.+)$")


def index_url_for(source: str) -> str:
    """The index file URL of a source: the URL itself when it names an index file, else the index in that folder."""
    if source.rstrip("/").endswith(".jsonl"):
        return source
    return join_url_path(source, REPOSITORY_INDEX_FILE)


def index_folder_url(index_url: str) -> str:
    """The folder an index file lives in (relative URLs resolve against it)."""
    trimmed = index_url.rstrip("/")
    cut = max(trimmed.rfind("/"), trimmed.rfind("\\"))
    return trimmed[:cut] if cut > 0 else trimmed


def package_relative_location(pin: PackagePin) -> str:
    """``<package_id>/<package_hash>`` (relative to the folder of the index)."""
    return f"{pin.package_id}/{pin.package_hash}"


def package_definition_relative_url(pin: PackagePin) -> str:
    """The index ``url`` value for a package stored in the ``wrapp std`` layout."""
    return f"{package_relative_location(pin)}/{DEFINITION_FILE}"


def is_hf_repository(url: str) -> bool:
    """True for a Hugging Face dataset URL (``hf://datasets/<owner>/<dataset>[...]``)."""
    # Imported lazily: `import wrapp` must not load native storage backends.
    from wrapp.utils.storage_impls.huggingface_storage import is_huggingface_url

    return is_huggingface_url(url)


def _unsafe_relative_url_reason(url: str) -> Optional[str]:
    """Why a relative index ``url`` could leave the index's folder, or None when it is a safe relative path."""
    if "\\" in url:
        return "it contains a backslash"
    decoded = unquote(url)
    if any(p in ("", ".", "..") for p in decoded.split("/")):
        return "it has an empty, '.' or '..' component"
    return None


def is_absolute_url(url: str) -> bool:
    """True for URLs with a scheme and for absolute local paths."""
    return url.startswith("/") or bool(urlsplit(url).scheme) or is_windows_path(url)


def normalized_url(url: str) -> str:
    """``url`` with a local Windows path spelled with forward slashes, as WRAPP spells local paths; other URLs are
    returned unchanged."""
    return url.replace("\\", "/") if is_windows_path(url) else url


def readable_url(url: str) -> str:
    """The URL to read ``url`` with: Hugging Face ``https://huggingface.co/datasets/.../resolve/<rev>/...`` URLs become
    ``hf://datasets/...@<rev>/...``; everything else is returned unchanged."""
    match = _HF_RESOLVE_RE.match(url)
    if match is None:
        return url
    from wrapp.utils.storage_impls.huggingface_storage import ParsedHuggingFaceUrl

    return ParsedHuggingFaceUrl(repo_id=match["repo_id"], path_in_repo=unquote(match["path"]), revision=unquote(match["revision"])).to_url()


def resolve_line_url(index_url: str, line: RepositoryIndexLine) -> str:
    """URL of the definition file a line points at.

    Absolute URLs are used as they are (they are immutable by the index rules), a local Windows path spelled with
    forward slashes; relative ones resolve against the index's folder and must stay inside it: backslashes and empty,
    ``.`` or ``..`` components are refused.
    """
    if not line.url:
        raise FailedCommand(f"Index entry for '{line.package_id}' in '{index_url}' has an empty url")
    if is_absolute_url(line.url):
        return normalized_url(line.url)
    reason = _unsafe_relative_url_reason(line.url)
    if reason is not None:
        raise FailedCommand(f"Index entry for '{line.package_id}' in '{index_url}' has an unsupported url '{line.url}': {reason}")
    return join_url_path(index_folder_url(index_url), *line.url.split("/"))


def resolve_line_folder(index_url: str, line: RepositoryIndexLine) -> str:
    """URL (readable by the storage backends) of the package folder a line points at."""
    definition = readable_url(resolve_line_url(index_url, line))
    if not definition.endswith("/" + DEFINITION_FILE):
        raise FailedCommand(f"Index entry for '{line.package_id}' does not point at a '{DEFINITION_FILE}' file: '{line.url}'")
    return definition[: -len("/" + DEFINITION_FILE)]


def parse_repository_index(data: bytes, source: str) -> List[RepositoryIndexLine]:
    """Parse JSON Lines content of an index; blank lines and lines without ``url`` (e.g. a description of the whole
    index) are skipped."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FailedCommand(f"'{source}' is not UTF-8: {e}") from e
    lines: List[RepositoryIndexLine] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as e:
            raise FailedCommand(f"'{source}' line {number} is not valid JSON: {e}") from e
        if not isinstance(obj, dict):
            raise FailedCommand(f"'{source}' line {number} must be a JSON object")
        if "url" not in obj:
            continue
        lines.append(parse_model(RepositoryIndexLine, obj, f"{source} line {number}"))
    return lines


async def read_repository_index(source: str) -> List[RepositoryIndexLine]:
    """Read the index of a source; an empty list when the index file does not exist."""
    url = index_url_for(source)
    data = await read_optional_file(url)
    if data is None:
        return []
    return parse_repository_index(data, url)


async def read_source_index(source: str) -> List[RepositoryIndexLine]:
    """Read the index of a source to read packages from. Without an index, a folder holding a package definition
    reads as an index with one line for that package (url: the definition, relative to the folder); otherwise the
    index is empty. An index next to a definition wins."""
    url = index_url_for(source)
    data = await read_optional_file(url)
    if data is not None:
        return parse_repository_index(data, url)
    if source.rstrip("/").endswith(".jsonl"):
        return []
    def_url = join_url_path(source, DEFINITION_FILE)
    def_bytes = await read_optional_file(def_url)
    if def_bytes is None:
        return []
    definition = parse_definition(def_bytes, def_url)
    return [make_index_line(definition.pin(), DEFINITION_FILE)]


async def closure_folder_hashes(folders: Optional[Sequence[str]]) -> Set[str]:
    """The ``package_hash`` values of the packages in ``folders``: package folders that a caller of create or mirror
    names for the dependencies, which then count like packages the target's index lists.

    Only the definition of each folder is read. FailedCommand when ``folders`` is a string, or when a folder holds no
    definition or one whose ``package_hash`` does not match its fields.
    """
    if folders is None:
        return set()
    if isinstance(folders, str):
        raise FailedCommand(f"Closure folders must be a list of package folder URLs, got the string {folders!r}")
    hashes: Set[str] = set()
    for folder in folders:
        def_url = join_url_path(folder, DEFINITION_FILE)
        def_bytes = await read_optional_file(def_url)
        if def_bytes is None:
            raise FailedCommand(f"Closure folder '{folder}' is not a package folder: it has no '{DEFINITION_FILE}'")
        definition = parse_definition(def_bytes, def_url)
        problem = check_definition_hash(definition)
        if problem is not None:
            raise FailedCommand(f"Closure folder '{folder}' does not hold a valid package: {problem}")
        hashes.add(definition.package_hash_hex)
    return hashes


async def append_repository_index_line(source: str, line: RepositoryIndexLine, *, context: CommandParameters = CommandParameters()) -> None:
    """Append ``line`` to the index of ``source`` (read-modify-write; single writer assumed).

    Call only after all of the package's files are written.
    """
    url = index_url_for(source)
    content = appended_index_bytes(await read_optional_file(url), line)
    result = await wrapp_write_file_bytes(context, url, content)
    if result != Result.OK:
        raise StorageOperationError(f"Can't write index {url}: {result}", result)


def index_line_bytes(line: RepositoryIndexLine) -> bytes:
    """``line`` as the bytes of one complete line of an index: its JSON and a newline."""
    return line.to_json_line().encode("utf-8") + b"\n"


def appended_lines(existing: Optional[bytes], lines: bytes) -> bytes:
    """The content of a file that holds ``existing`` (None for a missing file) after ``lines`` (complete lines, each
    ending with a newline) are appended: they start on a line of their own, so a newline is written first when
    ``existing`` does not end with one. What is there is kept byte for byte."""
    separator = b"\n" if existing and not existing.endswith(b"\n") else b""
    return (existing or b"") + separator + lines


def appended_index_bytes(existing: Optional[bytes], line: RepositoryIndexLine) -> bytes:
    """The index content with ``line`` appended to ``existing`` (None for a missing index); existing lines are kept
    byte for byte."""
    return appended_lines(existing, index_line_bytes(line))


def make_index_line(
    pin: PackagePin,
    url: str,
    *,
    revision: Optional[str] = None,
    revision_derived: Optional[bool] = None,
    description: Optional[str] = None,
    mirror_source: Optional[str] = None,
) -> RepositoryIndexLine:
    """An index line for ``pin`` with its definition at ``url``."""
    return RepositoryIndexLine(
        package_id=pin.package_id,
        package_hash=pin.package_hash_object(),
        url=url,
        revision=revision,
        revision_derived=revision_derived,
        description=description,
        mirror_source=mirror_source,
    )


def find_by_hash(lines: List[RepositoryIndexLine], package_hash: str) -> List[RepositoryIndexLine]:
    """Lines with ``package_hash`` (SHA-256 hex)."""
    return [line for line in lines if line.package_hash_hex == package_hash.lower()]


def find_by_package_id(lines: List[RepositoryIndexLine], package_id: str, package_hash: Optional[str] = None) -> List[RepositoryIndexLine]:
    """Lines with ``package_id`` (case-sensitive), narrowed by ``package_hash`` when given."""
    found = [line for line in lines if line.package_id == package_id]
    if package_hash is not None:
        found = find_by_hash(found, package_hash)
    return found


def unique_pins(lines: List[RepositoryIndexLine]) -> List[PackagePin]:
    """Distinct pins of ``lines`` in order (a package listed twice with the same hash counts once)."""
    seen = set()
    pins: List[PackagePin] = []
    for line in lines:
        pin = line.to_pin()
        if pin in seen:
            continue
        seen.add(pin)
        pins.append(pin)
    return pins
