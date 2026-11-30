#!/usr/bin/env python3
"""Konica Minolta print counter adapter: read the per-user counters of bizhub printers and push them to School OS.

Runs on a machine of the institution's network (the server does not reach the printers; Python 3.8+, stdlib only) from
a systemd timer (noon and evening). For each printer it logs in to Web Connection as administrator, reads the user list with the
counters (/wcd/a_user.xml, 50 users per range), and logs out again (one admin session at a time: a lingering session
would lock out the next login and the panel's admin mode). It only reads the printers. One printer's failure never
stops the others.

Two targets (KM_TARGET), one source:

  legacy       (default, the behaviour of the 0.x script) POST /api/nyomtatok/szamlalok with X-Digiszter-Token,
               one snapshot per printer, no spool: a run that cannot send loses that run's snapshot.
  integration  the vendor-neutral function core.print_counters 1.0 (documented by School OS):
               POST /api/integration/v1/core.print_counters/<SOS_INSTANCE> with X-Integration-Token, its own
               credential. Every reading is written to a file spool first (atomically), and deleted only after the
               host's durable acknowledgement (accepted or duplicate); a refused message is moved to failed/, never
               deleted. Resending is safe: a message keeps its id, a second delivery is a duplicate.

  km-push.py               one run (what the timer does): read, spool, send
  km-push.py --dry-run     read the printers, print a summary, send and spool nothing
  km-push.py --flush       integration: only send what the spool holds
  km-push.py --status      integration: the last run's status and the spool's content
  km-push.py --import FILE|- --printer ID [--dry-run]
                           send a Web Connection user counter export (the "..._UC_<date>.txt" file, UTF-16 TSV) as
                           that day's snapshot: a starting point from before the first run

Configuration comes from the environment (see km-push.env.example and README.md). Nothing secret is ever printed.
"""

import argparse
import datetime
import hashlib
import http.client
import http.cookiejar
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

VERSION = "1.1.0"
FUNCTION = "core.print_counters"
FUNCTION_VERSION = "1.0"

RANGE = 50
MAX_USERS = 1000
LISTS = ("PrintCounterList", "CopyCounterList", "ScanFaxCounterList", "TotalCounterList")
# The colour page types of the counters (the large size, "...Large", is part of them); the host's PrintCounters::counts().
COLOR_TYPES = ("FullColor", "MonoColor", "BiColor")
DEVICE = re.compile(r"^[0-9A-Za-z._:-]{1,40}$")
COUNTER_MAX = 2147483647

# The waits between two attempts of one run are taken with this function (the tests replace it).
sleep = time.sleep
# A token never goes over plain HTTP: School OS is reached over https only. The tests' fake host on the loopback turns
# this on in the code itself; no setting can.
ALLOW_HTTP = False


class ConfigError(Exception):
    """A setting is missing or wrong: nothing is read or sent."""


def env_int(name, default, minimum=0):
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    if not re.match(r"^\d+$", raw) or int(raw) < minimum:
        raise ConfigError("%s must be a whole number of at least %d" % (name, minimum))
    return int(raw)


