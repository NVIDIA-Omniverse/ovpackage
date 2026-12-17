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

"""Hashing for standard packages: file SHA-256, BOM building, content/package hash, definition checks.

The hash construction is PKG.HASH.001 and reuses ``compute_content_hash``/``compute_package_hash`` from
``wrapp.datastructures.package_standard``. BOM entries carry the hashes of
``wrapp.std.stream_hash.calc_package_standard_hashes_from_stream`` (``sha256``, plus ``sha256-first1m`` for files
over 1 MiB), like the BOMs of ovpackage's package-standard sidecars; files are hashed while streaming (see
``wrapp.std.transfer``).
"""

import hashlib
import io
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from wrapp.datastructures.package_standard import (
    PackageStandardBomItem,
    PackageStandardMetadataEntry,
    compute_content_hash,
    compute_package_hash,
)
from wrapp.std.model import (
    BOM_FILE,
    FORMAT_VERSION,
    Bom,
    PackageDefinition,
    parse_model,
)
from wrapp.std.stream_hash import calc_package_standard_hashes_from_stream
from wrapp.std.transfer import (
    digest_file,
    run_scheduled,
)
from wrapp.utils.api_marker import wrapp_public_api
from wrapp.utils.storage import (
    Result,
    wrapp_read_file_content,
)
from wrapp.utils.utils import StorageOperationError


