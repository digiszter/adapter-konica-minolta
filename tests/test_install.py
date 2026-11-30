"""The installer (install.sh) on a scratch root: KM_INSTALL_ROOT stands for /, a fake systemctl records its calls, and a
fake release server on the loopback serves a signed release. Install, upgrade from the 0.x script, rerun, rollback and
forward, fetch, and the signature check of every install: what each one changes, that a rerun changes nothing, and that
nothing the trust anchor did not sign is installed."""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FILES = ("VERSION", "CHANGELOG.md", "README.md", "LICENSE", "km-push.py", "km-push.service", "km-push.timer",
         "km-push.env.example", "install.sh", "allowed_signers")
TOKEN = "minta-letoltesi-token"
OLD_SCRIPT = b"#!/usr/bin/env python3\n# the 0.x script\n"
OLD_UNIT = b"[Service]\nExecStart=/usr/bin/python3 /usr/local/bin/km-push.py\nUser=nobody\n"
LOCAL_TIMER = b"[Timer]\nOnCalendar=*-*-* 12:15\nOnCalendar=*-*-* 21:15\n"
LOCAL_ENV = b"KM_TARGET=legacy\nKM_ADMIN_PASSWORD=minta\n"


def read(path):
    with open(path, "rb") as handle:
        return handle.read()


