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

"""One module per ``wrapp std`` command; each holds the API function and its thin CLI wrapper."""

from .apply_patch import std_apply_patch
from .create import (
    std_content_bom,
    std_create,
    std_plan_create,
)
from .import_ import std_import
from .index import std_index
from .init import std_init
from .install import (
    std_install,
    std_plan_install,
)
from .installed import std_installed
from .list_ import std_list
from .mirror import (
    std_mirror,
    std_plan_mirror,
)
from .remove import std_remove
from .status import std_status
from .uninstall import (
    std_plan_uninstall,
    std_uninstall,
)
from .verify import std_verify

__all__ = [
    "std_apply_patch",
    "std_content_bom",
    "std_create",
    "std_index",
    "std_import",
    "std_init",
    "std_install",
    "std_installed",
    "std_list",
    "std_mirror",
    "std_plan_create",
    "std_plan_install",
    "std_plan_mirror",
    "std_plan_uninstall",
    "std_remove",
    "std_status",
    "std_uninstall",
    "std_verify",
]
