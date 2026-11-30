"""The Konica Minolta adapter's own tests: stdlib unittest, a fake printer and a fake School OS (tests/fakes.py), no
network beyond the loopback, no real printer or credential. Run: ./ci.sh (or python3 -m unittest discover -s tests).

KM_UPDATE_FIXTURES=1 rewrites tests/fixtures/host-fixture.json: what both targets send for the same synthetic reading
(and export). School OS keeps a pinned copy of that file for its host test (tests/PrintCounterKmAdapterTest.php in the
School OS repository)."""

import ast
import contextlib
import datetime
import errno
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from fakes import FakeHost, FakePrinter  # noqa: E402

_spec = importlib.util.spec_from_file_location("km_push", os.path.join(ROOT, "km-push.py"))
km = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(km)

FIXTURE = os.path.join(HERE, "fixtures", "host-fixture.json")
PASSWORD = "minta-jelszo"
SOS_TOKEN = "minta-sos-token"
LEGACY_TOKEN = "minta-regi-token"
BUDAPEST = datetime.timezone(datetime.timedelta(hours=1))
AT = datetime.datetime(2026, 11, 30, 21, 15, 4, tzinfo=BUDAPEST)


def text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def mono_users():
    users = [
        {"no": 1, "name": "minta.anna", "email": "minta.anna@example.org", "counters": {
            "PrintCounterList": {"Bw": 1520}, "CopyCounterList": {"Bw": 310},
            "ScanFaxCounterList": {"DocumentReadTotal": 88}, "TotalCounterList": {"Bw": 1830}}},
        {"no": 2, "name": "0207", "counters": {
            "PrintCounterList": {"Bw": 40210}, "CopyCounterList": {"Bw": 2210}, "ScanFaxCounterList": {"DocumentReadTotal": 940}}},
        {"no": 3, "name": "minta.bela", "email": "minta.bela@example.org", "counters": {
            "PrintCounterList": {"Bw": 0}, "CopyCounterList": {"Bw": 0}, "ScanFaxCounterList": {"DocumentReadTotal": 0}}},
        {"no": 4, "name": "Public", "type": "Public", "counters": {"PrintCounterList": {"Bw": 5}}},
    ]
    # past the first range of 50: the adapter reads every range
    for i in range(5, 58):
        users.append({"no": i, "name": "minta.tanar%02d" % i, "email": "", "counters": {
            "PrintCounterList": {"Bw": i * 10}, "CopyCounterList": {"Bw": i}, "ScanFaxCounterList": {"DocumentReadTotal": 1}}})
    return users


def color_users():
    return [
        {"no": 7, "name": "minta.anna", "email": "minta.anna@example.org", "counters": {
            "PrintCounterList": {"Bw": 300, "FullColor": 200, "MonoColor": 10, "BiColor": 4},
            "CopyCounterList": {"Bw": 12, "FullColor": 3}, "ScanFaxCounterList": {"DocumentReadTotal": 5}}},
        {"no": 9, "name": "minta.cecilia", "email": "", "counters": {
            "PrintCounterList": {"Bw": 0, "FullColor": 7}, "CopyCounterList": {}, "ScanFaxCounterList": {"DocumentReadTotal": 0}}},
    ]


def export_file(path):
    """A synthetic Web Connection user counter export (UTF-16 TSV) of a mono machine, its header in three levels."""
    rows = [
        ["Date", "", "", "", "30/09/2026 7:42"],
        ["Machine Name", "", "", "", "360i"],
        [""],
        ["User Name", "", "", "", "Copy", "", "Printer", "", "Scan / Fax"],
        ["", "", "", "", "Total", "", "Total", "", ""],
        ["", "", "", "", "Total", "", "Total", "", "Scans"],
        ["minta.anna", "", "", "", "300", "", "1400", "", "80"],
        ["0207", "", "", "", "2000", "", "39000", "", "900"],
    ]
    with open(path, "wb") as handle:
        handle.write("\r\n".join("\t".join(r) for r in rows).encode("utf-16"))


