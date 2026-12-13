"""The sample messages (tests/fixtures/host-fixture.json: what the adapter sends, tests/test_km_push.py) validate against
the published schema of core.printers 1.0: tests/fixtures/core.printers-1.0.schema.json, byte for byte the
print-counters/schema-1.0.json of the integration contract's release 1.1.5 (digiszter/integration-contract). A published
schema never changes; another version of the function is another file there, and here."""

import copy
import hashlib
import json
import os
import unittest

import schema

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
# The sha256 the release's manifest (integration-contract.json) gives for the file.
PUBLISHED = "d7e08bdf282c15a91854c3531a05b767a6d3d470be8dbd036267c280047b762b"


def read(name):
    with open(os.path.join(FIXTURES, name), "rb") as handle:
        return handle.read()


class ContractTest(unittest.TestCase):
    def setUp(self):
        text = read("core.printers-1.0.schema.json")
        self.assertEqual(PUBLISHED, hashlib.sha256(text).hexdigest(), "not the published schema")
        self.schema = json.loads(text.decode("utf-8"))
        self.fixture = json.loads(read("host-fixture.json").decode("utf-8"))

    def test_the_sample_messages_follow_the_published_schema(self):
        function, version = self.fixture["function"].split(" ")
        self.assertTrue(self.schema["$id"].endswith("/%s/%s.json" % (function, version)),
                        "the adapter sends %s %s, the schema is %s" % (function, version, self.schema["$id"]))
        for part in ("integration", "import_integration"):
            self.assertEqual(version, self.fixture[part]["version"])
            self.assertTrue(self.fixture[part]["messages"], part)
            for message in self.fixture[part]["messages"]:
                self.assertEqual([], schema.errors(message["data"], self.schema), "%s: %s" % (part, message["id"]))

    def test_a_broken_sample_message_is_refused(self):
        good = self.fixture["integration"]["messages"][0]["data"]

        def without_unit(data):
            del data["unit"]

        def without_print(data):
            del data["users"][0]["print"]

        def text_counter(data):
            data["users"][0]["print"]["bw"] = "1520"

        def negative_counter(data):
            data["users"][0]["scan"]["total"] = -1

        def bad_device(data):
            data["device"] = "a printer"

        for broken in (without_unit, without_print, text_counter, negative_counter, bad_device):
            data = copy.deepcopy(good)
            broken(data)
            self.assertNotEqual([], schema.errors(data, self.schema), broken.__name__)


if __name__ == "__main__":
    unittest.main()
