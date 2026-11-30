#!/bin/sh
# The adapter's one check, the same locally and in CI (.github/workflows/ci.yml on Python 3.8 and a current Python 3,
# release.yml before a package is built): the version is the same in VERSION, km-push.py, adapter.yaml and
# CHANGELOG.md, the tests pass (a fake printer, a fake School OS: loopback only, no real printer, host or credential;
# the package manifest and its units), and the committed host fixture is what the adapter sends.
#
#   ./ci.sh            the check
#   ./ci.sh dist DIR   the check, then the release package: DIR/km-push-<version>.tar.gz (adapter.yaml and the files
#                      it lists, nothing else) and DIR/SHA256SUMS
#
# KM_UPDATE_FIXTURES=1 ./ci.sh rewrites tests/fixtures/host-fixture.json.
set -eu
cd "$(dirname "$0")"
python3 --version
version=$(cat VERSION)
printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "VERSION: not X.Y.Z: $version" >&2; exit 1; }
grep -qx "VERSION = \"$version\"" km-push.py || { echo "km-push.py: VERSION is not $version" >&2; exit 1; }
[ "$(grep -m1 '^## ' CHANGELOG.md | cut -d' ' -f2)" = "$version" ] || { echo "CHANGELOG.md: the first entry is not $version" >&2; exit 1; }
grep -qx "version: $version" adapter.yaml || { echo "adapter.yaml: version is not $version" >&2; exit 1; }
python3 -B -m unittest discover -s tests
if [ "${1:-}" = dist ]; then
    out=${2:?usage: ./ci.sh dist DIR}
    mkdir -p "$out"
    # A reproducible archive: fixed order, owner, mode and time, so the same commit gives the same bytes (whatever the
    # checkout's umask). The files adapter.yaml lists (tests/test_package.py checks this reading against the manifest).
    # shellcheck disable=SC2046
    tar --sort=name --owner=0 --group=0 --numeric-owner --mode='u+rwX,go+rX,go-w' --mtime='2000-01-01 00:00:00Z' \
        --transform "s,^,km-push-$version/," -cf - \
        adapter.yaml $(sed -n 's/^  - path: //p' adapter.yaml) \
        | gzip -n > "$out/km-push-$version.tar.gz"
    (cd "$out" && sha256sum "km-push-$version.tar.gz" > SHA256SUMS && cat SHA256SUMS)
fi
