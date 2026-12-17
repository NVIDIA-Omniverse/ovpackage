# List-repo

## Description

Takes a repository URL and returns a list of all packages and all versions that are stored there.

You can list the packages available in a repository using the `list-repo` command. This shows all known packages
with the list of the versions present in the repository.

The output displays one line per package with all available versions listed after the package name.

## Machine-readable output

Use `--output-format json` (or `--of json`) to write one JSON object to
stdout with `format_version` and a `packages` array of objects containing
`package_url` and `versions`. See [/inspection-json](../inspection-json.md) for the version 1.0
schema, examples, validation and compatibility rules.
Packages and their version strings are sorted lexically. An existing empty
repository returns an empty `packages` array; a missing repository is an error.
Progress and diagnostics use stderr. With JSON output, `--time` and
`--stats` also use stderr, so stdout can be piped directly to a JSON parser.
Exit codes remain 0 for success, 1 for unmet prerequisites, 2 for storage
failures, and 3 for unexpected failures. Failed commands do not emit a success
JSON object; inspect the exit code and stderr.

For usage examples, see the [Tutorial](../tutorial.md). For CLI options, run `ovpackage list-repo --help`.

## Python API Reference

See the `ovpackage.list_repo` function docstring for the full Python API reference (signature, parameters, and error handling).
