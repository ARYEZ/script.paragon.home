# -*- coding: utf-8 -*-
"""
Paragon Home
Creator: Aryez
Year: 2026
Part of: Paragon TV Project

netwatch.py -- the whole-home network watch.

Once a minute, on a thread of the master's service, everything the house
leans on is asked whether it is there: the router, the internet, name lookups
(DNS), the NAS, each TV box, each beacon and up to three other devices. And,
from the service's ten-minute sweep of the LAN lights, every light or plug
Paragon Home last turned *on* is checked to still be on.

Inside out
----------
Everything this box reaches goes through the same links in order, and the
first that fails says where the trouble is:

  1. this box's own connection   -- no address and nothing answers
  2. the router                  -- the local network
  3. the internet, by address    -- router fine, internet not: ISP or modem
  4. name lookups (DNS)          -- internet fine, names not
  5. the NAS, the boxes, the beacons, the other devices, the lights

With the router down, everything behind it fails too, and saying so a dozen
times would hide the one thing that matters. Those are "unknown" for the
round -- nothing said, nothing counted, no "back online" either -- and only
"Router is offline" is said. The internet only stands in front of DNS: the
NAS answers with the internet down, so it is still asked.

What is said
------------
The same as the beacon alerts always said, and the words Paragon Transit uses
for a box (beaconwatch.BeaconWatch does the counting): two missed checks in a
row is offline, said once for 30 seconds, again every few minutes while it
stays gone, and once more when it is back:

    NAS is offline
    NAS is still offline: Current Downtime 6 minutes
    NAS is back online: Total Downtime 13 minutes

A light says what it should be doing, who turned it on, and when:

    Hall Lamp should be on but isn't answering (turned on by Rising, Alpha, 5:00 am)
    Hall Lamp should be on but is off (turned on by the phone, 9:12 pm)
    Hall Lamp is still off: Current Downtime 20 minutes
    Hall Lamp is on again: Total Downtime 25 minutes

A light last turned off is never watched: unplugged afterwards, or switched
on by hand, it is doing nothing Paragon Home asked it not to.

Where the knocking comes from
-----------------------------
The knock, the DNS question and the reading of Paragon Transit's box list are
adapted from Paragon Transit's network.py, reboot.py and status.py (same
owner, same house), so the two add-ons test a link the same way and agree on
what is down. A knock opens a TCP connection and closes it again: anything
that answers, even to refuse, is there. No ping command -- it reads the same
on every platform and needs no privileges.

Nothing here touches the Govee listen port or any cloud: the lights' reading
is the service's own sweep, handed over (see NetworkWatch.take_reading).
"""

import base64
import errno
import json
import os
import socket
import sys
import threading
import time

import xbmc

import addon_utils as utils
import beaconwatch
from compat import (HTTPError, HTTPException, Request, URLError, to_bytes,
                    to_text, urlopen)
from devices import CAP_POSITION, CAP_POWER, CAP_STATE, TRANSPORT_CLOUD

# -- how a link is asked (from Paragon Transit's network.py) -----------------

# Knocks per target per round, and how long one may take.
ATTEMPTS = 3
KNOCK_TIMEOUT = 2.0
DNS_TIMEOUT = 5.0

# Ports to knock, most likely to answer first. A router nearly always serves
# its admin page or DNS; a NAS its file share; the two internet addresses are
# Cloudflare's and Google's public DNS, which answer on 443 and 53.
ROUTER_PORTS = (80, 443, 53)
DEVICE_PORTS = (445, 80, 443, 22)
INTERNET = (('1.1.1.1', (443, 53)), ('8.8.8.8', (443, 53)))
DNS_NAMES = ('www.google.com', 'one.one.one.one')

# Asked directly as well as through this machine's own lookups, so a DNS
# failure says whose it was: the router's DNS, or the way out to 1.1.1.1.
PUBLIC_DNS = '1.1.1.1'
DNS_PORT = 53
DNS_QUERY_TIMEOUT = 2.0
_RCODES = {1: 'format error', 2: 'server failure', 4: 'not implemented',
           5: 'refused'}

# Routers whose DNS has answered at least once. Not every router runs DNS,
# and one that never has is not failing when it does not.
_router_dns_seen = set()

_REFUSED = set([errno.ECONNREFUSED, 10061])        # 10061: Windows' refused
_UNREACHABLE = set([getattr(errno, 'EHOSTUNREACH', 113),
                    getattr(errno, 'ENETUNREACH', 101), 10065, 10051])

# The port each address last answered on, so later rounds knock that one.
_answered_on = {}

# A lookup that failed, kept apart from how long one took: 0.0 ms is a time.
_FAILED = object()

if hasattr(time, 'perf_counter'):
    _TICK = time.perf_counter
elif sys.platform.startswith('win'):  # pragma: no cover - Kodi 17 on Windows
    _TICK = time.clock
else:  # pragma: no cover - Kodi 17 on LibreELEC
    _TICK = time.time

# -- the boxes (from Paragon Transit's reboot.py and places.py) --------------

TRANSIT_ID = 'script.paragon.transit'
PLACES_FILE = 'places.json'
# The id Transit's own entry for the box it runs on always has.
LOCAL_ID = 'local'
# Kodi's own default for its web server, and so for JSON-RPC over HTTP.
BOX_PORT = 8080
BOX_TIMEOUT = 5
NETWORK_SCHEMES = ('smb', 'nfs', 'sftp', 'ssh', 'ftp', 'ftps', 'http',
                   'https', 'dav', 'davs')
LOOPBACK = ('127.0.0.1', 'localhost', '::1')

# A beacon asked for its /status, as the beacon alerts always did.
BEACON_TIMEOUT = 4.0

