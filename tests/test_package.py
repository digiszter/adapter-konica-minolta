"""The release package: adapter.yaml (the package manifest sos-adapter installs from) lists the files the package
holds, its version is the adapter's, and its units follow sos-adapter's unit rules: a dynamic user, the instance's
own settings file and state directory, the program from the active release. With SOS_ADAPTER=<path of the sos-adapter
script> the manifest and the rendered units are also checked by sos-adapter itself (CI's current-Python job: the release
pinned in tests/trial/sos-adapter.lock, from tests/trial/sos_adapter.py)."""

import importlib.machinery
import importlib.util
import os
import re
import shutil
import sys
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
import package  # noqa: E402

PLACEHOLDERS = {"@INSTANCE@", "@RELEASE@", "@CONFIG@", "@STATE@", "@BINDING@"}


def read(name):
    with open(os.path.join(REPO, name)) as handle:
        return handle.read()


def manifest():
    return read("adapter.yaml")


def listed():
    # The same reading as tools/package.py's and sos-adapter's: the package holds these files and adapter.yaml.
    return re.findall(r"^  - path: (.*)$", manifest(), re.M)


def unit_lines(name):
    out = {}
    section = None
    for line in read(name).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, _, value = line.partition("=")
        out.setdefault((section, key), []).append(value)
    return out


class PackageTest(unittest.TestCase):
    def test_the_package_carries_its_version(self):
        # A checkout carries none: the placeholder, which the package build replaces in its three places.
        self.assertIn("\nversion: 0.0.0\n", manifest())
        self.assertIn("\n  expect: km-push 0.0.0\n", manifest())
        self.assertIn('\nVERSION = "0.0.0"\n', read("km-push.py"))
        self.assertFalse(os.path.exists(os.path.join(REPO, "VERSION")))
        out = tempfile.mkdtemp(prefix="package-")
        self.addCleanup(shutil.rmtree, out, True)
        archive = package.build(out, "1.2.3")
        self.assertEqual("km-push-1.2.3.tar.gz", os.path.basename(archive))
        with tarfile.open(archive) as tar:
            members = {m.name: tar.extractfile(m).read().decode() for m in tar}
        self.assertEqual(sorted("km-push-1.2.3/" + n for n in set(["adapter.yaml"] + listed())), sorted(members))
        for name, text in members.items():
            rel = name.split("/", 1)[1]
            expected = read(rel)
            if rel == "adapter.yaml":
                expected = expected.replace("version: 0.0.0", "version: 1.2.3").replace("push 0.0.0", "push 1.2.3")
            elif rel == "km-push.py":
                expected = expected.replace('VERSION = "0.0.0"', 'VERSION = "1.2.3"')
            self.assertEqual(expected, text, rel)
        with open(os.path.join(out, "SHA256SUMS")) as handle:
            self.assertEqual("%s  km-push-1.2.3.tar.gz\n" % package.sha256_file(archive), handle.read())

    def test_the_listed_files_are_the_package(self):
        files = listed()
        self.assertEqual(sorted(files), sorted(["km-push.py", "units/km-push.service", "units/km-push.timer",
                                                "km-push.env.example", "README.md", "CHANGELOG.md", "LICENSE"]))
        for name in files:
            self.assertTrue(os.path.isfile(os.path.join(REPO, name)), name)
        self.assertIn('  - path: km-push.py\n    mode: "0755"\n', manifest())
        for name in re.findall(r"^    file: (.*)$", manifest(), re.M):
            self.assertIn(name, files)
        self.assertIn("  example: km-push.env.example\n", manifest())

    def test_the_settings_example_has_every_named_key(self):
        keys = set(re.findall(r"^#?([A-Z][A-Z0-9_]*)=", read("km-push.env.example"), re.M))
        for line in ("required", "secrets"):
            names = re.search(r"^  %s: \[(.*)\]$" % line, manifest(), re.M).group(1)
            for name in names.split(", "):
                self.assertIn(name, keys)

    def test_the_service_follows_the_unit_rules(self):
        unit = unit_lines("units/km-push.service")
        self.assertEqual(["yes"], unit[("Service", "DynamicUser")])
        self.assertEqual(["sos-@INSTANCE@"], unit[("Service", "User")])
        self.assertEqual(["@CONFIG@"], unit[("Service", "EnvironmentFile")])
        self.assertEqual(["@STATE@"], unit[("Service", "StateDirectory")])
        self.assertEqual(["/usr/bin/python3 @RELEASE@/km-push.py"], unit[("Service", "ExecStart")])
        self.assertNotIn(("Install", "WantedBy"), unit, "the timer starts the service")

    def test_the_timer_keeps_the_schedule(self):
        unit = unit_lines("units/km-push.timer")
        self.assertEqual(["*-*-* 12:15", "*-*-* 21:15", "*-*-* 23:15"], unit[("Timer", "OnCalendar")])
        self.assertEqual(["true"], unit[("Timer", "Persistent")])
        self.assertEqual(["timers.target"], unit[("Install", "WantedBy")])

    def test_only_known_placeholders(self):
        for name in ("units/km-push.service", "units/km-push.timer"):
            self.assertLessEqual(set(re.findall(r"@[A-Z_]+@", read(name))), PLACEHOLDERS, name)

    @unittest.skipUnless(os.environ.get("SOS_ADAPTER"), "SOS_ADAPTER is not set")
    def test_sos_adapter_accepts_the_package(self):
        loader = importlib.machinery.SourceFileLoader("sos_adapter_cli", os.environ["SOS_ADAPTER"])
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        data = cli.check_adapter_semantics(cli.load_manifest(manifest(), cli.ADAPTER_SCHEMA, "adapter.yaml"),
                                           "adapter.yaml")
        self.assertTrue(cli.cli_compatible(data), "sos-adapter %s is outside compatibility.cli" % cli.VERSION)
        package = cli.Package(REPO, data)
        paths = cli.Paths("")
        own = cli.own_units(package, "printers")
        for name, rel, _ in package.units():
            text = cli.render_unit(package, rel, "printers", paths, "core.printers/km")
            self.assertEqual([], cli.unit_problems(cli.unit_name("printers", name), text, own))


if __name__ == "__main__":
    unittest.main()
