# Check

## Description

The check command checks repository package catalogs. Entries without
`resource_identity_v2` are verified by comparing file hashes (SHA-256) and
sizes at their source addresses against the recorded catalog values. The
deprecated `resource_identity` field does not bypass this content check.

For entries with `resource_identity_v2`, `check` downloads the recorded
version to a temporary local file and verifies the downloaded hash and size
against the catalog. Temporary files are deleted after verification; package
content and metadata are not modified. Changes at the mutable source address
do not invalidate a recorded version that still serves the correct bytes.
Unavailable or invalid identities and content mismatches are reported as check
failures. Identity reads never fall back to the mutable source address.

Every identity-backed entry is downloaded on every check, so checking these
packages requires bandwidth and temporary disk space for their content.
`--recursive` applies the same verification to dependency packages.

Use `--hash-cache-file` (`--hcf`) to speed up repeated checks of legacy
entries by caching file hashes between runs. Identity-backed entries always
verify the downloaded bytes and do not use cached hashes. See
generic parameters for details.

Use `--file-transfer-jobs` (`--ftj`) to control the number of concurrent file
transfers when checking content against a Storage API backend.

For usage examples, see the [Tutorial](../tutorial.md). For CLI options, run `ovpackage check --help`.

## Python API Reference

See the `ovpackage.check_package_content` function docstring for the full Python API reference (signature, parameters, and error handling).