# -- what is watched, and the defaults Transit uses --------------------------

DEFAULT_ROUTER = '10.0.0.1'
DEFAULT_NAS_NAME = 'NAS'
DEFAULT_NAS_ADDRESS = '10.0.0.39'
DEFAULT_REMIND_MINUTES = 5
DEFAULT_KEEP_DAYS = 14

# How long a round may take altogether before what has not answered counts
# as not answering. Each check has its own timeout well inside this.
ROUND_LIMIT = 40

# The order things are listed in, which is the order they are asked in.
ORDER = ('this-box', 'router', 'internet', 'dns', 'nas', 'box', 'beacon',
         'device', 'light')

# -- where it is kept ----------------------------------------------------------

FOLDER = 'network'
STATUS_FILE = 'status.json'
HISTORY_FILE = 'history.json'
CSV_PREFIX = 'network-'

# A drop shorter than this is "a brief drop" in the history: one missed round.
BRIEF_SECONDS = 120
# The history keeps this many events at most, whatever the days allow.
MAX_EVENTS = 500
# How many lines of history the web remote and the menu show.
HISTORY_SHOWN = 20

# Half a minute on screen, whatever the notifications setting says.
ALERT_MILLIS = 30000


def _clock():
    return _TICK()


# ---------------------------------------------------------------------------
# Knocking
# ---------------------------------------------------------------------------

def _connect(address, port, timeout):
    """Open a connection and close it. Its own function so tests stand in."""
    connection = socket.create_connection((address, port), timeout)
    connection.close()


def knock(address, port, timeout=KNOCK_TIMEOUT):
    """(answered, milliseconds, why) for one knock on one port."""
    started = _clock()
    try:
        _connect(address, port, timeout)
        return True, (_clock() - started) * 1000.0, ''
    except socket.timeout:
        return False, None, 'did not answer'
    except (socket.error, OSError) as exc:
        code = getattr(exc, 'errno', None)
        if code is None and getattr(exc, 'args', None):
            code = exc.args[0]
        if code in _REFUSED:
            # Turned away, which only something that is there can do.
            return True, (_clock() - started) * 1000.0, ''
        if code in _UNREACHABLE:
            return False, None, 'unreachable'
        return False, None, '%s' % exc


class Probe(object):
    """One target's round: up or not, how fast, how much was lost."""

    def __init__(self, name, address=''):
        self.name = name
        self.address = address
        self.up = False
        self.ms = None          # average reply time of the answers
        self.lost = 0           # checks of `attempts` that got no answer
        self.attempts = ATTEMPTS
        self.why = ''

    def quality(self):
        """"3 ms", "450 ms, 1 of 3 lost", or why it is down."""
        if not self.up:
            return self.why or 'no answer'
        text = '%d ms' % round(self.ms) if self.ms is not None else 'answered'
        if self.lost:
            text += ', %d of %d lost' % (self.lost, self.attempts)
        return text


def answered(name, address, ms=None, why=''):
    """A Probe for something asked once that answered (or not, with `why`)."""
    found = Probe(name, address)
    found.attempts = 1
    found.up = not why
    found.ms = ms if found.up else None
    found.lost = 0 if found.up else 1
    found.why = why
    return found


def probe(name, address, ports, timeout=KNOCK_TIMEOUT):
    """Knock on `address` ATTEMPTS times. A Probe.

    The first knock tries each port until one answers; the rest use only the
    port that answered, or the likeliest one if none did -- so a device that
    is off costs one search of its ports, not three.
    """
    found = Probe(name, address)
    remembered = _answered_on.get(address)
    order = ([remembered] if remembered in ports else []) + \
        [port for port in ports if port != remembered]
    times = []
    for attempt in range(ATTEMPTS):
        tried = order if attempt == 0 else order[:1]
        for port in tried:
            yes, ms, why = knock(address, port, timeout)
            if yes:
                times.append(ms)
                _answered_on[address] = port
                order = [port] + [p for p in order if p != port]
                break
            found.why = why
    found.lost = ATTEMPTS - len(times)
    found.up = bool(times)
    if times:
        found.ms = sum(times) / len(times)
        found.why = ''
    return found


def best(name, probes):
    """One Probe from several that test the same thing: up if any is."""
    up = [one for one in probes if one.up]
    if not up:
        found = Probe(name)
        found.lost = ATTEMPTS
        found.why = probes[0].why if probes else 'no answer'
        return found
    chosen = min(up, key=lambda one: (one.lost, one.ms))
    chosen.name = name
    return chosen


# ---------------------------------------------------------------------------
# Name lookups
# ---------------------------------------------------------------------------

def _resolve(name):
    """Look a name up. Its own function so tests stand in."""
    socket.getaddrinfo(name, 443)


def _dns_query(server, name, timeout):
    """Ask `server` one DNS question for `name`: its reply code. Raises if
    there is no reply. Its own function so tests stand in."""
    import random
    import struct
    ident = random.randint(0, 0xffff)
    question = b''.join(struct.pack('!B', len(part)) + to_bytes(part)
                        for part in name.split('.') if part) + b'\0'
    packet = (struct.pack('!HHHHHH', ident, 0x0100, 1, 0, 0, 0) + question +
              struct.pack('!HH', 1, 1))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, (server, DNS_PORT))
        while True:
            data, _sender = sock.recvfrom(1500)
            if len(data) < 12:
                continue
            reply, flags = struct.unpack('!HH', data[:4])
            if reply == ident and flags & 0x8000:
                return flags & 0x000f
    finally:
        sock.close()