def config():
    """The settings from the environment. KM_PRINTERS: `address` or `device-id=address`, separated by |; the device
    id defaults to the address, as the legacy push has always named the printers (their history is kept by it)."""
    printers = []
    for item in os.environ.get("KM_PRINTERS", "").split("|"):
        item = item.strip()
        if not item:
            continue
        device, _, address = item.partition("=") if "=" in item else (item, "", item)
        device, address = device.strip(), address.strip()
        if not DEVICE.match(device) or not address:
            raise ConfigError("KM_PRINTERS: a bad entry (device id: 1-40 of 0-9 A-Z a-z . _ : -)")
        printers.append((device, address))
    if len({d for d, _ in printers}) != len(printers):
        raise ConfigError("KM_PRINTERS: a device id twice")
    target = os.environ.get("KM_TARGET", "legacy").strip() or "legacy"
    if target not in ("legacy", "integration"):
        raise ConfigError("KM_TARGET is legacy or integration")
    url = os.environ.get("DIGISZTER_URL", "").strip().rstrip("/")
    instance = os.environ.get("SOS_INSTANCE", "km").strip()
    if not re.match(r"^[a-z0-9_]{1,40}$", instance):
        raise ConfigError("SOS_INSTANCE: 1-40 of a-z 0-9 _")
    state = os.environ.get("KM_STATE_DIR") or os.environ.get("STATE_DIRECTORY", "").split(":")[0] or "/var/lib/km-push"
    sos_url = os.environ.get("SOS_URL", "").rstrip("/") or url
    used, name = (sos_url, "SOS_URL" if os.environ.get("SOS_URL") else "DIGISZTER_URL") if target == "integration" else (url, "DIGISZTER_URL")
    parts = urllib.parse.urlsplit(used)
    if not parts.hostname or parts.scheme != "https" and not (ALLOW_HTTP and parts.scheme == "http"):
        raise ConfigError("%s must be an https:// address (the token is never sent unencrypted)" % name)
    return {
        "target": target,
        "url": url,
        "token": os.environ.get("DIGISZTER_TOKEN", ""),
        "sos_url": sos_url,
        "sos_instance": instance,
        "sos_token": os.environ.get("SOS_TOKEN", ""),
        "printers": printers,
        "password": os.environ.get("KM_ADMIN_PASSWORD", ""),
        "state": state,
        "max_items": env_int("KM_SPOOL_MAX_ITEMS", 200, 1),
        "max_bytes": env_int("KM_SPOOL_MAX_BYTES", 50 * 1024 * 1024, 1),
        "max_age_days": env_int("KM_SPOOL_MAX_AGE_DAYS", 45, 1),
        "attempts": env_int("KM_SEND_ATTEMPTS", 3, 1),
        "max_wait": env_int("KM_MAX_WAIT", 120),
        "timeout": env_int("KM_HTTP_TIMEOUT", 60, 1),
    }


class Printer:
    """A Web Connection admin session on one printer."""

    def __init__(self, address):
        self.base = "http://%s/wcd/" % address
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.token = None

    def get(self, path):
        return self.opener.open(self.base + path, timeout=30).read()

    def post(self, path, fields):
        return self.opener.open(self.base + path, urllib.parse.urlencode(fields).encode(), timeout=30).read()

    def model(self):
        text = self.get("top.xml").decode("utf-8", "replace")
        match = re.search(r"<ProductName>([^<]*)</ProductName>", text)
        return match.group(1).strip() if match else ""

    def login(self, password):
        self.get("index.html")
        fields = dict.fromkeys(("AuthType", "TrackType", "ExtSvType", "PswcForm", "Mode", "publicuser", "username",
                                "AuthorityType", "ExtServ", "ViewMode", "BrowserMode", "Lang"), "")
        fields.update(func="PSL_LP1_LOG", R_ADM="AdminAdmin", password=password)
        answer = self.post("login.cgi", fields).decode("utf-8", "replace")
        if "a_system_counter.xml" not in answer:
            raise RuntimeError("admin login refused (wrong password, or someone is logged in as administrator)")
        self.token = json.loads(self.get("api/AppReqGetCustomData/_A-00-00001"))["MFP"]["Token"]

    def logout(self):
        if self.token is not None:
            self.post("a_user.cgi", {"func": "PSL_ACO_LGO", "h_token": self.token})
            self.token = None

    def users(self):
        users = []
        for start in range(1, MAX_USERS + 1, RANGE):
            self.post("a_user.cgi", {"func": "PSL_AA_USR_CNT", "h_token": self.token, "H_SRT": start, "H_END": start + RANGE - 1})
            root = ET.fromstring(self.get("a_user.xml"))
            counters = {}
            for counter in root.iter("AuthCounter"):
                counters[counter.findtext("AuthNo")] = {
                    lst.tag: {c.findtext("Type"): int(c.findtext("Count") or 0) for c in lst.iter("Counter")}
                    for lst in counter if lst.tag in LISTS
                }
            found = 0
            for user in root.iter("AuthUserSetting"):
                name = (user.findtext("UserName") or "").strip()
                if not name or user.findtext("UserType") != "User":
                    continue
                found += 1
                number = user.findtext("AuthNo")
                users.append({"azonosito": name, "email": (user.findtext("Address") or "").strip(),
                              "szamlalok": counters.get(number, {}), "counted": number in counters})
            if found == 0:
                break
        return users


