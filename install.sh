#!/bin/sh
# km-push's installer: install or upgrade from a release package, switch between installed versions (rollback), fetch
# and verify a release. README.md, "Install, upgrade, rollback". Every command can be run again: what is already in
# place is left as it is.
#
#   sudo km-push-install install DIR   verify the release in DIR (km-push-X.Y.Z.tar.gz, SHA256SUMS, SHA256SUMS.sig),
#                                      then install it and make it the active version
#   sudo ./install.sh                  the same from an extracted package: DIR is the directory around it
#   sudo km-push-install fetch 1.2.3   download release 1.2.3 (read-only token), then install it as above
#   sudo km-push-install verify DIR    check SHA256SUMS.sig and SHA256SUMS of a downloaded release in DIR
#   sudo km-push-install activate V    make the installed version V (or: previous) the active one: a rollback
#   km-push-install status             the active and the installed versions, the units, the settings files
#
# Nothing is installed that the trust anchor has not vouched for: install verifies the signature and the checksums
# itself, and installs the files of the verified archive, never the extracted files it was started from.
#
# The layout: the program in /opt/km-push/releases/<version>/ (never changed once installed), /opt/km-push/current and
# /opt/km-push/previous point at one of them, /usr/local/bin/km-push.py at current/km-push.py. Outside the program:
# the settings and the secrets in /etc/digiszter-km.env (never written over), the release trust anchor and the
# download token in /etc/km-push/, the spool in /var/lib/km-push (systemd's state directory). A local timer
# (/etc/systemd/system/km-push.timer) is never written over: the schedule is the installation's.
set -eu

ROOT=${KM_INSTALL_ROOT:-}            # the tests only: a directory standing for /
SYSTEMCTL=${KM_SYSTEMCTL:-systemctl}
PYTHON=${KM_PYTHON:-python3}
REPO=${KM_RELEASE_REPO:-digiszter/adapter-konica-minolta}
API=${KM_RELEASE_API:-https://api.github.com}

OPT=$ROOT/opt/km-push
RELEASES=$OPT/releases
UNITS=$ROOT/etc/systemd/system
ENV_FILE=$ROOT/etc/digiszter-km.env
TRUST=$ROOT/etc/km-push/allowed_signers
TOKEN=$ROOT/etc/km-push/github-token
CACHE=$ROOT/var/cache/km-push
BIN=$ROOT/usr/local/bin/km-push.py
SBIN=$ROOT/usr/local/sbin/km-push-install
PRINCIPAL=release@adapter-konica-minolta
FILES="VERSION CHANGELOG.md README.md LICENSE km-push.py km-push.service km-push.timer km-push.env.example install.sh allowed_signers"

say() { printf '%s\n' "$*"; }
die() { printf 'km-push-install: %s\n' "$*" >&2; exit 1; }

need_root() {
    [ -n "$ROOT" ] || [ "$(id -u)" = 0 ] || die "run it as root (sudo)"
}

current() {
    [ -L "$OPT/current" ] || return 0
    basename "$(readlink "$OPT/current")"
}

# Replace the symlink $2 with one to $1 in one step (a timer firing meanwhile sees the old or the new one).
link() {
    ln -sfn "$1" "$2.new"
    mv -T "$2.new" "$2"
}

# The 0.x script (a plain /usr/local/bin/km-push.py) becomes the installed version "0.x" with its own unit file, so a
# rollback to it is an `activate 0.x` like any other.
adopt_legacy() {
    [ -f "$BIN" ] && [ ! -L "$BIN" ] || return 0
    old=$RELEASES/0.x
    [ -e "$old" ] && die "$BIN is a plain file and $old exists: move one of them away first"
    mkdir -p "$old.tmp"
    cp -p "$BIN" "$old.tmp/km-push.py"
    if [ -f "$UNITS/km-push.service" ]; then
        cp -p "$UNITS/km-push.service" "$old.tmp/km-push.service"
    fi
    say "0.x" > "$old.tmp/VERSION"
    mv -T "$old.tmp" "$old"
    link "releases/0.x" "$OPT/current"
    link "$OPT/current/km-push.py" "$BIN"
    say "the 0.x script is kept as the installed version 0.x ($old)"
}

same_package() {
    for f in $FILES; do
        cmp -s "$1/$f" "$2/$f" || return 1
    done
}

install_package() {
    need_root
    release=${1:-$(cd "$(dirname "$0")/.." && pwd)}
    for f in SHA256SUMS SHA256SUMS.sig; do
        [ -f "$release/$f" ] || die "no $f in $release: install DIR, the directory of the release's three files (km-push-X.Y.Z.tar.gz, SHA256SUMS, SHA256SUMS.sig)"
    done
    verify "$release"
    archive=$(sed -n 's/^[0-9a-f]\{64\}  \(km-push-[0-9]*\.[0-9]*\.[0-9]*\.tar\.gz\)$/\1/p' "$release/SHA256SUMS")
    [ "$(printf '%s\n' "$archive" | grep -c .)" = 1 ] || die "SHA256SUMS does not name exactly one package km-push-X.Y.Z.tar.gz"
    version=${archive#km-push-}
    version=${version%.tar.gz}
    mkdir -p "$CACHE"
    work=$(mktemp -d "$CACHE/.install.XXXXXX")
    trap 'rm -rf "$work"' EXIT
    tar -xzf "$release/$archive" -C "$work" --no-same-owner
    here=$work/km-push-$version
    grep -qx "$version" "$here/VERSION" 2>/dev/null || die "$archive is not the package of km-push $version"
    for f in $FILES; do
        [ -f "$here/$f" ] || die "$f is missing from the package"
    done
    "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or later is needed ($PYTHON)"
    [ "$("$PYTHON" "$here/km-push.py" --version)" = "km-push $version" ] || die "km-push.py is not version $version"
    mkdir -p "$RELEASES"
    adopt_legacy
    dest=$RELEASES/$version
    if [ -d "$dest" ]; then
        same_package "$here" "$dest" || die "$dest differs from this package: an installed version is never changed"
        say "km-push $version is installed already ($dest)"
    else
        rm -rf "$dest.tmp"
        mkdir -p "$dest.tmp"
        for f in $FILES; do
            case $f in km-push.py|install.sh) mode=755 ;; *) mode=644 ;; esac
            install -m "$mode" "$here/$f" "$dest.tmp/$f"
        done
        mv -T "$dest.tmp" "$dest"
        say "km-push $version installed ($dest)"
    fi
    mkdir -p "$(dirname "$SBIN")"
    cmp -s "$dest/install.sh" "$SBIN" || install -m 755 "$dest/install.sh" "$SBIN"
    activate "$version"
}