def ask_server(server, name=DNS_NAMES[0], timeout=DNS_QUERY_TIMEOUT):
    """(answered, milliseconds, why) for one DNS question to one server.
    "No such name" is an answer; "server failure" is not."""
    started = _clock()
    try:
        code = _dns_query(server, name, timeout)
    except socket.timeout:
        return False, None, 'did not answer'
    except (socket.error, OSError) as exc:
        return False, None, '%s' % exc
    if code in (0, 3):
        return True, (_clock() - started) * 1000.0, ''
    return False, None, 'answered %s' % _RCODES.get(code, 'error %d' % code)


def probe_dns(names=DNS_NAMES, timeout=DNS_TIMEOUT, router=None):
    """Can names be looked up, and if not, whose DNS has failed?

    This machine's own lookups of `names`, and one question each straight to
    the router's DNS and to 1.1.1.1, all at once with a deadline (a lookup
    has no timeout of its own). Up when this machine's lookups work and the
    router's DNS -- once it has been seen to answer -- still does.
    """
    found = Probe('DNS')
    found.attempts = len(names)
    answers = [None] * len(names)
    errors = [''] * len(names)
    servers = {}

    def one(index, name):
        started = _clock()
        try:
            _resolve(name)
            answers[index] = (_clock() - started) * 1000.0
        except Exception as exc:
            answers[index] = _FAILED
            errors[index] = '%s' % exc

    def direct(label, server):
        servers[label] = ask_server(server)

    threads = [threading.Thread(target=one, args=(index, name))
               for index, name in enumerate(names)]
    if router:
        threads.append(threading.Thread(target=direct,
                                        args=('router', router)))
    threads.append(threading.Thread(target=direct,
                                    args=('public', PUBLIC_DNS)))
    for thread in threads:
        thread.daemon = True
        thread.start()
    deadline = time.time() + timeout
    for thread in threads:
        thread.join(max(deadline - time.time(), 0))

    times = [ms for ms in answers if ms is not None and ms is not _FAILED]
    found.lost = len(names) - len(times)
    if times:
        found.ms = sum(times) / len(times)
    own_ok = bool(times)

    router_answer = servers.get('router') or (None, None, '')
    router_ok, router_why = router_answer[0], router_answer[2]
    public_ok = (servers.get('public') or (False,))[0]
    if router and router_ok:
        _router_dns_seen.add(router)
    router_counts = bool(router) and router in _router_dns_seen
    router_failing = router_counts and not router_ok
    found.up = own_ok and not router_failing

    if found.up:
        return found
    if router_failing and public_ok:
        found.why = "the router's DNS is not answering (%s is)" % PUBLIC_DNS
    elif router_failing:
        found.why = "no DNS answers - not the router's, not %s" % PUBLIC_DNS
    elif public_ok:
        found.why = ('names could not be looked up (%s answers) - %s'
                     % (PUBLIC_DNS, _first_error(errors, answers, timeout)))
    else:
        found.why = ('names could not be looked up, and %s does not answer'
                     % PUBLIC_DNS)
    if router_failing and router_why:
        found.why += ' (router: %s)' % router_why
    return found


def _first_error(errors, answers, timeout):
    for error, answer in zip(errors, answers):
        if error:
            return error
        if answer is None:
            return 'no answer within %d s' % timeout
    return 'no answer'


# ---------------------------------------------------------------------------
# The TV boxes: Paragon Transit's list, each asked JSONRPC.Ping
# ---------------------------------------------------------------------------

def address_of(base):
    """The network address in a box's folder, or None: smb://10.0.0.99/Home/
    is 10.0.0.99. A user, password or port in the URL is the share's and is
    dropped; a local path or special:// has no box behind it."""
    base = (base or '').strip()
    if '://' not in base:
        return None
    scheme, rest = base.split('://', 1)
    if scheme.lower() not in NETWORK_SCHEMES:
        return None
    authority = rest.split('/', 1)[0].rsplit('@', 1)[-1]
    if authority.startswith('['):
        address = authority[1:].split(']', 1)[0]
    else:
        address = authority.split(':', 1)[0]
    return address or None


def _transit():
    try:
        import xbmcaddon

        return xbmcaddon.Addon(TRANSIT_ID)
    except Exception:
        # Not installed: Kodi raises, and the type has varied.
        return None


def own_address():
    """This machine's address, or '' when it has none to speak of."""
    try:
        address = to_text(xbmc.getIPAddress() or '')
    except Exception:
        address = ''
    return '' if address in ('', '0.0.0.0', '127.0.0.1') else address


def own_addresses():
    found = set(LOOPBACK)
    address = own_address()
    if address:
        found.add(address.lower())
    return found


def transit_boxes(mine=None):
    """[(id, name, address)] from Paragon Transit's box list, leaving out its
    entry for the box it runs on and any box at this machine's own address --
    asking itself says nothing. Empty when Transit is not installed."""
    addon = _transit()
    if addon is None:
        return []
    folder = utils._translate(addon.getAddonInfo('profile'))
    path = os.path.join(folder, PLACES_FILE) if folder else ''
    if not path or not os.path.isfile(path):
        return []
    try:
        handle = open(path, 'r')
        try:
            raw = json.loads(to_text(handle.read()))
        finally:
            handle.close()
    except (IOError, OSError, ValueError) as exc:
        utils.log('Network watch: could not read Transit\'s boxes: %s' % exc)
        return []
    mine = own_addresses() if mine is None else mine
    boxes = []
    seen = set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        box_id = entry.get('id')
        if not box_id or not hasattr(box_id, 'strip'):
            continue
        box_id = box_id.strip().lower()
        address = address_of(entry.get('base'))
        if box_id == LOCAL_ID or box_id in seen or not address \
                or address.lower() in mine:
            continue
        seen.add(box_id)
        name = entry.get('name')
        name = name.strip() if name and hasattr(name, 'strip') else ''
        boxes.append((box_id, name or box_id, address))
    return boxes


