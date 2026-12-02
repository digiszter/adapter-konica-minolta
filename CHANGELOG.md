# Changelog: km-push, the Konica Minolta print counter adapter

The adapter's versions (Semantic Versioning). The School OS side it talks to is in `README.md`, "Compatibility". After
3.0.0 the release writes each version's entry from the Conventional Commits that changed the package (`README.md`,
"Releases"): the GitHub Release and the package's `CHANGELOG.md` carry it; this file holds only the entries written by
hand before.

## 3.0.0 — 2026-11-30

- The function is `core.printers`: the messages go to `/api/integration/v1/core.printers/<SOS_INSTANCE>`, and the
  School OS binding is `adapters.core.printers.<instance>`. The function's earlier name `core.print_counters` is gone
  on both sides, so 3.0 needs a School OS that knows `core.printers`: bind the instance there under the new name before
  the update. A message that a School OS without the new name refuses stays in the spool and goes with the next run.
- The adapter type is `konica-minolta.printers` (`adapter.yaml`). sos-adapter does not change an instance's type in an
  update: pin the new type, version and binding, then `sos-adapter <instance> uninstall`, remove the instance's record
  (`/var/lib/sos-adapter/instances/<instance>.json`, the uninstall names it) and `sos-adapter <instance> install`. The
  settings, the token and the spool stay; the releases of the earlier type are removed with the program, so a way back
  is the same change with the earlier pin.
- The messages, the state format and the settings are those of 2.x.

## 2.0.0 — 2026-11-30

- The legacy target is removed: `core.print_counters` 1.0 over HTTPS, with the spool, is the only target. `KM_TARGET`
  and `DIGISZTER_TOKEN` are no settings any more: remove them from the instance's env. A settings file that still says
  `KM_TARGET=legacy` (or any other target) exits with 2 before a printer is read or anything is sent; one that says
  `KM_TARGET=integration` runs as before. `--import`, `--flush` and `--status` always work on the spool.
- The messages, the state format and the other settings are those of 1.x, so the host side is unchanged.

## 1.1.1 — 2026-11-30

- No change in the adapter. A merged change that bumps the version is released by the release workflow on `main`
  (README.md, "Releases").

## 1.1.0 — 2026-11-30

- An sos-adapter package: `adapter.yaml` (adapter type `konica-minolta.print-counters`, sos-adapter 0.1.4 or later
  below 1.0.0, `core.print_counters` 1.0, state format 1) and the units `units/km-push.service` and
  `units/km-push.timer`, installed as `sos-<instance>_km-push.*`: a dynamic user `sos-<instance>`, the settings in
  `/etc/sos-adapter/instances/<instance>/env`, the spool in `/var/lib/sos-adapter-<instance>/`. The schedule is
  unchanged (12:15, 21:15, 23:15).
- The package holds `adapter.yaml` and the files it lists only.
- The own installer (`install.sh`, `km-push-install`) is retired: sos-adapter installs, updates and rolls back the
  adapter. A move copies the settings and the state to the instance; the old installation stays (disabled) for a
  rollback.
- The adapter itself (`km-push.py`) is unchanged; its messages are those of 1.0.0.

## 1.0.1 — 2026-11-30

- The installer never installs what the trust anchor has not signed: `install` verifies `SHA256SUMS.sig` and
  `SHA256SUMS` itself and installs the files of the verified archive, not the extracted files it was started from
  (1.0.0 installed an extracted package without a check, so a manual install went on after a failed verification).
  `km-push-install install DIR` installs a downloaded release directory; `fetch` installs through it.
- The README's manual way is one command chain: a failed step stops it.
- The package's file modes are fixed (the same commit gives the same bytes whatever the umask).
- The adapter itself (`km-push.py`) is unchanged; its messages are those of 1.0.0.

## 1.0.0 — 2026-11-30

- New target `KM_TARGET=integration`: the vendor-neutral function `core.print_counters` 1.0 over HTTPS
  (`/api/integration/v1/core.print_counters/<SOS_INSTANCE>`, `X-Integration-Token`, its own credential `SOS_TOKEN`).
- A file spool for the integration target: every reading is written atomically before it is sent, and deleted only
  after the host's acknowledgement; a refused or expired one moves to `failed/`. Bounded retry with a doubling wait,
  `Retry-After` honoured, and a longer one kept for the next runs (`hold.json`); an acknowledgement is taken only for
  the message's own id; alerts (`ALERT:` lines, exit code 1, `status.json`) for every kept, refused or lost reading.
- School OS only over `https://` (both targets: an `http://` address is a settings error), no redirect followed.
- `--flush` (send the spool only), `--status`, `--version`; `--import -` reads the export from the standard input.
- `KM_PRINTERS` takes `device-id=address`, so a printer keeps its id when its address changes.
- The unit runs as its own dynamic user (`km-push`) with a state directory (`/var/lib/km-push`).
- The default target stays `legacy`: with an unchanged environment file the adapter sends what 0.x sent. A settings
  error now exits with 2 (it was 1). `DIGISZTER_URL` has no default any more: an installation names its School OS.
- Its own repository, CI and signed releases: the package `km-push-X.Y.Z.tar.gz` with `SHA256SUMS` and its SSH
  signature (`allowed_signers`). The installer (`install.sh`, then `km-push-install`): install and upgrade from a release
  package, `fetch` with a read-only token, `verify`, `activate` (rollback), `status`; the program in
  `/opt/km-push/releases/<version>/`, the settings, the timer and the spool never written over; the 0.x script kept as
  the installed version `0.x`.
- The package's timer also runs at 12:15 (a fallback for a day when the printers are off in the evening).

## 0.x — 2026-10-05 … 2026-11-28

The script before versioning: the legacy push to
`/api/nyomtatok/szamlalok`, the export import, two evening timers.