class AdapterTest(unittest.TestCase):

    def setUp(self):
        self.tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Budapest"
        time.tzset()
        self.dir = tempfile.mkdtemp(prefix="km-push-test-")
        self.mono = FakePrinter("Minta Mono 360", mono_users(), PASSWORD)
        self.color = FakePrinter("Minta Color 360", color_users(), PASSWORD)
        self.host = FakeHost(SOS_TOKEN, LEGACY_TOKEN)
        self.waits = []
        km.sleep = self.waits.append
        km.ALLOW_HTTP = True   # the fakes speak plain HTTP on the loopback; the rule itself: test_plain_http_is_refused
        self.output = ""

    def tearDown(self):
        for fake in (self.mono, self.color, self.host):
            fake.stop()
        shutil.rmtree(self.dir)
        km.sleep = time.sleep
        km.ALLOW_HTTP = False
        if self.tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.tz
        time.tzset()

    def env(self, **extra):
        values = {
            "TZ": "Europe/Budapest",
            "DIGISZTER_URL": self.host.url,
            "DIGISZTER_TOKEN": LEGACY_TOKEN,
            "KM_PRINTERS": "192.0.2.10=%s|minta-szines=%s" % (self.mono.address, self.color.address),
            "KM_ADMIN_PASSWORD": PASSWORD,
            "KM_TARGET": "integration",
            "SOS_TOKEN": SOS_TOKEN,
            "SOS_INSTANCE": "km",
            "KM_STATE_DIR": self.dir,
            "KM_HTTP_TIMEOUT": "5",
        }
        values.update({k: str(v) for k, v in extra.items()})
        return values

    def run_km(self, *argv, **extra):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(**extra), clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = km.main(list(argv))
        self.output += out.getvalue() + err.getvalue()
        return code, out.getvalue(), err.getvalue()

    def spool(self):
        path = os.path.join(self.dir, "spool")
        return sorted(os.listdir(path)) if os.path.isdir(path) else []

    def failed(self):
        return sorted(n for n in os.listdir(os.path.join(self.dir, "failed")) if n.endswith(".json"))

    def assertNoSecret(self):
        for secret in (PASSWORD, SOS_TOKEN, LEGACY_TOKEN):
            self.assertNotIn(secret, self.output, "a secret in the output")
        for root, _, files in os.walk(self.dir):
            for name in files:
                with open(os.path.join(root, name), "rb") as handle:
                    text = handle.read().decode("utf-8", "replace")
                for secret in (PASSWORD, SOS_TOKEN, LEGACY_TOKEN):
                    self.assertNotIn(secret, text, "a secret in %s" % name)

    # --- the legacy target: the 0.x behaviour, unchanged -------------------------------------------------------------

    def test_legacy_target_sends_what_the_old_script_sent(self):
        code, out, _ = self.run_km(KM_TARGET="legacy", SOS_TOKEN="")
        self.assertEqual(0, code, self.output)
        self.assertEqual(["192.0.2.10", "minta-szines"], [p["nyomtato"] for p in self.host.legacy])
        mono = self.host.legacy[0]
        self.assertEqual("Minta Mono 360", mono["modell"])
        self.assertEqual(56, len(mono["felhasznalok"]), "every range, without the non-User type")
        self.assertEqual({"azonosito": "minta.anna", "email": "minta.anna@example.org", "szamlalok": {
            "PrintCounterList": {"Bw": 1520}, "CopyCounterList": {"Bw": 310}, "ScanFaxCounterList": {"DocumentReadTotal": 88},
            "TotalCounterList": {"Bw": 1830}}}, mono["felhasznalok"][0])
        self.assertEqual([], self.host.seen, "nothing to the new endpoint")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "spool")), "no spool in the legacy target")
        self.assertEqual((1, 1), (self.mono.logins, self.mono.logouts), "one admin session, always closed")
        self.assertNoSecret()

    def test_legacy_target_one_printer_failing_does_not_stop_the_other(self):
        self.mono.busy = True
        code, _, err = self.run_km(KM_TARGET="legacy")
        self.assertEqual(1, code)
        self.assertIn("192.0.2.10: admin login refused", err)
        self.assertEqual(["minta-szines"], [p["nyomtato"] for p in self.host.legacy])

    # --- the integration target ---------------------------------------------------------------------------------------

    def test_integration_sends_the_contract_and_empties_the_spool(self):
        code, out, err = self.run_km()
        self.assertEqual(0, code, self.output)
        path, headers, raw = self.host.requests[0]
        self.assertEqual("/api/integration/v1/core.print_counters/km", path)
        self.assertEqual(SOS_TOKEN, headers["X-Integration-Token"])
        self.assertNotIn("X-Digiszter-Token", headers, "its own credential, not the legacy one")
        envelope = json.loads(raw.decode())
        self.assertEqual("1.0", envelope["version"])
        self.assertEqual(1, len(envelope["messages"]), "one reading per request")
        msg = envelope["messages"][0]
        self.assertRegex(msg["id"], r"^km:192\.0\.2\.10:\d{8}T\d{6}\+0100$")
        self.assertRegex(msg["occurred_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+01:00$", "the capture time with its offset")
        self.assertEqual({"device": "192.0.2.10", "model": "Minta Mono 360", "snapshot": "full", "unit": "pages"},
                         {k: msg["data"][k] for k in ("device", "model", "snapshot", "unit")})
        self.assertNotIn("day", msg["data"], "the host derives the school day from occurred_at")
        self.assertEqual(2, len(self.host.seen))
        self.assertEqual([], self.spool(), "acknowledged: deleted")
        status = json.loads(text(os.path.join(self.dir, "status.json")))
        self.assertEqual(({"192.0.2.10": "read", "minta-szines": "read"}, {"accepted": 2, "duplicate": 0}, 0, []),
                         (status["printers"], status["sent"], status["spool"], status["alerts"]))
        self.assertEqual([], self.host.legacy, "nothing to the legacy endpoint")
        self.assertEqual((1, 1), (self.mono.logins, self.mono.logouts))
        self.assertNoSecret()

    def test_the_values_are_the_legacy_push_values(self):
        self.run_km()
        mono, color = (self.host.stored[i]["data"]["users"] for i in self.host.seen)
        self.assertEqual({"id": "minta.anna", "email": "minta.anna@example.org", "print": {"bw": 1520, "color": 0},
                          "copy": {"bw": 310, "color": 0}, "scan": {"total": 88}}, mono[0])
        self.assertEqual({"id": "0207", "print": {"bw": 40210, "color": 0}, "copy": {"bw": 2210, "color": 0},
                          "scan": {"total": 940}}, mono[1], "no e-mail: left out")
        self.assertEqual(56, len(mono))
        self.assertEqual({"id": "minta.anna", "email": "minta.anna@example.org", "print": {"bw": 300, "color": 214},
                          "copy": {"bw": 12, "color": 3}, "scan": {"total": 5}}, color[0],
                         "colour = FullColor + MonoColor + BiColor, as the host's PrintCounters::counts()")
        self.assertEqual({"bw": 0, "color": 0}, color[1]["copy"], "an empty list: its types are 0, as in the legacy push")

    def test_a_missing_list_is_unknown_and_a_user_without_counters_makes_the_snapshot_partial(self):
        self.mono.users = [
            {"no": 1, "name": "minta.anna", "counters": {"PrintCounterList": {"Bw": 3}}},
            {"no": 2, "name": "minta.bela", "counters": None},
            {"no": 3, "name": " minta.cecilia ", "counters": {"PrintCounterList": {"Bw": 1}, "ScanFaxCounterList": {}}},
        ]
        code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(1, code, "an alert")
        self.assertIn("1 user(s) without counters, sent as a partial snapshot", err)
        data = self.host.stored[self.host.seen[0]]["data"]
        self.assertEqual("partial", data["snapshot"], "a reading gap never drops an account")
        self.assertEqual([{"id": "minta.anna", "print": {"bw": 3, "color": 0}},
                          {"id": "minta.cecilia", "print": {"bw": 1, "color": 0}}], data["users"],
                         "no copy or scan list: unknown, not 0; the id trimmed")

    def test_a_reset_counter_is_sent_as_read_and_no_day_is_made_up(self):
        self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.mono.users = [{"no": 1, "name": "minta.anna", "counters": {"PrintCounterList": {"Bw": 4}}}]
        with mock.patch.object(km, "now", return_value=AT + datetime.timedelta(days=3)):
            self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(2, len(self.host.seen), "two runs, two readings: nothing for the days between")
        self.assertEqual({"bw": 4, "color": 0}, self.host.stored[self.host.seen[1]]["data"]["users"][0]["print"],
                         "the lower value as the printer gave it: the host decides what a reset means")

    def test_one_printer_failing_does_not_stop_the_others(self):
        self.mono.busy = True
        code, _, err = self.run_km()
        self.assertEqual(1, code)
        self.assertIn("ALERT: 192.0.2.10: admin login refused", err)
        self.assertEqual(1, len(self.host.seen))
        status = json.loads(text(os.path.join(self.dir, "status.json")))
        self.assertEqual({"192.0.2.10": "read failed", "minta-szines": "read"}, status["printers"])

    def test_host_down_keeps_the_readings_and_the_next_run_sends_them_in_order(self):
        url = self.host.url
        self.host.stop()
        code, _, err = self.run_km(DIGISZTER_URL="http://127.0.0.1:9")
        self.assertEqual(1, code)
        self.assertIn("kept in the spool for the next run", err)
        kept = self.spool()
        self.assertEqual(2, len(kept))
        self.assertEqual(2, len(self.waits), "bounded attempts with a doubling wait")
        self.assertEqual([10, 20], self.waits)

        # a restart: the host is back, the timer runs again, the old readings go first with their own ids
        self.host = FakeHost(SOS_TOKEN, LEGACY_TOKEN)
        later = AT + datetime.timedelta(hours=2)
        with mock.patch.object(km, "now", return_value=later):
            code, _, _ = self.run_km(DIGISZTER_URL=self.host.url)
        self.assertEqual(0, code, self.output)
        self.assertEqual(4, len(self.host.seen))
        times = [self.host.stored[i]["occurred_at"] for i in self.host.seen]
        self.assertEqual(sorted(times), times, "oldest first")
        self.assertEqual([], self.spool())
        self.assertNotEqual(url, self.host.url)

    def test_a_lost_acknowledgement_is_resent_with_the_same_id_and_is_a_duplicate(self):
        self.host.script = [("drop",)]
        code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address, KM_SEND_ATTEMPTS=1)
        self.assertEqual(1, code)
        self.assertEqual(1, len(self.host.seen), "the host took it")
        self.assertEqual(1, len(self.spool()), "but without its answer the adapter keeps it")
        code, out, _ = self.run_km("--flush")
        self.assertEqual(0, code, self.output)
        self.assertEqual([self.host.seen[0]] * 2, self.host.seen, "the same id again")
        self.assertIn(": duplicate", out)
        self.assertEqual([], self.spool())
        self.assertEqual(1, self.mono.logins, "--flush does not read the printer again")

    def test_503_retry_after_is_honoured(self):
        self.host.script = [("http", 503, {"error": "Helyreállítás miatt átmenetileg szünetel."}, 7)]
        code, _, _ = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(0, code, self.output)
        self.assertEqual([7], self.waits)
        self.assertEqual([], self.spool())

    def test_a_retry_after_beyond_the_run_waits_for_the_next_run(self):
        self.host.script = [("http", 503, {"error": "Karbantartás."}, 300)]
        code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(1, code)
        self.assertEqual([], self.waits, "no 300 s wait inside the run")
        self.assertIn("HTTP 503", err)
        self.assertEqual(1, len(self.spool()))
        self.assertEqual(1, len(self.host.requests))
        status = json.loads(text(os.path.join(self.dir, "status.json")))
        self.assertGreater(status["hold_until"], time.time() + 290)

        # the next run inside the 300 s: it reads and keeps, but does not ask the host
        code, _, err = self.run_km()
        self.assertEqual(1, code)
        self.assertIn("the host asked to wait until", err)
        code, _, err = self.run_km("--flush")
        self.assertEqual(1, code)
        self.assertEqual(1, len(self.host.requests), "no request before the host's time")
        self.assertGreaterEqual(len(self.spool()), 2, "the old reading and the new ones (a reading in the same second is the same message)")

        # after it: everything goes, the wait is forgotten
        later = datetime.datetime.now().astimezone() + datetime.timedelta(seconds=301)
        with mock.patch.object(km, "now", return_value=later):
            code, _, _ = self.run_km("--flush")
        self.assertEqual(0, code, self.output)
        self.assertEqual([], self.spool())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "hold.json")))

    def test_an_acknowledgement_of_another_message_deletes_nothing(self):
        self.host.script = [("ack", "km:192.0.2.10:20200101T000000+0100")]
        code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(1, code)
        self.assertIn("the host answered for another message id", err)
        self.assertIn("nothing deleted", err)
        self.assertEqual(1, len(self.spool()), "kept until its own acknowledgement")
        code, out, _ = self.run_km("--flush")
        self.assertEqual(0, code, self.output)
        self.assertIn(": duplicate", out, "the host had taken it: the resend is a duplicate")
        self.assertEqual([], self.spool())

    def test_plain_http_is_refused_before_anything_is_sent(self):
        km.ALLOW_HTTP = False
        for extra, name in (({}, "DIGISZTER_URL"), ({"KM_TARGET": "legacy"}, "DIGISZTER_URL"), ({"DIGISZTER_URL": ""}, "DIGISZTER_URL"),
                            ({"DIGISZTER_URL": "https://192.0.2.1", "SOS_URL": self.host.url}, "SOS_URL"),
                            ({"DIGISZTER_URL": "ftp://192.0.2.1"}, "DIGISZTER_URL")):
            for argv in ((), ("--flush",)) if extra.get("KM_TARGET") != "legacy" else ((),):
                code, _, err = self.run_km(*argv, **extra)
                self.assertEqual(2, code, (extra, argv))
                self.assertIn("%s must be an https:// address" % name, err)
        self.assertEqual([], self.host.requests, "the token never went out")
        self.assertEqual(0, self.mono.logins, "refused before the printers are read")
        self.assertNoSecret()

    def test_a_redirect_is_not_followed(self):
        other = FakeHost(SOS_TOKEN, LEGACY_TOKEN)
        try:
            self.host.script = [("redirect", other.url)]
            code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
            self.assertEqual(1, code)
            self.assertIn("HTTP 307", err)
            self.assertEqual([], other.requests, "the token does not follow a redirect")
            self.assertEqual(1, len(self.spool()))
            self.host.script = [("redirect", other.url)]
            self.run_km(KM_TARGET="legacy", KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
            self.assertEqual([], other.requests, "nor the legacy token")
        finally:
            other.stop()

    def test_a_transient_outcome_and_429_are_retried(self):
        self.host.script = [("outcome", "transient", "belső hiba"), ("http", 429, {"error": "Túl sok kérés."}, 2)]
        code, _, _ = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(0, code, self.output)
        self.assertEqual([10, 2], self.waits)

    def test_refusals_keep_every_item_and_alert(self):
        for status, error in ((401, "Hiányzó azonosító."), (403, "Érvénytelen azonosító."), (404, "Nincs ilyen integrációs végpont."),
                              (413, "Túl nagy kérés."), (400, "Hibás boríték.")):
            self.host.script = [("http", status, {"error": error}, None)]
            code, _, err = self.run_km("--flush") if self.spool() else self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
            self.assertEqual(1, code)
            self.assertIn("HTTP %d %s" % (status, error), err)
            self.assertIn("nothing deleted", err)
            self.assertEqual(1, len(self.spool()), "HTTP %d" % status)
            self.assertEqual([], self.failed())
        code, _, _ = self.run_km("--flush", SOS_TOKEN="egy-rossz-token")
        self.assertEqual(1, len(self.spool()), "a wrong token: kept too")
        self.assertNoSecret()

    def test_a_permanent_or_uncertain_message_goes_to_failed_and_keeps_alerting(self):
        self.host.script = [("outcome", "permanent", "A mérés ideje (occurred_at) a jövőben van."), ("outcome", "uncertain", "")]
        code, _, err = self.run_km()
        self.assertEqual(1, code)
        self.assertEqual(2, len(self.failed()))
        self.assertIn("permanent by the host (A mérés ideje (occurred_at) a jövőben van.), moved to failed/", err)
        reason = text(os.path.join(self.dir, "failed", self.failed()[0][:-5] + ".reason"))
        self.assertIn("permanent", reason)
        code, _, err = self.run_km("--flush")
        self.assertEqual(1, code, "a failed item alerts until the operator acts")
        self.assertIn("2 refused or expired item(s) in failed/ need attention", err)
        code, out, _ = self.run_km("--status")
        self.assertEqual(1, code)
        self.assertEqual(2, out.count("failed "))

    def test_a_full_spool_refuses_the_new_reading_and_keeps_the_old(self):
        self.host.stop()
        self.run_km(DIGISZTER_URL="http://127.0.0.1:9", KM_PRINTERS="192.0.2.10=%s" % self.mono.address, KM_SEND_ATTEMPTS=1)
        kept = self.spool()
        with mock.patch.object(km, "now", return_value=AT + datetime.timedelta(days=1)):
            code, _, err = self.run_km(DIGISZTER_URL="http://127.0.0.1:9", KM_SPOOL_MAX_ITEMS=1, KM_SEND_ATTEMPTS=1)
        self.assertEqual(1, code)
        self.assertIn("the spool is full", err)
        self.assertEqual(kept, self.spool(), "an unsent reading is never deleted for a new one")
        self.host = FakeHost(SOS_TOKEN, LEGACY_TOKEN)

    def test_a_full_disk_alerts_and_leaves_nothing_half_written(self):
        real = os.fsync

        def full(fd):
            raise OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(km.os, "fsync", full):
            code, _, err = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertIs(real, os.fsync)
        self.assertEqual(1, code)
        self.assertIn("the spool cannot be written (OSError)", err)
        self.assertEqual([], self.spool(), "no temporary file left")
        self.assertEqual([], self.host.seen)

    def test_an_interrupted_write_is_never_sent(self):
        os.makedirs(os.path.join(self.dir, "spool"))
        with open(os.path.join(self.dir, "spool", "20261130T201504Z-abc.json.tmp"), "w") as handle:
            handle.write('{"id": "half')
        code, _, _ = self.run_km(KM_PRINTERS="192.0.2.10=%s" % self.mono.address)
        self.assertEqual(0, code, self.output)
        self.assertEqual(1, len(self.host.seen))
        self.assertEqual([], self.spool())

    def test_an_expired_item_goes_to_failed_not_to_the_host(self):
        self.host.stop()
        self.run_km(DIGISZTER_URL="http://127.0.0.1:9", KM_PRINTERS="192.0.2.10=%s" % self.mono.address, KM_SEND_ATTEMPTS=1)
        name = os.path.join(self.dir, "spool", self.spool()[0])
        old = time.time() - 46 * 86400
        os.utime(name, (old, old))
        self.host = FakeHost(SOS_TOKEN, LEGACY_TOKEN)
        code, _, err = self.run_km("--flush", DIGISZTER_URL=self.host.url)
        self.assertEqual(1, code)
        self.assertIn("expired in the spool, moved to failed/", err)
        self.assertEqual([], self.host.seen)
        self.assertEqual(1, len(self.failed()))

    def test_the_import_keeps_its_day_and_is_a_duplicate_when_loaded_again(self):
        path = os.path.join(self.dir, "360i_MINTA_UC_20260930.txt")
        export_file(path)
        code, _, _ = self.run_km("--import", path, "--printer", "192.0.2.10")
        self.assertEqual(0, code, self.output)
        msg = self.host.stored[self.host.seen[0]]
        self.assertEqual(("2026-09-30", "2026-09-30T07:42:00+02:00", "full"), (msg["data"]["day"], msg["occurred_at"], msg["data"]["snapshot"]))
        self.assertRegex(msg["id"], r"^km-import:192\.0\.2\.10:[0-9a-f]{20}$")
        self.assertEqual([{"id": "minta.anna", "print": {"bw": 1400, "color": 0}, "copy": {"bw": 300, "color": 0}, "scan": {"total": 80}},
                          {"id": "0207", "print": {"bw": 39000, "color": 0}, "copy": {"bw": 2000, "color": 0}, "scan": {"total": 900}}],
                         msg["data"]["users"])
        with open(path, "rb") as handle, mock.patch.object(km.sys, "stdin", io.TextIOWrapper(io.BytesIO(handle.read()))):
            self.run_km("--import", "-", "--printer", "192.0.2.10")
        self.assertEqual([self.host.seen[0]] * 2, self.host.seen, "the same file again (from the standard input): the same id")
        code, _, _ = self.run_km("--import", path, "--printer", "192.0.2.10", KM_TARGET="legacy")
        self.assertEqual(("2026-09-30", "bizhub 360i"), (self.host.legacy[0]["datum"], self.host.legacy[0]["modell"]))

    def test_settings_are_checked_before_anything_is_read(self):
        for extra, text in (({"KM_PRINTERS": "minta 1=192.0.2.10"}, "KM_PRINTERS"), ({"KM_TARGET": "both"}, "KM_TARGET"),
                            ({"SOS_TOKEN": ""}, "SOS_TOKEN is not set"), ({"SOS_INSTANCE": "Km/x"}, "SOS_INSTANCE"),
                            ({"KM_SPOOL_MAX_ITEMS": "0"}, "KM_SPOOL_MAX_ITEMS"),
                            ({"KM_PRINTERS": "a=%s|a=%s" % (self.mono.address, self.color.address)}, "a device id twice")):
            code, _, err = self.run_km(**extra)
            self.assertEqual(2, code, extra)
            self.assertIn(text, err)
        self.assertEqual(0, self.mono.logins)
        code, _, err = self.run_km("--flush", KM_TARGET="legacy")
        self.assertEqual(2, code)

    def test_the_device_id_defaults_to_the_address(self):
        self.run_km(KM_PRINTERS=self.mono.address)
        self.assertEqual(self.mono.address, self.host.stored[self.host.seen[0]]["data"]["device"])

    def test_dry_run_reads_but_sends_and_keeps_nothing(self):
        code, out, _ = self.run_km("--dry-run")
        self.assertEqual(0, code, self.output)
        self.assertIn("192.0.2.10 (Minta Mono 360): 56 users, full snapshot", out)
        self.assertEqual(([], []), (self.host.seen, self.host.legacy))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "spool")))

    def test_the_source_is_python_3_8(self):
        for path in (os.path.join(ROOT, "km-push.py"), os.path.join(HERE, "fakes.py"), __file__):
            ast.parse(text(path), path, feature_version=(3, 8))

    # --- the host fixture ---------------------------------------------------------------------------------------------

    def test_the_host_fixture_is_what_the_adapter_sends(self):
        """Both targets for one synthetic reading at a fixed time (and one export): the host's test replays them."""
        with mock.patch.object(km, "now", return_value=AT):
            self.run_km(KM_TARGET="legacy")
            self.run_km()
            path = os.path.join(self.dir, "360i_MINTA_UC_20260930.txt")
            export_file(path)
            self.run_km("--import", path, "--printer", "192.0.2.10", KM_TARGET="legacy")
            self.run_km("--import", path, "--printer", "192.0.2.10")
        messages = [self.host.stored[i] for i in self.host.seen]
        fixture = {
            "comment": "Generated by tests/test_km_push.py (KM_UPDATE_FIXTURES=1 ./ci.sh). School OS keeps a pinned copy for its host test (tests/PrintCounterKmAdapterTest.php).",
            "adapter": "km-push " + km.VERSION,
            "function": km.FUNCTION + " " + km.FUNCTION_VERSION,
            "legacy": self.host.legacy[:2],
            "integration": {"version": km.FUNCTION_VERSION, "messages": messages[:2]},
            "import_legacy": self.host.legacy[2],
            "import_integration": {"version": km.FUNCTION_VERSION, "messages": messages[2:]},
        }
        text = json.dumps(fixture, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        if os.environ.get("KM_UPDATE_FIXTURES") == "1":
            with open(FIXTURE, "w", encoding="utf-8") as handle:
                handle.write(text)
        with open(FIXTURE, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), text, "the committed host fixture is stale: KM_UPDATE_FIXTURES=1 ./ci.sh")


if __name__ == "__main__":
    unittest.main()