activate() {
    need_root
    version=$1
    if [ "$version" = previous ]; then
        [ -L "$OPT/previous" ] || die "there is no previous version"
        version=$(basename "$(readlink "$OPT/previous")")
    fi
    printf '%s' "$version" | grep -Eq '^[0-9A-Za-z.+-]+$' || die "not a version: $version"
    [ -f "$RELEASES/$version/km-push.py" ] || die "km-push $version is not installed (km-push-install status)"
    was=$(current)
    if [ "$was" != "$version" ]; then
        link "releases/$version" "$OPT/current"
        [ -z "$was" ] || link "releases/$was" "$OPT/previous"
    fi
    mkdir -p "$(dirname "$BIN")" "$UNITS"
    [ "$(readlink "$BIN" 2>/dev/null || true)" = "$OPT/current/km-push.py" ] || link "$OPT/current/km-push.py" "$BIN"
    reload=
    if [ -f "$RELEASES/$version/km-push.service" ] && ! cmp -s "$RELEASES/$version/km-push.service" "$UNITS/km-push.service"; then
        install -m 644 "$RELEASES/$version/km-push.service" "$UNITS/km-push.service"
        say "km-push.service of $version installed"
        reload=1
    fi
    new_timer=
    if [ ! -e "$UNITS/km-push.timer" ]; then
        install -m 644 "$RELEASES/$version/km-push.timer" "$UNITS/km-push.timer"
        say "km-push.timer installed"
        reload=1
        new_timer=1
    elif [ -f "$RELEASES/$version/km-push.timer" ] && ! cmp -s "$RELEASES/$version/km-push.timer" "$UNITS/km-push.timer"; then
        say "km-push.timer kept: the local schedule stays (the package's: $RELEASES/$version/km-push.timer)"
    fi
    fresh=
    if [ ! -e "$ENV_FILE" ]; then
        install -m 600 "$RELEASES/$version/km-push.env.example" "$ENV_FILE"
        fresh=1
    elif [ "$(stat -c %a "$ENV_FILE")" != 600 ]; then
        say "WARNING: $ENV_FILE holds secrets, its mode should be 600 (it is $(stat -c %a "$ENV_FILE"))"
    fi
    [ -z "$reload" ] || "$SYSTEMCTL" daemon-reload
    if [ -n "$fresh" ]; then
        say "fill in $ENV_FILE (README.md, \"Settings\"), then: systemctl enable --now km-push.timer"
    elif [ -n "$new_timer" ]; then
        "$SYSTEMCTL" enable --now km-push.timer
    fi
    if [ "$was" = "$version" ]; then
        say "km-push $version is the active version"
    else
        say "km-push $version is the active version (it was: ${was:-none})"
    fi
}

