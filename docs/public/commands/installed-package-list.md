# Installed Package List

## Description

Given a top-level ovpackage file, outputs the list of all packages within that top-level package.

Usage::

    ovpackage installed-package-list <top_level_wrapp_file>

This recursively loads all ovpackage files and prints, for each subpackage:

- Package name
- Version
- Install location
- Source repository
- Number of file items

This will pick up both properly installed packages with their dependency recorded and stray ovpackage files
which are present in the folder tree and will only be picked up by the next create command.

For CLI options, run `ovpackage installed-package-list --help`.

## Machine-readable output

Use `--output-format json` (or `--of json`) to write one object with
`format_version`, `packages` and `dependencies` fields to stdout. See
[/inspection-json](../inspection-json.md) for the version 1.0 schema, examples, validation and
compatibility rules. Each package has `name`,
`version`, `wrapp_file_url`, `install_location`, `repository`,
`num_items` and `dependencies` fields. A missing repository is JSON null.
The package list preserves the Python API traversal order and includes the
top-level package unless `--direct-only` is selected.

The top-level `dependencies` array contains the root package's recorded pins;
each package's array contains its own recorded pins. A pin has `package`,
`version`, `relative_destination` and `repository` fields. These are
recorded requirements; the package entries report the discovered versions.
Use `status --of json` to detect content or version drift.

Progress and diagnostics use stderr; no `--progress-report off` workaround
is needed for piped JSON or TSV. `--time` and `--stats` use stderr for
machine-readable formats, and progress is suppressed when stderr is not a
terminal. An empty direct-dependency list has `packages: []`. Exit codes are
0 for success, 1 for unmet prerequisites, 2 for storage failures and 3 for
unexpected failures. Failures do not emit a success JSON object.

## Python API Reference

See the `ovpackage.installed_package_list` function docstring for the full Python API reference (signature, parameters, and error handling).
## Output formats

`--output-format long-tsv` prints a header and tab-separated name, version,
package-file URL, install path, repository, and item count. `tsv` prints the
same data rows without the header. `short` prints package-file URLs and
`normal` prints the human-readable listing. Successful listings exit 0,
including when the workspace contains modified files.
