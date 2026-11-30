# km-push: the Konica Minolta print counter adapter of School OS

An external adapter of School OS: it reads the per-user counters of Konica Minolta bizhub printers and pushes them to
School OS. It runs on a machine of the institution's network (the School OS server does not reach the printers), from a
systemd timer, Python 3.8+ with the standard library only, installed and updated by
[sos-adapter](https://github.com/digiszter/sos-adapter) from this repository's signed releases (`adapter.yaml`: adapter
type `konica-minolta.print-counters`). The function it feeds, its rules and its schema belong to School OS
(`core.print_counters`); the adapter uses nothing of School OS but that documented HTTPS contract.

This repository is the adapter's only source: its version (`VERSION`, `CHANGELOG.md`), its package manifest
(`adapter.yaml`), its tests and check (`ci.sh`), its CI and its signed releases.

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

| km-push | Installed by | Target | School OS side |
|---|---|---|---|
| 1.1.x | sos-adapter 0.1.4 or later (below 1.0.0) | `legacy`, `integration` | `/api/nyomtatok/szamlalok` (legacy); `core.print_counters` 1.0 |
| 1.0.x | its own installer (`km-push-install`, retired) | `legacy`, `integration` | as above |

A new minor version of `core.print_counters` (1.1, …) keeps working: the adapter sends `version: "1.0"`. The adapter's
own version follows Semantic Versioning: a patch for fixes, a minor for new optional settings, a major for a changed
default or a removed setting. Every 1.x reads and writes the same settings and the same state (state format 1).

## Settings

`/etc/sos-adapter/instances/<instance>/env` (root, mode 600; sos-adapter puts `km-push.env.example` there at the first install and never writes over it):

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

- Every reading is written to `/var/lib/sos-adapter-<instance>/spool/` before it is sent: a temporary file, `fsync`, rename, `fsync`
  of the directory. A half-written file is never sent (a leftover `.tmp` is removed at the next start).
- The spool is sent oldest first, one message per request. `accepted` or `duplicate`: the file is deleted. A message
  keeps its id, so resending is always safe: one the host already took (the acknowledgement was lost) is a `duplicate`.
- No answer, `503`, `429`, `5xx` or the outcome `transient`: up to `KM_SEND_ATTEMPTS` attempts with a doubling wait
  (10 s, 20 s, …), the host's `Retry-After` honoured; a wait over `KM_MAX_WAIT` (a maintenance or a restore asks for
  300 s) ends the sending of this run. Everything stays for the next run.
- The host's wait is kept (`/var/lib/sos-adapter-<instance>/hold.json`, `hold_until` in `status.json`): a run before that time reads
  and spools, but does not ask the host (alert); the first answer of the host after it clears the wait.
- An answer that acknowledges another message id than the one sent is not the contract's: nothing is deleted, the
  sending stops, alert (the resend is a `duplicate` if the host had taken it).
- `401`, `403`, `404`, `413`, `400`, a redirect: a setting or the binding is wrong (credential, instance, size, address): nothing is deleted,
  the sending stops, alert.