def parse_export(raw):
    """A Web Connection user counter export (UTF-16 TSV, its bytes) -> (machine name, 'Y-m-d', 'H:M' or None,
    [{azonosito, email, szamlalok}]). The columns are found by their three-level header (group, subgroup, label), not by
    position: the colour machine has more of them, and there the black pages are "Black", not "Total"."""
    text = raw.decode('utf-16')
    rows = [l.split('\t') for l in text.replace('\r', '').split('\n')]
    date = next(r[4] for r in rows if r and r[0] == 'Date')
    d, m, y = re.match(r'(\d+)/(\d+)/(\d{4})', date.strip()).groups()
    clock = re.search(r'(\d{1,2}):(\d{2})', date)
    head = rows[3:6]
    width = max(len(r) for r in head)
    labels, g1, g2 = [], '', ''
    for i in range(width):
        a = head[0][i].strip() if i < len(head[0]) else ''
        b = head[1][i].strip() if i < len(head[1]) else ''
        c = head[2][i].strip() if i < len(head[2]) else ''
        if a: g1, g2 = a, ''
        if b: g2 = b
        labels.append((g1, g2, c))
    def col(group, sub, leaf):
        for i, l in enumerate(labels):
            if l == (group, sub, leaf):
                return i
        return None
    # On the colour machine the "Total" is black + colour, the black pages are "Black".
    black = 'Black' if col('Copy', 'Total', 'Black') is not None else 'Total'
    spec = {
        'CopyCounterList': {'Bw': [('Copy', 'Total', black)], 'FullColor': [('Copy', 'Total', 'Full Color')],
                            'BiColor': [('Copy', 'Total', '2 Color')], 'MonoColor': [('Copy', 'Total', 'Single Color')]},
        'PrintCounterList': {'Bw': [('Printer', 'Total', black)], 'FullColor': [('Printer', 'Total', 'Full Color')],
                             'BiColor': [('Printer', 'Total', '2 Color')]},
    }
    scans = next((i for i, l in enumerate(labels) if l[0] == 'Scan / Fax' and l[2] == 'Scans'), None)
    users = {}
    for r in rows[6:]:
        if not r or not r[0].strip() or not any(c.strip().isdigit() for c in r[1:]):
            continue
        num = lambda i: int(r[i]) if i is not None and i < len(r) and r[i].strip().isdigit() else 0
        lists = {}
        for lst, types in spec.items():
            lists[lst] = {t: sum(num(col(*k)) for k in keys) for t, keys in types.items() if any(col(*k) is not None for k in keys)}
        lists['ScanFaxCounterList'] = {'DocumentReadTotal': num(scans)}
        users[r[0].strip()] = lists
    machine = next((r[4].strip() for r in rows if r and r[0] == 'Machine Name'), '')
    at = '%02d:%02d' % (int(clock.group(1)), int(clock.group(2))) if clock else None
    return machine, '%s-%02d-%02d' % (y, int(m), int(d)), at, [{'azonosito': k, 'email': '', 'szamlalok': v} for k, v in users.items()]


# --- the vendor-neutral message (core.print_counters 1.0) -------------------------------------------------------------

def _sum(lists, name, types):
    return sum(max(0, int(lists[name].get(t) or 0)) for t in types)


def account(user):
    """One user of the printer as a `users` element of core.print_counters 1.0, or None if the printer gave no counter
    block for it. The values are the legacy push's (the host's PrintCounters::counts()): print and copy black = Bw,
    colour = FullColor + MonoColor + BiColor, scan = DocumentReadTotal. A list the printer did not give is unknown and
    left out (never 0); print is required, so a user without it is left out too."""
    lists = user.get("szamlalok") or {}
    if not user.get("counted", True) or "PrintCounterList" not in lists:
        return None
    item = {"id": user["azonosito"].strip()}
    email = (user.get("email") or "").strip()[:100]
    if email:
        item["email"] = email
    item["print"] = {"bw": _sum(lists, "PrintCounterList", ("Bw",)), "color": _sum(lists, "PrintCounterList", COLOR_TYPES)}
    if "CopyCounterList" in lists:
        item["copy"] = {"bw": _sum(lists, "CopyCounterList", ("Bw",)), "color": _sum(lists, "CopyCounterList", COLOR_TYPES)}
    if "DocumentReadTotal" in lists.get("ScanFaxCounterList", {}):
        item["scan"] = {"total": _sum(lists, "ScanFaxCounterList", ("DocumentReadTotal",))}
    return item