def transit_rpc():
    """(port, username, password) for the boxes' JSON-RPC, as Transit has
    them set (Settings - Reload and reboot), or Kodi's defaults."""
    addon = _transit()
    port, user, password = BOX_PORT, 'kodi', ''
    if addon is not None:
        try:
            port = int(addon.getSetting('rpc_port') or BOX_PORT)
        except (TypeError, ValueError):
            port = BOX_PORT
        user = addon.getSetting('rpc_user') or user
        password = addon.getSetting('rpc_password') or ''
    return port, user, password


def _post(url, body, username='', password='', timeout=BOX_TIMEOUT):
    """POST `body` as JSON. The reply's text. Its own function so tests
    stand in for the network."""
    request = Request(url, data=to_bytes(json.dumps(body)))
    request.add_header('Content-Type', 'application/json')
    if username:
        token = base64.b64encode(to_bytes('%s:%s' % (username, password)))
        request.add_header('Authorization', 'Basic %s' % to_text(token))
    handle = urlopen(request, timeout=timeout)
    try:
        return to_text(handle.read())
    finally:
        handle.close()


def ping_box(name, address, port=BOX_PORT, username='', password='',
             timeout=BOX_TIMEOUT):
    """Ask one box JSONRPC.Ping, which Kodi and PR7-TV both answer. A Probe.

    Any HTTP answer at all is a box that is up -- a wrong password (401)
    still means Kodi's web server is there -- so only no answer is down.
    """
    host = '[%s]' % address if ':' in address else address
    url = 'http://%s:%d/jsonrpc' % (host, int(port))
    started = _clock()
    try:
        _post(url, {'jsonrpc': '2.0', 'method': 'JSONRPC.Ping', 'id': 1},
              username, password, timeout)
    except HTTPError:
        pass
    except URLError as exc:
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, socket.timeout):
            return answered(name, address, why='did not answer')
        return answered(name, address, why=(
            'would not connect - is it on, with "Allow remote control via '
            'HTTP" switched on?'))
    except socket.timeout:
        return answered(name, address, why='did not answer')
    except HTTPException:
        # Connected and answered, if not with anything whole: it is there.
        pass
    except (socket.error, OSError) as exc:
        return answered(name, address, why='%s' % exc)
    return answered(name, address, ms=(_clock() - started) * 1000.0)


def ask_beacon(device, transport):
    """A beacon asked for its /status, the cheapest thing it answers."""
    from speaker_driver import SpeakerDriver
    from speaker_lan import SpeakerError

    name = device.name or device.ip
    started = _clock()
    try:
        transport.status(device.ip, SpeakerDriver._port(device))
    except SpeakerError as exc:
        return answered(name, device.ip, why='%s' % exc)
    return answered(name, device.ip, ms=(_clock() - started) * 1000.0)


# ---------------------------------------------------------------------------
# What to watch
# ---------------------------------------------------------------------------

def read_settings():
    """Settings - Network watch, as one dict.

    The router's and the NAS's addresses are read with no fallback: Kodi
    hands back settings.xml's default (10.0.0.1, 10.0.0.39) for a field
    nobody has touched, and an emptied field is how one is left out.
    """
    devices = []
    # Spelt out rather than built from the slot number, so the settings
    # check (tests/validate_addon.py) sees each one read.
    for name, where in (
            (utils.get_setting('device1_name', ''),
             utils.get_setting('device1_address', '')),
            (utils.get_setting('device2_name', ''),
             utils.get_setting('device2_address', '')),
            (utils.get_setting('device3_name', ''),
             utils.get_setting('device3_address', ''))):
        if where.strip():
            devices.append((name.strip() or where.strip(), where.strip()))
    nas = utils.get_setting('nas_address', '').strip()
    nas_name = utils.get_setting('nas_name', DEFAULT_NAS_NAME).strip()
    return {
        'on': utils.get_bool('network_watch', True),
        'router': utils.get_setting('router_address', '').strip(),
        'internet': utils.get_bool('watch_internet', True),
        'dns': utils.get_bool('watch_dns', True),
        'nas': (nas_name or nas, nas) if nas else None,
        'boxes': utils.get_bool('watch_boxes', True),
        # The beacon alerts' own switch and reminder, kept under their old
        # ids so a house that had set them keeps what it set.
        'beacons': utils.get_bool('beacon_alerts', True),
        'devices': devices,
        'lights': utils.get_bool('watch_lights', True),
        'repeat': max(0, utils.get_int('beacon_alert_repeat',
                                       DEFAULT_REMIND_MINUTES)),
        'days': max(1, utils.get_int('network_days', DEFAULT_KEEP_DAYS)),
    }


class Target(object):
    """One thing to ask: its key, what to call it, and how to ask it."""

    def __init__(self, key, name, kind, address, ask):
        self.key = key
        self.name = name
        self.kind = kind
        self.address = address
        self.ask = ask