- The outcome `permanent` or `uncertain` (e.g. a reading from the future: the machine's clock is ahead): the file moves
  to `/var/lib/sos-adapter-<instance>/failed/` with a `.reason` file, alert.
- A full spool (`KM_SPOOL_MAX_ITEMS`, `KM_SPOOL_MAX_BYTES`) refuses the new reading, a full disk loses it: alert, and
  no unsent reading is deleted for it. The next run reads the printer again: the totals are not lost, only that run's
  reading.
- An item older than `KM_SPOOL_MAX_AGE_DAYS` (counted from its writing) moves to `failed/` instead of being sent.

Every alert is an `ALERT:` line on stderr (in the journal), the exit code 1 (the unit is `failed`: an `OnFailure=` of the
installation can notify) and a line of `status.json`. Items in `failed/` keep alerting on every run until the operator
acts.

**Failed items.** `sudo ls /var/lib/sos-adapter-<instance>/failed/` and `sudo cat /var/lib/sos-adapter-<instance>/failed/*.reason`. After fixing the
cause, move an item back to send it again (`sudo mv /var/lib/sos-adapter-<instance>/failed/<name>.json /var/lib/sos-adapter-<instance>/spool/`); delete
it, with its `.reason`, only if it must not reach School OS.

## Install

sos-adapter installs the adapter as an instance of a host: the host's deployment manifest names the instance, its
School OS binding and the pinned release (version and package digest), e.g.

```yaml
instances:
  printers:
    adapter: konica-minolta.print-counters
    binding: core.print_counters/km
    repository: digiszter/adapter-konica-minolta
    version: 1.1.0
    digest: sha256:<sha256 of km-push-1.1.0.tar.gz>
```

The trust anchor is this repository's `allowed_signers`, placed once by the operator (never from a release) and
compared with the key's fingerprint:

```sh
sudo install -m 644 allowed_signers /etc/sos-adapter/trust/digiszter__adapter-konica-minolta.allowed_signers
awk '{print $3, $4}' /etc/sos-adapter/trust/digiszter__adapter-konica-minolta.allowed_signers | ssh-keygen -lf -
# SHA256:sbb7fbkRf7G1sYc5YE5M7swvYGK3uu4xLTtLxvdGzRo
```

A first install on a machine without the adapter:

```sh
sudo sos-adapter printers install                       # the program, the units, the example settings
sudoedit /etc/sos-adapter/instances/printers/env        # "Settings"
sudo sos-adapter printers install                       # settings complete: the timer is enabled
sudo sos-adapter printers validate
```

An update is a merged pull request of the deployment repository, then on the machine `sos-adapter printers update
plan` and `update apply`; `sos-adapter printers rollback` goes back to the former version. sos-adapter waits for a
running collection (up to 15 minutes, `state.stop_timeout`) before it switches. The settings, the spool and a local
drop-in of the timer (`systemctl edit sos-printers_km-push.timer`) stay as they are.

| What | Where |
|---|---|
| the program, one directory per version | `/opt/sos-adapter/adapters/<instance>/releases/X.Y.Z/` (`current`, `previous`) |
| the units | `/etc/systemd/system/sos-<instance>_km-push.service`, `sos-<instance>_km-push.timer` (12:15, 21:15, 23:15) |
| the settings and secrets | `/etc/sos-adapter/instances/<instance>/env` (root, 600) |
| the spool, `failed/`, `status.json`, `hold.json` | `/var/lib/sos-adapter-<instance>/` (systemd's state directory, the unit's own user) |

### Manual runs

A manual command runs as the unit's own user, with its settings and its state directory:

```sh
i=printers   # the instance id
sudo systemctl start sos-${i}_km-push.service && sudo sos-adapter $i logs -n 20     # a run now
sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/sos-adapter/instances/$i/env -p DynamicUser=yes -p User=sos-$i \
  -p StateDirectory=sos-adapter-$i python3 /opt/sos-adapter/adapters/$i/current/km-push.py --status   # or --flush, --dry-run
```

"…: N users stored" per printer on the legacy target, `accepted` on the integration target.

## Moving a km-push-install installation to sos-adapter

The 1.0.x releases installed themselves (`km-push-install`): `/opt/km-push/`, `/etc/digiszter-km.env`, `/etc/km-push/`,
`/var/lib/km-push/`, `km-push.service` and `km-push.timer`. That installer is retired: 1.1.0 and later are installed by
sos-adapter only. The move copies the settings and the state to the instance and leaves the old installation as it is
(disabled), for a rollback. Nothing is rotated: the same settings, credentials, printer ids and binding.

Before: sos-adapter is on the machine (its README, "Bootstrap"), the deployment manifest pins the instance (above, with
the binding the old settings send to: `SOS_INSTANCE`), and the trust anchor is in place (the same key as
`/etc/km-push/allowed_signers`). As root, at a time no run is due:

```sh
i=printers                                              # the instance id of the deployment manifest
sos-adapter $i update plan                              # read-only: the release verified, the steps
systemctl disable --now km-push.timer                   # the old schedule ends: never two timers
while [ "$(systemctl show -p ActiveState --value km-push.service)" = activating ]; do sleep 5; done
install -d -m 700 /etc/sos-adapter/instances/$i
install -m 600 /etc/digiszter-km.env /etc/sos-adapter/instances/$i/env
cp -a -T /var/lib/private/km-push /var/lib/private/sos-adapter-$i   # the spool, failed/, status.json, hold.json
chown -R --reference=/var/lib/private/sos-adapter-$i /var/lib/private/sos-adapter-$i
sos-adapter $i install                                  # settings complete: the timer is enabled
sos-adapter $i validate
systemctl list-timers 'km-push*' "sos-${i}_*"           # only sos-<instance>_km-push.timer
rm /usr/local/sbin/km-push-install                      # no second way to install (each release keeps its copy)
```

Then a run (`systemctl start sos-${i}_km-push.service`, "Manual runs") shows `accepted` per printer. The same
commands move it again after a rollback (below): the old state is copied over the instance's, and the copied files get
the owner of the instance's state directory. A local schedule of the old timer (other times than 12:15, 21:15, 23:15)
goes into a drop-in of the new one.

A failed `install` changes nothing of the old installation: `systemctl enable --now km-push.timer` takes it back.

**Rollback to the old installation**, as root:

```sh
i=printers
sos-adapter $i uninstall                                # the units and the program; the settings and state stay
cp -a /var/lib/private/sos-adapter-$i/spool/. /var/lib/private/km-push/spool/     # what was not sent yet
chown -R --reference=/var/lib/private/km-push /var/lib/private/km-push/spool
systemctl enable --now km-push.timer
```

A changed setting of the instance (`/etc/sos-adapter/instances/<instance>/env`) goes back into `/etc/digiszter-km.env`
by hand. A message sent twice (from both spools) is a `duplicate` in School OS. Once no rollback is needed, the old
installation can be removed: `/opt/km-push/`, `/usr/local/bin/km-push.py`, `/etc/digiszter-km.env`, `/etc/km-push/`,
`/var/lib/private/km-push` (and its link `/var/lib/km-push`), `/etc/systemd/system/km-push.service`, `km-push.timer`.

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

2. The adapter: in `/etc/sos-adapter/instances/<instance>/env` set `KM_TARGET=integration`, `SOS_INSTANCE=km`, `SOS_TOKEN=<the secret>`; keep
   `DIGISZTER_TOKEN` for a rollback. Then `sudo systemctl start sos-<instance>_km-push.service` and `sudo sos-adapter <instance> logs`: one
   `km:<device>:<time>: accepted` per printer, `sent: N accepted`.
3. School OS, Admin → Nyomtatók: the printers' last data is the run's time. From the first accepted reading the printer
   belongs to the instance: the legacy endpoint answers `400` for it while the binding is on.

Done in the wrong order: an adapter switched before the binding gets `404` (alert, every reading kept in the spool, sent
once the binding is on); a binding without the adapter switched changes nothing.

## Rollback to the legacy endpoint

1. Send what the spool holds, if School OS takes it (`--flush` through `systemd-run`, "Manual runs").
2. School OS: switch the binding off (`enabled: false`). From then on the legacy push takes the printers back.
3. The adapter: `KM_TARGET=legacy` in `/etc/sos-adapter/instances/<instance>/env`; the next run uses the legacy endpoint.

What stays in the spool after a rollback is sent at the next cutover (a reading older than the newer ones of its day
changes nothing in School OS). In the wrong order (the adapter first) the legacy push gets `400` for the printers while
the binding is on: the run fails, the next one after step 2 works.

## A starting point (an export)

Web Connection can export the user counters (Administrator → User Auth/Account Track → User Counter → export:
`<model>_<serial>_UC_<date>.txt`, UTF-16 TSV). Such a file can be sent as that day's snapshot, e.g. the month's opening
values from before the first run. With the integration target it keeps the export's own day and time, and the same file
loaded twice is a duplicate:

```sh
i=printers   # the instance id
sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/sos-adapter/instances/$i/env -p DynamicUser=yes -p User=sos-$i \
  -p StateDirectory=sos-adapter-$i python3 /opt/sos-adapter/adapters/$i/current/km-push.py \
  --import - --printer 192.0.2.10 < 360i_SERIAL_UC_20260930.txt
```

## Backup and restore

What the machine keeps for the adapter, for its own backup: `/etc/sos-adapter/instances/<instance>/env` (secrets),
`/etc/sos-adapter/trust/` and the download token, a local drop-in of the timer, `/var/lib/sos-adapter-<instance>/` (the
spool, `failed/`, `status.json`, `hold.json`). The program itself is the release package. Nothing of it is in the
School OS backup. While School OS is in maintenance or restore mode it answers `503` with `Retry-After`: the readings
stay in the spool and go after the reopening; one the restored School OS already had is a `duplicate`, an older one
changes nothing.

## Read path (bizhub 300i/360i/C360i, Web Connection `/wcd/`)

- login: `GET index.html`, then `POST login.cgi` (`func=PSL_LP1_LOG`, `R_ADM=AdminAdmin`, `password`);
- CSRF token: `GET api/AppReqGetCustomData/_A-00-00001` → `MFP.Token`;
- users and counters: `GET a_user.xml`, 50 users per range; the range is set with
  `POST a_user.cgi` (`func=PSL_AA_USR_CNT`, `h_token`, `H_SRT`, `H_END`);
- logout: `POST a_user.cgi` (`func=PSL_ACO_LGO`, `h_token`).

## Releases

A release is the tag `vX.Y.Z` on a commit of `main` whose `VERSION` and first `CHANGELOG.md` entry are `X.Y.Z`
(`.github/workflows/release.yml`): the package is built by `./ci.sh dist` (a reproducible archive: the same commit gives
the same bytes; `adapter.yaml` and the files it lists, nothing else), `SHA256SUMS` is signed with the release key, and the GitHub Release gets three files:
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

- `./ci.sh`: the version is the same in `VERSION`, `km-push.py`, `adapter.yaml` and `CHANGELOG.md`; the tests pass
  (`tests/`: a fake printer and a fake School OS on the loopback: the targets, the mapping, the spool, the outages, the
  lost acknowledgement, the refusals, the limits, the import, no secret in the output; the package manifest and the
  units; no installation's address, host or e-mail in the repository). With `SOS_ADAPTER=<path of the sos-adapter
  script>` sos-adapter itself checks the manifest and the rendered units too. CI (`.github/workflows/ci.yml`) runs it
  on Python 3.8 and a current Python 3 for every pull request and on `main`, the latter also building the package and
  running `shellcheck`.
- `tests/fixtures/host-fixture.json`: what both targets send for one synthetic reading and one export, generated by the
  tests (`KM_UPDATE_FIXTURES=1 ./ci.sh`; a stale file fails the check). School OS keeps a pinned copy of it for its own
  host test: when the messages change, the School OS side takes the new copy.
- A release: `VERSION`, `km-push.py`'s `VERSION`, `adapter.yaml`'s `version` and `check.expect`, and a `CHANGELOG.md`
  entry in a pull request; after its merge, the tag `vX.Y.Z` on that commit of `main` ("Releases").

## Licence

See `LICENSE`.