def message(device, model, users, at, day=None, ident=None):
    """One reading of one printer as a message of the integration envelope. The snapshot is full (every account of the
    printer), unless a listed user had no counters: then it is partial, so nobody is dropped for a reading gap. The
    school day comes from `at` (the host computes it in the school's time zone); only an export names its own day."""
    accounts = {}
    missing = 0
    for user in users:
        item = account(user)
        if item is None:
            missing += 1
        elif item["id"]:
            accounts[item["id"]] = item   # an account twice: the last one, as the legacy push
    data = {"device": device, "model": (model or "")[:60], "snapshot": "partial" if missing else "full", "unit": "pages"}
    if day is not None:
        data["day"] = day
    data["users"] = list(accounts.values())
    stamp = at.strftime("%Y%m%dT%H%M%S%z")
    return {"id": ident or "km:%s:%s" % (device, stamp), "occurred_at": at.isoformat(timespec="seconds"), "data": data}, missing


def legacy_payload(device, model, users, day=None):
    payload = {"nyomtato": device, "modell": model, "felhasznalok": [
        {"azonosito": u["azonosito"], "email": u.get("email", ""), "szamlalok": u.get("szamlalok", {})} for u in users]}
    if day is not None:
        payload["datum"] = day
    return payload


def now():
    return datetime.datetime.now().astimezone().replace(microsecond=0)


# --- the spool --------------------------------------------------------------------------------------------------------