def targets(app, config, transport=None):
    """Everything to ask this round, inside out. The lights are not here:
    they are read by the service's own sweep, not asked by this thread."""
    found = []
    router = config.get('router')
    if router:
        found.append(Target('router', 'Router', 'router', router,
                            lambda: probe('Router', router, ROUTER_PORTS)))
    if config.get('internet'):
        def internet():
            return best('Internet', [probe('Internet', address, ports)
                                     for address, ports in INTERNET])
        found.append(Target('internet', 'Internet', 'internet', '', internet))
    if config.get('dns'):
        found.append(Target('dns', 'DNS', 'dns', '',
                            lambda: probe_dns(router=router or None)))
    if config.get('nas'):
        name, address = config['nas']
        found.append(Target('nas', name, 'nas', address,
                            lambda: probe(name, address, DEVICE_PORTS)))
    if config.get('boxes'):
        port, user, password = transit_rpc()
        for box_id, name, address in transit_boxes():
            found.append(Target(
                'box:%s' % box_id, name, 'box', address,
                lambda n=name, a=address: ping_box(n, a, port, user,
                                                   password)))
    if config.get('beacons'):
        if transport is None:
            from speaker_lan import SpeakerTransport

            transport = SpeakerTransport(timeout=BEACON_TIMEOUT)
        for device in app.enabled_devices:
            if device.driver == 'speaker' and device.ip:
                found.append(Target(
                    'beacon:%s' % device.device_id, device.name or device.ip,
                    'beacon', device.ip,
                    lambda d=device: ask_beacon(d, transport)))
    for name, address in config.get('devices') or []:
        found.append(Target('device:%s' % address, name, 'device', address,
                            lambda n=name, a=address: probe(n, a,
                                                            DEVICE_PORTS)))
    return found


def measure(found, limit=ROUND_LIMIT):
    """Ask every target at once, a thread each. {key: Probe}.

    A target that raises, or has not answered by `limit`, counts as not
    answering -- one going wrong must not take the round down with it.
    """
    results = {}

    def one(target):
        try:
            results[target.key] = target.ask()
        except Exception as exc:
            results[target.key] = answered(target.name, target.address,
                                           why='checking it failed: %s' % exc)

    threads = [threading.Thread(target=one, args=(target,))
               for target in found]
    for thread in threads:
        thread.daemon = True
        thread.start()
    deadline = time.time() + limit
    for thread in threads:
        thread.join(max(deadline - time.time(), 0))
    for target in found:
        if target.key not in results:
            results[target.key] = answered(target.name, target.address,
                                           why='no answer in time')
    return results


# ---------------------------------------------------------------------------
# What it means
# ---------------------------------------------------------------------------

class Condition(object):
    """One thing that is up (True), down (False), or not knowable this round
    (None), with `behind` saying why not."""

    def __init__(self, key, name, kind, address='', up=None, ms=None,
                 why='', behind=''):
        self.key = key
        self.name = name
        self.kind = kind
        self.address = address
        self.up = up
        self.ms = ms
        self.why = why
        self.behind = behind
        self.extra = {}

    def entry(self):
        found = {'key': self.key, 'name': self.name, 'kind': self.kind,
                 'address': self.address, 'up': self.up,
                 'ms': None if self.ms is None else int(round(self.ms)),
                 'why': self.why, 'behind': self.behind}
        found.update(self.extra)
        return found


def diagnose(found, results, own):
    """The conditions this round, in ORDER, the first failed link counted
    and what is behind it unknown. (conditions, local_ok, behind) -- the
    last two for the lights, which are judged on the same footing."""
    conditions = []
    # No address and nothing answering: this box is off the network. An
    # address Kodi cannot report, with the router answering, is not that.
    any_answer = any(result.up for result in results.values())
    own_ok = bool(own) or any_answer
    conditions.append(Condition(
        'this-box', "This box's network", 'this-box', own, own_ok,
        why='' if own_ok else 'no network address'))
    behind = 'this box has no network'

    router = results.get('router')
    router_ok = None
    if router is not None:
        router_ok = router.up if own_ok else None
    local_ok = own_ok and router_ok is not False
    if own_ok:
        behind = 'the router is down'

    internet_ok = None
    for target in found:
        result = results[target.key]
        if target.kind == 'router':
            up = router_ok
            why_not = 'this box has no network'
        elif target.kind == 'dns' and 'internet' in results:
            internet_ok = results['internet'].up if local_ok else None
            up = result.up if internet_ok else None
            why_not = (behind if internet_ok is None
                       else 'the internet is down')
        else:
            up = result.up if local_ok else None
            why_not = behind
        conditions.append(Condition(
            target.key, target.name, target.kind, target.address, up,
            result.ms if up else None, '' if up else result.why,
            why_not if up is None else ''))
    return conditions, local_ok, behind


# ---------------------------------------------------------------------------
# Lights and plugs that should be on
# ---------------------------------------------------------------------------

def _clock_words(stamp, now):
    """"5:00 am", "yesterday 9:12 pm", "Mon 12 Dec 9:12 pm"."""
    then, today = time.localtime(stamp), time.localtime(now)
    said = '%d:%02d %s' % ((then.tm_hour % 12) or 12, then.tm_min,
                           'am' if then.tm_hour < 12 else 'pm')
    if then[:3] == today[:3]:
        return said
    if then[:3] == time.localtime(now - 86400)[:3]:
        return 'yesterday %s' % said
    return '%s %s' % (time.strftime('%a %d %b', then), said)


def turned_on_by(record, now):
    """"Rising, Alpha, 5:00 am" -- who, and when."""
    by = (record or {}).get('by') or utils.ADDON_NAME
    at = (record or {}).get('at')
    if not at:
        return by
    return '%s, %s' % (by, _clock_words(at, now))


def watchable(app, device):
    """Whether this is a light or plug read over the LAN by the service's
    sweep -- never a cloud light (that would be spending Govee's or
    SwitchBot's allowance), never a beacon, lock or blind, and never the
    whole-plug entry of a plug whose outlets are listed: those are watched
    one by one."""
    controller = app.controller
    caps = controller.capabilities(device)
    if CAP_POWER not in caps or CAP_STATE not in caps:
        return False
    # A blind has power (open and close live there) but is not a light; a
    # beacon or a lock has no power at all, so the check above has them.
    if CAP_POSITION in caps:
        return False
    if not controller.can_locate(device):
        return False
    if controller.pick_transport(device) == TRANSPORT_CLOUD:
        return False
    driver = controller.driver_for(device)
    is_master = getattr(driver, 'is_master', None)
    if is_master is not None and getattr(driver, 'native_id', None):
        try:
            if is_master(device) and app.covered_by(device):
                return False
        except Exception:
            return False
    return True


