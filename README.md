# km-push

A School OS external adapter for Konica Minolta bizhub printers (tested with 300i, 360i and C360i). It reads the
per-user print, copy and scan counters through Web Connection and pushes them to School OS's `core.printers`
function over HTTPS. It runs from a systemd timer on a host that can reach the printers; Python 3.8+, standard library
only. It is installed, updated and rolled back by [sos-adapter](https://github.com/digiszter/sos-adapter) from this
repository's signed releases (adapter type `konica-minolta.printers`).

## How it works

For each printer in `KM_PRINTERS` it logs in to Web Connection as administrator, reads the user list with its
counters and logs out. It only reads; one printer's failure does not stop the others. The printer allows one admin
session at a time, so a run fails for a printer while someone else is logged in as administrator.

Each reading becomes one message: `device`, `model`, `occurred_at`, `snapshot: full`, `unit: pages`, and per account
`print`, `copy` and `scan` (black = `Bw`; colour = `FullColor` + `MonoColor` + `BiColor`; scan = `DocumentReadTotal`).
A counter the printer does not report is omitted, never sent as 0. A user without counters makes the snapshot
`partial` (with an alert). Counters are cumulative; School OS computes the differences.

The device id identifies a printer in School OS. `KM_PRINTERS` takes `address` or `device-id=address`; keep the
device id when an address changes (`printer-1=192.0.2.110`).

## Settings

`/etc/sos-adapter/instances/<instance>/env` (root, 600), created by sos-adapter from `km-push.env.example`:

| Variable | Meaning |
|---|---|
| `KM_PRINTERS` | `address` or `device-id=address`, separated by `\|` |
| `KM_ADMIN_PASSWORD` | the Web Connection administrator password |
| `DIGISZTER_URL` | the School OS address; `https://` only, redirects are never followed |
| `SOS_INSTANCE`, `SOS_TOKEN` | the School OS binding instance (`km`) and its own secret |
| `SOS_URL` | another School OS address for the binding than `DIGISZTER_URL` (optional) |
| `KM_SPOOL_MAX_ITEMS`, `KM_SPOOL_MAX_BYTES`, `KM_SPOOL_MAX_AGE_DAYS` | spool limits (200 items, 50 MiB, 45 days) |
| `KM_SEND_ATTEMPTS`, `KM_MAX_WAIT` | attempts per message per run (3), longest wait between them (120 s) |

The output contains counts, device ids, message ids and outcomes, never a password or token.

## Spool and alerts

With the `integration` target every reading is written to the spool (`/var/lib/sos-adapter-<instance>/spool/`, atomic
write) before it is sent, and deleted only after an `accepted` or `duplicate` answer. Message ids are stable, so a
resend is always safe.

- `503`, `429`, `5xx`, no answer or `transient`: retried with backoff, honouring `Retry-After`; a longer wait
  (`hold.json`) is kept until the next run after it.
- An acknowledgement for another message id, `400`, `401`, `403`, `404`, `413` or a redirect: nothing is deleted,
  sending stops, alert.
- `permanent` or `uncertain`, or an item older than `KM_SPOOL_MAX_AGE_DAYS`: moved to `failed/` with a `.reason` file.
  Move it back to `spool/` after fixing the cause, or delete it if it must not be sent.
- A full spool or disk loses only that run's reading; the next run reads the cumulative totals again.

Every alert is an `ALERT:` line in the journal, exit code 1 (the unit becomes `failed`) and an entry in
`status.json`.

## Install

The host's deployment manifest pins the instance (see sos-adapter's README for the bootstrap and trust anchors):

```yaml
instances:
  counters:
    adapter: konica-minolta.printers
    binding: core.printers/<binding instance>
    repository: digiszter/adapter-konica-minolta
    version: X.Y.Z
    digest: sha256:<sha256 of km-push-X.Y.Z.tar.gz>
```

```sh
sos-adapter counters install
sudoedit /etc/sos-adapter/instances/counters/env
sos-adapter counters install          # settings complete: the timer is enabled
sos-adapter counters validate
systemctl start sos-counters_km-push.service && sos-adapter counters logs -n 20
```

The timer runs at 12:15, 21:15 and 23:15; change it with a drop-in (`systemctl edit sos-<instance>_km-push.timer`).
Updates and rollbacks: `sos-adapter <instance> update plan | update apply | rollback`.

Manual commands (`--status`, `--flush`, `--dry-run`, `--import`) run as the unit's user:

```sh
i=counters
systemd-run --wait --pipe -p EnvironmentFile=/etc/sos-adapter/instances/$i/env -p DynamicUser=yes -p User=sos-$i \
  -p StateDirectory=sos-adapter-$i python3 /opt/sos-adapter/adapters/$i/current/km-push.py --status
```

`--import - --printer <device> < <export>.txt` sends a Web Connection user counter export (UTF-16 TSV) as a snapshot of
its own time, e.g. opening values before the first run.

## School OS side

Bind the adapter in the School OS settings with its own secret, check the settings, then set `SOS_INSTANCE` and
`SOS_TOKEN` in the adapter's env:

```yaml
adapters:
  core:
    printers:
      <binding instance>:
        enabled: true
        transport: https
        provider: konica_minolta.km_push
        credentials: [{secret: <secret name>}]
```

`core.printers` is the adapter's only target. To go back to an earlier 3.x release, use sos-adapter's rollback; the
spool and the settings stay. A release before 3.0 is another adapter type and sends to the function's earlier name: it
goes back as a type change (CHANGELOG.md, 3.0.0), and only to a School OS that still knows that name.

## Compatibility

km-push 3.x needs sos-adapter ≥ 0.1.4 and < 1.0.0, and speaks `core.printers` 1.0 (later 1.x versions accept it).
The adapter follows Semantic Versioning. 3.0 keeps the messages, the state format and the settings of 2.x; what
changed is the function's name and the adapter type (CHANGELOG.md, 3.0.0).

## Releases

No version is written by hand: a checkout carries none (`version` and `check.expect` in `adapter.yaml` and `VERSION`
in `km-push.py` hold the placeholder 0.0.0), the published releases and their tags `vX.Y.Z` hold them. Once CI has
passed on a push to `main`, `.github/workflows/release.yml` (`tools/release.py`, the adapter template's release)
releases the commit when a **release input** changed since the last published release:

| | |
|---|---|
| a release input (releases) | `adapter.yaml` and the files it lists (`km-push.py`, its units, the settings' example, the licence), the packaging (`tools/package.py`); the version lines are read as the placeholder |
| not one (releases nothing) | `README.md` and `CHANGELOG.md` (they ship, as the package's documentation: the next release carries them), `tests/`, `ci.sh`, `.github/`, `renovate.json`, `tools/release.py` |

The adapter has no dependency of its own (Python's standard library only) and no lock file: what Renovate updates
(the CI's actions) is CI only and releases nothing.

The version is the last one raised by the [Conventional Commits](https://www.conventionalcommits.org) of the commits
that changed an input, so the commit's type is the change's Semantic Versioning class and reviewed with it: a breaking
change (`feat!:`, `fix!:`, or a `BREAKING CHANGE:` footer) raises the major, `feat` the minor, anything else the patch.
A breaking change is what needs the installation to act: a renamed or a new required setting, another function or
contract major, a state format an old release cannot read, another adapter type. `adapter.yaml` sets a floor: a new
required setting, a state format one side cannot read, a function dropped or of another major is a breaking change
whatever the commits say, and `./ci.sh` fails on the pull request until a commit declares it. A file of the program
`adapter.yaml` does not list (a Python file at the top, or a file of the repository `km-push.py` imports) would be left
out of the package: `./ci.sh`, the build and the release run fail on it until it is listed. `./ci.sh` prints what
merging the checkout's HEAD releases (`tools/release.py plan`). Several changes released together are one pull request
(or merges in a row: a run releases everything merged before it).

The release, in one run at a time: the package (`tools/package.py`: a reproducible archive of `adapter.yaml` and the
files it lists, the version written into its three places, `CHANGELOG.md` with the new entry generated from the
commits), `SHA256SUMS` signed with the release key (an SSH key, namespace `file`, principal
`release@adapter-konica-minolta`; its only copy is the `RELEASE_SIGNING_KEY` secret, its public half is
`allowed_signers`), a draft GitHub Release with `km-push-X.Y.Z.tar.gz`, `SHA256SUMS` and `SHA256SUMS.sig`, the files
downloaded and compared, then the release published (GitHub makes the tag `vX.Y.Z` on the commit only then),
downloaded and compared once more, the tag checked. A run that stopped half way leaves at most a draft, which the next
run (a rerun, the next push, the daily run) deletes before it makes the release. Every run first downloads the last
published release and checks it (the signature, the digest, and for a release made this way the archive's files
against its commit's), so a run stopped after publishing leaves nothing unchecked. A version is released once: one
whose tag exists (a tag pushed by hand too) is never made again, and a published release is never changed (the
repository's immutable releases are on). A commit that needs a release but whose CI failed fails the release run.
The entries of 3.0.0 and before were written by hand; those after it are generated. Check a release by hand:

```sh
gh release download vX.Y.Z -R digiszter/adapter-konica-minolta -D km-push-X.Y.Z && cd km-push-X.Y.Z
ssh-keygen -Y verify -f allowed_signers -I release@adapter-konica-minolta -n file -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check --strict SHA256SUMS
```

## Development

`./ci.sh` runs the tests against a fake printer and a fake School OS (targets, mapping, spool, outages, refusals,
limits, import, no secrets in output, package manifest and units) and of the release tools, and prints the release
plan (README.md, "Releases"). With `SOS_ADAPTER=<path to sos-adapter>` it also validates the manifest and rendered
units with sos-adapter.
`tests/fixtures/host-fixture.json` holds the messages for one synthetic reading; regenerate it with
`KM_UPDATE_FIXTURES=1 ./ci.sh`.

## Licence

Copyright 2026 Frank Tamás. Licensed under the Apache License, Version 2.0 (`LICENSE`).