class Spool:
    """The readings not yet acknowledged by the host: one JSON file per message in <state>/spool, written atomically
    (a temporary file, fsync, rename, fsync of the directory), in the order of the measurement. A message leaves it
    only after the host's acknowledgement (deleted) or its refusal (moved to <state>/failed, kept for the operator).
    Its limits (count, size) refuse a new reading rather than delete an unsent one; an item older than the maximum age
    (counted from its writing, so a loaded old export is not old) is moved to failed/, not sent."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.dir = os.path.join(cfg["state"], "spool")
        self.failed_dir = os.path.join(cfg["state"], "failed")
        for path in (cfg["state"], self.dir, self.failed_dir):
            os.makedirs(path, mode=0o700, exist_ok=True)
        for name in os.listdir(self.dir):   # an interrupted write: never a message
            if name.endswith(".tmp"):
                os.unlink(os.path.join(self.dir, name))

    @staticmethod
    def _name(msg):
        stamp = datetime.datetime.fromisoformat(msg["occurred_at"]).astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        key = hashlib.sha256(msg["id"].encode()).hexdigest()[:16]
        return "%s-%s-%s.json" % (stamp, msg["data"]["device"], key)

    def items(self):
        return sorted(n for n in os.listdir(self.dir) if n.endswith(".json"))

    def failed(self):
        return sorted(n for n in os.listdir(self.failed_dir) if n.endswith(".json"))

    def size(self):
        return sum(os.path.getsize(os.path.join(self.dir, n)) for n in self.items())

    def add(self, msg):
        """Store one message; returns its file name. Raises OSError (disk full…) or SpoolFull: then nothing is kept."""
        body = json.dumps(msg, ensure_ascii=False, sort_keys=True).encode("utf-8")
        name = self._name(msg)
        if os.path.exists(os.path.join(self.dir, name)):
            return name
        if len(self.items()) + 1 > self.cfg["max_items"] or self.size() + len(body) > self.cfg["max_bytes"]:
            raise SpoolFull("the spool is full (%d items, %d bytes): this reading is not kept" % (len(self.items()), self.size()))
        tmp = os.path.join(self.dir, name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, os.path.join(self.dir, name))
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        self._sync()
        return name

    def age(self, name):
        return time.time() - os.path.getmtime(os.path.join(self.dir, name))

    def read(self, name):
        with open(os.path.join(self.dir, name), "rb") as handle:
            return json.loads(handle.read().decode("utf-8"))

    def done(self, name):
        os.unlink(os.path.join(self.dir, name))
        self._sync()

    def quarantine(self, name, reason):
        os.replace(os.path.join(self.dir, name), os.path.join(self.failed_dir, name))
        with open(os.path.join(self.failed_dir, name[:-5] + ".reason"), "w", encoding="utf-8") as handle:
            handle.write(reason[:300] + "\n")
        self._sync()

    def hold(self):
        """The host's last Retry-After that ended a run's sending: (epoch seconds, reason), or None."""
        try:
            with open(os.path.join(self.cfg["state"], "hold.json"), encoding="utf-8") as handle:
                hold = json.load(handle)
            return float(hold["until"]), str(hold.get("reason", ""))[:200]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return None   # unreadable: the host answers again, and its next Retry-After is kept again

    def hold_until(self, until, reason=""):
        """Keep the time before which no run asks the host (None: the host answered, no wait)."""
        path = os.path.join(self.cfg["state"], "hold.json")
        if until is None:
            if os.path.exists(path):
                os.unlink(path)
            return
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump({"until": int(until), "reason": reason[:200]}, handle)
        os.replace(path + ".tmp", path)

    def _sync(self):
        fd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class SpoolFull(Exception):
    pass


# --- sending ----------------------------------------------------------------------------------------------------------

class Transient(Exception):
    """The host did not take it now: keep it, try again later (retry_after: seconds the host asked for, or None)."""

    def __init__(self, reason, retry_after=None):
        Exception.__init__(self, reason)
        self.retry_after = retry_after


class Refused(Exception):
    """The host refuses every message the same way (credential, binding, size, envelope): keep them all, alert."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: it would take the token to another address (an http:// one, too). It is answered
    as its own status (3xx), which the sending refuses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def post_json(url, headers, payload, timeout):
    """POST a JSON body; (status, parsed body or None, Retry-After header). A network error is Transient."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers=dict({"Content-Type": "application/json"}, **headers))
    try:
        with _opener.open(req, timeout=timeout) as response:
            return response.status, _json(response.read()), response.headers.get("Retry-After")
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read()), e.headers.get("Retry-After") if e.headers else None
    except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", None) or e.__class__.__name__
        raise Transient("no answer from the host (%s): the acknowledgement may be lost, the same id goes again" % reason)


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8") or "null")
    except ValueError:
        return None


def _seconds(value):
    try:
        return max(1, int(str(value).strip()))
    except (TypeError, ValueError):
        return None


def send_message(cfg, msg):
    """One message to core.print_counters: its outcome ('accepted', 'duplicate', 'permanent', 'uncertain') and reason.
    Raises Transient or Refused."""
    url = "%s/api/integration/v1/%s/%s" % (cfg["sos_url"], FUNCTION, cfg["sos_instance"])
    status, body, retry = post_json(url, {"X-Integration-Token": cfg["sos_token"]},
                                    {"version": FUNCTION_VERSION, "messages": [msg]}, cfg["timeout"])
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else ""
    if status == 200 and isinstance(body, dict) and isinstance(body.get("results"), list) and len(body["results"]) == 1:
        result = body["results"][0] if isinstance(body["results"][0], dict) else {}
        if result.get("id") != msg["id"]:
            # an acknowledgement of another message says nothing of this one: nothing is deleted
            raise Refused("the host answered for another message id than %s (not the contract's answer)" % msg["id"])
        outcome = result.get("outcome")
        reason = str(result.get("reason") or "")[:200]
        if outcome == "transient":
            raise Transient("the host: transient (%s)" % reason, _seconds(result.get("retry_after")))
        if outcome in ("accepted", "duplicate", "permanent", "uncertain"):
            return outcome, reason
        raise Transient("the host's answer has no known outcome")
    if status == 200:
        raise Transient("the host's answer is not the contract's")
    if status in (429, 503) or status >= 500:
        raise Transient("the host: HTTP %d %s" % (status, error[:200]), _seconds(retry))
    raise Refused("the host: HTTP %d %s" % (status, error[:200]))


class Run:
    """One run's account: what was read, sent, kept and refused; the alerts; written to <state>/status.json."""

    def __init__(self):
        self.alerts = []
        self.printers = {}
        self.sent = {"accepted": 0, "duplicate": 0}
        self.kept = 0
        self.quarantined = 0
        self.pending = False

    def alert(self, text):
        self.alerts.append(text)
        print("ALERT: %s" % text, file=sys.stderr)


