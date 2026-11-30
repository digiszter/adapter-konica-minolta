# km-push: the Konica Minolta print counter adapter of School OS

A vendor adapter of School OS (D-24): it reads the per-user counters of Konica Minolta bizhub printers and pushes them
to School OS. It is not part of the School OS product: it runs on a machine of the school LAN (the server does not reach
the printers), from a systemd timer, Python 3.8+ with the standard library only. The function it feeds, its rules and
its schema belong to School OS: `core.print_counters`, `docs/sos/PRINT-COUNTERS.md` in the School OS repository. It uses
nothing of School OS but that documented HTTPS contract, and School OS needs nothing of this repository: it keeps a
pinned copy of the host fixture (`tests/fixtures/host-fixture.json`) for its own host test.

This repository is the adapter's only source: its version (`VERSION`, `CHANGELOG.md`), its tests and check (`ci.sh`),
its CI and its signed releases. It is the reference for the later external adapters of School OS.

## What it does

For each printer in `KM_PRINTERS` it logs in to Web Connection as administrator, reads the user list with the counters,
and logs out (one admin session at a time: a run fails for that printer only if someone is logged in as administrator).
It only reads the printers, once per run. One printer's failure never stops the others. Two targets (`KM_TARGET`):

| | `legacy` (default) | `integration` |
|---|---|---|
| Endpoint | `POST /api/nyomtatok/szamlalok` | `POST /api/integration/v1/core.print_counters/<SOS_INSTANCE>` |
| Credential | `X-Digiszter-Token`: `DIGISZTER_TOKEN` (the School OS setting `integrations.printers.token`, shared) | `X-Integration-Token`: `SOS_TOKEN`, the binding's own secret |
| Body | the printer's raw counter lists, School OS maps them | one message per reading: `device`, `model`, `snapshot: full`, `unit: pages`, per account `print`/`copy`/`scan` |
| Time | the day of arrival | `occurred_at`: the time of the reading with its offset; School OS takes the school day from it, so a late send keeps the original day |
| School OS down | that run's snapshot is lost (the counters are cumulative: the next run has the totals) | kept in the spool, sent by a later run; nothing is deleted before the acknowledgement |
| Alert | exit code 1, the error on stderr | exit code 1, `ALERT:` lines on stderr, `status.json` |

The values are the same on both targets: print and copy black = `Bw`, colour = `FullColor` + `MonoColor` + `BiColor`
(the large sizes are part of them), scan = `DocumentReadTotal`. A counter list the printer does not give is sent as
unknown (left out), never as 0. A user without a counter block is left out and that reading is sent as a partial
snapshot (with an alert), so a reading gap never drops an account. A counter that went down (reset, a new machine) is
sent as read; a day without a run has no reading: nothing is filled in.

The device id is how School OS knows a printer (its history, its name, the pairing): `KM_PRINTERS` takes an address, or
`device-id=address`. The id defaults to the address, as the legacy push has always named the printers: keep it at a
cutover, and keep it when an address changes (`192.0.2.10=192.0.2.110`).

## Compatibility

