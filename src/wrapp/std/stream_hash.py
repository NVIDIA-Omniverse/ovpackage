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

"""The package standard's hashes of a byte stream.

Apart from the public API marker, this module imports nothing from WRAPP. The legacy code that computes these hashes
(the catalog pass and ``wrapp.datastructures.package_standard``) still imports it inside the functions that need it:
importing any module of this package imports ``wrapp.std`` first, and with it the std commands, which import that
legacy code.
"""

import hashlib
from typing import (
    BinaryIO,
    Dict,
    Tuple,
)

from wrapp.utils.api_marker import wrapp_public_api

#: Size of the leading window the package standard hashes separately as ``sha256-first1m``.
PACKAGE_STANDARD_FIRST1M_BYTES: int = 1024 * 1024

_READ_CHUNK_SIZE: int = 1024 * 1024


@wrapp_public_api
def calc_package_standard_hashes_from_stream(f: BinaryIO) -> Tuple[Dict[str, str], int]:
    """Compute the SimReady package-standard content hashes for a stream.

    The stream is read in chunks, so the whole file is never held in memory. The result is what a BOM item records
    for the file (PKG.BOM.001).

    :param f: A binary stream positioned at the start of the content; it is read to its end.
    :return: A ``(hashes, size)`` pair. ``hashes`` always contains a plain ``sha256`` of the whole content and, for
        content larger than 1 MiB, an additional ``sha256-first1m`` over the first 1 MiB. ``size`` is the number of
        bytes read.
    """
    full_hash = hashlib.sha256()
    first1m_hash = hashlib.sha256()
    first1m_remaining = PACKAGE_STANDARD_FIRST1M_BYTES
    size = 0
    while chunk := f.read(_READ_CHUNK_SIZE):
        full_hash.update(chunk)
        if first1m_remaining > 0:
            first1m_chunk = chunk[:first1m_remaining]
            first1m_hash.update(first1m_chunk)
            first1m_remaining -= len(first1m_chunk)
        size += len(chunk)

    hashes = {"sha256": full_hash.hexdigest()}
    if size > PACKAGE_STANDARD_FIRST1M_BYTES:
        hashes["sha256-first1m"] = first1m_hash.hexdigest()
    return hashes, size
