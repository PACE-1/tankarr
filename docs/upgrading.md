---
description: How Tankarr is released, which Docker image tag to run, how to update safely, back up and roll back.
---

# Upgrading

## Release channels

Tankarr publishes stable releases, temporary branch images for testing pull
requests, and immutable builds. There is no permanent `develop` channel.

| Image tag | Built from | Recommended for |
| --- | --- | --- |
| `latest` | the newest stable release | Most installations |
| `X.Y.Z` (for example `1.2.3`) | that exact release | Pinning a version; updates only when you change the tag |
| `X.Y` | the newest patch of that minor version | Receiving fixes without new features |
| `sha-<commit>` | one exact build | Rolling back, or reproducing a problem |
| `branch-<name>` | a branch with an open pull request | Trying a change before it is merged; removed when the branch is deleted |

All tags are multi-architecture (`linux/amd64`, `linux/arm64`). Release notes
for every stable version are on the
[releases page](https://github.com/Renzodef/tankarr/releases); a `branch-<name>`
image corresponds to an open pull request and disappears with its branch.

Stable versions follow [semantic versioning](https://semver.org): a patch
release (`1.2.3` → `1.2.4`) only fixes problems, a minor release adds features
without breaking existing configurations, and a major release announces
breaking changes in its notes. Before 1.0, minor releases may still contain
breaking changes, always listed in the notes.

## Updating

### Upgrading from v0.9.0 to v0.10.0

Create a configuration/database backup before upgrading. This release adds
persisted source preferences, manual catalogue data, import assignments and
verification metadata. Restore the pre-upgrade backup if you roll back to
v0.9.0.

The retired `TANKARR_SPECIAL_CHAPTERS_OUTSIDE_BOOKS` setting can be removed
from existing configuration. Optional extras do not contribute to automatic
acquisition or main-story completion; official season-opening episodes still
count as main chapters.

OpenID Connect is optional and disabled by default. Enabling it requires an
HTTPS issuer and callback, client credentials and an explicit subject or group
allowlist. Local login remains available. See
[OpenID Connect](configuration.md#openid-connect) for configuration.

### Upgrading to user accounts

Your current login becomes the first administrator and keeps its bookmarks,
reading settings and dismissed alerts. Nothing has to be configured, and an
installation with one login works as before. The database is backed up first;
an older Tankarr cannot open the upgraded one, so restore that backup to go
back. See [Users and roles](configuration.md#users-and-roles).

### Upgrading with comics or English releases in the library

These rules came with the comic work. They apply to new imports and grabs; files
already in the library are not checked again.

- **Language in doubt.** A release that does not say it is English, and whose
  pages show no English to the OCR, is not imported by itself any more. This also
  meets wordless and hand-lettered books. The download is kept and its slot is not
  searched until you use **Confirm the language and import** in **History**, or
  remove the download. See [the OCR language
  audit](how-it-works.md#language-per-release-and-the-ocr-language-audit).
- **Short comics.** An automatic import refuses a comic file with fewer than four
  pages. Import it by hand if it is complete.
- **Deluxe editions.** For a run of one issue, a release whose name goes on after
  the title ("The Deluxe Edition") is another book and is not taken. Add the
  edition as a run of its own, or import it by hand.

### Update the image

```sh
docker compose pull tankarr
docker compose up -d tankarr
```

Tankarr can be restarted at any time: interrupted chapter jobs are queued
again and a torrent or Usenet import resumes with the saved file selection
and manual volume/chapter assignments. It is still
kinder to update while **Activity** shows no import in progress.

After an update the web interface is available within seconds. The container
reports healthy (`/api/ready`) once the library, the download queue and the
deletion recovery have finished their safe startup, which can take several
minutes on a large library.

### Automatic updates

Tools like Watchtower or Diun work with Tankarr. If you use one, follow a
fixed channel (`latest`, or `X.Y` for fixes only) rather than a branch image, and
keep automatic backups enabled.

## Backups

Tankarr writes an application backup bundle automatically, keeps the last
seven (**Settings → Data**, `TANKARR_BACKUP_RETENTION_COUNT`) and can create
one on demand from **System**. A bundle is a ZIP with a consistent SQLite
snapshot, the effective configuration, the library identity and the reader's
chapter index, each member verified by size and SHA-256. Bundles are stored in `/config/backups` unless
`TANKARR_BACKUP_DIRECTORY` points elsewhere.

A bundle contains your integration secrets **unencrypted**: keep it on trusted
storage. It does not contain your library files, the managed Suwayomi runtime
or its extensions; back up the library folder with your usual tools.

Verify and restore a bundle offline into a new, not yet existing directory:

```sh
docker run --rm -v /srv/backups:/backups -v /srv/restore:/restore \
  ghcr.io/renzodef/tankarr:latest \
  python -m tankarr.backups --verify /backups/tankarr-example.zip
docker run --rm -v /srv/backups:/backups -v /srv/restore:/restore \
  ghcr.io/renzodef/tankarr:latest \
  python -m tankarr.backups --restore /backups/tankarr-example.zip --destination /restore/config
```

Then point the `/config` mount at the restored directory. A restored
installation starts in *safe mode*: no worker, monitor, recovery or write
operation runs. App keys are deleted and have to be created again. Check mounts,
jobs and paths on the **System** page and who may sign in on the **Users** page, then
restart with `TANKARR_RESTORED_SAFE_MODE=false`. See
[Operations and safety](operations-safety.md) for the details.

## Rolling back

The database schema only moves forward: a newer version may upgrade it on
its first start. An older image refuses to start with an upgraded database: it
changes nothing and logs both schema versions. That also holds for an upgrade
that was cut off: start the newer version again to finish it, or roll back with
the backup from before it. However often such an upgrade is retried, this backup
stays. To roll back:

1. Stop the container.
2. If the release notes of the version you are leaving mention a database
   change, restore the backup taken before the upgrade (see above). Use the
   image that wrote the backup to restore it: an older one may not know every
   file in the bundle.
3. Start the previous image by its version or `sha-` tag, for example
   `ghcr.io/renzodef/tankarr:1.2.3`.

## Moving from a self-built image

If you built Tankarr yourself before images were published, replace
`build: .` with `image: ghcr.io/renzodef/tankarr:latest` in your Compose file
and run `docker compose pull && docker compose up -d`. Your `/config` and
`/library` folders are used as they are.