| km-push | Target | School OS side | School OS version |
|---|---|---|---|
| 1.0.x | `legacy` | `/api/nyomtatok/szamlalok` (the legacy endpoint) | every version since the printers' counters (2026-10-05) |
| 1.0.x | `integration` | `core.print_counters` 1.0 (`config/integration_functions.php`), the D-24 envelope 1.0 | the commit that added the function (#1939, PR #1963) and later, until a major version of the function |
| 0.x | `legacy` only | as above | as above |

A new minor version of `core.print_counters` (1.1, …) keeps working: the adapter sends `version: "1.0"`. The adapter's
own version follows Semantic Versioning: a patch for fixes, a minor for new optional settings, a major for a changed
default or a removed setting.

## Settings

`/etc/digiszter-km.env` (root, mode 600; `km-push.env.example`):

| Variable | Target | |
|---|---|---|
| `KM_TARGET` | both | `legacy` (default) or `integration` |
| `KM_PRINTERS` | both | `address` or `device-id=address`, separated by `\|` |
| `KM_ADMIN_PASSWORD` | both | the Web Connection administrator password |
| `DIGISZTER_URL` | both | the School OS address, `https://` only: an `http://` one is a settings error, and a redirect is never followed (a token never goes out unencrypted or to another address) |
| `DIGISZTER_TOKEN` | legacy | the shared legacy token |
| `SOS_INSTANCE`, `SOS_TOKEN` | integration | the binding's instance (default `km`) and its own secret; `SOS_URL` if another address |
| `KM_SPOOL_MAX_ITEMS`, `KM_SPOOL_MAX_BYTES`, `KM_SPOOL_MAX_AGE_DAYS` | integration | the spool's limits: 200 items, 50 MiB, 45 days |
| `KM_SEND_ATTEMPTS`, `KM_MAX_WAIT` | integration | attempts per message in one run (3) and the longest wait between two (120 s) |

The adapter prints counts, device ids, message ids and outcomes; never a password or a token. The spool holds what
School OS gets: the device, the account ids, their e-mail addresses on the printer and the counters.

## Spool and alerts (integration)

- Every reading is written to `/var/lib/km-push/spool/` before it is sent: a temporary file, `fsync`, rename, `fsync`
  of the directory. A half-written file is never sent (a leftover `.tmp` is removed at the next start).
- The spool is sent oldest first, one message per request. `accepted` or `duplicate`: the file is deleted. A message
  keeps its id, so resending is always safe: one the host already took (the acknowledgement was lost) is a `duplicate`.
- No answer, `503`, `429`, `5xx` or the outcome `transient`: up to `KM_SEND_ATTEMPTS` attempts with a doubling wait
  (10 s, 20 s, …), the host's `Retry-After` honoured; a wait over `KM_MAX_WAIT` (a maintenance or a restore asks for
  300 s) ends the sending of this run. Everything stays for the next run.
- The host's wait is kept (`/var/lib/km-push/hold.json`, `hold_until` in `status.json`): a run before that time reads
  and spools, but does not ask the host (alert); the first answer of the host after it clears the wait.
- An answer that acknowledges another message id than the one sent is not the contract's: nothing is deleted, the
  sending stops, alert (the resend is a `duplicate` if the host had taken it).
- `401`, `403`, `404`, `413`, `400`, a redirect: a setting or the binding is wrong (credential, instance, size, address): nothing is deleted,
  the sending stops, alert.
