# std import

`ovpackage std import SOURCE WORKING_FOLDER` imports bare standard content from any
listable storage folder into a local standard working folder. The standalone command is
`ovpackage std import`. Import prepares content for publication; it does not
write a repository package or invent a base-package pin.

The source must have a root file named exactly
`com.nvidia.simready.packaging.json`, containing at least:

```json

{
  "format_version": "1.0",
  "package_id": "com.example.my_asset",
  "license": "CC-BY-4.0"
}

```
The storage backend owns source address syntax and access. Native local paths,
file URLs, S3, configured Storage API addresses, Hugging Face and other backends
that support directory listing can be used. Install the storage extras and
configure authentication for the source you use. Import does not infer identity
or license from the directory name. JSON numbers must round-trip as finite values
without changing their numeric value. Non-finite constants, overflow, underflow
and precision loss are refused before import writes the working folder; ordinary
values such as `0.1` and `1e20` are supported.

For example, each command below prepares a separate local working folder:

```bash

ovpackage std import ./assets/my_asset ./working-local
ovpackage std import s3://my-bucket/assets/my_asset ./working-s3
ovpackage std import file-storage-id://assets/my_asset ./working-storage-api

```
The Storage API example assumes a configured service advertises the
`file-storage-id://` address root; use the address your service actually exposes.
Sources that are missing, are files, or cannot list folders are refused.

For Hugging Face, a commit-pinned URL is recommended for reproducibility:

```bash

ovpackage std import \
  hf://datasets/nvidia/simready-assets@c933b9d43cad760029478d714e5e52940e54086f/sm_container_orange_c04_01/ \
  ./working
ovpackage std create ./working ./repository
ovpackage std verify \
  simready.hf.nvidia.simready-assets.sm_container_orange_c04_01.2026.03.03_00 \
  ./repository

```
The package layer imposes no Hugging Face commit requirement: branch/tag and
revision selection follow the backend's normal rules. Mutable sources on any
backend are copied as observed, without a transactional-snapshot guarantee.

The source definition supplies the complete opaque `package_id` and license.
Import stores them as working-folder defaults and records the source URL in
`import_source`. It copies payload bytes, including hidden files, but does not
keep a package definition at the working-folder root. Ordinary `std create`
then generates the BOM, `content_hash` and `package_hash` without requiring
the caller to supply the identity and license again. Unknown definition fields
are retained for that first publication.

## Large packages and progress

Payload files and opaque metadata-folder files stream through the normal storage
backend into local staging. Payload hashes are computed from bounded chunks of
the staged files, without buffering complete assets in memory. Small root JSON
control documents are parsed in memory; path and BOM records grow with file count.
Normal import needs local staging space for the complete working folder. Remote
backends can also need temporary or cache space for materialized source files.

Use the standard job controls to tune parallel work and progress output:

```bash

ovpackage std import s3://my-bucket/assets/my_asset ./working \
  --jobs 16 --file-transfer-jobs 4 --progress-report off

```
`--jobs` bounds concurrent directory listing work. Active file copy/hash jobs
are bounded by the smaller of `--jobs` and `--file-transfer-jobs`; storage
backends also apply their normal throttlers. Import submits bounded batches so
thousands of files do not become thousands of active tasks. A dry run streams and
checks temporary files, removing each after processing, without publishing the
destination. Cancellation or failure waits for active native copy/hash work to
settle before deleting staging; interrupt cleanup can take time for a large file.

## Metadata

Ordinary root metadata files must be UTF-8 JSON objects with reverse-domain
filenames and a `format_version` in the supported `1.minor` form. Import
preserves their bytes, including unknown fields, and records their names as
pending `imported_metadata` defaults. The first `std create` registers and
hashes them. Explicit metadata supplied to create overrides files of the same
name, subject to create's existing `com.nvidia.simready.<name>.json` naming
restriction. Valid explicit replacements are selected before reading imported
originals, so a missing or malformed original can be replaced. Imported metadata
in other reverse-domain namespaces can be edited in the working folder before
create. This import handoff does not change how create handles an existing base
package's metadata on later versions.

Before publication, create checks imported metadata files and folders together
with generated metadata paths. A file cannot also be a parent folder; names and
folder prefixes that differ only in case are refused on case-insensitive targets.
These checks also run during planning and dry runs, leaving the repository and
pending workspace defaults unchanged on failure.

Subfolders under `.metadata/` are preserved as unregistered data. Their contents
are excluded from the payload BOM and are never added as nested entries to the
root definition's `metadata` array. Old conformance claims, generated
`*_validation.json` / `*_evaluation.json` evidence, revision files and base
records are not adopted as claims about the new package. A supplied BOM,
`content_hash` or registered metadata hash must verify before import finishes;
the new package's BOM is generated by create.

Opaque metadata-folder bytes and unknown definition fields are outside the
standard package hash. If that hash is already indexed when first publishing an
imported working folder, create checks the indexed package's unknown fields and
complete opaque metadata file tree before reusing it. Different values, paths or
bytes cause a refusal, including during planning and dry runs. Both the immutable
published package and pending import defaults remain unchanged. Matching imported
data can reuse the indexed package at its existing location. Register appropriate
JSON metadata or choose a distinct package identity when publishing different
information that must have a distinct package hash.

## Limitations and failures

The destination must be a new or empty local path or file URL. Files already in a
destination are never overwritten. Source reads and validation complete in local
staging before the working folder is committed; a source or transfer failure
leaves an existing empty destination unchanged and creates no partial destination.
The Python API's `context.dry_run` checks the source without writing a working
folder. Re-importing into a nonempty working folder is refused. A destination
inside or equal to a local source is refused, including paths that overlap through
aliases. Local source symbolic links and junctions are refused rather than
followed, including links in metadata folders.

This version accepts bare definitions without `package_hash`. Use ``std
install` to consume a published hashed package and `std mirror`` to copy one
unchanged. Dependency conversion, carried dependency metadata and source workspace
state are refused explicitly. Metadata must not be flattened to bypass those
checks.

`std import` is the extension point for future conversion of legacy ovpackage
packages. Reading or converting `.wrapp` packages is not implemented in this
version. The separate legacy `ovpackage import` command still restores exported TAR
archives and does not perform this conversion.

## Python API

Use the normal `ovpackage.ContextManager` lifecycle. Omit `scheduler` for an
internal scheduler, or reuse a caller-owned scheduler across imports:

```python

import ovpackage

async def import_sources():
    async with ovpackage.ContextManager():
        params = ovpackage.SchedulingParameters(jobs=16, file_transfer_jobs=4)
        async with ovpackage.WrappScheduler(params=params) as scheduler:
            await ovpackage.std_import("./source-a", "./working-a", scheduler=scheduler)
            await ovpackage.std_import("./source-b", "./working-b", scheduler=scheduler)

```
Import leaves a caller-owned scheduler available after success or failure. Await
cancellation completion before reusing or inspecting its destination.

See the `ovpackage.std_import` function docstring for the full Python API reference (signature, parameters, and error handling).