def watched_lights(app):
    """[(device, its last power record)] for every enabled light or plug
    Paragon Home last turned on."""
    log = app.power_log
    found = []
    for device in app.enabled_devices:
        record = log.get(device.device_id)
        if not isinstance(record, dict) or record.get('power') != 'on':
            continue
        try:
            if not watchable(app, device):
                continue
        except Exception as exc:
            utils.debug('Network watch: %s: %s' % (device.name, exc))
            continue
        found.append((device, record))
    return found


def judge_lights(app, reading, local_ok, behind, now):
    """One condition per watched light, from the sweep's `reading`
    ({'at', 'states'}). A light the sweep did not read, or read before it
    was turned on, is unknown."""
    conditions = []
    states = (reading or {}).get('states') or {}
    read_at = (reading or {}).get('at')
    for device, record in watched_lights(app):
        condition = Condition('light:%s' % device.device_id, device.name,
                              'light', device.ip)
        condition.extra = {'by': turned_on_by(record, now),
                           'power_at': record.get('at'),
                           'read_at': read_at}
        condition.mark = record.get('at')
        if read_at is None or device.device_id not in states \
                or read_at < (record.get('at') or 0):
            condition.behind = 'not read since it was turned on'
        elif not local_ok:
            condition.behind = behind
        else:
            state = states.get(device.device_id)
            power = (state or {}).get('power') if state is not None else None
            if state is None:
                condition.up = False
                condition.why = "isn't answering"
                condition.extra['still'] = 'not answering'
            elif power == 'on':
                condition.up = True
            elif power == 'off':
                condition.up = False
                condition.why = 'is off'
                condition.extra['still'] = 'off'
            else:
                condition.behind = 'it did not say whether it is on'
        conditions.append(condition)
    return conditions


# ---------------------------------------------------------------------------
# History and a CSV a day
# ---------------------------------------------------------------------------

def folder():
    return os.path.join(utils.PROFILE_PATH, FOLDER)


def _write(path, payload):
    """Write JSON beside `path` and move it into place, so a reader in the
    other interpreter never sees half a file."""
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        os.makedirs(directory)
    temporary = path + '.new'
    handle = open(temporary, 'w')
    try:
        handle.write(json.dumps(payload, indent=1, sort_keys=True))
    finally:
        handle.close()
    if os.path.exists(path):
        os.remove(path)
    os.rename(temporary, path)


def _read(path, default):
    try:
        handle = open(path, 'r')
        try:
            return json.loads(to_text(handle.read()))
        finally:
            handle.close()
    except (IOError, OSError, ValueError):
        return default


# What each kind of outage means, for the history: (what, where to look).
MEANING = {
    'this-box': ('This box lost its network', 'its own cable or Wi-Fi'),
    'router': ('Router unreachable', 'the router, a switch, a cable or the '
               'Wi-Fi'),
    'internet': ('Internet down, router OK', 'the ISP or the modem'),
    'dns': ('Name lookups failing, internet OK', 'DNS'),
    'nas': ('%s offline', ''),
    'box': ('%s offline', ''),
    'beacon': ('%s offline', ''),
    'device': ('%s offline', ''),
    'light': ('%s not on', ''),
}


class History(object):
    """Outages, start to end, kept on disk; and a CSV line per check a day.

    An outage opens at the first failed round and closes at the first good
    one; a single missed round is kept too, as a brief drop -- for a network
    that keeps dropping, the short ones are the clue. A light opens only once
    it has been said: one missed reading is a Wi-Fi bulb being one.
    """

    def __init__(self, where=None, days=DEFAULT_KEEP_DAYS):
        self.where = where or folder()
        self.days = days
        self.events = self._load()

    def _path(self, name):
        return os.path.join(self.where, name)

    def _load(self):
        found = _read(self._path(HISTORY_FILE), [])
        return [event for event in found if isinstance(event, dict)] \
            if isinstance(found, list) else []

    def _save(self):
        try:
            _write(self._path(HISTORY_FILE), self.events)
        except (IOError, OSError) as exc:
            utils.log('Could not save the network history: %s' % exc,
                      xbmc.LOGERROR)

    def open_event(self, key):
        for event in self.events:
            if event.get('key') == key and event.get('end') is None:
                return event
        return None

    def update(self, now, conditions):
        """Open and close outages from one round. True if anything changed.
        A condition's `down` (its `up`, unless it says otherwise) decides."""
        changed = False
        for condition in conditions:
            down = getattr(condition, 'down', None)
            if down is None:
                if condition.up is None:
                    continue
                down = condition.up is False
            event = self.open_event(condition.key)
            if down and event is None:
                self.events.append({
                    'key': condition.key, 'name': condition.name,
                    'kind': condition.kind,
                    'start': getattr(condition, 'since', None) or now,
                    'end': None,
                    'detail': condition.why or '',
                    'by': condition.extra.get('by', '')})
                changed = True
            elif down and event is not None and condition.why \
                    and event.get('detail') != condition.why:
                event['detail'] = condition.why
                changed = True
            elif not down and event is not None:
                # A light's own moment is its reading's, not the round's.
                event['end'] = getattr(condition, 'at', None) or now
                changed = True
        cutoff = now - self.days * 86400
        kept = [event for event in self.events
                if event.get('end') is None or event['end'] >= cutoff]
        kept = kept[-MAX_EVENTS:]
        if len(kept) != len(self.events):
            self.events = kept
            changed = True
        if changed:
            self._save()
        return changed

    def close_all_but(self, now, keys):
        """Close what is no longer watched -- taken off the list, or the
        watch switched off -- so it does not read as ongoing for ever."""
        changed = False
        for event in self.events:
            if event.get('end') is None and event.get('key') not in keys:
                event['end'] = now
                changed = True
        if changed:
            self._save()
        return changed

    def log(self, now, conditions):
        """One line per thing checked to today's CSV, and old days cleared.
        A plain CSV a spreadsheet opens."""
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))
        rows = []
        for condition in conditions:
            state = ('unknown' if condition.up is None
                     else 'up' if condition.up else 'down')
            rows.append('%s,%s,%s,%s,%s,%s,%s\n' % (
                stamp, condition.name.replace(',', ' '), condition.kind,
                condition.address or '', state,
                '' if condition.ms is None else '%d' % round(condition.ms),
                (condition.why or condition.behind or '').replace(',', ';')))
        if not rows:
            return
        name = time.strftime(CSV_PREFIX + '%Y-%m-%d.csv', time.localtime(now))
        try:
            if not os.path.isdir(self.where):
                os.makedirs(self.where)
            path = self._path(name)
            fresh = not os.path.exists(path)
            handle = open(path, 'a')
            try:
                if fresh:
                    handle.write('time,target,kind,address,state,ms,why\n')
                handle.write(''.join(rows))
            finally:
                handle.close()
            self._clear_old_logs(now)
        except (IOError, OSError) as exc:
            utils.log('Could not write the network log: %s' % exc,
                      xbmc.LOGERROR)

    def _clear_old_logs(self, now):
        oldest = time.strftime(CSV_PREFIX + '%Y-%m-%d.csv',
                               time.localtime(now - self.days * 86400))
        for name in os.listdir(self.where):
            if name.startswith(CSV_PREFIX) and name.endswith('.csv') \
                    and name < oldest:
                try:
                    os.remove(self._path(name))
                except OSError:
                    pass


