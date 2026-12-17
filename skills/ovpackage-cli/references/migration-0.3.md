# ovpackage 0.2.1 to 0.3.0 migration

Use this checklist for the public ovpackage release boundary. These are public ovpackage distribution versions, not content package versions; other distributions may use different release numbers. The previous public tag is `0.2.1`; the `0.2.0` changelog section is not a public checkout tag. Check each caller's installed version and command help before prescribing commands.

## Before upgrading

- Inventory every reader, including CI, Python integrations, mirrors and offline consumers. ovpackage 0.3.0 writes package/catalog format **6.0** and copy-patch format **3.0**; 0.2.1 and earlier cannot consume those outputs. Storage-core manifest wire format remains **1.0** and is a separate compatibility boundary.
- Preserve the old environment and compatible package/catalog/patch artifacts, including dependencies, for rollback. Downgrading the executable does not convert new-format outputs. Do not edit format fields or overwrite published versions to make them appear compatible.
- Enable S3 bucket or Azure blob versioning before writing and cataloging content, and retain referenced versions for the package lifetime. Enabling versioning later does not upgrade existing ETag-only catalog identities. S3 readers of recorded `versionId` identities also need `s3:GetObjectVersion`.

## Roll out readers before writers

1. Install the target release in an isolated environment with the required backend extras. Record its version, configuration and authentication method without recording secrets.
2. Validate existing packages with the upgraded reader in a fresh destination; run integrity checks and exercise the actual mirror/offline and Python integration paths. Keep Python operations inside `ContextManager`.
3. Upgrade every required consumer before introducing 0.3.0 outputs. If a consumer must stay on 0.2.1, continue serving retained compatible artifacts; do not send it new 6.0 catalogs or 3.0 copy patches.
4. Publish only a disposable test package first, verify it with each upgraded consumer, and switch production writers only after the required workflows pass. Preserve the compatible artifacts until rollback is no longer required.

## Recover without changing the recorded content

| Failure | Diagnose and recover |
| --- | --- |
| Recorded resource identity cannot be read | Identify the backend and recorded version/ETag; distinguish permission denial from a missing retained version or ETag mismatch. Restore authorized access to the exact recorded identity when it still exists. If it cannot be recovered, stop and arrange publication of a new version from verified content. Never substitute the mutable source path or silently recatalog a published version. |
| S3 version-qualified access denied | Verify the reader has `s3:GetObjectVersion` for the referenced objects, in addition to its ordinary object-read permissions. Retry the same recorded identity after access is corrected. |
| ETag mismatch after a metadata or property update | S3/Azure metadata changes can invalidate ETag-only identities without changing file bytes. Enabling versioning now does not repair that identity. Treat the catalog read as failed; do not bypass its identity check. |
| Legacy `build-manifest` identity reconstruction fails | Reconstruction is on by default: it reads through a newly observed identity and verifies bytes against recorded hashes and sizes when present. It may download all legacy files, including dependencies. Missing hashes, changed bytes or unavailable content cause failure; it does not rewrite the published catalog. Recover the original verifiable content/access or stop. `--no-recalculate-identities` / `recalculate_identities=False` requires already-recorded identities; it is not a bypass. |
| Manifest requested for local files | Every file needs a durable identity. Local-file manifests are unsupported; neither recalculation nor `--minimal-format` / `minimal_format=True` removes that requirement. Use a backend supported by the manifest API, or use package versions and integrity checks without claiming a storage-core manifest. |

After correcting access, retry the original read and integrity check. After publishing replacement content, verify the new version in a fresh destination and update consumers deliberately. A rollback must select both the preserved environment and its compatible artifacts.

Sources: [ovpackage 0.3.0 release notes](https://github.com/NVIDIA-Omniverse/ovpackage/blob/be85533cc6366b1e15e9f7eeeeb672ca145245d5/docs/public/changes.md), `docs/public/storage.md` (catalog identities, version retention and S3 consumer permissions), and `docs/public/api.md` (manifest format and reconstruction).
