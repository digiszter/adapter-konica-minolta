# km-push

A School OS external adapter for Konica Minolta bizhub printers (tested with 300i, 360i and C360i). It reads the
per-user print, copy and scan counters through Web Connection and pushes them to School OS's `core.printers`
function over HTTPS. It runs from a systemd timer on a host that can reach the printers; Python 3.8+, standard library
only. [sos-adapter](https://github.com/digiszter/sos-adapter) installs, updates and rolls it back from this
repository's signed releases (adapter type `konica-minolta.printers`).

## How it works

For each printer in `KM_PRINTERS` it logs in to Web Connection as administrator, reads the user list with its
counters and logs out. It only reads; one printer's failure does not stop the others. The printer allows one admin
session at a time, so reading a printer fails while someone else is logged in to it as administrator.

Each reading is one message: `device`, `model`, `occurred_at`, `snapshot: full`, `unit: pages`, and per account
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

Every reading is written to the spool (`/var/lib/sos-adapter-<instance>/spool/`, atomic write) before it is sent, and
deleted only after an `accepted` or `duplicate` answer. Message ids are stable, so a resend is always safe.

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
Updates and rollbacks: `sos-adapter <instance> update plan | update apply | rollback`; the spool and the settings
stay.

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

## Compatibility

km-push needs sos-adapter ≥ 0.1.4 and < 1.0.0 and speaks `core.printers` 1.0 (`adapter.yaml`, `compatibility`). It
follows Semantic Versioning.

## Releases

Releases are automatic; a checkout carries the placeholder version 0.0.0. Once CI passes on a push to `main`,
`.github/workflows/release.yml` (`tools/release.py`) releases the commit if a release input changed: `adapter.yaml`,
the files it lists, or `tools/package.py`. README, CHANGELOG, tests and CI changes release nothing.

The version comes from the [Conventional Commits](https://www.conventionalcommits.org) of the changed inputs: a
breaking change (`feat!:`, `fix!:`, `BREAKING CHANGE:`) raises the major, `feat` the minor, anything else the patch.
`adapter.yaml` sets a floor: a new required setting, an unreadable state format or another function major is breaking.
`./ci.sh` prints the plan and fails if the commits declare less, or if the program has a file `adapter.yaml` does not
list.

A release holds `km-push-X.Y.Z.tar.gz` (reproducible, built by `tools/package.py`), `SHA256SUMS` and
`SHA256SUMS.sig`, signed with the `RELEASE_SIGNING_KEY` secret (SSH key, namespace `file`); `allowed_signers` holds its
one public key. A published release is never changed or remade. It is tagged `X.Y.Z`; releases up to 3.0.2 keep their
`vX.Y.Z` tags, which count the same.

`tools/release.py` and `tools/package.py` are the [adapter template](https://github.com/digiszter/adapter-template)'s,
with one difference: two error messages of `tools/release.py` (the keys of `allowed_signers`, the missing
`RELEASE_SIGNING_KEY`) point to this section, as this repository has no `docs/new-adapter.md`.

Verify a release from a checkout:

```sh
gh release download X.Y.Z -R digiszter/adapter-konica-minolta -D km-push-X.Y.Z && cd km-push-X.Y.Z
ssh-keygen -Y verify -f ../allowed_signers -I release@adapter-konica-minolta -n file -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check --strict SHA256SUMS
```

## Development

```sh
./ci.sh                                 # tests, host fixture and its schema, release plan
./ci.sh dist DIR [VERSION]              # the same, then the release package in DIR
KM_UPDATE_FIXTURES=1 ./ci.sh            # regenerate tests/fixtures/host-fixture.json
SOS_ADAPTER=<path to sos-adapter> ./ci.sh   # also validate the manifest and units with sos-adapter
SOS_ADAPTER=$(python3 tests/trial/sos_adapter.py DIR) ./ci.sh   # the same with the pinned sos-adapter, as CI does
```

The tests run against a fake printer and a fake School OS on the loopback; no real printer or credential is needed.

`tests/fixtures/host-fixture.json` holds the messages the adapter sends for synthetic readings. `tests/test_contract.py`
checks them against the published schema of `core.printers` 1.0, kept unchanged from the
[integration contract](https://github.com/digiszter/integration-contract) 1.1.5
(`tests/fixtures/core.printers-1.0.schema.json`), so CI fails, and nothing is released, when a message no longer
follows it.

## Licence

Apache License, Version 2.0 (`LICENSE`).