def _when(stamp, now):
    """"Today 07:12", "Yesterday 07:12", "Mon 03 Oct 07:12"."""
    then, today = time.localtime(stamp), time.localtime(now)
    clock = time.strftime('%H:%M', then)
    if then[:3] == today[:3]:
        return 'Today %s' % clock
    if then[:3] == time.localtime(now - 86400)[:3]:
        return 'Yesterday %s' % clock
    return '%s %s' % (time.strftime('%a %d %b', then), clock)


def describe_event(event, now):
    """One history line: when, what, how long, and where to look."""
    kind = event.get('kind')
    what, where = MEANING.get(kind, ('%s', ''))
    if '%s' in what:
        what = what % event.get('name', '')
    if kind in ('dns', 'light') and event.get('detail'):
        where = event['detail']
    if kind == 'light' and event.get('by'):
        where = '%s (turned on by %s)' % (where, event['by'])
    start, end = event.get('start', now), event.get('end')
    if end is None:
        when = '%s - now' % _when(start, now)
        length = 'ongoing, %s so far' % beaconwatch.minutes(now - start)
    else:
        when = '%s - %s' % (_when(start, now),
                            time.strftime('%H:%M', time.localtime(end)))
        length = ('brief drop' if end - start < BRIEF_SECONDS
                  else beaconwatch.minutes(end - start))
    line = '%s  %s - %s' % (when, what, length)
    return '%s - %s' % (line, where) if where else line


def history_lines(now=None, where=None, count=None):
    """The history, newest first, as lines."""
    now = time.time() if now is None else now
    events = History(where).events
    events = sorted(events, key=lambda event: event.get('start', 0),
                    reverse=True)
    if count is not None:
        events = events[:count]
    return [describe_event(event, now) for event in events]


# ---------------------------------------------------------------------------
# One round, as the service runs it
# ---------------------------------------------------------------------------