# A downloaded release: the signature of SHA256SUMS by the trust anchor, then every file it names.
# (sh has no local variables: the names here are verify's own, fetch's $dir stays.)
verify() {
    checked=$1
    [ -f "$TRUST" ] || die "no trust anchor: $TRUST (README.md, \"Install, upgrade, rollback\")"
    command -v ssh-keygen >/dev/null || die "ssh-keygen (OpenSSH 8.2 or later) is needed"
    ssh-keygen -Y verify -f "$TRUST" -I "$PRINCIPAL" -n file -s "$checked/SHA256SUMS.sig" < "$checked/SHA256SUMS" >/dev/null 2>&1 \
        || die "SHA256SUMS.sig: not signed by a release key in $TRUST"
    (cd "$checked" && sha256sum --check --strict --quiet SHA256SUMS) || die "SHA256SUMS: a file does not match"
    say "verified: SHA256SUMS signed by $PRINCIPAL, every file matches"
}

asset_id() {
    "$PYTHON" -c 'import json, sys
ids = [a["id"] for a in json.load(open(sys.argv[1]))["assets"] if a["name"] == sys.argv[2]]
sys.exit(1) if len(ids) != 1 else print(ids[0])' "$1" "$2"
}

fetch() {
    need_root
    version=$1
    printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || die "not a version: $version"
    [ -f "$TOKEN" ] || die "no download token: $TOKEN (README.md, \"Install, upgrade, rollback\")"
    [ -f "$TRUST" ] || die "no trust anchor: $TRUST"
    command -v curl >/dev/null || die "curl is needed"
    dir=$CACHE/$version
    rm -rf "$dir.part"
    mkdir -p "$dir.part"
    chmod 700 "$dir.part"
    # The token goes in a header file, never on the command line (ps shows that to every user).
    (umask 077 && printf 'Authorization: Bearer %s\n' "$(cat "$TOKEN")" > "$dir.part/.auth")
    proto='=https'
    [ -z "$ROOT" ] || proto='=http,https'   # the tests' fake release server is on the loopback
    get() {
        curl -fsSL --proto "$proto" --proto-redir "$proto" -H "@$dir.part/.auth" -H "X-GitHub-Api-Version: 2022-11-28" "$@"
    }
    get -H "Accept: application/vnd.github+json" -o "$dir.part/release.json" "$API/repos/$REPO/releases/tags/v$version" \
        || { rm -rf "$dir.part"; die "release v$version of $REPO: not found, or the token cannot read it"; }
    for name in "km-push-$version.tar.gz" SHA256SUMS SHA256SUMS.sig; do
        id=$(asset_id "$dir.part/release.json" "$name") || { rm -rf "$dir.part"; die "release v$version has no $name"; }
        get -H "Accept: application/octet-stream" -o "$dir.part/$name" "$API/repos/$REPO/releases/assets/$id" \
            || { rm -rf "$dir.part"; die "$name: the download failed"; }
    done
    rm -f "$dir.part/.auth" "$dir.part/release.json"
    verify "$dir.part"
    grep -q " km-push-$version.tar.gz\$" "$dir.part/SHA256SUMS" || die "SHA256SUMS does not name km-push-$version.tar.gz"
    rm -rf "$dir"
    mv -T "$dir.part" "$dir"
    say "release $version downloaded and verified ($dir)"
    install_package "$dir"
}

status() {
    say "active:    $(current || true)"
    if [ -L "$OPT/previous" ]; then
        say "previous:  $(basename "$(readlink "$OPT/previous")")"
    fi
    say "installed: $(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d ! -name '*.tmp' -printf '%f\n' 2>/dev/null | sort | tr '\n' ' ')"
    say "program:   $BIN -> $(readlink "$BIN" 2>/dev/null || echo '(not a link)')"
    for f in "$ENV_FILE" "$TRUST" "$TOKEN"; do
        if [ -e "$f" ]; then
            say "settings:  $f ($(stat -c '%a %U' "$f"))"
        else
            say "settings:  $f (missing)"
        fi
    done
    [ -n "$ROOT" ] || "$SYSTEMCTL" list-timers km-push.timer --no-pager || true
}

case ${1:-install} in
    install) install_package "${2:-}" ;;
    activate) activate "${2:?usage: km-push-install activate VERSION}" ;;
    fetch) fetch "${2:?usage: km-push-install fetch VERSION}" ;;
    verify) verify "${2:?usage: km-push-install verify DIR}" ;;
    status) status ;;
    -h|--help|help) sed -n '2,17s/^# \{0,1\}//p' "$0" ;;
    *) die "unknown command: $1 (install, fetch, verify, activate, status)" ;;
esac