def write(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    os.chmod(path, mode)


def tree(root):
    """Every path under root with its kind and content (or link target): what a rerun must leave unchanged."""
    out = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                out[rel] = "-> " + os.readlink(path)
            elif os.path.isfile(path):
                out[rel] = "%o %s" % (stat.S_IMODE(os.stat(path).st_mode), hashlib.sha256(read(path)).hexdigest())
    return out


class Releases:
    """A fake GitHub release API: GET /repos/<repo>/releases/tags/v<version> and the assets, behind the token."""

    def __init__(self):
        self.releases = {}
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(404, b"{}")
                parts = self.path.split("/")
                if self.path.startswith("/repos/minta/km/releases/tags/v") and parts[-1][1:] in fake.releases:
                    assets = fake.releases[parts[-1][1:]]
                    body = {"assets": [{"id": aid, "name": name} for aid, (name, _) in assets.items()]}
                    return self._send(200, json.dumps(body).encode())
                if self.path.startswith("/repos/minta/km/releases/assets/") and self.headers.get("Accept") == "application/octet-stream":
                    for assets in fake.releases.values():
                        if int(parts[-1]) in assets:
                            return self._send(200, assets[int(parts[-1])][1])
                self._send(404, b"{}")

            def _send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="km-install-")
        self.root = os.path.join(self.dir, "root")
        os.makedirs(self.root)
        self.calls = os.path.join(self.dir, "systemctl.log")
        self.systemctl = os.path.join(self.dir, "systemctl")
        write(self.systemctl, ("#!/bin/sh\necho \"$*\" >> %s\n" % self.calls).encode(), 0o755)
        self.version = read(os.path.join(REPO, "VERSION")).decode().strip()
        self.signer = self.key("release")
        self.trust(self.signer)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def files(self, version, extra=b""):
        """The package's files of `version` (the repository's, the version changed if asked) in a new directory."""
        dest = os.path.join(self.dir, "files-%s-%d" % (version, len(os.listdir(self.dir))), "km-push-" + version)
        os.makedirs(dest)
        for name in FILES:
            data = read(os.path.join(REPO, name))
            if name == "VERSION":
                data = (version + "\n").encode()
            elif name == "km-push.py":
                data = data.replace(('VERSION = "%s"' % self.version).encode(), ('VERSION = "%s"' % version).encode()) + extra
            write(os.path.join(dest, name), data, 0o755 if name in ("km-push.py", "install.sh") else 0o644)
        return dest

    def assets(self, version, key=None, extra=b"", tamper=False):
        """A release's three files: the archive, SHA256SUMS and its signature by `key` (the release key by default); and
        the directory of the package's files (what extracting the archive gives)."""
        files = self.files(version, extra)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(files, arcname="km-push-" + version)
        archive = buf.getvalue()
        sums = ("%s  km-push-%s.tar.gz\n" % (hashlib.sha256(archive).hexdigest(), version)).encode()
        sums_path = os.path.join(os.path.dirname(files), "SHA256SUMS")
        write(sums_path, sums)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", key or self.signer, "-n", "file", sums_path], check=True)
        if tamper:
            archive = archive[:-1] + bytes([archive[-1] ^ 1])
        return {"km-push-%s.tar.gz" % version: archive, "SHA256SUMS": sums, "SHA256SUMS.sig": read(sums_path + ".sig")}, files

    def package(self, version=None, **kwargs):
        """A downloaded release in a directory of its own, extracted there as README.md says: the extracted package."""
        version = version or self.version
        release = os.path.join(self.dir, "release-%s-%d" % (version, len(os.listdir(self.dir))))
        assets, files = self.assets(version, **kwargs)
        for name, data in assets.items():
            write(os.path.join(release, name), data)
        shutil.copytree(files, os.path.join(release, "km-push-" + version))   # a changed archive does not extract
        return os.path.join(release, "km-push-" + version)

    def key(self, name):
        path = os.path.join(self.dir, name)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", path], check=True)
        return path

    def trust(self, key):
        write(self.path("etc/km-push/allowed_signers"),
              ('release@adapter-konica-minolta namespaces="file" %s\n' % " ".join(read(key + ".pub").decode().split()[:2])).encode())

    def run_install(self, script, *argv, **env):
        full = dict(os.environ, KM_INSTALL_ROOT=self.root, KM_SYSTEMCTL=self.systemctl, KM_PYTHON=sys.executable, **env)
        done = subprocess.run(["sh", script] + list(argv), env=full, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
        self.output = done.stdout + done.stderr
        return done.returncode, self.output

    def install(self, package, *argv, **env):
        return self.run_install(os.path.join(package, "install.sh"), *argv, **env)

    def systemctl_calls(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as handle:
            lines = handle.read().splitlines()
        os.remove(self.calls)
        return lines

    def active(self):
        return os.readlink(self.path("opt/km-push/current"))

    def old_installation(self):
        write(self.path("usr/local/bin/km-push.py"), OLD_SCRIPT, 0o755)
        write(self.path("etc/systemd/system/km-push.service"), OLD_UNIT)
        write(self.path("etc/systemd/system/km-push.timer"), LOCAL_TIMER)
        write(self.path("etc/digiszter-km.env"), LOCAL_ENV, 0o600)

    # --- install, rerun ------------------------------------------------------------------------------------------------

    def test_a_first_install_waits_for_the_settings(self):
        package = self.package()
        code, out = self.install(package)
        self.assertEqual(0, code, out)
        self.assertEqual("releases/" + self.version, self.active())
        self.assertEqual(self.path("opt/km-push/current/km-push.py"), os.readlink(self.path("usr/local/bin/km-push.py")))
        env = self.path("etc/digiszter-km.env")
        self.assertEqual(read(os.path.join(REPO, "km-push.env.example")), read(env))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(env).st_mode), "the settings file holds secrets")
        self.assertEqual(read(os.path.join(REPO, "km-push.timer")), read(self.path("etc/systemd/system/km-push.timer")))
        self.assertEqual(["daemon-reload"], self.systemctl_calls(), "not enabled before the settings are filled in")
        self.assertIn("fill in", out)
        self.assertEqual(read(os.path.join(package, "install.sh")), read(self.path("usr/local/sbin/km-push-install")))

        before = tree(self.root)
        code, out = self.install(package)
        self.assertEqual(0, code, out)
        self.assertIn("installed already", out)
        self.assertEqual(before, tree(self.root), "a rerun changes nothing")
        self.assertEqual([], self.systemctl_calls())

    def test_the_upgrade_from_0x_keeps_the_settings_the_timer_and_the_old_script(self):
        self.old_installation()
        code, out = self.install(self.package())
        self.assertEqual(0, code, out)
        self.assertEqual(OLD_SCRIPT, read(self.path("opt/km-push/releases/0.x/km-push.py")))
        self.assertEqual(OLD_UNIT, read(self.path("opt/km-push/releases/0.x/km-push.service")))
        self.assertEqual("releases/0.x", os.readlink(self.path("opt/km-push/previous")))
        self.assertEqual("releases/" + self.version, self.active())
        self.assertEqual(read(os.path.join(REPO, "km-push.service")), read(self.path("etc/systemd/system/km-push.service")))
        self.assertEqual(LOCAL_TIMER, read(self.path("etc/systemd/system/km-push.timer")), "the local schedule stays")
        self.assertIn("km-push.timer kept", out)
        self.assertEqual(LOCAL_ENV, read(self.path("etc/digiszter-km.env")), "the settings are never written over")
        self.assertEqual(["daemon-reload"], self.systemctl_calls(), "the timer's enablement is the installation's")
        before = tree(self.root)
        self.assertEqual(0, self.install(self.package())[0], self.output)
        self.assertEqual(before, tree(self.root))
        self.assertEqual([], self.systemctl_calls())

    def test_rollback_and_forward(self):
        self.old_installation()
        self.install(self.package())
        self.systemctl_calls()
        tool = self.path("usr/local/sbin/km-push-install")
        code, out = self.run_install(tool, "activate", "previous")
        self.assertEqual(0, code, out)
        self.assertEqual("releases/0.x", self.active())
        self.assertEqual(OLD_UNIT, read(self.path("etc/systemd/system/km-push.service")), "the old version's own unit")
        self.assertEqual(OLD_SCRIPT, read(self.path("usr/local/bin/km-push.py")), "through the link")
        self.assertEqual(["daemon-reload"], self.systemctl_calls())
        before = tree(self.root)
        code, out = self.run_install(tool, "activate", "0.x")
        self.assertEqual(0, code, out)
        self.assertEqual(before, tree(self.root), "activating the active version changes nothing")
        self.assertEqual([], self.systemctl_calls())
        code, out = self.run_install(tool, "activate", self.version)
        self.assertEqual(0, code, out)
        self.assertEqual("releases/" + self.version, self.active())
        self.assertEqual(read(os.path.join(REPO, "km-push.service")), read(self.path("etc/systemd/system/km-push.service")))
        self.assertEqual(LOCAL_TIMER, read(self.path("etc/systemd/system/km-push.timer")))
        self.assertEqual(LOCAL_ENV, read(self.path("etc/digiszter-km.env")))

    def test_an_upgrade_keeps_the_former_version_for_a_rollback(self):
        self.install(self.package())
        code, out = self.install(self.package("9.9.9"))
        self.assertEqual(0, code, out)
        self.assertEqual("releases/9.9.9", self.active())
        self.assertEqual("releases/" + self.version, os.readlink(self.path("opt/km-push/previous")))
        self.assertIn("km-push 9.9.9", subprocess.run([sys.executable, self.path("usr/local/bin/km-push.py"), "--version"],
                                                      stdout=subprocess.PIPE, universal_newlines=True).stdout)

    def test_an_installed_version_is_never_changed(self):
        self.install(self.package())
        before = tree(self.root)
        code, out = self.install(self.package(extra=b"# changed\n"))
        self.assertEqual(1, code)
        self.assertIn("never changed", out)
        self.assertEqual(before, tree(self.root))

    def test_activate_refuses_what_is_not_installed(self):
        self.install(self.package())
        code, out = self.run_install(self.path("usr/local/sbin/km-push-install"), "activate", "8.8.8")
        self.assertEqual(1, code)
        self.assertIn("not installed", out)
        code, out = self.run_install(self.path("usr/local/sbin/km-push-install"), "activate", "../x")
        self.assertEqual(1, code)

    # --- the signature check of every install --------------------------------------------------------------------------

    def test_a_package_without_a_valid_signature_is_never_installed(self):
        other = self.key("other")
        cases = [
            ("signed by another key", self.package(key=other), "not signed by a release key"),
            ("a changed archive", self.package(tamper=True), "does not match"),
        ]
        bad_signature = self.package()
        write(os.path.join(os.path.dirname(bad_signature), "SHA256SUMS.sig"), b"-----BEGIN SSH SIGNATURE-----\nbroken\n")
        cases.append(("a broken signature", bad_signature, "not signed by a release key"))
        no_signature = self.package()
        os.remove(os.path.join(os.path.dirname(no_signature), "SHA256SUMS.sig"))
        cases.append(("no signature", no_signature, "no SHA256SUMS.sig"))
        for what, package, message in cases:
            with self.subTest(what):
                code, out = self.install(package)
                self.assertEqual(1, code, out)
                self.assertIn(message, out)
                self.assertEqual({}, tree(self.path("opt")) if os.path.exists(self.path("opt")) else {}, "nothing installed")
                self.assertFalse(os.path.exists(self.path("usr/local/bin/km-push.py")))
        os.remove(self.path("etc/km-push/allowed_signers"))
        code, out = self.install(self.package())
        self.assertEqual(1, code, out)
        self.assertIn("no trust anchor", out)

    def test_the_verified_archive_is_installed_not_the_extracted_files(self):
        package = self.package()
        with open(os.path.join(package, "km-push.py"), "ab") as handle:
            handle.write(b"# changed after the extraction\n")
        code, out = self.install(package)
        self.assertEqual(0, code, out)
        self.assertEqual(read(os.path.join(REPO, "km-push.py")), read(self.path("opt/km-push/current/km-push.py")))

    def test_the_installed_installer_installs_a_release_directory(self):
        self.old_installation()
        self.install(self.package())
        tool = self.path("usr/local/sbin/km-push-install")
        code, out = self.run_install(tool, "install")
        self.assertEqual(1, code, out)
        self.assertIn("install DIR", out)
        upgrade = os.path.dirname(self.package("9.9.9"))
        shutil.rmtree(os.path.join(upgrade, "km-push-9.9.9"))   # not extracted: the installer needs only the three files
        code, out = self.run_install(tool, "install", upgrade)
        self.assertEqual(0, code, out)
        self.assertIn("verified", out)
        self.assertEqual("releases/9.9.9", self.active())
        self.assertEqual(LOCAL_TIMER, read(self.path("etc/systemd/system/km-push.timer")))
        self.assertEqual(LOCAL_ENV, read(self.path("etc/digiszter-km.env")))
        code, out = self.run_install(tool, "install", os.path.dirname(self.package("9.9.8", key=self.key("other"))))
        self.assertEqual(1, code, out)
        self.assertEqual("releases/9.9.9", self.active())

    # --- fetch, verify -------------------------------------------------------------------------------------------------

    def release(self, server, version, key, tamper=False):
        """Publish `version` on the fake server: the package, SHA256SUMS and its signature by `key`."""
        base = 100 * (len(server.releases) + 1)
        server.releases[version] = {base + i: item for i, item in enumerate(self.assets(version, key, tamper=tamper)[0].items())}

    @unittest.skipIf(shutil.which("curl") is None, "needs curl")
    def test_fetch_verifies_the_signature_and_installs(self):
        server = Releases()
        self.addCleanup(server.stop)
        key, other = self.signer, self.key("other")
        write(self.path("etc/km-push/github-token"), TOKEN.encode(), 0o600)
        self.install(self.package())
        tool = self.path("usr/local/sbin/km-push-install")
        env = {"KM_RELEASE_API": server.url, "KM_RELEASE_REPO": "minta/km"}

        self.release(server, "9.9.7", key, tamper=True)
        self.release(server, "9.9.8", other)
        self.release(server, "9.9.9", key)
        before = tree(self.path("opt"))
        code, out = self.run_install(tool, "fetch", "9.9.7", **env)
        self.assertEqual(1, code, out)
        self.assertIn("does not match", out)
        code, out = self.run_install(tool, "fetch", "9.9.8", **env)
        self.assertEqual(1, code, out)
        self.assertIn("not signed by a release key", out)
        code, out = self.run_install(tool, "fetch", "9.9.6", **env)
        self.assertEqual(1, code, out)
        self.assertIn("not found", out)
        self.assertEqual(before, tree(self.path("opt")), "nothing unverified is installed")

        code, out = self.run_install(tool, "fetch", "9.9.9", **env)
        self.assertEqual(0, code, out)
        self.assertEqual("releases/9.9.9", self.active())
        self.assertIn("verified", out)
        self.assertNotIn(TOKEN, out)
        self.assertTrue(all(auth == "Bearer " + TOKEN for _, auth, _ in server.requests), "the token goes in the header")
        self.assertFalse(os.path.exists(self.path("var/cache/km-push/9.9.9/.auth")), "the token is not left behind")
        code, out = self.run_install(tool, "fetch", "9.9.9", **env)
        self.assertEqual(0, code, out)
        self.assertIn("installed already", out)

        write(self.path("etc/km-push/github-token"), b"another", 0o600)
        code, out = self.run_install(tool, "fetch", "9.9.9", **env)
        self.assertEqual(1, code)
        self.assertIn("the token cannot read it", out)


if __name__ == "__main__":
    unittest.main()