class NetworkWatch(object):
    """The watch's memory between rounds: the alert counts, the history, the
    latest reading of the lights and what was made of it."""

    def __init__(self, where=None, clock=time.time, measure_func=None,
                 transport=None):
        self.where = where or folder()
        self.watch = beaconwatch.BeaconWatch(clock=clock)
        self.history = History(self.where)
        self.clock = clock
        self.measure = measure_func or measure
        self.transport = transport
        self.lights = []
        self._reading = None
        self._judged = None
        self._idle = None
        self._lock = threading.Lock()

    def take_reading(self, states, at=None):
        """What the service's sweep of the LAN devices heard -- handed over
        on the loop's thread, judged on the next round on this one."""
        with self._lock:
            self._reading = {'at': self.clock() if at is None else at,
                             'states': dict(states or {})}

    def round(self, app, now=None):
        """Ask everything, say what changed, write it down. The notices to
        show, oldest first -- each a (message, why) pair."""
        now = self.clock() if now is None else now
        config = read_settings()
        self.watch.repeat = config['repeat'] * 60
        self.history.days = config['days']
        if not config['on'] or app.satellite_mode:
            # Off, or a satellite: the master watches, or every TV in the
            # house would say it. Nothing said, nothing kept.
            self.watch.forget()
            self.lights = []
            self.history.close_all_but(now, ())
            idle = 'off' if not config['on'] else 'satellite'
            if self._idle != idle:
                # Once, not every minute: a satellite would otherwise write
                # the same "not watching" to its SD card all day.
                self.write_status(now, None, idle)
                self._idle = idle
            return []
        self._idle = None

        found = targets(app, config, self.transport)
        results = self.measure(found)
        conditions, local_ok, behind = diagnose(found, results, own_address())

        notices = []
        for condition in conditions:
            message = self.watch.observe(condition.key, condition.name,
                                         condition.up, now)
            self._state_into(condition)
            if message:
                notices.append((message, condition.why))

        judged = []
        if config['lights']:
            # Judged every round against the latest sweep, so a light just
            # turned on is listed at once ("not read since"); but only a new
            # sweep counts towards an alert -- one sweep is one check, however
            # many rounds see it.
            with self._lock:
                reading = self._reading
            fresh = reading is not None and reading['at'] != self._judged
            lights = judge_lights(app, reading, local_ok, behind, now)
            for light in lights:
                if fresh:
                    message = self.watch.observe(
                        light.key, light.name, light.up, reading['at'],
                        beaconwatch.LIGHT,
                        {'why': light.why, 'by': light.extra.get('by'),
                         'still': light.extra.get('still', '')},
                        mark=light.mark)
                    if message:
                        notices.append((message, light.why))
                self._state_into(light)
                light.at = reading['at'] if reading else None
                # Into the history once said, not at the first miss.
                light.down = (None if light.up is None
                              else bool(light.extra.get('offline')))
            if fresh:
                self._judged = reading['at']
                judged = lights
            self.lights = lights
        else:
            self.lights = []

        everything = conditions + self.lights
        self.watch.forget(keep=[condition.key for condition in everything])
        self.history.close_all_but(
            now, set(condition.key for condition in everything))
        self.history.update(now, conditions + judged)
        self.history.log(now, conditions + judged)
        self.write_status(now, everything)
        return notices

    def _state_into(self, condition):
        """What the watch remembers of it, for the screens."""
        state = self.watch.state.get(condition.key) or {}
        condition.since = state.get('since')
        condition.extra['since'] = state.get('since')
        condition.extra['offline'] = bool(state.get('offline'))
        condition.extra['misses'] = state.get('misses', 0)

    def write_status(self, now, conditions, why=''):
        payload = {'at': now, 'watching': conditions is not None,
                   'why': why,
                   'entries': [condition.entry()
                               for condition in conditions or []]}
        try:
            _write(os.path.join(self.where, STATUS_FILE), payload)
        except (IOError, OSError) as exc:
            utils.log('Could not save the network status: %s' % exc,
                      xbmc.LOGERROR)


# ---------------------------------------------------------------------------
# What the screens show: the web remote's Network tab and the Kodi menu
# ---------------------------------------------------------------------------

_cache = {}


def load_status(where=None):
    """The last round, as written. Read again only when the file changed:
    the web remote rebuilds its snapshot every two seconds."""
    path = os.path.join(where or folder(), STATUS_FILE)
    try:
        stamp = os.stat(path)
        stamp = (stamp.st_mtime, stamp.st_size)
    except OSError:
        return None
    cached = _cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    found = _read(path, None)
    if not isinstance(found, dict):
        return None
    _cache[path] = (stamp, found)
    return found


def describe_entry(entry, now):
    """(state, text) for one thing: state is up, missed, down, unknown."""
    kind = entry.get('kind')
    since = entry.get('since')
    length = beaconwatch.minutes(now - since) if since else ''
    if kind == 'light':
        by = ' (turned on by %s)' % entry['by'] if entry.get('by') else ''
        if entry.get('up') is None:
            return 'unknown', 'Unknown - %s%s' % (entry.get('behind') or
                                                  'not read yet', by)
        if entry.get('up'):
            return 'up', 'On%s' % by
        what = 'Should be on but %s' % (entry.get('why') or 'is not')
        if entry.get('offline'):
            return 'down', '%s - for %s%s' % (what, length, by)
        return 'missed', '%s - once so far%s' % (what, by)
    if entry.get('up') is None:
        return 'unknown', 'Unknown - %s' % (entry.get('behind') or
                                            'not checked')
    if entry.get('up'):
        if kind == 'this-box':
            return 'up', 'Online - %s' % (entry.get('address') or
                                          'address not reported')
        return 'up', ('Online - %d ms' % entry['ms']
                      if entry.get('ms') is not None else 'Online')
    why = entry.get('why') or 'no answer'
    if entry.get('offline'):
        return 'down', 'Offline for %s - %s' % (length, why)
    return 'missed', 'Missed one check - %s' % why


def view(now=None, where=None, satellite=False):
    """The Network tab: every watched thing with its state, and the recent
    history. None when there is nothing to show -- a satellite, the watch
    switched off, or no round yet."""
    if satellite:
        return None
    status = load_status(where)
    if not status or not status.get('watching'):
        return None
    now = time.time() if now is None else now
    items = []
    for entry in status.get('entries') or []:
        state, text = describe_entry(entry, now)
        light = entry.get('kind') == 'light'
        items.append({'name': entry.get('name', ''),
                      'kind': entry.get('kind', ''),
                      'address': entry.get('address') or '',
                      'state': state, 'text': text,
                      'word': {'up': 'On' if light else 'Online',
                               'missed': 'Missed a check',
                               'down': 'Not on' if light else 'Offline',
                               'unknown': 'Unknown'}[state],
                      'ms': entry.get('ms')})
    checked = status.get('at') or now
    return {'checked': 'Checked at %s' % _clock_words(checked, now),
            'items': items,
            'down': len([item for item in items if item['state'] == 'down']),
            'history': history_lines(now, where, HISTORY_SHOWN)}


def status_lines(now=None, where=None):
    """The Kodi menu's lines: "NAS: Online - 2 ms", or why there are none."""
    status = load_status(where)
    if not status:
        return []
    now = time.time() if now is None else now
    return ['%s: %s' % (entry.get('name', ''), describe_entry(entry, now)[1])
            for entry in status.get('entries') or []]
