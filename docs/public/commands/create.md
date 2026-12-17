# Create

## Description

Takes package name and version plus either a catalog or a root directory, creates a new package in the repository.

The create command creates a versioned package in an ovpackage repository. It will take a snapshot of the content within the supplied
directory or catalog and copy it to the version in your repository, so anybody installing the package will be certain to get the correct data.
By default, the package is created in the `.packages` folder at the server root.

![ovpackage Create](../images/create_diagram.png)

ovpackage will only capture files, not folders. If your package requires an empty folder, please add a dummy file to the folder.

Before copying, ovpackage checks the files selected for the new package for paths
that differ only by letter case, such as `dir/File.txt` and `dir/file.txt`.
If the destination is case-insensitive, creation fails with
`Cross platform case insensitive path conflicts found` and lists the
conflicting paths. This applies to both directory sources and `--catalog`;
ignored files and files owned by dependencies are excluded from the check.
Case-sensitive destinations can preserve both paths. After successful creation,
ovpackage warns if the final catalog contains case-only conflicts because that
package cannot be installed on a case-insensitive filesystem.

On creation, ovpackage will scan the source tree for other ovpackage files, and record all files found as subpackages, and store a dependency instead
of the subpackage content itself. Those subpackages must not be "new" packages without an explicit catalog. Otherwise, it's unclear which
files belong to the subpackage versus the top-level package, since the top-level package collects all files not already claimed by a
subpackage anywhere in the source tree. See [Catalog](catalog.md) for creating catalogs to define subpackage boundaries.

Use `--create-package-standard <LICENSE>` (or `--cps <LICENSE>`) to also
write SimReady package-standard sidecars next to the generated `.wrapp` file.
If the source directory already contains a package-standard *definition seed*
(for example one written by `ovpackage new --create-package-standard`), `create`
picks up its license automatically, so `--cps` is not required; an explicit
`--cps` overrides the seed. If the created package records dependencies, ovpackage
logs an error and skips sidecar generation because the released package-standard
metadata does not model ovpackage dependencies yet.
When publishing by reference, generated sidecars are written before the
`.wrapp` manifest. If sidecar generation or writing fails, the reference
package is not published; repair the failure and retry creation.
See package standard sidecars for the compatibility model and sidecar
behavior.

By default the created `.wrapp` file records where the content came from in its
`source` and `repository` fields. When publishing data outside internal
infrastructure these can expose internal addresses. Use `--strip-source` (env
`OVPACKAGE_STRIP_SOURCE`) to clear both fields, or `--canonical-source <address>`
(`--cs`, env `OVPACKAGE_CANONICAL_SOURCE`) to record a canonical public base
address instead — for example `https://simready.example.com` — so a package
built from a local disk still advertises the globally recognized repository. The
two options are mutually exclusive and are also available on `mirror`,
`export`, `import`, and `publish-redirect`.

The canonical address may be a filesystem path or a URL, including addresses
for ovpackage storage backends. It is normalized without checking that the location
exists or restricting its URL scheme. Explicit empty or whitespace-only values
are rejected before publication; omit the option (or use `None` in the Python
API) to keep the default provenance. Use `--strip-source` to clear provenance.

For usage examples, see the [Tutorial](../tutorial.md). For CLI options, run `ovpackage create --help`.

## Python API Reference

See the `ovpackage.create` function docstring for the full Python API reference (signature, parameters, and error handling).
## Reference existing file versions

Use `--reference` to publish an identity-preserving redirect package directly
from existing content, without copying payload into the package repository:

```bash

ovpackage create assets 1.0.0 "$SOURCE_URL" --repo "$REPO_URL" --reference

```
The Python API exposes the same option as `reference=True`. Without this
option, creation continues to copy content into the repository.

The result uses the ordinary package and catalog formats, just like a
metadata-only [redirect package](publish-redirect.md): the
repository contains the package metadata while the catalog retains the source
addresses and captured `resource_identity_v2` tokens. The metadata repository
can use any writable backend. Source storage must provide explicit, readable
file versions and exact resource identities. Supported selectors include S3
`versionId` (except mutable `null`), Azure blob version IDs, GCS generations,
immutable Hugging Face commits, Nucleus checkpoints, and Storage API opaque
version identities. These selectors are persisted inside each file's existing
`resource_identity_v2` field; there is no new catalog format. Local files and
ordinary HTTP sources without such identities cannot be published by reference.

Installation uses the existing identity contract: return the captured bytes or
fail, never substitute newer content at the same address. Version retention
and access permissions determine whether a captured version remains readable.
An ETag can guard a read but does not supply the explicit version required for
new reference packages. Unversioned S3 buckets, ETag-only selectors, and mutable
`null` versions are therefore rejected by `--reference`. Standard creation,
ordinary address reads, and consumption of existing ETag-only packages retain
their existing behavior. Creation may read source payload for validation and
hashing, but writes zero payload bytes into the package repository.

Before publishing, creation reads every file through the exact identity being
persisted, even if cataloging already obtained a cached or server-provided hash.
Empty S3 and Hugging Face objects require a successful pinned GET, not just HEAD metadata.
Hugging Face reference validation forces a fresh commit-qualified download;
a warm SDK snapshot cache cannot hide denied file access. Ordinary cached
reads retain their existing behavior.
An inaccessible version fails creation without copy fallback. The error names
the file and retains its underlying cause. CLI failures include:

```text

Explicit file version unable to be found, please use create without --reference to create a standard package.

```
Python callers receive equivalent guidance to omit `reference=True` or use
`reference=False`. Storage version retention and permission to read versions
(for example, S3 `GetObjectVersion`) must remain available for later installs.

`--catalog --reference` preserves recorded identities and validates the
catalog's content claims before publication. An entry without a trusted token
can capture current content only when it matches the recorded hash and size.
Saved identities require their captured size and modification time; they are
never refreshed by querying the current source address.
Saved redirect catalogs retain their mapped read addresses. Package setup used
to identify dependency-owned files requires a captured identity or a recorded
content hash; its size alone cannot establish which bytes were captured.

Dependencies keep their existing repositories and versions. Install, update,
rollback, patches, status, and checks retain their ordinary behavior. Mirroring
materializes the captured content in the destination; export/import can produce
an independent offline copy. Use recursive transfer options when dependencies
must also be copied.

Source provenance options affect only the `source` field for reference
publication; `repository` continues to identify the metadata repository.
As with existing redirects, provenance options do not conceal the payload
addresses required for retrieval. Explicit CDN redirection retains its existing
prefix-based rewriting rules; content outside the rewritten repository keeps
its original addresses and identities.