- The outcome `permanent` or `uncertain` (e.g. a reading from the future: the machine's clock is ahead): the file moves
  to `/var/lib/km-push/failed/` with a `.reason` file, alert.
- A full spool (`KM_SPOOL_MAX_ITEMS`, `KM_SPOOL_MAX_BYTES`) refuses the new reading, a full disk loses it: alert, and
  no unsent reading is deleted for it. The next run reads the printer again: the totals are not lost, only that run's
  reading.
- An item older than `KM_SPOOL_MAX_AGE_DAYS` (counted from its writing) moves to `failed/` instead of being sent.

Every alert is an `ALERT:` line on stderr (in the journal), the exit code 1 (the unit is `failed`: an `OnFailure=` of the
installation can notify) and a line of `status.json`. Items in `failed/` keep alerting on every run until the operator
acts.

**Failed items.** `sudo ls /var/lib/km-push/failed/` and `sudo cat /var/lib/km-push/failed/*.reason`. After fixing the
cause, move an item back to send it again (`sudo mv /var/lib/km-push/failed/<name>.json /var/lib/km-push/spool/`); delete
it, with its `.reason`, only if it must not reach School OS.

## Install, upgrade, rollback

A LAN machine installs only from a published, signed release package (`km-push-X.Y.Z.tar.gz`): no source checkout, no
build. The installer (`install.sh` in the package, then `/usr/local/sbin/km-push-install`) keeps the program apart from
everything that is the installation's:

| What | Where | Written by the installer |
|---|---|---|
| the program, one directory per version | `/opt/km-push/releases/X.Y.Z/` (`current`, `previous`: links) | once per version, never changed after |
| the command | `/usr/local/bin/km-push.py` → `/opt/km-push/current/km-push.py` | a link |
| the service | `/etc/systemd/system/km-push.service` | the active version's own unit |
| the schedule | `/etc/systemd/system/km-push.timer` (or its drop-ins) | only if there is none: a local timer is never replaced |
| the settings and secrets | `/etc/digiszter-km.env` (root, 600) | only if there is none (the example, timer not enabled) |
| the release trust anchor | `/etc/km-push/allowed_signers` (root, 644) | never: the operator places it from this repository |
| the download token | `/etc/km-push/github-token` (root, 600) | never |
| the spool, `failed/`, `status.json`, `hold.json` | `/var/lib/km-push/` (systemd's state directory, the unit's own user) | never |

Every command can be run again: a version already installed is left as it is (a package that differs from an installed
version of the same number is refused), the active version is not switched again, `daemon-reload` runs only when a unit
changed.

### The download right

The repository is private. The LAN machine reads its releases with a fine-grained personal access token that can only
read this repository: resource owner the organisation, *Only select repositories*: this one, permission *Contents:
Read-only* (the release assets need nothing more), an expiry date. It cannot write anywhere, and it is the only GitHub
credential on the machine. Put it in place:

```sh
sudo install -d -m 755 /etc/km-push
sudo sh -c 'umask 077; cat > /etc/km-push/github-token'   # paste the token, Enter, Ctrl-D
```

Without a token (or when the machine must not reach GitHub) download the three files of the release elsewhere
(`gh release download vX.Y.Z -R digiszter/adapter-konica-minolta`), copy them to the machine, and install them with
`km-push-install install DIR` (below): the same verification runs there.

### The trust anchor

`allowed_signers` of this repository names the release key. Copy it to the machine once, from the repository (never
from a release: a package cannot vouch for itself), and compare the key's fingerprint with the one below:

```sh
sudo install -d -m 755 /etc/km-push
sudo install -m 644 allowed_signers /etc/km-push/allowed_signers
awk '{print $3, $4}' /etc/km-push/allowed_signers | ssh-keygen -lf -   # SHA256:sbb7fbkRf7G1sYc5YE5M7swvYGK3uu4xLTtLxvdGzRo
```

### First install or upgrade

The installer never installs what the trust anchor has not signed: `install` checks `SHA256SUMS.sig` and `SHA256SUMS`
itself and installs the files of the verified archive. A failed check stops it before anything changes.

With the token and the trust anchor in place, once the installer is there (1.0.1 or later):

```sh
sudo km-push-install fetch X.Y.Z     # download, verify (signature, checksums), install, activate
sudo km-push-install status
```

Without the token: download the three files of the release elsewhere, copy them to the machine into a new, empty
directory, and let the installed installer verify and install them:

```sh
sudo km-push-install install /path/to/that/directory
```

The first time (no installer on the machine, or an installer before 1.0.1): in that directory, one command chain, so a
failed verification stops it (the installer then checks the same files once more):

```sh
ssh-keygen -Y verify -f /etc/km-push/allowed_signers -I release@adapter-konica-minolta -n file \
    -s SHA256SUMS.sig < SHA256SUMS \
  && sha256sum --check --strict SHA256SUMS \
  && tar xzf km-push-X.Y.Z.tar.gz \
  && sudo sh km-push-X.Y.Z/install.sh
```

On a machine without the adapter, the installer puts the example settings in `/etc/digiszter-km.env` and installs the
timer, but does not enable it: fill in the settings ("Settings"), then `sudo systemctl enable --now km-push.timer`.

An upgrade keeps the settings, the timer and its schedule, the spool, and the former version (for a rollback). From
0.x (a plain `/usr/local/bin/km-push.py`), the old script and its unit file become the installed version `0.x`. The
environment file stays as it is: without `KM_TARGET` the target is `legacy`, the same requests as before.

Check after an install: `sudo systemctl start km-push.service; journalctl -u km-push -n 20` ("…: N users stored" per
printer on the legacy target, `accepted` on the integration target) and `km-push-install status`. A manual command runs
as the unit's own user, with its settings and its state directory:

```sh
sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/digiszter-km.env -p DynamicUser=yes -p User=km-push \
  -p StateDirectory=km-push python3 /usr/local/bin/km-push.py --status    # or --flush, --dry-run
```

### Rollback

```sh
sudo km-push-install activate previous    # or a version: km-push-install activate 0.x
sudo km-push-install activate X.Y.Z       # forward again
```

It switches the program and its unit, nothing else: the settings, the timer and the spool stay. A version that can no
longer read the settings (a newer setting it does not know is ignored; a target it does not know is a settings error)
fails the run, alerting, and loses nothing: the spool waits for the next version.

## Cutover to `core.print_counters`

The order matters: School OS first, then the adapter.

1. School OS: a secret file for the adapter (its own, never the entry system's or the legacy token) and the binding in
   the settings, then the settings check:

   ```yaml
   adapters:
     core:
       print_counters:
         km:
           enabled: true
           transport: https
           provider: konica_minolta.km_push
           credentials: [{secret: print_counters_km_token}]
           networks: [192.0.2.0/24]   # the LAN machine's network, if its address is fixed
   ```

2. The adapter: in `/etc/digiszter-km.env` set `KM_TARGET=integration`, `SOS_INSTANCE=km`, `SOS_TOKEN=<the secret>`; keep
   `DIGISZTER_TOKEN` for a rollback. Then `sudo systemctl start km-push.service` and `journalctl -u km-push`: one
   `km:<device>:<time>: accepted` per printer, `sent: N accepted`.
3. School OS, Admin → Nyomtatók: the printers' last data is the run's time. From the first accepted reading the printer
   belongs to the instance: the legacy endpoint answers `400` for it while the binding is on.

Done in the wrong order: an adapter switched before the binding gets `404` (alert, every reading kept in the spool, sent
once the binding is on); a binding without the adapter switched changes nothing.

## Rollback to the legacy endpoint

1. Send what the spool holds, if School OS takes it (`--flush` through `systemd-run`, as `--status` above).
2. School OS: switch the binding off (`enabled: false`). From then on the legacy push takes the printers back.
3. The adapter: `KM_TARGET=legacy` in `/etc/digiszter-km.env`; the next run uses the legacy endpoint.

What stays in the spool after a rollback is sent at the next cutover (a reading older than the newer ones of its day
changes nothing in School OS). In the wrong order (the adapter first) the legacy push gets `400` for the printers while
the binding is on: the run fails, the next one after step 2 works.

## A starting point (an export)

Web Connection can export the user counters (Administrator → User Auth/Account Track → User Counter → export:
`<model>_<serial>_UC_<date>.txt`, UTF-16 TSV). Such a file can be sent as that day's snapshot, e.g. the month's opening
values from before the first run. With the integration target it keeps the export's own day and time, and the same file
loaded twice is a duplicate:

```sh
sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/digiszter-km.env -p DynamicUser=yes -p User=km-push \
  -p StateDirectory=km-push python3 /usr/local/bin/km-push.py --import - --printer 192.0.2.10 < 360i_SERIAL_UC_20260930.txt
```

## Backup and restore

What the LAN machine keeps for the adapter, for its own backup: `/etc/digiszter-km.env` (secrets), the two unit files and
the timer's drop-ins, `/etc/km-push/` (the trust anchor, the download token), `/var/lib/km-push/` (the spool, `failed/`,
`status.json`, `hold.json`). The program itself is the release package. Nothing of it is in the School OS backup. While School OS is in maintenance or restore mode it answers `503` with `Retry-After`: the readings stay in the
spool and go after the reopening; one the restored School OS already had is a `duplicate`, an older one changes nothing.

## Read path (bizhub 300i/360i/C360i, Web Connection `/wcd/`)

- login: `GET index.html`, then `POST login.cgi` (`func=PSL_LP1_LOG`, `R_ADM=AdminAdmin`, `password`);
- CSRF token: `GET api/AppReqGetCustomData/_A-00-00001` → `MFP.Token`;
- users and counters: `GET a_user.xml`, 50 users per range; the range is set with
  `POST a_user.cgi` (`func=PSL_AA_USR_CNT`, `h_token`, `H_SRT`, `H_END`);
- logout: `POST a_user.cgi` (`func=PSL_ACO_LGO`, `h_token`).

## Releases

A release is the tag `vX.Y.Z` on a commit of `main` whose `VERSION` and first `CHANGELOG.md` entry are `X.Y.Z`
(`.github/workflows/release.yml`): the package is built by `./ci.sh dist` (a reproducible archive: the same commit gives
the same bytes), `SHA256SUMS` is signed with the release key, and the GitHub Release gets three files:
`km-push-X.Y.Z.tar.gz`, `SHA256SUMS`, `SHA256SUMS.sig`. A published version is never replaced.

The signature is an SSH signature (`ssh-keygen -Y sign`, namespace `file`, principal
`release@adapter-konica-minolta`), so the LAN machine checks it with its own OpenSSH (8.2 or later), offline. Check a
release anywhere:

```sh
gh release download vX.Y.Z -R digiszter/adapter-konica-minolta -D km-push-X.Y.Z && cd km-push-X.Y.Z
ssh-keygen -Y verify -f /path/to/allowed_signers -I release@adapter-konica-minolta -n file \
    -s SHA256SUMS.sig < SHA256SUMS && sha256sum --check --strict SHA256SUMS
```

The release key is an Ed25519 key of its own, for this repository's releases only; its private half lives only in the
repository's Actions secret `RELEASE_SIGNING_KEY`. A rotation: a new key, its line added to `allowed_signers` (the old
line stays while releases signed by it are in use), the new `allowed_signers` copied to the machines, the secret
replaced. Keyless signing (Sigstore) is not used while the repository is private: it would publish the repository's
name and workflow to the public transparency log; it can be added when the repository goes public.

