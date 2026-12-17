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

"""Read-only queries of the name lookup rules *inside* a local directory.

None means unsupported or unavailable, never a platform-based guess. In
particular, changing the case of a directory's own path tests its ancestors'
rules and cannot establish how names inside that directory are resolved.
"""

import array
import ctypes
import logging
import os
import stat
import sys
from typing import Optional

logger = logging.getLogger("omni.wrapp")


def _existing_directory(path: str) -> str:
    candidate = os.path.abspath(path)
    while True:
        try:
            metadata = os.stat(candidate)
        except FileNotFoundError:
            if os.path.lexists(candidate):
                raise OSError(f"Cannot resolve destination symlink: {candidate}")
        else:
            if stat.S_ISDIR(metadata.st_mode):
                return candidate
        parent = os.path.dirname(candidate)
        if parent == candidate:
            raise OSError(f"Cannot find an existing destination directory for {path}")
        candidate = parent


class _LinuxStatFS(ctypes.Structure):
    """The Linux 64-bit statfs ABI, including the complete output buffer."""

    _fields_ = [
        ("f_type", ctypes.c_long),
        ("f_bsize", ctypes.c_long),
        ("f_blocks", ctypes.c_ulong),
        ("f_bfree", ctypes.c_ulong),
        ("f_bavail", ctypes.c_ulong),
        ("f_files", ctypes.c_ulong),
        ("f_ffree", ctypes.c_ulong),
        ("f_fsid", ctypes.c_int * 2),
        ("f_namelen", ctypes.c_long),
        ("f_frsize", ctypes.c_long),
        ("f_flags", ctypes.c_long),
        ("f_spare", ctypes.c_long * 4),
    ]


def _linux_filesystem_type(fd: int) -> int:
    # WRAPP's Linux distributions are x86_64 and aarch64. Do not use this
    # structure with a different statfs ABI and risk an undersized buffer.
    if ctypes.sizeof(ctypes.c_void_p) != 8 or ctypes.sizeof(ctypes.c_long) != 8:
        raise OSError("Unsupported Linux statfs ABI")
    libc = ctypes.CDLL(None, use_errno=True)
    fstatfs = libc.fstatfs
    fstatfs.argtypes = [ctypes.c_int, ctypes.POINTER(_LinuxStatFS)]
    fstatfs.restype = ctypes.c_int
    metadata = _LinuxStatFS()
    if fstatfs(fd, ctypes.byref(metadata)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return metadata.f_type


def _linux_case_sensitive(directory: str) -> Optional[bool]:
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        filesystem = _linux_filesystem_type(fd)
        if filesystem in (0x4D44, 0x2011BAB0):  # FAT/vfat, exFAT
            # Deliberately conservative for unusual vfat check=strict mounts.
            return False
        if filesystem not in (0xEF53, 0xF2F52010):  # ext2/3/4, F2FS
            # Other filesystems may return inode flags without implementing
            # casefold reporting. A cleared bit is not universal proof.
            return None
        # FS_IOC_GETFLAGS = _IOR('f', 1, long), for supported Linux ABIs.
        getflags = (2 << 30) | (ctypes.sizeof(ctypes.c_long) << 16) | (ord("f") << 8) | 1
        flags = array.array("l", [0])
        fcntl.ioctl(fd, getflags, flags, True)  # type: ignore[attr-defined]
        return not bool(flags[0] & 0x40000000)  # FS_CASEFOLD_FL
    finally:
        os.close(fd)


def _windows_case_sensitive(directory: str) -> Optional[bool]:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    create_file = kernel.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    query.restype = ctypes.c_int
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    # Read attributes, share reads/writes/deletes, OPEN_EXISTING, directory
    # handle. Despite the API name this never creates a file or directory.
    handle = create_file(directory, 0x80, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(f"Cannot open directory attributes: {directory}")
    try:
        flags = ctypes.c_uint32()
        if query(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)):  # FileCaseSensitiveInfo
            return bool(flags.value & 1)  # FILE_CS_FLAG_CASE_SENSITIVE_DIR

        # FAT variants do not implement the NTFS per-directory flag. Only
        # classify recognized fixed behavior; an NTFS/share query failure
        # must remain unknown rather than silently becoming insensitive.
        volume_info = kernel.GetVolumeInformationByHandleW
        volume_info.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        volume_info.restype = ctypes.c_int
        filesystem = ctypes.create_unicode_buffer(32)
        if volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)):
            if filesystem.value.upper() in ("FAT", "FAT32", "EXFAT"):
                return False
        raise OSError(f"Directory case-sensitivity metadata is unavailable: {directory}")
    finally:
        if not close_handle(handle):
            logger.warning("Could not close case-sensitivity directory handle for %s", directory)


def directory_is_case_sensitive(path: str) -> Optional[bool]:
    """Return known lookup behavior without creating or changing any entries.

    Missing directories use the nearest existing ancestor's inherited rules.
    Existing nested mount points and directory-specific overrides are not
    recursively audited by this destination-level check.
    """
    try:
        directory = _existing_directory(path)
        if sys.platform == "win32":
            result = _windows_case_sensitive(directory)
        elif sys.platform == "linux":
            result = _linux_case_sensitive(directory)
        elif sys.platform == "darwin" and "PC_CASE_SENSITIVE" in os.pathconf_names:
            result = bool(os.pathconf(directory, "PC_CASE_SENSITIVE"))
        else:
            result = None
        if result is None:
            logger.warning("Unable to determine case sensitivity from read-only filesystem metadata for %s", path)
        return result
    except (OSError, AttributeError, ValueError) as error:
        logger.warning("Unable to determine case sensitivity from read-only filesystem metadata for %s: %s", path, error)
        return None