def sha256_bytes(data: bytes) -> str:
    """SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


async def read_file_bytes(url: str) -> bytes:
    """Read a whole file; StorageOperationError (with the storage result) when that fails."""
    status, content = await wrapp_read_file_content(url)
    if status != Result.OK:
        raise StorageOperationError(f"Can't read {url}: {status}", status)
    return content


FIRST1M_HASH = "sha256-first1m"


def content_hashes(data: bytes) -> Dict[str, str]:
    """The BOM hashes of ``data``: ``sha256``, plus ``sha256-first1m`` when it is larger than 1 MiB."""
    hashes, _size = calc_package_standard_hashes_from_stream(io.BytesIO(data))
    return hashes


async def hash_file(url: str) -> Tuple[Dict[str, str], int]:
    """The BOM hashes (see :func:`content_hashes`) and size of the file at ``url``, streamed from a local file holding
    it (see :mod:`wrapp.std.transfer`) and never held in memory. StorageOperationError when it is missing."""
    digest = await digest_file(url)
    if digest is None:
        raise StorageOperationError(f"Can't read {url}: {Result.ERROR_NOT_FOUND}", Result.ERROR_NOT_FOUND)
    return digest.hashes, digest.size


async def sha256_file(url: str) -> Tuple[str, int]:
    """SHA-256 hex digest and size of the file at ``url`` (streamed)."""
    hashes, size = await hash_file(url)
    return hashes["sha256"], size


def bom_item(relative_path: str, data: bytes) -> PackageStandardBomItem:
    """A BOM item for content ``data`` at ``relative_path``."""
    return PackageStandardBomItem(relative_path=relative_path, size=len(data), hash=content_hashes(data))


async def bom_item_for_file(relative_path: str, url: str) -> PackageStandardBomItem:
    """A BOM item for the file at ``url`` (streamed for local files)."""
    hashes, size = await hash_file(url)
    return PackageStandardBomItem(relative_path=relative_path, size=size, hash=hashes)


def make_bom(items: Iterable[PackageStandardBomItem]) -> Bom:
    """A BOM with the items sorted by UTF-8 path bytes (the order PKG.HASH.001 hashes in)."""
    return Bom(format_version=FORMAT_VERSION, items=sorted(items, key=lambda i: i.relative_path.encode("utf-8")))


async def bom_items_for_files(files: Sequence[Tuple[str, str]]) -> List[PackageStandardBomItem]:
    """BOM items for every ``(relative_path, url)`` file (in order), hashed streaming as scheduled, throttled tasks."""
    return await run_scheduled(f"Hashing {len(files)} file(s)", [bom_item_for_file(rel, url) for rel, url in files], task_name="Hash file")


async def build_bom(files: Sequence[Tuple[str, str]]) -> Bom:
    """Build a BOM by hashing every ``(relative_path, url)`` file (streamed)."""
    return make_bom(await bom_items_for_files(files))


@wrapp_public_api
def content_hash_hex(bom: Bom) -> str:
    """The ``content_hash`` of a package whose BOM is ``bom`` (PKG.HASH.001).

    :param bom: The BOM listing the package's own content files.
    :return: The SHA-256 hex digest.
    """
    return compute_content_hash(list(bom.items))["sha256"]


def package_hash_hex(package_id: str, license_id: str, content_hash: str, metadata: Sequence[PackageStandardMetadataEntry]) -> str:
    """``package_hash`` (SHA-256 hex) per PKG.HASH.001 from its covered fields."""
    return compute_package_hash(package_id, license_id, {"sha256": content_hash}, list(metadata))["sha256"]


@wrapp_public_api
def recompute_package_hash(definition: PackageDefinition) -> str:
    """Recompute a definition's ``package_hash`` from the fields it covers (``package_id``, ``license``,
    ``content_hash``, ``metadata[]``; PKG.HASH.001). A definition is the package a pin names exactly when this
    equals the pin's ``package_hash``.

    :param definition: The definition; its recorded ``package_hash`` is not used.
    :return: The SHA-256 hex digest.
    """
    return package_hash_hex(definition.package_id, definition.license, definition.content_hash_hex, definition.metadata)


def build_definition(
    package_id: str,
    license_id: str,
    bom_bytes: bytes,
    registered: Optional[Mapping[str, bytes]] = None,
    extra_fields: Optional[Mapping[str, Any]] = None,
) -> PackageDefinition:
    """Build the definition of a package whose BOM and other registered metadata files are given as the exact bytes
    that will be written to ``.metadata/``.

    Registers the BOM and every file of ``registered`` (name relative to ``.metadata/`` -> bytes) in ``metadata[]``,
    computes ``content_hash`` from the BOM and ``package_hash`` from the covered fields. ``extra_fields`` are fields
    to keep from an earlier definition (e.g. ``description``); known fields in it are ignored.
    """
    bom = parse_model(Bom, bom_bytes, BOM_FILE)
    files = {BOM_FILE: bom_bytes, **(registered or {})}
    metadata = [PackageStandardMetadataEntry(name=name, hash={"sha256": sha256_bytes(data)}) for name, data in files.items()]
    metadata.sort(key=lambda e: e.name.encode("utf-8"))
    content_hash = content_hash_hex(bom)
    package_hash = package_hash_hex(package_id, license_id, content_hash, metadata)
    known = set(PackageDefinition.model_fields)
    extras: Dict[str, Any] = {k: v for k, v in (extra_fields or {}).items() if k not in known}
    return PackageDefinition(
        format_version=FORMAT_VERSION,
        package_id=package_id,
        license=license_id,
        metadata=metadata,
        content_hash={"sha256": content_hash},
        package_hash={"sha256": package_hash},
        **extras,
    )


def check_definition_hash(definition: PackageDefinition) -> Optional[str]:
    """Return a problem message when the definition's ``package_hash`` doesn't match its own fields, else None."""
    recomputed = recompute_package_hash(definition)
    if recomputed != definition.package_hash_hex:
        return (
            f"package_hash of '{definition.package_id}' does not match its fields "
            f"(recorded {definition.package_hash_hex}, recomputed {recomputed})"
        )
    return None


def check_content_hash(definition: PackageDefinition, bom: Bom) -> Optional[str]:
    """Return a problem message when ``content_hash`` recomputed from ``bom`` differs from the definition's, else None."""
    recomputed = content_hash_hex(bom)
    if recomputed != definition.content_hash_hex:
        return (
            f"content_hash of '{definition.package_id}' does not match its BOM "
            f"(recorded {definition.content_hash_hex}, recomputed {recomputed})"
        )
    return None


def check_registered_metadata(definition: PackageDefinition, files: Mapping[str, Optional[bytes]]) -> List[Tuple[str, str]]:
    """Check every registered metadata file against its SHA-256.

    ``files`` maps registered names (relative to ``.metadata/``) to their bytes, or None when missing. Returns
    ``(name, message)`` pairs for missing or mismatching files; an empty list means all registered files match.
    """
    problems: List[Tuple[str, str]] = []
    for entry in definition.metadata:
        data = files.get(entry.name)
        if data is None:
            problems.append((entry.name, f"registered metadata file '{entry.name}' of '{definition.package_id}' is missing"))
            continue
        actual = sha256_bytes(data)
        expected = entry.hash["sha256"]
        if actual != expected:
            problems.append(
                (
                    entry.name,
                    f"registered metadata file '{entry.name}' of '{definition.package_id}' does not match its hash "
                    f"(expected {expected}, got {actual})",
                )
            )
    return problems