def flush(cfg, spool, run):
    """Send the spool, oldest first, one message per request. Transient: a bounded number of attempts with a doubling
    wait (the host's Retry-After honoured; a longer one ends the run's sending and is kept for the next runs, so none
    of them asks before that time), then the rest waits for the next run. Every item stays until it is acknowledged; a
    refused one goes to failed/."""
    until = spool.hold()
    if until is not None and spool.items():
        if now().timestamp() < until[0]:
            run.pending = True
            run.kept = len(spool.items())
            run.alert("the host asked to wait until %s (%s); %d item(s) kept in the spool, nothing sent"
                      % (datetime.datetime.fromtimestamp(until[0]).astimezone().isoformat(timespec="seconds"), until[1], run.kept))
            return
    for name in spool.items():
        try:
            msg = spool.read(name)
            msg["id"], msg["data"]["device"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            spool.quarantine(name, "unreadable spool item: %s" % e.__class__.__name__)
            run.quarantined += 1
            run.alert("%s: an unreadable spool item, moved to failed/" % name)
            continue
        if spool.age(name) > cfg["max_age_days"] * 86400:
            spool.quarantine(name, "expired: older than %d days, not sent" % cfg["max_age_days"])
            run.quarantined += 1
            run.alert("%s (%s): expired in the spool, moved to failed/" % (msg["id"], msg["data"].get("device", "")))
            continue
        wait = 10
        for attempt in range(1, cfg["attempts"] + 1):
            try:
                outcome, reason = send_message(cfg, msg)
            except Transient as e:
                if attempt == cfg["attempts"] or (e.retry_after or wait) > cfg["max_wait"]:
                    if e.retry_after:
                        spool.hold_until(now().timestamp() + e.retry_after, str(e))
                    run.pending = True
                    run.kept = len(spool.items())
                    run.alert("%s; %d item(s) kept in the spool for the next run" % (e, run.kept))
                    return
                sleep(e.retry_after or wait)
                wait = min(wait * 2, max(cfg["max_wait"], 1))
                continue
            except Refused as e:
                run.pending = True
                run.kept = len(spool.items())
                run.alert("%s; nothing deleted, %d item(s) kept in the spool" % (e, run.kept))
                return
            spool.hold_until(None)
            if outcome in ("accepted", "duplicate"):
                spool.done(name)
                run.sent[outcome] += 1
                print("%s: %s" % (msg["id"], outcome))
            else:
                spool.quarantine(name, "%s: %s" % (outcome, reason))
                run.quarantined += 1
                run.alert("%s: %s by the host (%s), moved to failed/" % (msg["id"], outcome, reason))
            break
    run.kept = len(spool.items())


def write_status(cfg, spool, run):
    status = {"version": VERSION, "at": now().isoformat(timespec="seconds"), "target": cfg["target"],
              "printers": run.printers, "sent": run.sent, "spool": len(spool.items()), "spool_bytes": spool.size(),
              "failed": len(spool.failed()), "hold_until": (spool.hold() or (None,))[0], "alerts": run.alerts}
    path = os.path.join(cfg["state"], "status.json")
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(status, handle, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


# --- the runs ---------------------------------------------------------------------------------------------------------

def read(address, password):
    printer = Printer(address)
    model = printer.model()
    printer.login(password)
    try:
        at = now()
        return model, printer.users(), at
    finally:
        printer.logout()


def legacy_request(cfg, payload):
    req = urllib.request.Request(cfg["url"] + "/api/nyomtatok/szamlalok", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Digiszter-Token": cfg["token"]})
    try:
        with _opener.open(req, timeout=60) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError("School OS -> %d: %s" % (e.code, e.read().decode("utf-8", "replace")[:300]))


def run_legacy(cfg, args):
    if not args.dry_run and not cfg["token"]:
        raise ConfigError("DIGISZTER_TOKEN is not set")
    failed = 0
    for device, address in cfg["printers"]:
        try:
            model, users, _ = read(address, cfg["password"])
            if args.dry_run:
                print("%s (%s): %d users" % (device, model, len(users)))
                continue
            result = legacy_request(cfg, legacy_payload(device, model, users))
            print("%s (%s): %d users stored" % (device, model, result.get("stored", 0)))
        except Exception as e:  # one printer's failure must not stop the others
            failed += 1
            print("%s: %s" % (device, e), file=sys.stderr)
    return 1 if failed else 0


def run_integration(cfg, args, read_printers=True):
    if not args.dry_run and not cfg["sos_token"]:
        raise ConfigError("SOS_TOKEN is not set")
    run = Run()
    spool = None if args.dry_run else Spool(cfg)
    if read_printers:
        for device, address in cfg["printers"]:
            try:
                model, users, at = read(address, cfg["password"])
            except Exception as e:  # one printer's failure must not stop the others
                run.printers[device] = "read failed"
                run.alert("%s: %s" % (device, e))
                continue
            msg, missing = message(device, model, users, at)
            if missing:
                run.alert("%s: %d user(s) without counters, sent as a partial snapshot" % (device, missing))
            if args.dry_run:
                print("%s (%s): %d users, %s snapshot" % (device, model, len(msg["data"]["users"]), msg["data"]["snapshot"]))
                continue
            try:
                spool.add(msg)
                run.printers[device] = "read"
            except (SpoolFull, OSError) as e:
                run.printers[device] = "not kept"
                run.alert("%s: %s" % (device, e if isinstance(e, SpoolFull) else "the spool cannot be written (%s)" % e.__class__.__name__))
    if spool is None:
        return 1 if run.alerts else 0
    flush(cfg, spool, run)
    if spool.failed():
        run.alert("%d refused or expired item(s) in failed/ need attention (README: \"Failed items\")" % len(spool.failed()))
    try:
        write_status(cfg, spool, run)
    except OSError as e:
        run.alert("the status cannot be written (%s)" % e.__class__.__name__)
    print("sent: %d accepted, %d duplicate; spool: %d; failed: %d" % (run.sent["accepted"], run.sent["duplicate"], len(spool.items()), len(spool.failed())))
    return 1 if run.alerts else 0


def import_message(device, raw, model, day, clock, users):
    """An export as one message: its own day, measured at the export's time (local), its id the file's digest, so a
    second load of the same file is a duplicate."""
    local = datetime.datetime.strptime(day + " " + (clock or "00:00"), "%Y-%m-%d %H:%M").astimezone()
    digest = hashlib.sha256(raw).hexdigest()[:20]
    return message(device, model, users, local, day=day, ident="km-import:%s:%s" % (device, digest))[0]


def run_import(cfg, args):
    if not args.printer:
        raise ConfigError("--import needs --printer")
    device = args.printer
    if not DEVICE.match(device):
        raise ConfigError("--printer: a bad device id")
    if args.export == "-":   # from the standard input (systemd-run --pipe … < file)
        raw = sys.stdin.buffer.read()
    else:
        with open(args.export, "rb") as handle:
            raw = handle.read()
    machine, day, clock, users = parse_export(raw)
    model = "bizhub " + machine
    msg = import_message(device, raw, model, day, clock, users)
    if args.dry_run:
        print("%s (%s), %s: %d users" % (device, machine, day, len(users)))
        return 0
    if cfg["target"] == "legacy":
        if not cfg["token"]:
            raise ConfigError("DIGISZTER_TOKEN is not set")
        result = legacy_request(cfg, legacy_payload(device, model, users, day))
        print("%s (%s), %s: %d users stored" % (device, machine, day, result.get("stored", 0)))
        return 0
    if not cfg["sos_token"]:
        raise ConfigError("SOS_TOKEN is not set")
    Spool(cfg).add(msg)
    print("%s (%s), %s: %d users spooled" % (device, machine, day, len(msg["data"]["users"])))
    return run_integration(cfg, argparse.Namespace(dry_run=False), read_printers=False)


def show_status(cfg):
    path = os.path.join(cfg["state"], "status.json")
    if os.path.exists(path):
        print(open(path, encoding="utf-8").read().rstrip())
    else:
        print("no run yet (%s)" % path)
    spool = Spool(cfg)
    for name in spool.items():
        print("spool  %s" % name)
    for name in spool.failed():
        print("failed %s" % name)
    return 1 if spool.failed() else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Push the per-user counters of the bizhub printers to School OS.")
    parser.add_argument("--version", action="version", version="km-push " + VERSION)
    parser.add_argument("--dry-run", action="store_true", help="read the printers, print a summary, send nothing")
    parser.add_argument("--flush", action="store_true", help="integration: send only what the spool holds")
    parser.add_argument("--status", action="store_true", help="integration: the last run and the spool")
    parser.add_argument("--import", dest="export", help="a user counter export file (- : the standard input) to send as that day's snapshot")
    parser.add_argument("--printer", help="--import: the printer's device id (as in KM_PRINTERS)")
    args = parser.parse_args(argv)
    try:
        cfg = config()
        if args.export:
            return run_import(cfg, args)
        if args.status or args.flush:
            if cfg["target"] != "integration":
                raise ConfigError("--status and --flush need KM_TARGET=integration")
            return show_status(cfg) if args.status else run_integration(cfg, args, read_printers=False)
        if not cfg["printers"] or not cfg["password"]:
            raise ConfigError("KM_PRINTERS and KM_ADMIN_PASSWORD must be set")
        return run_legacy(cfg, args) if cfg["target"] == "legacy" else run_integration(cfg, args)
    except ConfigError as e:
        print("km-push: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
