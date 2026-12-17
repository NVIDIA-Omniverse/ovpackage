Ls
==

## Description

Given a URL, `ls` lists its direct children. Add `--recursive` to include
nested entries. It supports shell-style glob pattern matching
(e.g., `*.usd`, `**/*.png`).

Multiple patterns can be provided; if none are given, all entries are listed.

## File Hashes

Use `--with-hash` (Python: `with_hash=True`) to populate each listed file's
hash. For local files, ovpackage reads the file contents and calculates the same
`sha-256-flat;1048576;...` hash used by catalogs. For remote storage, ovpackage
uses hashes supplied by the backend, fetching missing listing hashes with an
additional stat request. The operation fails if a requested file hash cannot
be obtained. Folders have no content hash (`None` in Python).

Only files selected by the listing options are hashed. For example:

```bash

ovpackage ls src --with-hash --output-format long-tsv

```
## Output Formats

`--output-format tsv` writes two tab-separated columns, base URL and relative
path, without hashes. This format is intended for `catalog --file-list` input.

`--output-format long-tsv` writes the same columns as the normal console
output as tab-separated values: Modified, Type, Size, URL, Hash, and Version.

For CLI options, run `ovpackage ls --help`.

## Python API Reference

See the `ovpackage.ls` function docstring for the full Python API reference (signature, parameters, and error handling).
