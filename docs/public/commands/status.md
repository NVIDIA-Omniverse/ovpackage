# Status

## Description

Given the URL for a top level ovpackage file, return an ordered list of packages that are dirty, and a map of ovpackage file to the list of detailed status entries found in that subpackage.

To help detect issues of a modified folder content, the status command can be used to compare the content of an installed
folder with the originally installed content. This checks if an installed package with all its subpackages is unmodified.

For usage examples, see the [Tutorial](../tutorial.md). For CLI options, run `ovpackage status --help`.

## Machine-readable output

Use `--output-format json` (or `--of json`) for a versioned document with
`format_version`, `clean`, `dirty_packages` and `issues` fields. See
[/inspection-json](../inspection-json.md) for the version 1.0 schema, examples, validation and
compatibility rules. An unchanged workspace has `clean: true` and empty arrays.
Modified workspaces set `clean` to false, list dirty package-file URLs, and
include issue objects with `package_name`, `absolute_wrapp_file_path`,
`status_message` and `status_item_type` fields. The latter contains the
machine-readable status type described below; messages are human-readable.

JSON stdout contains only the result, including when differences return exit
code 1. Progress, diagnostics, `--time` and `--stats` use stderr for JSON,
TSV and short output. Progress is suppressed when stderr is not a terminal.
Exit codes are 0 for clean, 1 for differences or unmet prerequisites, 2 for
storage failures and 3 for unexpected failures. A failed analysis emits no
success JSON object; distinguish it from differences using stderr and the
presence of a result.

### Return Value

The `status` function returns a tuple of:

1. `List[str]` - Ordered list of ovpackage file URLs for packages that are dirty
2. `Dict[str, List[PackageStatusItem]]` - Map of ovpackage file URL to detailed status entries

Each `PackageStatusItem` contains:

- `package_name`: Name of the package
- `absolute_wrapp_file_path`: Location of the package file
- `status_message`: Human-readable description of the issue
- `status_item_type`: One of the `PackageStatusItemType` values

## Python API Reference

See the `ovpackage.status` function docstring for the full Python API reference (signature, parameters, and error handling).
### Output formats

`--output-format long-tsv` (like `tsv`) prints a header followed by
tab-separated package name, error type, description, and package-file URL for
each modification. `normal` prints a summary table and `short` prints dirty
package-file URLs. A clean workspace exits 0; modifications exit 1 in every
format. Clean workspaces produce no rows in the tab-separated formats.