## Development

- `./ci.sh`: the version is the same in `VERSION`, `km-push.py` and `CHANGELOG.md`; the tests pass (`tests/`: a fake
  printer and a fake School OS on the loopback: the targets, the mapping, the spool, the outages, the lost
  acknowledgement, the refusals, the limits, the import, no secret in the output; the installer on a scratch root with a
  fake release server; no installation's address, host or e-mail in the repository). CI (`.github/workflows/ci.yml`)
  runs it on Python 3.8 and a current Python 3 for every pull request and on `main`, the latter also building the package
  and running `shellcheck`.
- `tests/fixtures/host-fixture.json`: what both targets send for one synthetic reading and one export, generated by the
  tests (`KM_UPDATE_FIXTURES=1 ./ci.sh`; a stale file fails the check). School OS keeps a pinned copy of it with the
  version it came from (`tests/PrintCounterKmAdapterTest.php` there): when the messages change, the School OS side takes
  the new copy in its own pull request.
- A release: `VERSION`, `km-push.py`'s `VERSION` and a `CHANGELOG.md` entry in a pull request; after its merge, the tag
  `vX.Y.Z` on that commit of `main` ("Releases").

## Origin and licence

The adapter was written by Frank Tamás as part of School OS (Digiszter, its directory `tools/km`) and moved here without
its history: this repository starts from a clean export, so nothing of an installation (addresses, hosts, names) from
the earlier history comes with it. The licence is unchanged: see `LICENSE`.
