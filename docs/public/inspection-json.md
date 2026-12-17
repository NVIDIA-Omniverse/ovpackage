# Inspection JSON formats

`list-repo`, `status` and `installed-package-list`, and the standard-only
commands `std list`, `std installed`, `std status` and `std verify`
(see below), accept `--output-format json` (`--of json`). Each writes one versioned JSON
document to stdout. Redirecting stdout saves the same format to a file::

    ovpackage list-repo ./repository --of json > repository.json
    ovpackage status ./workspace/.scene.wrapp --of json > status.json
    ovpackage installed-package-list ./workspace/.scene.wrapp --of json > installed.json

Progress, diagnostics, timing and statistics use stderr. Operational failures
emit no result document; inspect stderr and the exit code. `status` also
returns exit 1 for a completed analysis that found differences, in which case
stdout contains a valid status document.

## Format identification and compatibility

Every document contains `"format_version": {"version_string": "1.0"}`.
This is the same version-object representation used by the other ovpackage JSON
file formats. It identifies the output schema version, independently of the
installed ovpackage/ovpackage release or any package version inside the result.
The command identifies the document type; each format has an independent
version history.

Saved-file and JSON readers require this explicit version object; an omitted
version is an error. `version_string` must contain only a numeric major
version, optionally followed by a dot and numeric minor version (for example,
`1` or `1.0`). Prefixes, suffixes and surrounding whitespace are invalid.

Consumers should check the version before interpreting fields. Within a major
version, new fields must be optional with defaults; existing fields, types and
meanings stay compatible. Consumers should tolerate unknown fields and preserve
them when reading and writing saved results. Breaking changes require a new
major version, documented migration guidance and a migration path in the typed
file model. Readers reject unsupported newer major versions with an upgrade
message. No option currently selects an older output version.

The typed models in `ovpackage/datastructures/inspection_output.py` validate the
results before serialization. Committed JSON Schemas and representative data
live under `tests/test_data/previous_versions/` in the source distribution.
Their names use the model and format version, for example
`RepositoryListOutput_v1.0_schema.json` and
`RepositoryListOutput_v1.0.json`. CLI integration tests validate actual
output against these schemas. The standard file-format compatibility suite
checks schema changes and frozen snapshots. Any schema change requires a
format-version change, updated documentation, and compatibility fixtures.

## Repository list: version 1.0

Model: `RepositoryListOutput`. Required fields:

* `format_version`: the format-version object.
* `packages`: an array of objects containing `package_url` (string) and
  `versions` (array of strings). Package URLs identify repository package
  locations; version strings are opaque identifiers, sorted lexically.

Packages are sorted lexically by URL. An existing empty repository returns an
empty `packages` array; a missing repository is an error.

```json

{
  "format_version": {"version_string": "1.0"},
  "packages": [
    {"package_url": "file:///repository/.packages/asset", "versions": ["1", "2"]}
  ]
}

```
## Workspace status: version 1.0

Model: `WorkspaceStatusOutput`. Required fields:

* `format_version`: the format-version object.
* `clean`: boolean; true when no differences were found.
* `dirty_packages`: ordered array of package-file URL strings with differences.
* `issues`: array of detailed issue objects, in dirty-package order.

Each issue has string fields `package_name`, `absolute_wrapp_file_path`,
`status_message` and `status_item_type`. Use `status_item_type` for
automation; `status_message` is diagnostic text whose wording can change.
The version 1.0 status types are `package_modified`, `subpackage_modified`,
`package_version_mismatch`, `package_missing`, `extra_package`,
`package_no_catalog`, `item_differs`, `item_missing` and `extra_item`.
Consumers should handle unrecognized diagnostic types without interpreting
them as a clean result.

```json

{
  "format_version": {"version_string": "1.0"},
  "clean": true,
  "dirty_packages": [],
  "issues": []
}

```
A clean analysis returns exit 0. Differences return exit 1 with a result;
unmet prerequisites also return 1 but have no result. Storage errors return 2
and unexpected failures return 3.

## Installed packages: version 1.0

Model: `InstalledPackageListOutput`. Required fields:

* `format_version`: the format-version object.
* `dependencies`: array of the root package's recorded dependency pins.
* `packages`: array of discovered installed package objects.

Each installed package contains `name`, `version`, `wrapp_file_url` and
`install_location` (strings), `repository` (string or null), `num_items`
(integer file-item count), and `dependencies` (its own array of pins).
`install_location` is relative to the workspace root. Missing repository
information is encoded as null. Packages follow API traversal order, including
the root package unless `--direct-only` is selected. With no direct
dependencies, `--direct-only` returns an empty `packages` array.

Each pin contains `package`, `version`, `relative_destination` and
`repository` (strings). Pins record requirements;
the package entries report the discovered versions. These can differ when a
workspace has drifted. Use `status --of json` to detect content and version
drift.

```json

{
  "format_version": {"version_string": "1.0"},
  "dependencies": [],
  "packages": []
}

```
Repository and installed-package listings return exit 0 on success, 1 for
unmet prerequisites, 2 for storage errors and 3 for unexpected failures.

## Standard-only commands: version 1.0

The `ovpackage std` commands read and write only SimReady packaging standard
files. Their documents follow the same contract as above; the models live in
`ovpackage/std/output.py`. Package hashes are SHA-256 hex strings.

* `std list` (`StdIndexListOutput`): `packages`, an array of objects with
  `package_id` and `package_hash`, in index order.
* `std installed` (`StdInstalledOutput`): `packages`, an array of
  installed instances ordered by effective path. Each has `effective_path`
  (relative to the composition root; `""` for a package root itself, and
  starting with `..` for a dependency that a package root declares next to
  itself),
  `package_id`, `package_hash`, `revision` (string or null) and
  `parents` (the `package_id` values of the packages that declare it,
  outermost first; empty for direct dependencies of the root).
* `std status` (`StdStatusOutput`): `clean` (boolean) and `items`.
* `std verify` (`StdVerifyOutput`): `valid` (boolean) and `items`.

Each item of `std status` and `std verify` has `kind`, `path`
(relative to the composition root), `package_id` (string or null) and
`message`. Use `kind` for automation; `message` is diagnostic text whose
wording can change. `changed`, `added`, `removed`,
`dependency_added`, `dependency_removed`, `dependency_changed` (the
working folder's own changes against its base package) and
`metadata_missing` (a warning for a package accepted as incomplete) leave a
tree clean or a package valid; `modified`, `missing`, `pin_mismatch`,
`metadata_mismatch`, `conflict`, `link` and `unlisted` do not. The set
of kinds is open: consumers should rely on `clean` and `valid` and must not
treat an unrecognized kind as harmless.

```json

{
  "format_version": {"version_string": "1.0"},
  "clean": false,
  "items": [
    {"kind": "modified", "path": "com.example.chair/chair.usd",
     "package_id": "com.example.chair", "message": "..."}
  ]
}

```
`std status` and `std verify` return exit 1 with a document when the tree
is not clean or the package is not valid. All four return exit 1 without a
document for unmet prerequisites (for example a folder that is neither a
working folder nor a package), 2 for storage errors and 3 for unexpected
failures.

## Format history

Version 1.0 is the initial documented format for all inspection documents. Each format has a frozen 1.0 snapshot and schema/data fixtures.
