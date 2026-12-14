# -*- coding: utf-8 -*-
"""
Paragon Home - test suite.

Runs off-device: Kodi is replaced by the stubs in tests/kodistubs, the Govee
LAN device is replaced by a UDP socket on loopback, and the Govee cloud is
replaced by a local HTTP server. That covers the protocol encoding, the
transport-selection logic and the scene engine without needing hardware.

    python3 tests/test_paragon_home.py
"""

import base64
import datetime
import hashlib
import hmac
import json
import io
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib

try:
    from http.server import BaseHTTPRequestHandler, HTTPServer
except ImportError:  # pragma: no cover - Python 2 runner
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, 'kodistubs'))
sys.path.insert(0, os.path.join(ROOT, 'resources', 'lib'))
sys.path.insert(0, ROOT)

import xbmc  # noqa: E402
import xbmcaddon  # noqa: E402
import xbmcgui  # noqa: E402

import devices as devices_mod  # noqa: E402
import hub as hub_mod  # noqa: E402
import govee_cloud  # noqa: E402
import govee_lan  # noqa: E402
import scenes as scene_lib  # noqa: E402
from devices import (CAP_BRIGHTNESS, CAP_COLOR,  # noqa: E402
                     CAP_COLOR_TEMP, CAP_COMMANDS, CAP_LOCK, CAP_POSITION,
                     CAP_POWER, CAP_STATE, CAP_UNLOCK, ControlError, Device,
                     GoveeController)

PROFILE = xbmcaddon._PROFILE

# High ports so the suite never needs the privileged Govee ports or a real
# multicast-capable network.
TEST_SCAN_PORT = 44001
TEST_LISTEN_PORT = 44002
TEST_COMMAND_PORT = 44003


def _free_port():
    """A port nothing is listening on, for testing an unreachable device."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def gui_highlight():
    import gui
    return tuple(gui.HIGHLIGHT_COLOR)


def palette_row(panel, name):
    """Index of the palette row for `name` in a colour menu."""
    return [e['name'] for e in panel.app.palette].index(name)


def utils_read(name):
    """What is actually on disk for `name`, or None. For asserting absence."""
    import addon_utils

    return addon_utils.read_json(name, default=None)


def menu_row(open_menu, prefix):
    """Index of a menu row by its label prefix, and the labels it sat among.

    Looked up rather than hardcoded, for the same reason scene_row is: every
    positional index into a menu has broken at least once when a row was
    added above it.
    """
    xbmcgui.SELECT_QUEUE.extend([-1])
    open_menu()
    labels = xbmcgui.SELECT_CALLS[-1][1]
    xbmcgui.reset()
    matches = [i for i, label in enumerate(labels)
               if label.startswith(prefix)]
    assert matches, 'no row starting "%s" among %r' % (prefix, labels)
    return matches[0], labels


def scene_row(panel, prefix, index=None):
    """Index of a scene-editor row by its label prefix.

    Looked up rather than hardcoded: the editor has grown rows several times,
    and every positional index in these tests broke each time it did.
    """
    xbmcgui.SELECT_QUEUE.extend([-1])
    panel.edit_scene(index)
    labels = xbmcgui.SELECT_CALLS[-1][1]
    xbmcgui.reset()
    return [i for i, label in enumerate(labels)
            if label.startswith(prefix)][0]


def clean_profile():
    if os.path.isdir(PROFILE):
        shutil.rmtree(PROFILE)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeGoveeDevice(object):
    """A UDP socket that answers scan and devStatus like a real Govee light."""

    def __init__(self, device_id, sku, port, host='127.0.0.1'):
        self.device_id = device_id
        self.sku = sku
        self.host = host
        self.received = []
        self.state = {'onOff': 1, 'brightness': 42,
                      'color': {'r': 10, 'g': 20, 'b': 30},
                      'colorTemInKelvin': 0}
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve)
        self.thread.daemon = True
        self.thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                payload, address = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                message = json.loads(payload.decode('utf-8'))['msg']
            except (ValueError, KeyError, UnicodeDecodeError):
                continue

            self.received.append(message)
            cmd = message.get('cmd')
            if cmd == 'scan':
                self._reply(address, {'msg': {'cmd': 'scan', 'data': {
                    'ip': self.host, 'device': self.device_id,
                    'sku': self.sku, 'wifiVersionSoft': '1.02.03'}}})
            elif cmd == 'devStatus':
                self._reply(address, {'msg': {'cmd': 'devStatus',
                                              'data': self.state}})

    def _reply(self, address, message):
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Bind to this device's own address so the reply carries it as the
            # source. A real light answers from its own IP, and the transport
            # relies on that to tell which device a status reply belongs to.
            out.bind((self.host, 0))
            out.sendto(json.dumps(message).encode('utf-8'), address)
        finally:
            out.close()

    def commands(self, name):
        return [m for m in self.received if m.get('cmd') == name]

    def close(self):
        self._stop.set()
        self.thread.join(timeout=2)
        self.sock.close()


class _CloudHandler(BaseHTTPRequestHandler):
    """Stands in for developer-api.govee.com."""

    responses = {}
    calls = []

    def log_message(self, fmt, *args):
        pass

    def _respond(self):
        key = (self.command, self.path.split('?')[0])
        status, body = self.responses.get(key, (404, {'code': 404,
                                                      'message': 'no route'}))
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        self.calls.append({
            'method': self.command,
            'path': self.path,
            'api_key': self.headers.get('Govee-API-Key'),
            'body': json.loads(raw.decode('utf-8')) if raw else None,
        })
        payload = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _respond
    do_PUT = _respond


class FakeCloud(object):
    def __init__(self):
        self.server = HTTPServer(('127.0.0.1', 0), _CloudHandler)
        self.port = self.server.server_address[1]
        _CloudHandler.responses = {}
        _CloudHandler.calls = []
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()

    @property
    def base(self):
        return 'http://127.0.0.1:%d' % self.port

    def route(self, method, path, status, body):
        _CloudHandler.responses[(method, path)] = (status, body)

    @property
    def calls(self):
        return _CloudHandler.calls

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class RecordingController(object):
    """Stands in for the Hub so scene ordering can be asserted.

    Presents the same surface the Hub does, which is what the menus and the
    scene engine talk to.
    """

    def __init__(self, fail_on=None, caps=None):
        self.calls = []
        self.fail_on = fail_on or set()
        self.caps = caps
        # What a state read comes back with, for the callers that do one.
        self.states = {}
        # The codes each blaster has been taught, by device id.
        self.command_map = {}
        # Which of a beacon's clips are songs, by device id.
        self.song_map = {}

    def capabilities(self, device):
        """The real implementation unless a test asks for something else.

        Deliberately not a fixed set of everything: a stub that claims every
        capability for every device cannot catch a scene sending a plug a
        brightness, which is one of the things this stub exists to watch.
        """
        if self.caps is not None:
            return hub_mod.narrow(self.caps, device)
        if (getattr(device, 'driver', None) or '') == 'broadlink':
            # What the blaster driver really answers: commands and nothing
            # else, whether or not any have been learned yet.
            return set([CAP_COMMANDS])
        if (getattr(device, 'driver', None) or '') == 'speaker':
            # What the beacon driver answers: clips, state, and a player.
            return set([CAP_COMMANDS, CAP_STATE, 'playback'])
        # Through the Hub's own narrowing, not around it. A double that says
        # a device can be coloured where the Hub says it cannot would hide
        # exactly the kind of bug it is here to catch.
        return hub_mod.narrow(GoveeController.capabilities(device), device)

    def commands(self, device):
        return list(self.command_map.get(device.device_id, []))

    def songs(self, device):
        # Which of a beacon's clips are songs, as the Hub answers.
        return list(self.song_map.get(device.device_id, []))

    class _StandIn(object):
        """What the Hub would hand back for this device's driver."""

        def __init__(self, has_transports, learns=False):
            self.HAS_TRANSPORTS = has_transports
            if learns:
                # The menus decide whether to offer a Learn row by asking the
                # driver whether it can, the way test_device asks whether it
                # can be tested. A stand-in for the blaster driver learns;
                # one for a speaker -- clips are files on a Pi -- does not.
                self.start_learning = lambda device: True

    def driver_for(self, device):
        # Answering None made every driver look alike, which cannot catch a
        # menu tagging a plug with a transport it has no choice about.
        driver_id = getattr(device, 'driver', None) or 'govee'
        return self._StandIn(driver_id == 'govee',
                             learns=driver_id == 'broadlink')

    def _record(self, name, device, *args):
        if device.device_id in self.fail_on:
            raise ControlError('%s is unreachable' % device.name)
        self.calls.append((name, device.device_id) + args)

    def turn(self, device, on):
        self._record('turn', device, on)

    def set_brightness(self, device, percent):
        self._record('brightness', device, percent)

    def set_color(self, device, r, g, b):
        self._record('color', device, r, g, b)

    def set_color_temp(self, device, kelvin):
        self._record('temp', device, kelvin)

    def send_command(self, device, name):
        # The Hub has this; leaving it off meant a sequence step that fires an
        # infrared code failed against the stub for a reason the real code
        # would never have had.
        self._record('command', device, name)

    def set_position(self, device, percent):
        # Same reason. A blind step against a stub without this failed with
        # "no attribute", which reads in a test as the step being wrong.
        self._record('position', device, percent)

    def pause(self, device):
        self._record('pause', device)

    def resume(self, device):
        self._record('resume', device)

    def queue_command(self, device, name, volume=None):
        self._record('queue', device, name, volume)

    def set_volume(self, device, volume):
        # The Hub answers with the volume the beacon settled on.
        settled = max(0, min(100, int(volume)))
        self._record('volume', device, settled)
        return settled

    def driver(self, driver_id):
        """The Hub answers with the driver object, or None for an unknown id."""
        return None

    def get_state(self, device):
        return self.states.get(device.device_id)

    def get_states(self, devices, timeout=3.0):
        return dict((device.device_id, self.states.get(device.device_id))
                    for device in devices)


# ---------------------------------------------------------------------------
# Scenes
# ---------------------------------------------------------------------------

class TestWhatASceneDoesToEachLight(unittest.TestCase):
    """A captured scene held a colour for every light and never showed one back.

    Capture wrote them and only the bulbs saw them again: there was no way to
    read a scene's per-device settings, let alone move one to another scene.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'scenes', 'gui'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def strip(self, device_id='STRIP#1', name='Lightstrip Left'):
        return Device(device_id, name=name, lan=True)

    def twilight(self):
        """Captured: every light carries its own recorded settings."""
        return scene_lib.normalise({
            'name': 'Twilight',
            'targets': ['STRIP#1', 'BULB#1'],
            'devices': {
                'STRIP#1': {'power': 'on', 'brightness': 35,
                            'mode': 'color', 'color': [120, 40, 90]},
                'BULB#1': {'power': 'on', 'brightness': 60,
                           'mode': 'temp', 'kelvin': 2400},
            },
        })

    def dusk(self):
        """Ordinary: one colour and one brightness for everything it reaches."""
        return scene_lib.make_scene('Dusk', power=scene_lib.POWER_ON,
                                    brightness=50,
                                    mode=scene_lib.MODE_TEMP, kelvin=2700)

    # -- reading it back ---------------------------------------------------

    def test_a_captured_light_reports_its_own_colour_and_brightness(self):
        scene = self.twilight()

        said = scene_lib.describe_settings(
            scene_lib.effective_settings(scene, self.strip()))

        self.assertEqual(said, '35%, RGB 120, 40, 90')

    def test_a_captured_light_on_a_temperature_reports_that(self):
        scene = self.twilight()

        said = scene_lib.describe_settings(
            scene_lib.effective_settings(scene, self.strip('BULB#1', 'Lamp')))

        self.assertEqual(said, '60%, 2400K')

    def test_a_light_with_no_entry_reports_the_scene_own_values(self):
        said = scene_lib.describe_settings(
            scene_lib.effective_settings(self.dusk(), self.strip()))

        self.assertEqual(said, '50%, 2700K')

    def test_a_light_that_is_switched_off_says_so_and_nothing_else(self):
        scene = scene_lib.normalise({
            'name': 'Night', 'targets': ['STRIP#1'],
            'devices': {'STRIP#1': {'power': 'off', 'brightness': 80,
                                    'mode': 'color', 'color': [1, 2, 3]}}})

        self.assertEqual(
            scene_lib.describe_settings(
                scene_lib.effective_settings(scene, self.strip())),
            'Off')

    def test_the_shape_figure_is_what_the_light_really_gets(self):
        """A strip brightness overrides the scene's own, so it must be shown."""
        scene = scene_lib.make_scene('Dusk', brightness=50,
                                     strip_brightness=12,
                                     mode=scene_lib.MODE_TEMP, kelvin=2700)

        said = scene_lib.describe_settings(
            scene_lib.effective_settings(scene, self.strip()))

        self.assertEqual(said, '12%, 2700K')

    def test_the_shape_figure_beats_even_a_captured_entry(self):
        """Because that is the order apply_scene resolves them in."""
        scene = self.twilight()
        scene['strip_brightness'] = 12

        settings = scene_lib.effective_settings(scene, self.strip())

        self.assertEqual(settings['brightness'], 12)
        self.assertEqual(settings['color'], [120, 40, 90], 'lost the colour')

    def test_reading_a_light_never_writes_back_into_the_scene(self):
        """settings_for hands back the scene's own dict where there is no entry."""
        scene = self.dusk()
        scene['strip_brightness'] = 12

        scene_lib.effective_settings(scene, self.strip())

        self.assertEqual(scene['brightness'], 50,
                         "a shape's figure was written into the scene")

    # -- copying it --------------------------------------------------------

    def test_a_light_can_be_given_its_own_settings_in_another_scene(self):
        source = self.twilight()
        target = self.dusk()
        settings = scene_lib.effective_settings(source, self.strip())

        scene_lib.set_device_settings(target, 'STRIP#1', settings)

        self.assertEqual(
            scene_lib.describe_settings(
                scene_lib.effective_settings(target, self.strip())),
            '35%, RGB 120, 40, 90')

    def test_the_rest_of_the_target_scene_is_untouched(self):
        target = self.dusk()
        scene_lib.set_device_settings(target, 'STRIP#1',
                                      {'power': 'on', 'brightness': 35,
                                       'mode': 'color', 'color': [120, 40, 90]})

        other = scene_lib.effective_settings(target,
                                             self.strip('BULB#1', 'Lamp'))

        self.assertEqual(scene_lib.describe_settings(other), '50%, 2700K')

    def test_copying_into_an_all_lights_scene_does_not_narrow_it(self):
        """The bug this would have shipped with.

        An empty targets list means "everything this scene can express".
        Appending one id to it would quietly turn a scene that lit a whole room
        into one that lights a single strip.
        """
        target = self.dusk()
        self.assertEqual(target['targets'], [])

        scene_lib.set_device_settings(target, 'STRIP#1',
                                      {'power': 'on', 'brightness': 35})

        self.assertEqual(target['targets'], [],
                         'a whole-room scene was narrowed to one light')

    def test_copying_into_a_named_scene_adds_the_light_to_it(self):
        """Otherwise the scene would hold settings for a light it never reaches."""
        target = scene_lib.make_scene('Dusk', targets=['BULB#1'])

        scene_lib.set_device_settings(target, 'STRIP#1',
                                      {'power': 'on', 'brightness': 35})

        self.assertIn('STRIP#1', target['targets'])

    def test_a_light_is_not_added_to_the_targets_twice(self):
        target = scene_lib.make_scene('Dusk', targets=['STRIP#1'])

        scene_lib.set_device_settings(target, 'strip#1',
                                      {'power': 'on', 'brightness': 35})

        self.assertEqual(target['targets'], ['STRIP#1'])

    def test_settings_are_stored_under_the_case_they_are_looked_up_by(self):
        target = self.dusk()

        scene_lib.set_device_settings(target, 'strip#1',
                                      {'power': 'on', 'brightness': 35})

        self.assertEqual(
            scene_lib.settings_for(target, 'STRIP#1')['brightness'], 35)

    def test_rubbish_is_not_written_into_a_scene(self):
        target = self.dusk()

        scene_lib.set_device_settings(target, 'STRIP#1', 'not settings')
        scene_lib.set_device_settings(target, '', {'brightness': 35})

        self.assertEqual(target.get('devices') or {}, {})

    def test_a_light_can_be_put_back_on_the_scene_own_values(self):
        scene = self.twilight()

        self.assertTrue(scene_lib.forget_device_settings(scene, 'STRIP#1'))

        self.assertEqual(
            scene_lib.describe_settings(
                scene_lib.effective_settings(scene, self.strip())),
            'leave alone')
        self.assertFalse(scene_lib.forget_device_settings(scene, 'STRIP#1'))

    # -- how the list reads it ---------------------------------------------

    def test_a_captured_scene_still_reads_as_captured(self):
        self.assertIn('captured', scene_lib.describe(self.twilight()))

    def test_a_scene_with_one_light_held_out_is_not_called_captured(self):
        """It still has a colour and a brightness of its own worth reporting."""
        target = scene_lib.make_scene('Dusk', brightness=50,
                                      mode=scene_lib.MODE_TEMP, kelvin=2700,
                                      targets=['STRIP#1', 'BULB#1'])
        scene_lib.set_device_settings(target, 'STRIP#1',
                                      {'power': 'on', 'brightness': 35})

        said = scene_lib.describe(target)

        self.assertNotIn('captured', said)
        self.assertIn('50%', said)
        self.assertIn('2700K', said)
        self.assertIn('1 set apart', said)

    def test_a_scene_naming_no_lights_is_never_fully_captured(self):
        """"All lights" and "these two, exactly" are different things."""
        target = self.dusk()
        scene_lib.set_device_settings(target, 'STRIP#1',
                                      {'power': 'on', 'brightness': 35})

        self.assertFalse(scene_lib.fully_captured(target))
        self.assertNotIn('captured', scene_lib.describe(target))

    # -- and it is what really happens -------------------------------------

    def test_what_the_list_shows_is_what_the_lights_are_sent(self):
        """The whole point of one effective_settings rather than two."""
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        recorder.capabilities = lambda d: {CAP_POWER, CAP_BRIGHTNESS,
                                           CAP_COLOR, CAP_STATE}
        app.controller = recorder
        app._devices = [self.strip()]
        scene = self.twilight()
        app._scenes = [scene]

        shown = scene_lib.describe_settings(
            scene_lib.effective_settings(scene, app.devices[0]))
        app.apply_scene(scene, announce=False)

        self.assertEqual(shown, '35%, RGB 120, 40, 90')
        sent = dict((c[0], c[2:]) for c in recorder.calls)
        self.assertEqual(sent['brightness'], (35,))
        self.assertEqual(sent['color'], (120, 40, 90))


class TestScenes(unittest.TestCase):

    def test_normalise_clamps_out_of_range_values(self):
        scene = scene_lib.normalise({
            'name': '  Bright  ', 'power': 'nonsense', 'brightness': 5000,
            'mode': 'weird', 'color': [999, -5, 'x'], 'kelvin': 99999,
            'targets': ['ab:cd'],
        })
        self.assertEqual(scene['name'], 'Bright')
        self.assertEqual(scene['power'], scene_lib.POWER_ON)
        self.assertEqual(scene['brightness'], 100)
        self.assertEqual(scene['mode'], scene_lib.MODE_NONE)
        self.assertEqual(scene['color'], [255, 255, 255])
        self.assertEqual(scene['kelvin'], 12000)
        self.assertEqual(scene['targets'], ['AB:CD'])

    def test_normalise_rejects_unusable_entries(self):
        self.assertIsNone(scene_lib.normalise(None))
        self.assertIsNone(scene_lib.normalise({'name': '   '}))
        self.assertIsNone(scene_lib.normalise({'power': 'on'}))
        self.assertIsNone(scene_lib.normalise('not a dict'))

    def test_normalise_keeps_none_brightness(self):
        scene = scene_lib.normalise({'name': 'Keep', 'brightness': None})
        self.assertIsNone(scene['brightness'])

    def test_normalise_all_drops_duplicates_and_junk(self):
        cleaned = scene_lib.normalise_all([
            {'name': 'One'}, {'name': 'one'}, 'junk', {'name': 'Two'},
        ])
        self.assertEqual([s['name'] for s in cleaned], ['One', 'Two'])

    def test_find_is_case_insensitive(self):
        found = scene_lib.find(scene_lib.default_scenes(), '  movie NIGHT ')
        self.assertEqual(found['name'], 'Movie Night')
        self.assertIsNone(scene_lib.find(scene_lib.default_scenes(), 'nope'))

    def test_default_scenes_all_survive_normalisation(self):
        defaults = scene_lib.default_scenes()
        self.assertEqual(len(scene_lib.normalise_all(defaults)), len(defaults))

    def test_lightbar_brightness_overrides_for_bars_only(self):
        controller = RecordingController()
        bulb = Device('AA:BB', name='Bulb', model='H6008', lan=True,
                      ip='127.0.0.1')
        bar = Device('CC:DD', name='Greatroom Lightbar One', model='H610A',
                     lan=True, ip='127.0.0.2')
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     bar_brightness=5)
        applied, errors = scene_lib.apply_scene(controller, scene,
                                                [bulb, bar])

        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'AA:BB': 50, 'CC:DD': 5})

    def test_lightbar_brightness_absent_leaves_bars_on_scene_value(self):
        controller = RecordingController()
        bar = Device('CC:DD', name='Bar', model='H610A', lan=True,
                     ip='127.0.0.2')
        scene = scene_lib.make_scene('Dawn', brightness=50)
        scene_lib.apply_scene(controller, scene, [bar])

        levels = [c[2] for c in controller.calls if c[0] == 'brightness']
        self.assertEqual(levels, [50])

    def test_lightbar_recognised_by_name_as_well_as_model(self):
        by_model = Device('AA:BB', name='Anything', model='h610a')
        by_name = Device('CC:DD', name='Kitchen LIGHTBAR two', model='H6008')
        plain = Device('EE:FF', name='Bedroom Left Top', model='H6008')
        self.assertTrue(scene_lib.is_lightbar(by_model))
        self.assertTrue(scene_lib.is_lightbar(by_name))
        self.assertFalse(scene_lib.is_lightbar(plain))

    def test_lightbar_override_does_not_write_back_into_the_scene(self):
        controller = RecordingController()
        bar = Device('CC:DD', name='Bar', model='H610A', lan=True,
                     ip='127.0.0.2')
        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5)
        scene_lib.apply_scene(controller, scene, [bar])
        self.assertEqual(scene['brightness'], 50)
        self.assertEqual(scene['bar_brightness'], 5)

    def test_backlight_brightness_overrides_for_the_backlight_only(self):
        """The same idea as the lightbars, for a strip behind a screen."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Bulb', model='H6008', lan=True,
                      ip='127.0.0.1')
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     backlight_brightness=20)
        applied, errors = scene_lib.apply_scene(controller, scene,
                                                [bulb, back])

        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'AA:BB': 50, 'EE:11': 20})

    def test_the_three_brightnesses_land_on_three_different_lights(self):
        """The point of the whole thing: one scene, three levels."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Bulb', model='H6008', lan=True,
                      ip='127.0.0.1')
        bar = Device('CC:DD', name='Greatroom Lightbar One', model='H610A',
                     lan=True, ip='127.0.0.2')
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5,
                                     backlight_brightness=20)
        scene_lib.apply_scene(controller, scene, [bulb, bar, back])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'AA:BB': 50, 'CC:DD': 5, 'EE:11': 20})

    def test_a_backlight_built_from_a_lightbar_takes_the_backlight_figure(self):
        """Both claims match, and the more specific one wins."""
        controller = RecordingController()
        both = Device('EE:11', name='Screen Backlight', model='H610A',
                      lan=True, ip='127.0.0.3')
        self.assertTrue(scene_lib.is_lightbar(both))
        self.assertTrue(scene_lib.is_backlight(both))

        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5,
                                     backlight_brightness=20)
        scene_lib.apply_scene(controller, scene, [both])

        levels = [c[2] for c in controller.calls if c[0] == 'brightness']
        self.assertEqual(levels, [20])

    def test_backlight_brightness_absent_leaves_it_on_the_scene_value(self):
        controller = RecordingController()
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene('Dawn', brightness=50)
        scene_lib.apply_scene(controller, scene, [back])

        levels = [c[2] for c in controller.calls if c[0] == 'brightness']
        self.assertEqual(levels, [50])

    def test_a_backlight_is_recognised_by_name_and_nothing_else(self):
        """No SKU list: what makes a light a backlight is where it points."""
        named = Device('EE:11', name='Hundy Backlight', model='H6008')
        lower = Device('EE:22', name='hallway backlight', model='H6008')
        bar = Device('CC:DD', name='Kitchen Lightbar two', model='H610A')
        plain = Device('AA:BB', name='Bedroom Left Top', model='H6008')

        self.assertTrue(scene_lib.is_backlight(named))
        self.assertTrue(scene_lib.is_backlight(lower))
        # "Lightbar" does not contain "Backlight" -- the two never collide
        # on a name by accident.
        self.assertFalse(scene_lib.is_backlight(bar))
        self.assertFalse(scene_lib.is_backlight(plain))

    def test_backlight_override_does_not_write_back_into_the_scene(self):
        controller = RecordingController()
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     backlight_brightness=20)
        scene_lib.apply_scene(controller, scene, [back])

        self.assertEqual(scene['brightness'], 50)
        self.assertEqual(scene['backlight_brightness'], 20)

    def test_backlight_brightness_overrides_a_captured_scene_too(self):
        """A capture records what each light was doing; the override still
        applies, exactly as the lightbar one does."""
        controller = RecordingController()
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene(
            'Captured', backlight_brightness=20,
            devices={'EE:11': {'power': 'on', 'brightness': 90,
                               'mode': 'none', 'color': [255, 255, 255],
                               'kelvin': 2700}})
        scene_lib.apply_scene(controller, scene, [back])

        levels = [c[2] for c in controller.calls if c[0] == 'brightness']
        self.assertEqual(levels, [20])
        self.assertEqual(scene['devices']['EE:11']['brightness'], 90)

    def test_strip_brightness_overrides_for_the_strip_only(self):
        """A strip along a counter is a line of light, not a room's worth."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Bulb', model='H6008', lan=True,
                      ip='127.0.0.1')
        strip = Device('FF:99', name='Kitchen Light Strip', model='H6008',
                       lan=True, ip='127.0.0.4')
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     strip_brightness=35)
        applied, errors = scene_lib.apply_scene(controller, scene,
                                                [bulb, strip])

        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'AA:BB': 50, 'FF:99': 35})

    def test_the_four_brightnesses_land_on_four_different_lights(self):
        """One scene, four levels, each on the light it was meant for."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Bulb', model='H6008', lan=True,
                      ip='127.0.0.1')
        bar = Device('CC:DD', name='Greatroom Lightbar One', model='H610A',
                     lan=True, ip='127.0.0.2')
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        strip = Device('FF:99', name='Kitchen Light Strip', model='H6008',
                       lan=True, ip='127.0.0.4')
        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5,
                                     backlight_brightness=20,
                                     strip_brightness=35)
        scene_lib.apply_scene(controller, scene, [bulb, bar, back, strip])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'AA:BB': 50, 'CC:DD': 5,
                                  'EE:11': 20, 'FF:99': 35})

    def test_a_backlight_strip_takes_the_backlight_figure(self):
        """Two of the three words in one name, and the order has to hold.

        A backlight is usually a strip, so this is the collision that will
        actually happen in a room rather than a contrived one.
        """
        controller = RecordingController()
        both = Device('EE:11', name='TV Backlight Strip', model='H6008',
                      lan=True, ip='127.0.0.3')
        self.assertTrue(scene_lib.is_backlight(both))
        self.assertTrue(scene_lib.is_lightstrip(both))

        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     backlight_brightness=20,
                                     strip_brightness=35)
        scene_lib.apply_scene(controller, scene, [both])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'EE:11': 20})

    def test_a_lightbar_strip_takes_the_bar_figure(self):
        """The other collision. Strip is last of the three, deliberately."""
        controller = RecordingController()
        both = Device('CC:DD', name='Counter Strip', model='H610A',
                      lan=True, ip='127.0.0.2')
        self.assertTrue(scene_lib.is_lightbar(both))
        self.assertTrue(scene_lib.is_lightstrip(both))

        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5,
                                     strip_brightness=35)
        scene_lib.apply_scene(controller, scene, [both])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'CC:DD': 5})

    def test_adding_strips_changed_nothing_for_bars_and_backlights(self):
        """A scene written before strips existed behaves exactly as it did.

        The whole reason strip is asked last: no light that already took a
        bar or backlight figure may quietly start taking a different one.
        """
        controller = RecordingController()
        bar = Device('CC:DD', name='Greatroom Lightbar One', model='H610A',
                     lan=True, ip='127.0.0.2')
        back = Device('EE:11', name='Hundy Backlight', model='H6008',
                      lan=True, ip='127.0.0.3')
        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5,
                                     backlight_brightness=20)

        scene_lib.apply_scene(controller, scene, [bar, back])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'CC:DD': 5, 'EE:11': 20})

    def test_a_strip_is_recognised_by_name_and_nothing_else(self):
        """Shape, not SKU -- the same reasoning as a backlight."""
        named = Device('FF:99', name='Kitchen Light Strip', model='H6008')
        lower = Device('FF:98', name='under cabinet led strip', model='H6008')
        joined = Device('FF:97', name='Lightstrip', model='H6008')
        bulb = Device('AA:BB', name='Bulb', model='H6008')
        back = Device('EE:11', name='Hundy Backlight', model='H6008')

        self.assertTrue(scene_lib.is_lightstrip(named))
        self.assertTrue(scene_lib.is_lightstrip(lower))
        self.assertTrue(scene_lib.is_lightstrip(joined))
        self.assertFalse(scene_lib.is_lightstrip(bulb))
        # "Backlight" does not contain "strip"; the words never collide by
        # accident, only when a name really carries both.
        self.assertFalse(scene_lib.is_lightstrip(back))

    def test_strip_brightness_absent_leaves_it_on_the_scene_value(self):
        controller = RecordingController()
        strip = Device('FF:99', name='Kitchen Light Strip', model='H6008',
                       lan=True, ip='127.0.0.4')
        scene = scene_lib.make_scene('Dawn', brightness=50)

        scene_lib.apply_scene(controller, scene, [strip])

        levels = dict((c[1], c[2]) for c in controller.calls
                      if c[0] == 'brightness')
        self.assertEqual(levels, {'FF:99': 50})

    def test_strip_override_does_not_write_back_into_the_scene(self):
        controller = RecordingController()
        strip = Device('FF:99', name='Kitchen Light Strip', model='H6008',
                       lan=True, ip='127.0.0.4')
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     strip_brightness=35)

        scene_lib.apply_scene(controller, scene, [strip])

        self.assertEqual(scene['brightness'], 50)
        self.assertEqual(scene['strip_brightness'], 35)

    def test_normalise_clamps_strip_brightness(self):
        scene = scene_lib.normalise({'name': 'X', 'strip_brightness': 900})
        self.assertEqual(scene['strip_brightness'], 100)
        scene = scene_lib.normalise({'name': 'X', 'strip_brightness': 'junk'})
        self.assertIsNone(scene['strip_brightness'])
        scene = scene_lib.normalise({'name': 'X'})
        self.assertIsNone(scene['strip_brightness'])

    def test_a_scene_saved_before_strips_existed_still_loads(self):
        """The field is simply absent in scenes.json on every existing box."""
        scene = scene_lib.normalise({'name': 'Warshade', 'brightness': 40,
                                     'bar_brightness': 5,
                                     'backlight_brightness': 20})

        self.assertEqual(scene['brightness'], 40)
        self.assertEqual(scene['bar_brightness'], 5)
        self.assertEqual(scene['backlight_brightness'], 20)
        self.assertIsNone(scene['strip_brightness'])

    def test_the_scene_reads_out_its_strip_brightness(self):
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     strip_brightness=35)

        self.assertIn('strip 35%', scene_lib.describe(scene))

    def test_normalise_clamps_backlight_brightness(self):
        scene = scene_lib.normalise({'name': 'X', 'backlight_brightness': 900})
        self.assertEqual(scene['backlight_brightness'], 100)
        scene = scene_lib.normalise({'name': 'X',
                                     'backlight_brightness': 'junk'})
        self.assertIsNone(scene['backlight_brightness'])
        scene = scene_lib.normalise({'name': 'X'})
        self.assertIsNone(scene['backlight_brightness'])

    def test_a_scene_saved_before_backlights_existed_still_loads(self):
        """The field is simply absent in scenes.json on every existing box."""
        scene = scene_lib.normalise({'name': 'Warshade', 'brightness': 40,
                                     'bar_brightness': 5})

        self.assertEqual(scene['brightness'], 40)
        self.assertEqual(scene['bar_brightness'], 5)
        self.assertIsNone(scene['backlight_brightness'])

    def test_normalise_clamps_lightbar_brightness(self):
        scene = scene_lib.normalise({'name': 'X', 'bar_brightness': 900})
        self.assertEqual(scene['bar_brightness'], 100)
        scene = scene_lib.normalise({'name': 'X', 'bar_brightness': 'junk'})
        self.assertIsNone(scene['bar_brightness'])
        scene = scene_lib.normalise({'name': 'X'})
        self.assertIsNone(scene['bar_brightness'])

    def test_describe_reports_backlight_brightness(self):
        scene = scene_lib.make_scene('Dawn', brightness=50,
                                     backlight_brightness=20)
        self.assertIn('backlight 20%', scene_lib.describe(scene))
        plain = scene_lib.make_scene('Dawn', brightness=50)
        self.assertNotIn('backlight', scene_lib.describe(plain))

    def test_describe_reports_lightbar_brightness(self):
        scene = scene_lib.make_scene('Dawn', brightness=50, bar_brightness=5)
        self.assertIn('bars 5%', scene_lib.describe(scene))
        plain = scene_lib.make_scene('Dawn', brightness=50)
        self.assertNotIn('bars', scene_lib.describe(plain))

    def test_apply_scene_orders_brightness_before_colour(self):
        controller = RecordingController()
        device = Device('AA:BB', name='Lamp', lan=True, ip='127.0.0.1')
        scene = scene_lib.make_scene('Test', brightness=30,
                                     mode=scene_lib.MODE_COLOR,
                                     color=[10, 20, 30])
        applied, errors = scene_lib.apply_scene(controller, scene, [device])

        self.assertEqual(applied, 1)
        self.assertEqual(errors, [])
        self.assertEqual([c[0] for c in controller.calls],
                         ['turn', 'brightness', 'color'])
        self.assertEqual(controller.calls[2], ('color', 'AA:BB', 10, 20, 30))

    def test_apply_scene_off_skips_everything_else(self):
        controller = RecordingController()
        device = Device('AA:BB', name='Lamp', lan=True)
        scene = scene_lib.make_scene('Off', power=scene_lib.POWER_OFF,
                                     brightness=50)
        scene_lib.apply_scene(controller, scene, [device])
        self.assertEqual(controller.calls, [('turn', 'AA:BB', False)])

    def test_apply_scene_keep_power_does_not_switch(self):
        controller = RecordingController()
        device = Device('AA:BB', name='Lamp', lan=True)
        scene = scene_lib.make_scene('Dim', power=scene_lib.POWER_KEEP,
                                     brightness=20)
        scene_lib.apply_scene(controller, scene, [device])
        self.assertEqual([c[0] for c in controller.calls], ['brightness'])

    def test_apply_scene_continues_past_a_failing_device(self):
        controller = RecordingController(fail_on={'BAD'})
        good = Device('GOOD', name='Good', lan=True)
        bad = Device('BAD', name='Bad', lan=True)
        scene = scene_lib.make_scene('Test', brightness=50)

        applied, errors = scene_lib.apply_scene(controller, scene, [bad, good])
        self.assertEqual(applied, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn('Bad is unreachable', errors[0])

    def test_apply_scene_respects_targets(self):
        controller = RecordingController()
        one = Device('ONE', name='One', lan=True)
        two = Device('TWO', name='Two', lan=True)
        scene = scene_lib.make_scene('Only one', targets=['TWO'])
        scene_lib.apply_scene(controller, scene, [one, two])
        self.assertEqual({c[1] for c in controller.calls}, {'TWO'})

    def test_apply_scene_skips_unsupported_commands(self):
        """A device that can express part of a scene gets that part only."""
        controller = RecordingController()
        device = Device('AA:BB', name='Warm bulb', lan=False, cloud=True,
                        supports=['turn', 'colorTem'])
        scene = scene_lib.make_scene('Test', brightness=30,
                                     mode=scene_lib.MODE_TEMP, kelvin=3000)

        scene_lib.apply_scene(controller, scene, [device])

        self.assertEqual([c[0] for c in controller.calls], ['turn', 'temp'])

    def test_an_untargeted_scene_leaves_out_what_it_cannot_describe(self):
        """The bug behind a sequence switching every plug in the house.

        A scene naming no targets meant "every enabled device", which was
        right when lights were all there was. Once plugs were listed too, a
        colour scene switched all of them as a side effect of the power
        setting that came with the colour.
        """
        controller = RecordingController()
        bulb = Device('AA:BB', name='Lamp', driver='govee', lan=True)
        plug = Device('8006ABCD', name='Christmas Tree', driver='kasa',
                      lan=True)
        controller.capabilities = lambda d: set(
            ['power', 'state'] if d.driver == 'kasa'
            else ['power', 'brightness', 'color', 'color_temp', 'state'])
        scene = scene_lib.make_scene('Warshade', mode=scene_lib.MODE_COLOR,
                                     color=[80, 0, 120])

        scene_lib.apply_scene(controller, scene, [bulb, plug])

        self.assertEqual(set(c[1] for c in controller.calls), set(['AA:BB']))

    def test_a_scene_that_only_says_off_leaves_the_plugs_alone(self):
        """"All" means the lights. Switching plugs is a sequence's job."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Lamp', driver='govee', lan=True)
        plug = Device('8006ABCD', name='Christmas Tree', driver='kasa',
                      lan=True)
        controller.capabilities = lambda d: set(
            ['power', 'state'] if d.driver == 'kasa'
            else ['power', 'brightness', 'color', 'color_temp', 'state'])
        scene = scene_lib.make_scene('All Off', power=scene_lib.POWER_OFF)

        scene_lib.apply_scene(controller, scene, [bulb, plug])

        self.assertEqual(set(c[1] for c in controller.calls), set(['AA:BB']))

    def test_only_a_light_is_a_scene_target(self):
        """A plug switches and a blaster emits; neither has a look."""
        controller = RecordingController()
        cases = [
            (Device('AA:BB', name='Lamp', driver='govee'),
             ['power', 'brightness', 'color', 'color_temp', 'state'], True),
            (Device('8006ABCD', name='Kitchen Plug', driver='kasa'),
             ['power', 'state'], False),
            (Device('WP9#1', name='Office Monitor Plug', driver='tuya'),
             ['power', 'state'], False),
            (Device('EE:FF', name='Bedroom Broadlink', driver='broadlink'),
             ['commands'], False),
        ]
        for device, caps, expected in cases:
            controller.capabilities = lambda d, c=caps: set(c)
            self.assertEqual(scene_lib.is_a_light(device, controller), expected,
                             '%s judged wrongly' % device.name)

    def test_a_device_is_a_light_when_nothing_can_say_otherwise(self):
        """No controller means no capability list, so do not silently drop it."""
        self.assertTrue(scene_lib.is_a_light(Device('AA:BB', name='Lamp')))

    def test_a_plug_named_in_a_scene_is_passed_over(self):
        """One rule throughout, so the picker and the engine cannot disagree.

        A scene saved before plugs were excluded may still name one. It is
        passed over rather than switched, which is what the target picker now
        shows -- the alternative is a scene doing something it cannot be
        edited to stop doing.
        """
        controller = RecordingController()
        bulb = Device('AA:BB', name='Lamp', driver='govee', lan=True)
        plug = Device('8006ABCD', name='Christmas Tree', driver='kasa',
                      lan=True)
        controller.capabilities = lambda d: set(
            ['power', 'state'] if d.driver == 'kasa'
            else ['power', 'brightness', 'color', 'color_temp', 'state'])
        scene = scene_lib.make_scene('Warshade', mode=scene_lib.MODE_COLOR,
                                     color=[80, 0, 120],
                                     targets=['AA:BB', '8006ABCD'])

        scene_lib.apply_scene(controller, scene, [bulb, plug])

        self.assertEqual(set(c[1] for c in controller.calls), set(['AA:BB']))

    def test_apply_scene_ignores_disabled_devices(self):
        controller = RecordingController()
        device = Device('AA:BB', name='Lamp', lan=True, enabled=False)
        applied, errors = scene_lib.apply_scene(
            controller, scene_lib.make_scene('Test'), [device])
        self.assertEqual(applied, 0)
        self.assertEqual(controller.calls, [])
        self.assertTrue(errors)


class TestPlugsInScenes(unittest.TestCase):
    """A scene is written once and applied to whatever is enabled.

    Once that includes plugs, "what commands does this bulb list" is the wrong
    question -- a plug lists nothing and would be sent everything.
    """

    def plug(self):
        return Device('wp9abc#1', name='Office Plug', driver='tuya',
                      native_id='wp9abc', driver_data={'dp': '1'})

    def test_a_plug_in_a_scene_is_only_switched(self):
        controller = RecordingController(caps=['power', 'state'])
        settings = scene_lib.make_scene(
            'Evening', power=scene_lib.POWER_ON, brightness=40,
            mode=scene_lib.MODE_COLOR, color=[255, 0, 0])

        scene_lib.apply_settings(controller, self.plug(), settings)

        self.assertEqual([call[0] for call in controller.calls], ['turn'])

    def test_a_plug_still_turns_off_with_the_rest(self):
        controller = RecordingController(caps=['power', 'state'])
        settings = scene_lib.make_scene(
            'All off', power=scene_lib.POWER_OFF)

        scene_lib.apply_settings(controller, self.plug(), settings)

        self.assertEqual(controller.calls, [('turn', 'WP9ABC#1', False)])

    def test_a_cycle_step_passes_a_plug_by(self):
        """A colour-only step has nothing to say to something with no colour."""
        controller = RecordingController(caps=['power', 'state'])
        settings = scene_lib.make_scene(
            'Mix', power=scene_lib.POWER_ON,
            mode=scene_lib.MODE_COLOR, color=[0, 255, 0])

        scene_lib.apply_settings(controller, self.plug(), settings,
                                 colors_only=True)

        self.assertEqual(controller.calls, [])

    def test_a_bulb_is_unaffected_by_the_capability_gate(self):
        """The Govee path must behave exactly as it did before."""
        controller = RecordingController()
        bulb = Device('AA:BB', name='Lamp', supports=['turn', 'brightness'])
        settings = scene_lib.make_scene(
            'Evening', power=scene_lib.POWER_ON, brightness=40,
            mode=scene_lib.MODE_COLOR, color=[255, 0, 0])

        scene_lib.apply_settings(controller, bulb, settings)

        self.assertEqual([call[0] for call in controller.calls],
                         ['turn', 'brightness'])


class TestSequences(unittest.TestCase):
    """Ten ordered steps, run as one."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.sequences = sequences

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        # Per driver, as the real Hub reports it. A blaster has commands and
        # no power; giving every device the same set would have let a scene
        # send a blaster a power command and called it correct.
        by_driver = {'govee': ['power', 'brightness', 'color', 'color_temp',
                               'state'],
                     'tuya': ['power', 'state'],
                     'broadlink': ['commands']}
        self.recorder.capabilities = lambda d: set(by_driver[d.driver])
        self.recorder.commands = lambda device: ['TV power', 'Volume up']
        app.controller = self.recorder
        app._devices = [
            Device('AA:BB', name='Back Office Left Low', driver='govee',
                   lan=True),
            Device('WP9ABC#ALL', name='Office Plug All outlets',
                   driver='tuya', lan=True, native_id='wp9abc'),
            Device('EE:FF', name='Bedroom Broadlink', driver='broadlink',
                   lan=True),
        ]
        app._scenes = [scene_lib.make_scene('Warshade',
                                            power=scene_lib.POWER_ON,
                                            mode=scene_lib.MODE_COLOR,
                                            color=[80, 0, 120],
                                            targets=['AA:BB'])]
        return app

    def example(self):
        """The sequence from the request, written the way it was described."""
        return self.sequences.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#ALL',
             'action': 'on'},
            {'kind': 'command', 'driver': 'broadlink', 'target': 'EE:FF',
             'action': 'TV power'},
        ])

    # -- shape -------------------------------------------------------------

    def test_a_sequence_always_has_fifteen_slots(self):
        """Named after the preset system, and fixed like it: slot 4 is slot 4."""
        sequence = self.sequences.make_sequence('Wind Down')

        self.assertEqual(len(sequence['steps']), self.sequences.STEP_COUNT)
        self.assertEqual(self.sequences.STEP_COUNT, 15)
        self.assertTrue(all(s['kind'] == 'none' for s in sequence['steps']))

    def test_three_steps_leave_twelve_empty_slots(self):
        sequence = self.example()

        self.assertEqual(len(self.sequences.filled_steps(sequence)), 3)
        self.assertEqual(len(sequence['steps']), 15)

    def test_more_than_fifteen_steps_are_trimmed(self):
        sequence = self.sequences.make_sequence(
            'Too many',
            [{'kind': 'scene', 'target': 'Warshade'}] * 20)

        self.assertEqual(len(sequence['steps']), 15)

    def test_a_sequence_saved_with_ten_slots_gains_the_five_new_ones(self):
        """The file on disk predates the fifteenth slot. It is padded, not
        rejected, and the ten it had stay where they were."""
        old = {'name': 'Bedtime',
               'steps': [{'kind': 'scene', 'target': 'Warshade'}]
                        + [{'kind': 'none'}] * 8
                        + [{'kind': 'scene', 'target': 'Off'}]}

        sequence = self.sequences.normalise(old)

        self.assertEqual(len(sequence['steps']), 15)
        self.assertEqual(sequence['steps'][0]['target'], 'Warshade')
        self.assertEqual(sequence['steps'][9]['target'], 'Off')
        self.assertTrue(all(step['kind'] == 'none'
                            for step in sequence['steps'][10:]))

    # -- reordering --------------------------------------------------------

    def test_a_step_moved_down_pulls_the_ones_it_passes_up(self):
        steps = ['a', 'b', 'c', 'd']

        self.assertEqual(self.sequences.move_step(steps, 0, 2),
                         ['b', 'c', 'a', 'd'])

    def test_a_step_moved_up_pushes_the_ones_it_passes_down(self):
        steps = ['a', 'b', 'c', 'd']

        self.assertEqual(self.sequences.move_step(steps, 3, 1),
                         ['a', 'd', 'b', 'c'])

    def test_moving_a_step_leaves_the_original_list_alone(self):
        """A caller that changes its mind still has what it started with."""
        steps = ['a', 'b', 'c']

        self.sequences.move_step(steps, 0, 2)

        self.assertEqual(steps, ['a', 'b', 'c'])

    def test_a_move_never_changes_how_many_slots_there_are(self):
        sequence = self.example()

        sequence['steps'] = self.sequences.move_step(sequence['steps'], 0, 14)

        self.assertEqual(len(sequence['steps']), 15)
        self.assertEqual(len(self.sequences.filled_steps(sequence)), 3)

    def test_a_pause_travels_with_the_step_it_belongs_to(self):
        """The gap is "wait for the television", not "wait at slot 2"."""
        sequence = self.sequences.make_sequence('Wake', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Bright', 'pause': 12}])

        moved = self.sequences.move_step(sequence['steps'], 1, 0)

        self.assertEqual(moved[0]['target'], 'Bright')
        self.assertEqual(moved[0]['pause'], 12)
        self.assertEqual(moved[1]['pause'], 0)

    def test_a_nonsense_move_returns_the_steps_unchanged(self):
        steps = ['a', 'b', 'c']

        for frm, to in ((0, 0), (-1, 1), (1, 99), (99, 1), (1, -4)):
            self.assertEqual(self.sequences.move_step(steps, frm, to),
                             ['a', 'b', 'c'],
                             'move_step(%r, %r) changed something' % (frm, to))

    def test_reordering_changes_the_order_the_steps_run_in(self):
        """The whole point, checked at the far end: what actually runs."""
        sequence = self.sequences.make_sequence('Wake', [
            {'kind': 'scene', 'target': 'First'},
            {'kind': 'scene', 'target': 'Second'},
            {'kind': 'scene', 'target': 'Third'}])
        sequence['steps'] = self.sequences.move_step(sequence['steps'], 2, 0)

        self.assertEqual(
            [step['target']
             for step in self.sequences.filled_steps(sequence)],
            ['Third', 'First', 'Second'])

    def test_a_half_filled_step_becomes_empty_rather_than_broken(self):
        """A slot that looks filled but cannot run is worse than a blank one."""
        for raw in ({'kind': 'power', 'target': ''},
                    {'kind': 'power', 'target': 'AA:BB', 'action': 'sideways'},
                    {'kind': 'command', 'target': 'EE:FF', 'action': ''},
                    {'kind': 'scene', 'target': '   '}):
            self.assertEqual(self.sequences.normalise_step(raw)['kind'], 'none',
                             'accepted %r' % (raw,))

    def test_a_sequence_with_no_name_is_not_a_sequence(self):
        self.assertIsNone(self.sequences.normalise({'name': '  '}))

    # -- running -----------------------------------------------------------

    def test_the_example_runs_top_to_bottom_in_order(self):
        app = self.app()

        done, errors = self.sequences.run(app, self.example())

        self.assertEqual((done, errors), (3, []))
        self.assertEqual(
            [call[:2] for call in self.recorder.calls],
            [('turn', 'AA:BB'),          # 1. Govee, scene, Warshade
             ('color', 'AA:BB'),         #    (the scene's colour)
             ('turn', 'WP9ABC#ALL'),     # 2. Tuya, all outlets, on
             ('command', 'EE:FF')])      # 3. Broadlink, bedroom, TV power

    def test_a_scene_step_applies_the_scene_to_whatever_the_scene_says(self):
        """A sequence step runs a scene; it does not redefine one.

        The scene here names one bulb, so the plug beside it is untouched --
        the sequence's own step 2 is what switches that.
        """
        app = self.app()
        sequence = self.sequences.make_sequence(
            'Just the scene', [{'kind': 'scene', 'target': 'Warshade'}])

        self.sequences.run(app, sequence)

        self.assertEqual(set(call[1] for call in self.recorder.calls),
                         set(['AA:BB']))

    def test_a_scene_step_beside_a_plug_step_leaves_the_other_plugs_alone(self):
        """The reported bug: one Kasa step, and every Kasa plug switched.

        The scene was doing it. A scene naming no targets meant every enabled
        device, so "Scene: Warshade" switched all four plugs as a side effect
        of the power setting that came with the colour -- and the plug step
        beside it only accounted for one of them.
        """
        app = self.app()
        for suffix in ('1', '2', '3', '4'):
            app._devices.append(
                Device('8006ABC%s' % suffix, name='Kasa %s' % suffix,
                       driver='kasa', lan=True))
        by_driver = {'govee': ['power', 'brightness', 'color', 'color_temp',
                               'state'],
                     'tuya': ['power', 'state'],
                     'broadlink': ['commands'],
                     'kasa': ['power', 'state']}
        self.recorder.capabilities = lambda d: set(by_driver[d.driver])
        # An ordinary colour scene, saved before any plug existed and so
        # naming no targets at all.
        app._scenes = [scene_lib.make_scene('Warshade',
                                            mode=scene_lib.MODE_COLOR,
                                            color=[80, 0, 120])]

        sequence = self.sequences.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'kasa', 'target': '8006ABC2',
             'action': 'on'},
        ])
        self.sequences.run(app, sequence)

        switched = set(call[1] for call in self.recorder.calls)
        self.assertEqual(switched, set(['AA:BB', '8006ABC2']))
        for suffix in ('1', '3', '4'):
            self.assertNotIn('8006ABC%s' % suffix, switched)

    def test_an_all_off_scene_step_leaves_the_plugs_to_a_power_step(self):
        """A scene says how the room looks; cutting plugs is a power step."""
        app = self.app()
        app._devices.append(Device('8006ABC1', name='Kasa 1', driver='kasa',
                                   lan=True))
        by_driver = {
            'govee': ['power', 'brightness', 'color', 'color_temp', 'state'],
            'tuya': ['power', 'state'],
            'broadlink': ['commands'],
            'kasa': ['power', 'state']}
        self.recorder.capabilities = lambda d: set(by_driver[d.driver])
        app._scenes = [scene_lib.make_scene('All Off',
                                            power=scene_lib.POWER_OFF)]

        self.sequences.run(app, self.sequences.make_sequence(
            'Goodnight', [{'kind': 'scene', 'target': 'All Off'}]))

        touched = set(call[1] for call in self.recorder.calls)
        self.assertNotIn('8006ABC1', touched)
        self.assertTrue(touched, 'the lights should still have been switched')

    def test_a_failing_step_does_not_stop_the_ones_after_it(self):
        """A plug that has been unplugged is no reason to leave the room dark."""
        app = self.app()
        self.recorder.fail_on = set(['WP9ABC#ALL'])

        done, errors = self.sequences.run(app, self.example())

        self.assertEqual(done, 2)
        self.assertEqual(len(errors), 1)
        self.assertIn('Step 2', errors[0])
        self.assertIn(('command', 'EE:FF'),
                      [call[:2] for call in self.recorder.calls])

    def test_a_step_pointing_at_nothing_says_so_and_carries_on(self):
        app = self.app()
        sequence = self.sequences.make_sequence('Gone', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'NOT:HERE',
             'action': 'on'},
            {'kind': 'scene', 'target': 'Warshade'},
        ])

        done, errors = self.sequences.run(app, sequence)

        self.assertEqual(done, 1)
        self.assertIn('Nothing matches', errors[0])

    def test_a_missing_scene_is_reported_rather_than_silently_skipped(self):
        app = self.app()
        sequence = self.sequences.make_sequence(
            'Ghost', [{'kind': 'scene', 'target': 'No Such Scene'}])

        done, errors = self.sequences.run(app, sequence)

        self.assertEqual(done, 0)
        self.assertIn('No scene called', errors[0])

    def test_a_pause_waits_after_its_step_not_before(self):
        """A television told to wake and change channel at once misses one."""
        app = self.app()
        slept = []
        sequence = self.sequences.make_sequence('Slow', [
            {'kind': 'command', 'driver': 'broadlink', 'target': 'EE:FF',
             'action': 'TV power', 'pause': 4},
            {'kind': 'command', 'driver': 'broadlink', 'target': 'EE:FF',
             'action': 'Volume up'},
        ])

        self.sequences.run(app, sequence, sleep_func=slept.append)

        self.assertEqual(slept, [4])
        self.assertEqual(len(self.recorder.calls), 2)

    def test_empty_slots_cost_nothing_and_are_skipped(self):
        app = self.app()
        sequence = self.sequences.make_sequence('Sparse')
        sequence['steps'][7] = {'kind': 'scene', 'target': 'Warshade',
                              'pause': 0}
        slept = []

        done, errors = self.sequences.run(app, sequence, sleep_func=slept.append)

        self.assertEqual((done, errors), (1, []))
        self.assertEqual(slept, [])

    def test_all_of_a_driver_is_a_valid_target(self):
        app = self.app()
        app._devices.append(Device('WP9ABC#1', name='Outlet 1', driver='tuya',
                                   lan=True, native_id='wp9abc'))
        sequence = self.sequences.make_sequence('Plugs off', [
            {'kind': 'power', 'driver': 'tuya',
             'target': self.sequences.TARGET_ALL, 'action': 'off'}])

        self.sequences.run(app, sequence)

        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#ALL'), ('turn', 'WP9ABC#1')])

    def test_a_renamed_device_is_still_found_by_id(self):
        """Sequences refer to ids, so renaming a device does not break one."""
        app = self.app()
        sequence = self.example()
        app._devices[1].name = 'Something Else Entirely'

        done, errors = self.sequences.run(app, sequence)

        self.assertEqual((done, errors), (3, []))

    def test_a_step_written_by_hand_can_name_a_device(self):
        app = self.app()
        sequence = self.sequences.make_sequence('By name', [
            {'kind': 'power', 'target': 'Office Plug All outlets',
             'action': 'on'}])

        done, errors = self.sequences.run(app, sequence)

        self.assertEqual((done, errors), (1, []))

    def test_a_run_can_be_stopped_part_way(self):
        app = self.app()
        seen = []

        def stop_after_first(index, step):
            seen.append(index)
            return len(seen) <= 1

        done, _errors = self.sequences.run(app, self.example(),
                                         on_step=stop_after_first)

        self.assertEqual(done, 1)

    # -- when it runs ------------------------------------------------------

    SATURDAY_6PM = datetime.datetime(2026, 8, 22, 18, 0)   # a Saturday

    def ignition(self):
        """The sequence from the request: Saturday nights at six."""
        return self.sequences.make_sequence('Ignition', [
            {'kind': 'scene', 'target': 'Warshade'}], time='6pm', days=[5])

    def test_a_time_is_read_however_it_is_typed(self):
        """Entered on a remote, where "6pm" is much less work than "18:00"."""
        for text, expected in (('18:00', '18:00'), ('6pm', '18:00'),
                               ('6 PM', '18:00'), ('6:30pm', '18:30'),
                               ('1800', '18:00'), ('0:05', '00:05'),
                               ('12am', '00:00'), ('12pm', '12:00')):
            self.assertEqual(self.sequences.parse_time(text), expected,
                             'could not read %r' % text)

    def test_something_that_is_not_a_time_is_refused(self):
        for text in ('24:00', '18:60', 'banana', '', None, '99'):
            self.assertEqual(self.sequences.parse_time(text), '',
                             'accepted %r as a time' % (text,))

    def test_a_schedule_needs_both_a_time_and_days(self):
        """Either alone would be a schedule that can never come round."""
        self.assertFalse(self.sequences.scheduled(
            self.sequences.make_sequence('A', time='6pm')))
        self.assertFalse(self.sequences.scheduled(
            self.sequences.make_sequence('B', days=[5])))
        self.assertTrue(self.sequences.scheduled(self.ignition()))

    def test_it_is_due_at_its_time_on_its_day(self):
        self.assertTrue(self.sequences.due(self.ignition(), self.SATURDAY_6PM))

    def test_it_is_not_due_before_its_time(self):
        self.assertFalse(self.sequences.due(
            self.ignition(), self.SATURDAY_6PM - datetime.timedelta(minutes=1)))

    def test_it_is_not_due_on_another_day(self):
        for offset in (1, 2, 3, 4, 5, 6):
            self.assertFalse(
                self.sequences.due(self.ignition(),
                                 self.SATURDAY_6PM
                                 + datetime.timedelta(days=offset)),
                'fired %d day(s) late' % offset)

    def test_a_few_minutes_late_still_counts(self):
        """Kodi is not always awake at the exact minute."""
        self.assertTrue(self.sequences.due(
            self.ignition(), self.SATURDAY_6PM + datetime.timedelta(minutes=4)))

    def test_an_hour_late_does_not(self):
        """A sequence that lifts the lights at six should not do it at seven."""
        self.assertFalse(self.sequences.due(
            self.ignition(), self.SATURDAY_6PM + datetime.timedelta(hours=1)))

    def test_grace_covers_time_the_service_could_not_look(self):
        """An hour-long pause must not silently swallow what came due in it."""
        late = self.SATURDAY_6PM + datetime.timedelta(minutes=40)
        self.assertFalse(self.sequences.due(self.ignition(), late))
        self.assertTrue(self.sequences.due(self.ignition(), late,
                                           grace=3600))

    def test_grace_does_not_resurrect_something_older_than_the_allowance(self):
        """The allowance is the time actually spent busy, not a blank cheque."""
        late = self.SATURDAY_6PM + datetime.timedelta(hours=3)
        self.assertFalse(self.sequences.due(self.ignition(), late,
                                            grace=3600))

    def test_grace_of_zero_is_the_ordinary_catch_up_window(self):
        late = self.SATURDAY_6PM + datetime.timedelta(minutes=40)
        self.assertFalse(self.sequences.due(self.ignition(), late, grace=0))
        self.assertTrue(self.sequences.due(
            self.ignition(), self.SATURDAY_6PM + datetime.timedelta(minutes=4),
            grace=0))

    def test_a_negative_grace_cannot_narrow_the_window(self):
        self.assertTrue(self.sequences.due(
            self.ignition(), self.SATURDAY_6PM + datetime.timedelta(minutes=4),
            grace=-9999))

    def test_an_hour_long_pause_is_allowed(self):
        step = self.sequences.normalise_step(
            {'kind': self.sequences.KIND_SCENE, 'target': 'Dawn',
             'pause': 3600})
        self.assertEqual(step['pause'], 3600)

    def test_a_pause_beyond_the_maximum_is_clamped(self):
        step = self.sequences.normalise_step(
            {'kind': self.sequences.KIND_SCENE, 'target': 'Dawn',
             'pause': 99999})
        self.assertEqual(step['pause'], self.sequences.MAX_PAUSE)

    def test_it_does_not_run_twice_in_the_same_day(self):
        sequence = self.ignition()
        already = self.sequences.stamp(sequence, self.SATURDAY_6PM)

        self.assertFalse(self.sequences.due(sequence, self.SATURDAY_6PM, already))

    def test_moving_the_time_later_the_same_day_lets_it_run_again(self):
        """The stamp holds the time as well as the date, on purpose."""
        sequence = self.ignition()
        already = self.sequences.stamp(sequence, self.SATURDAY_6PM)
        sequence['time'] = '20:00'

        self.assertTrue(self.sequences.due(
            sequence, self.SATURDAY_6PM.replace(hour=20), already))

    def test_next_week_it_is_due_again(self):
        sequence = self.ignition()
        already = self.sequences.stamp(sequence, self.SATURDAY_6PM)

        self.assertTrue(self.sequences.due(
            sequence, self.SATURDAY_6PM + datetime.timedelta(days=7), already))

    def test_the_schedule_reads_the_way_it_would_be_said(self):
        self.assertEqual(self.sequences.describe_schedule(self.ignition()),
                         'Sat at 18:00')
        self.assertEqual(self.sequences.describe_schedule(
            self.sequences.make_sequence('A', time='07:00',
                                     days=[0, 1, 2, 3, 4])),
            'weekdays at 07:00')
        self.assertEqual(self.sequences.describe_schedule(
            self.sequences.make_sequence('B', time='09:00', days=[5, 6])),
            'weekends at 09:00')
        self.assertEqual(self.sequences.describe_schedule(
            self.sequences.make_sequence('C', time='23:00', days=list(range(7)))),
            'every day at 23:00')
        self.assertEqual(
            self.sequences.describe_schedule(self.sequences.make_sequence('D')),
            'only when you run it')

    # -- firing ------------------------------------------------------------

    def test_a_due_sequence_runs_and_is_not_run_again(self):
        app = self.app()
        app._sequences = [self.ignition()]

        first = app.run_due_sequences(now=self.SATURDAY_6PM)
        second = app.run_due_sequences(
            now=self.SATURDAY_6PM + datetime.timedelta(minutes=2))

        self.assertEqual(first, ['Ignition'])
        self.assertEqual(second, [])

    def test_a_restart_does_not_re_run_what_already_ran(self):
        """The record is on disk, so it survives Kodi closing."""
        app = self.app()
        app._sequences = [self.ignition()]
        app.run_due_sequences(now=self.SATURDAY_6PM)

        from paragon_home import ParagonHome
        again = ParagonHome()
        again.controller = self.recorder
        again._sequences = [self.ignition()]

        self.assertEqual(
            again.run_due_sequences(
                now=self.SATURDAY_6PM + datetime.timedelta(minutes=1)),
            [])

    def test_it_is_marked_as_run_before_it_runs(self):
        """A sequence that fails half way must not retry on every tick."""
        app = self.app()
        sequence = self.ignition()
        sequence['steps'][1] = {'kind': 'scene', 'target': 'No Such Scene',
                              'pause': 0}
        app._sequences = [sequence]

        app.run_due_sequences(now=self.SATURDAY_6PM)

        self.assertEqual(
            app.run_due_sequences(
                now=self.SATURDAY_6PM + datetime.timedelta(minutes=1)),
            [])

    def test_an_unscheduled_sequence_never_fires_itself(self):
        app = self.app()
        app._sequences = [self.sequences.make_sequence('Manual only', [
            {'kind': 'scene', 'target': 'Warshade'}])]

        self.assertEqual(app.run_due_sequences(now=self.SATURDAY_6PM), [])

    def test_two_sequences_due_at_once_both_run(self):
        app = self.app()
        other = self.ignition()
        other['name'] = 'Also Ignition'
        app._sequences = [self.ignition(), other]

        self.assertEqual(sorted(app.run_due_sequences(now=self.SATURDAY_6PM)),
                         ['Also Ignition', 'Ignition'])

    def test_deleting_a_sequence_forgets_when_it_last_ran(self):
        """Otherwise a new one of the same name inherits a day it never had."""
        app = self.app()
        app.save_sequence(self.ignition())
        app.run_due_sequences(now=self.SATURDAY_6PM)
        app.delete_sequence({'name': 'Ignition'})

        app.save_sequence(self.ignition())
        self.assertEqual(app.run_due_sequences(now=self.SATURDAY_6PM),
                         ['Ignition'])

    def test_a_schedule_survives_a_restart(self):
        app = self.app()
        app.save_sequence(self.ignition())

        from paragon_home import ParagonHome
        saved = ParagonHome().sequence_by_name('Ignition')

        self.assertEqual(saved['time'], '18:00')
        self.assertEqual(saved['days'], [5])

    # -- duplicating -------------------------------------------------------

    def _ignition(self, **extra):
        import sequences

        return sequences.make_sequence('Ignition', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#ALL',
             'action': 'on', 'pause': 3},
            {'kind': 'command', 'driver': 'broadlink', 'target': 'EE:FF',
             'action': 'TV power'},
        ], **extra)

    def _duplicate(self, panel, original, name):
        rows = menu_row(lambda: panel.edit_sequence(original), 'Duplicate')[1]
        xbmcgui.INPUT_QUEUE.append(name)
        xbmcgui.SELECT_QUEUE.extend([rows.index('Duplicate...'), -1])
        panel.edit_sequence(original)

    def panel_for(self, app):
        import gui

        return gui.ControlPanel(app)

    def test_all_fifteen_slots_come_across(self):
        """Fifteen steps is what makes retyping a variant worth avoiding."""
        app = self.app()
        app._sequences = [self._ignition()]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], 'Ignition Late')

        copied = app.sequence_by_name('Ignition Late')
        self.assertIsNotNone(copied)
        self.assertEqual(len(copied['steps']), 15)
        self.assertEqual(
            [self.sequences.describe_step(s) for s in copied['steps'][:3]],
            [self.sequences.describe_step(s)
             for s in app.sequence_by_name('Ignition')['steps'][:3]])

    def test_the_copy_does_not_inherit_the_schedule(self):
        """Two of them at the same minute is not what a variant means."""
        app = self.app()
        app._sequences = [self._ignition(time='6pm', days=[5])]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], 'Ignition Late')

        copied = app.sequence_by_name('Ignition Late')
        self.assertEqual(copied['time'], '')
        self.assertEqual(copied['days'], [])
        self.assertEqual(copied['phase'], 0)
        # And the original keeps its own.
        self.assertEqual(app.sequence_by_name('Ignition')['time'], '18:00')

    def test_the_copy_does_not_inherit_a_paragon_tv_phase_either(self):
        app = self.app()
        app._sequences = [self._ignition(phase=2)]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], 'Ignition Late')

        self.assertEqual(app.sequence_by_name('Ignition Late')['phase'], 0)

    def test_editing_the_copys_steps_does_not_touch_the_original(self):
        """The shallow-copy trap again: steps are a list of dicts."""
        app = self.app()
        app._sequences = [self._ignition()]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], 'Ignition Late')
        copied = app.sequence_by_name('Ignition Late')
        copied['steps'][1]['action'] = 'off'
        copied['steps'][1]['pause'] = 99

        original = app.sequence_by_name('Ignition')
        self.assertEqual(original['steps'][1]['action'], 'on')
        self.assertEqual(original['steps'][1]['pause'], 3)

    def test_a_name_already_in_use_is_refused(self):
        app = self.app()
        app._sequences = [self._ignition(),
                          self.sequences.make_sequence('Ignition Late')]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], 'ignition late')

        self.assertEqual(len(app.sequences), 2)
        self.assertIn('already a sequence', xbmcgui.OK_DIALOGS[-1][1])

    def test_backing_out_of_the_name_copies_nothing(self):
        app = self.app()
        app._sequences = [self._ignition()]
        panel = self.panel_for(app)

        self._duplicate(panel, app.sequences[0], '')

        self.assertEqual(len(app.sequences), 1)

    # -- persistence -------------------------------------------------------

    def test_sequences_saved_as_reracks_are_carried_over(self):
        """These were called reracks until v2.14, and were already in use."""
        import addon_utils as utils
        import sequences

        utils.write_json('reracks.json', [
            sequences.make_sequence('Ignition',
                                    [{'kind': 'scene', 'target': 'Warshade'}],
                                    time='6pm', days=[5])])

        app = self.app()
        carried = app.sequence_by_name('Ignition')

        self.assertIsNotNone(carried)
        self.assertEqual(carried['time'], '18:00')
        self.assertEqual(len(carried['steps']), 15)
        # Written out under the new name, so the old file is read only once.
        self.assertIsNotNone(utils.read_json('sequences.json', default=None))

    def test_when_it_last_ran_is_carried_over_too(self):
        """Otherwise the rename would re-run everything that ran today."""
        import addon_utils as utils
        import sequences

        utils.write_json('reracks.json', [
            sequences.make_sequence('Ignition',
                                    [{'kind': 'scene', 'target': 'Warshade'}],
                                    time='6pm', days=[5])])
        utils.write_json('rerack_state.json',
                         {'Ignition': '2026-08-22 18:00'})

        app = self.app()

        self.assertEqual(
            app.run_due_sequences(now=datetime.datetime(2026, 8, 22, 18, 0)),
            [])

    def test_a_new_install_does_not_look_for_the_old_file(self):
        app = self.app()

        self.assertEqual(app.sequences, [])

    def test_a_sequence_survives_a_restart(self):
        app = self.app()
        app.save_sequence(self.example())

        from paragon_home import ParagonHome
        again = ParagonHome()

        saved = again.sequence_by_name('Wind Down')
        self.assertIsNotNone(saved)
        self.assertEqual(len(saved['steps']), 15)
        self.assertEqual(saved['steps'][0]['target'], 'Warshade')

    def test_saving_the_same_name_replaces_rather_than_duplicates(self):
        app = self.app()
        app.save_sequence(self.example())
        app.save_sequence(self.sequences.make_sequence(
            'Wind Down', [{'kind': 'scene', 'target': 'Warshade'}]))

        self.assertEqual(len(app.sequences), 1)
        self.assertEqual(len(self.sequences.filled_steps(app.sequences[0])), 1)

    def test_a_sequence_is_found_however_its_name_is_typed(self):
        app = self.app()
        app.save_sequence(self.example())

        self.assertIsNotNone(app.sequence_by_name('  wind DOWN '))

    def test_deleting_one_leaves_the_others(self):
        app = self.app()
        app.save_sequence(self.example())
        app.save_sequence(self.sequences.make_sequence('Other'))

        self.assertTrue(app.delete_sequence({'name': 'Other'}))
        self.assertEqual([r['name'] for r in app.sequences], ['Wind Down'])

    def test_a_fresh_install_has_no_sequences_rather_than_invented_ones(self):
        """A starter sequence would be fifteen slots pointing at nobody's devices."""
        self.assertEqual(self.app().sequences, [])

    def test_run_by_name_reports_a_name_that_is_not_there(self):
        app = self.app()

        self.assertFalse(app.run_sequence_by_name('Nothing', announce=False))

    # -- how it reads ------------------------------------------------------

    def test_the_summary_keeps_the_names_as_they_were_typed(self):
        self.assertEqual(self.sequences.describe(self.example()),
                         '3 steps, first: Scene: Warshade')

    def test_a_step_reads_back_in_the_order_it_was_chosen(self):
        sequence = self.example()

        self.assertEqual(
            [self.sequences.describe_step(s) for s in sequence['steps'][:3]],
            ['Scene: Warshade', 'WP9ABC#ALL: On', 'EE:FF: TV power'])

    def test_a_pause_is_shown_on_the_step_it_follows(self):
        step = self.sequences.normalise_step(
            {'kind': 'scene', 'target': 'Warshade', 'pause': 30})

        self.assertEqual(self.sequences.describe_step(step),
                         'Scene: Warshade  (+30s)')

    def test_an_all_target_reads_as_all_of_them(self):
        step = self.sequences.normalise_step(
            {'kind': 'power', 'driver': 'tuya',
             'target': self.sequences.TARGET_ALL, 'action': 'off'})

        self.assertEqual(self.sequences.describe_step(step),
                         'all tuya devices: Off')


# Kept so the guard below can be lifted again between tests.
_real_sleep = time.sleep


class TestNestedSequences(unittest.TestCase):
    """One sequence running another, so a shutdown can say "and the blinds".

    The blinds are the case this was written for: closing five of them is five
    steps, and every sequence that wants them closed had to hold all five.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'reracks'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.sequences = sequences

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {'power', 'state', 'position'}
        app.controller = self.recorder
        app._devices = [
            Device('BLIND#1', name='Blind One', driver='switchbot'),
            Device('BLIND#2', name='Blind Two', driver='switchbot'),
            Device('WP9ABC#1', name='Amp', driver='tuya', lan=True,
                   native_id='wp9abc'),
        ]
        app._scenes = []
        return app

    def blinds(self):
        return self.sequences.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0'},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ])

    def shutdown(self, pause=0):
        return self.sequences.make_sequence('Shutdown', [
            {'kind': 'sequence', 'target': 'Blinds Down', 'pause': pause},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'},
        ])

    # -- what a nested step is ---------------------------------------------

    def test_a_step_can_name_another_sequence(self):
        step = self.sequences.normalise_step(
            {'kind': 'sequence', 'target': 'Blinds Down'})

        self.assertEqual(step['kind'], self.sequences.KIND_SEQUENCE)
        self.assertEqual(step['target'], 'Blinds Down')

    def test_a_nested_step_with_no_name_is_an_empty_slot(self):
        for raw in ({'kind': 'sequence', 'target': '  '},
                    {'kind': 'sequence'}):
            self.assertEqual(
                self.sequences.normalise_step(raw)['kind'], 'none',
                'accepted %r' % (raw,))

    def test_a_nested_step_reads_as_what_it_runs(self):
        step = self.sequences.normalise_step(
            {'kind': 'sequence', 'target': 'Blinds Down', 'pause': 5})

        self.assertEqual(self.sequences.describe_step(step),
                         'Sequence: Blinds Down  (+5s)')

    # -- splicing ----------------------------------------------------------

    def test_the_nested_steps_are_spliced_in_where_it_sits(self):
        flat = self.sequences.expand(self.shutdown(),
                                     [self.blinds(), self.shutdown()])

        self.assertEqual(
            [self.sequences.describe_step(step)
             for step in flat if step['kind'] != 'none'],
            ['Blind One: 0% open', 'Blind Two: 0% open', 'Amp: Off'])

    def test_the_nesting_step_pause_lands_after_everything_it_brought(self):
        """+5 after "run the blinds" means after the blinds, not before them."""
        flat = self.sequences.expand(self.shutdown(pause=5),
                                     [self.blinds(), self.shutdown(pause=5)])
        filled = [step for step in flat if step['kind'] != 'none']

        self.assertEqual([step.get('pause') or 0 for step in filled],
                         [0, 5, 0])

    def test_the_nested_sequence_does_not_keep_the_host_pause(self):
        """The step carried over is the nested sequence's own, on disk."""
        blinds = self.blinds()
        self.sequences.expand(self.shutdown(pause=5), [blinds])

        self.assertEqual(
            [step.get('pause') or 0
             for step in blinds['steps'] if step['kind'] != 'none'],
            [0, 0])

    def test_an_empty_nested_sequence_brings_nothing_not_even_its_pause(self):
        empty = self.sequences.make_sequence('Blinds Down')
        flat = self.sequences.expand(self.shutdown(pause=5), [empty])
        filled = [step for step in flat if step['kind'] != 'none']

        self.assertEqual([self.sequences.describe_step(s) for s in filled],
                         ['Amp: Off'])

    def test_nesting_goes_more_than_one_deep(self):
        inner = self.blinds()
        middle = self.sequences.make_sequence('Evening', [
            {'kind': 'sequence', 'target': 'Blinds Down'},
        ])
        outer = self.sequences.make_sequence('Shutdown', [
            {'kind': 'sequence', 'target': 'Evening'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'},
        ])

        flat = self.sequences.expand(outer, [inner, middle, outer])

        self.assertEqual(
            [self.sequences.describe_step(s)
             for s in flat if s['kind'] != 'none'],
            ['Blind One: 0% open', 'Blind Two: 0% open', 'Amp: Off'])

    # -- the things that must not happen -----------------------------------

    def test_a_sequence_that_reaches_itself_is_left_to_fail_not_expanded(self):
        """Dropping it would be a shutdown quietly doing less than it was told."""
        loop = self.sequences.make_sequence('Shutdown', [
            {'kind': 'sequence', 'target': 'Shutdown'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'},
        ])

        flat = self.sequences.expand(loop, [loop])
        filled = [step for step in flat if step['kind'] != 'none']

        self.assertEqual([self.sequences.describe_step(s) for s in filled],
                         ['Sequence: Shutdown', 'Amp: Off'])

    def test_a_ring_between_two_sequences_does_not_expand_for_ever(self):
        a = self.sequences.make_sequence('A', [
            {'kind': 'sequence', 'target': 'B'}])
        b = self.sequences.make_sequence('B', [
            {'kind': 'sequence', 'target': 'A'}])

        flat = self.sequences.expand(a, [a, b])

        self.assertEqual(
            [self.sequences.describe_step(s)
             for s in flat if s['kind'] != 'none'],
            ['Sequence: A'])

    def test_nesting_stops_at_the_stated_depth(self):
        chain = []
        for number in range(self.sequences.MAX_NESTING + 3):
            chain.append(self.sequences.make_sequence(
                'S%d' % number,
                [{'kind': 'sequence', 'target': 'S%d' % (number + 1)}]))
        chain.append(self.sequences.make_sequence('S%d' % (
            self.sequences.MAX_NESTING + 3), [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'}]))

        flat = self.sequences.expand(chain[0], chain)
        filled = [s for s in flat if s['kind'] != 'none']

        # It stops with the step it could not go further into, rather than the
        # switch-off at the bottom of the chain.
        self.assertEqual(len(filled), 1)
        self.assertEqual(filled[0]['kind'], self.sequences.KIND_SEQUENCE)

    def test_the_whole_expansion_is_capped(self):
        """Ten sequences each holding the next twice is not ten steps."""
        wide = []
        for number in range(self.sequences.MAX_NESTING):
            wide.append(self.sequences.make_sequence('W%d' % number, [
                {'kind': 'sequence', 'target': 'W%d' % (number + 1)},
                {'kind': 'sequence', 'target': 'W%d' % (number + 1)},
            ]))
        wide.append(self.sequences.make_sequence('W%d' % (
            self.sequences.MAX_NESTING), [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'}] * 1))

        flat = self.sequences.expand(wide[0], wide)

        self.assertLessEqual(len(flat), self.sequences.MAX_EXPANDED_STEPS)

    # -- refused before it is saved ----------------------------------------

    def test_a_loop_is_spotted_before_the_step_is_chosen(self):
        a = self.sequences.make_sequence('A', [
            {'kind': 'sequence', 'target': 'B'}])
        b = self.sequences.make_sequence('B')
        pool = [a, b]

        # B already runs nothing, so A may go in it -- except that A runs B.
        self.assertTrue(self.sequences.would_loop(pool, 'B', 'A'))
        # And nothing may run itself.
        self.assertTrue(self.sequences.would_loop(pool, 'A', 'A'))
        # The other way round is what already exists and is fine.
        self.assertFalse(self.sequences.would_loop(pool, 'A', 'B'))

    def test_a_loop_three_deep_is_spotted_too(self):
        a = self.sequences.make_sequence('A', [
            {'kind': 'sequence', 'target': 'B'}])
        b = self.sequences.make_sequence('B', [
            {'kind': 'sequence', 'target': 'C'}])
        c = self.sequences.make_sequence('C')

        self.assertTrue(self.sequences.would_loop([a, b, c], 'C', 'A'))
        self.assertFalse(self.sequences.would_loop([a, b, c], 'A', 'C'))

    # -- running it --------------------------------------------------------

    def test_running_the_shutdown_runs_the_blinds_then_the_rest(self):
        app = self.app()
        app._sequences = [self.blinds(), self.shutdown()]

        ran = app.run_sequence_by_name('Shutdown', announce=False)

        self.assertTrue(ran)
        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('position', 'BLIND#1'),
                          ('position', 'BLIND#2'),
                          ('turn', 'WP9ABC#1')])

    def test_a_missing_nested_sequence_says_so_and_the_rest_still_runs(self):
        app = self.app()
        app._sequences = [self.shutdown()]   # no Blinds Down at all
        errors = []

        done, errors = self.sequences.run(
            app, dict(self.shutdown(),
                      steps=self.sequences.expand(self.shutdown(),
                                                  app.sequences)))

        self.assertEqual(done, 1, 'the amp was left on')
        self.assertEqual(len(errors), 1)
        self.assertIn('No sequence called "Blinds Down"', errors[0])

    def test_a_sequence_that_reaches_itself_says_that_when_it_runs(self):
        app = self.app()
        loop = self.sequences.make_sequence('Shutdown', [
            {'kind': 'sequence', 'target': 'Shutdown'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'},
        ])
        app._sequences = [loop]

        done, errors = self.sequences.run(
            app, dict(loop, steps=self.sequences.expand(loop, app.sequences)))

        self.assertEqual(done, 1, 'the amp was left on')
        self.assertIn('would reach itself', errors[0])

    def test_a_long_pause_inside_a_nested_sequence_still_defers(self):
        """The wait is written down against the host, at the spliced index."""
        app = self.app()
        slow = self.sequences.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0', 'pause': 600},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ])
        app._sequences = [slow, self.shutdown()]

        app.run_sequence_by_name('Shutdown', announce=False)

        waiting = app.pending_for('Shutdown')
        self.assertIsNotNone(waiting, 'the nested pause was slept through')
        self.assertEqual(waiting['step'], 1)
        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('position', 'BLIND#1')])

        app.run_due_resumes(now=time.time() + 601)

        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('position', 'BLIND#1'),
                          ('position', 'BLIND#2'),
                          ('turn', 'WP9ABC#1')])
        self.assertIsNone(app.pending_for('Shutdown'))

    # -- the reuse being visible -------------------------------------------

    def test_a_sequence_says_which_sequences_run_it(self):
        app = self.app()
        app._sequences = [self.blinds(), self.shutdown()]

        self.assertEqual(app.sequence_used_by('Blinds Down'), ['Shutdown'])
        self.assertEqual(app.sequence_used_by('Shutdown'), [])

    def test_renaming_takes_everything_naming_it_along(self):
        """A rename that left them behind would break the shutdown silently."""
        app = self.app()
        app._sequences = [self.blinds(), self.shutdown()]

        renamed, moved = app.rename_sequence(app.sequence_by_name('Blinds Down'),
                                             'Blinds Shut')

        self.assertTrue(renamed)
        self.assertEqual(moved, 1)
        self.assertEqual(app.sequence_used_by('Blinds Shut'), ['Shutdown'])
        # And it still runs, which is the point of repointing it.
        app.run_sequence_by_name('Shutdown', announce=False)
        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('position', 'BLIND#1'),
                          ('position', 'BLIND#2'),
                          ('turn', 'WP9ABC#1')])

    def test_a_rename_also_moves_the_rerack_phases(self):
        import reracks as rerack_lib

        app = self.app()
        app._sequences = [self.blinds()]
        app._reracks = rerack_lib.normalise_all([
            rerack_lib.make_rerack('Alpha', [
                {'sequence': 'Blinds Down', 'time': '22:00'}])])

        _renamed, moved = app.rename_sequence(
            app.sequence_by_name('Blinds Down'), 'Blinds Shut')

        self.assertEqual(moved, 1)
        self.assertEqual(app.sequence_used_by('Blinds Shut'), ['Alpha phase 1'])


class TestSayingWhatADeviceReported(unittest.TestCase):
    """Show status was a bulb's shape and stayed one while the house grew.

    Power, brightness, colour, temperature -- written when every device here
    was a Govee light. A blind and then a deadbolt were added under it, both
    reporting perfectly well, and both were shown as "Power: unknown" because
    neither has a power and nothing ever asked what they did have.
    """

    def lines(self, state):
        from devices import describe_state

        return describe_state(state)

    # -- the deadbolt ------------------------------------------------------

    def test_a_locked_door_says_it_is_locked(self):
        said = self.lines({'lock': 'locked', 'door': 'closed', 'battery': 84})

        self.assertEqual(said[0], 'Lock: Locked')
        self.assertIn('Door: closed', said)
        self.assertIn('Battery: 84%', said)
        self.assertNotIn('Power: unknown', said)

    def test_an_unlocked_door_says_so(self):
        self.assertEqual(self.lines({'lock': 'unlocked'})[0], 'Lock: Unlocked')

    def test_a_jammed_bolt_shouts(self):
        """The one answer worth crossing a room over."""
        self.assertEqual(self.lines({'lock': 'jammed'})[0], 'Lock: JAMMED')

    # -- the blind, broken just as long --------------------------------------

    def test_a_blind_says_where_it_is(self):
        said = self.lines({'position': 40, 'battery': 90})

        self.assertEqual(said[0], 'Open: 40%')
        self.assertNotIn('Power: unknown', said)

    def test_a_blind_shut_says_nought_rather_than_nothing(self):
        """0 is a position. Falsy, and the thing you most want to be told."""
        self.assertIn('Open: 0%', self.lines({'position': 0}))

    def test_a_blind_on_the_move_says_so(self):
        self.assertIn('Moving now', self.lines({'position': 40,
                                                'moving': True}))

    # -- the bulb it was always right about ----------------------------------

    def test_a_bulb_still_reports_everything_it_used_to(self):
        said = self.lines({'power': 'on', 'brightness': 60,
                           'color': {'r': 120, 'g': 40, 'b': 90},
                           'colorTem': 2700, 'source': 'lan'})

        self.assertEqual(said, ['Power: on', 'Brightness: 60%',
                                'Colour: RGB 120, 40, 90',
                                'Temperature: 2700K', 'Read over: LAN'])

    def test_a_plug_reports_its_power_and_nothing_invented(self):
        self.assertEqual(self.lines({'power': 'off'}), ['Power: off'])

    def test_a_bulb_at_nought_brightness_still_says_the_number(self):
        self.assertIn('Brightness: 0%', self.lines({'brightness': 0}))

    def test_a_black_colour_is_not_reported_as_a_colour(self):
        """All zeroes is what a bulb says when it has no colour to report."""
        said = self.lines({'power': 'on',
                           'color': {'r': 0, 'g': 0, 'b': 0}})

        self.assertEqual(said, ['Power: on'])

    # -- nothing to say ----------------------------------------------------

    def test_a_state_with_nothing_known_in_it_says_nothing(self):
        """So the caller can say "it answered, but" rather than invent a line."""
        self.assertEqual(self.lines({'wibble': 1}), [])
        self.assertEqual(self.lines({}), [])

    def test_anything_that_is_not_a_state_is_not_read_as_one(self):
        """A driver returning the wrong shape must not reach .get on a string."""
        for junk in (None, 'locked', ['locked'], 42, True):
            self.assertEqual(self.lines(junk), [],
                             'made something of %r' % (junk,))

    # -- and the screen it is for -------------------------------------------

    def test_show_status_puts_the_lock_on_the_screen(self):
        """The screen this was all for. It used to say "Power: unknown"."""
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import gui
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        recorder.capabilities = lambda d: {CAP_LOCK, CAP_STATE}
        recorder.states = {'LK1': {'lock': 'locked', 'door': 'closed',
                                   'battery': 84}}
        app.controller = recorder
        lock = Device('LK1', name='Front Door', driver='switchbot',
                      model='Lock Vision', cloud=True)
        app._devices = [lock]

        gui.ControlPanel(app).show_status(lock)

        said = xbmcgui.OK_DIALOGS[-1][1]
        self.assertIn('Lock: Locked', said)
        self.assertIn('Door: closed', said)
        self.assertIn('Battery: 84%', said)
        self.assertNotIn('unknown', said)
        clean_profile()


class TestTheLockCannotUnlock(unittest.TestCase):
    """The rule the whole deadbolt feature rests on, checked as a rule.

    Paragon Home can throw a bolt and cannot withdraw one. Not because the
    paths that could refuse -- because there is no unlock verb anywhere for
    them to reach. These are the tests that would notice if that stopped being
    true, including by somebody adding the obvious missing method.
    """

    LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'resources', 'lib')

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui', 'hub',
                     'switchbot_driver', 'remote'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def sources(self):
        for name in sorted(os.listdir(self.LIB)):
            if not name.endswith('.py'):
                continue
            handle = io.open(os.path.join(self.LIB, name), encoding='utf-8')
            try:
                yield name, handle.read()
            finally:
                handle.close()

    def test_only_two_modules_define_an_unlock(self):
        """The Hub's gate and the driver it guards. A third would be a way round.

        Whatever called a third one would not pass the box's permission on the
        way. The scan is here rather than left to a review, because "somebody
        added a helper" is exactly how a gate stops being one.
        """
        found = []
        for name, source in self.sources():
            if re.search(r'def\s+unlock\s*\(', source):
                found.append(name)
        self.assertEqual(sorted(found), ['hub.py', 'switchbot_driver.py'])

    def test_the_gate_lives_in_the_hub_and_nowhere_else(self):
        """One copy of the rule. Two would be two chances for them to differ."""
        sources = dict(self.sources())
        self.assertIn('allow_unlock', sources['hub.py'])
        self.assertNotIn('allow_unlock', sources['switchbot_driver.py'])

    def test_the_remote_routes_unlock_rather_than_deciding_it(self):
        import remote as remote_lib

        self.assertIn('lock', remote_lib.ACTIONS)
        self.assertIn('unlock', remote_lib.ACTIONS)

    # -- the gate ----------------------------------------------------------

    def hub_for(self, allow_unlock):
        import hub as hub_lib
        import switchbot_driver

        driver = switchbot_driver.SwitchBotDriver()
        self.sent = []
        driver._send = lambda d, c, **kw: self.sent.append(c)
        return hub_lib.Hub([driver], allow_unlock=allow_unlock)

    def test_a_box_that_is_not_allowed_to_will_not_open_a_door(self):
        hub = self.hub_for(False)

        self.assertRaises(ControlError, hub.unlock, self.a_lock())
        self.assertEqual(self.sent, [], 'a bolt was withdrawn anyway')

    def test_a_box_that_is_allowed_to_opens_the_door(self):
        hub = self.hub_for(True)

        hub.unlock(self.a_lock())

        self.assertEqual(self.sent, ['unlock'])

    def test_locking_is_never_gated(self):
        """A door can always be locked. That is the asymmetry, kept."""
        hub = self.hub_for(False)

        hub.lock(self.a_lock())

        self.assertEqual(self.sent, ['lock'])

    def test_the_refusal_says_where_to_switch_it_on(self):
        hub = self.hub_for(False)
        try:
            hub.unlock(self.a_lock())
            self.fail('it opened')
        except ControlError as exc:
            self.assertIn('Settings', str(exc))

    def test_a_box_is_not_allowed_to_unless_it_has_been_told(self):
        """Off by default. A house runs several boxes off one front door."""
        import hub as hub_lib

        self.assertFalse(hub_lib.Hub([]).allow_unlock)

    def test_unlocking_something_that_is_not_a_lock_is_refused(self):
        hub = self.hub_for(True)
        blind = Device('BT01', name='Blinds', driver='switchbot',
                       model='Blind Tilt')

        self.assertRaises(ControlError, hub.unlock, blind)
        self.assertEqual(self.sent, [])

    def test_the_hub_checks_for_itself_that_it_is_a_lock(self):
        """Its own guard, not the driver's, so a driver cannot be the exception.

        The double here says yes to anything, which is the case the Hub's check
        exists for: a driver that would open whatever it was handed.
        """
        import hub as hub_lib

        class WouldOpenAnything(object):
            DRIVER_ID = 'anything'
            DRIVER_LABEL = 'Anything'
            opened = []

            @staticmethod
            def capabilities(device):
                return set([CAP_POWER])

            @staticmethod
            def commands(device):
                return []

            def unlock(self, device):
                WouldOpenAnything.opened.append(device.device_id)

        hub = hub_lib.Hub([WouldOpenAnything()], allow_unlock=True)
        plug = Device('WP1', name='Amp', driver='anything')

        self.assertRaises(ControlError, hub.unlock, plug)
        self.assertEqual(WouldOpenAnything.opened, [])

    def test_the_driver_checks_for_itself_that_it_is_a_lock(self):
        """Its own guard, reached without the Hub's. Two guards, tested apart."""
        sent = []
        driver = self.driver().SwitchBotDriver()
        driver._send = lambda d, c, **kw: sent.append(c)
        blind = Device('BT01', name='Blinds', driver='switchbot',
                       model='Blind Tilt')

        self.assertRaises(ControlError, driver.unlock, blind)
        self.assertEqual(sent, [])

    # -- the setting behind the gate ---------------------------------------

    def test_a_box_does_not_ask_before_unlocking_unless_told_to(self):
        """One press, not two. The permission above it was the decision."""
        import hub as hub_lib

        self.assertFalse(hub_lib.Hub([]).confirm_unlock)
        self.assertTrue(hub_lib.Hub([], confirm_unlock=True).confirm_unlock)

    def test_asking_first_is_a_question_about_screens_not_about_locking(self):
        """It must not become a second gate. Unlocking is gated once, above.

        Asserted with asking switched ON, which is the only way round it can
        fail: a box told to ask must still open the door once the screen has
        asked, and the screen is not down here.
        """
        hub = self.hub_for(True)
        hub.confirm_unlock = True

        hub.unlock(self.a_lock())

        self.assertEqual(self.sent, ['unlock'],
                         'asking first turned into a refusal')

    def test_the_menus_ask_only_where_the_box_says_to(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import gui
        from paragon_home import ParagonHome

        for asks, expected_prompts in ((False, 0), (True, 1)):
            xbmcgui.reset()
            app = ParagonHome()
            recorder = RecordingController()
            recorder.capabilities = lambda d: {CAP_LOCK, CAP_UNLOCK, CAP_STATE}
            recorder.allow_unlock = True
            recorder.confirm_unlock = asks
            opened = []
            recorder.unlock = lambda d: opened.append(d.device_id)
            app.controller = recorder
            lock = Device('LK1', name='Front Door', driver='switchbot',
                          model='Lock Vision')
            app._devices = [lock]
            xbmcgui.YESNO_QUEUE.append(True)

            gui.ControlPanel(app)._unlock_them([lock], 'Front Door')

            self.assertEqual(opened, ['LK1'],
                             'the door did not open with asks=%r' % asks)
            # The queue is drained only when something actually asked.
            self.assertEqual(1 - len(xbmcgui.YESNO_QUEUE), expected_prompts,
                             'wrong number of prompts with asks=%r' % asks)
        clean_profile()

    def test_a_fresh_box_is_not_allowed_to_open_doors(self):
        """No setting, no unlocking. The default is the whole safety net."""
        clean_profile()
        xbmcaddon.reset()
        # devices and hub are deliberately not reloaded. Reimporting devices
        # makes a second ControlError class, and every assertRaises in this
        # file is holding the first one.
        for name in ('addon_utils', 'paragon_home'):
            if name in sys.modules:
                del sys.modules[name]
        from paragon_home import ParagonHome

        controller = ParagonHome().controller
        self.assertFalse(controller.allow_unlock)
        # And does not ask, because there is nothing yet to ask about.
        self.assertFalse(controller.confirm_unlock)
        clean_profile()

    def test_the_setting_is_what_opens_the_gate(self):
        """And it has to reach the Hub, which is three files away from it."""
        clean_profile()
        xbmcaddon.reset()
        xbmcaddon.SETTINGS['allow_unlock'] = 'true'
        xbmcaddon.SETTINGS['confirm_unlock'] = 'true'
        for name in ('addon_utils', 'paragon_home'):
            if name in sys.modules:
                del sys.modules[name]
        from paragon_home import ParagonHome

        controller = ParagonHome().controller
        self.assertTrue(controller.allow_unlock)
        # Both settings travel the same road -- ParagonHome to build_hub to the
        # Hub -- and either could be dropped anywhere along it.
        self.assertTrue(controller.confirm_unlock)
        xbmcaddon.reset()
        clean_profile()

    # -- a lock is not a switch --------------------------------------------

    def driver(self):
        import switchbot_driver

        return switchbot_driver

    def a_lock(self, model='Smart Lock Pro'):
        return Device('LK1', name='Front Door', driver='switchbot',
                      model=model, cloud=True)

    def test_a_lock_offers_only_its_two_verbs_and_reporting(self):
        """No power, so no "switch everything off" ever sees a door.

        And no named commands, which matters more now than when it was written:
        a command is free text, this hardware's vocabulary includes "unlock",
        and that path would go round the gate rather than through it.
        """
        caps = self.driver().SwitchBotDriver.capabilities(self.a_lock())

        self.assertEqual(caps, set([CAP_LOCK, CAP_UNLOCK, CAP_STATE]))
        self.assertNotIn(CAP_POWER, caps)
        self.assertNotIn(CAP_POSITION, caps)
        self.assertNotIn(CAP_COMMANDS, caps)

    def test_a_lock_offers_no_named_commands(self):
        """The command path would be a way to type "unlock" and send it."""
        self.assertEqual(
            self.driver().SwitchBotDriver.commands(self.a_lock()), [])

    def test_switching_a_lock_is_refused_by_the_driver_itself(self):
        """Hub.turn does not check capabilities; this is the backstop.

        On this hardware "turnOn" at a deadbolt is an open front door, so the
        rule is enforced where it would be broken and not only where it is
        declared.
        """
        sent = []
        driver = self.driver().SwitchBotDriver()
        driver._send = lambda d, c, **kw: sent.append(c)

        self.assertRaises(ControlError, driver.turn, self.a_lock(), True)
        self.assertRaises(ControlError, driver.turn, self.a_lock(), False)
        self.assertEqual(sent, [], 'a command reached a deadbolt')

    def test_driving_a_lock_to_a_position_is_refused(self):
        sent = []
        driver = self.driver().SwitchBotDriver()
        driver._send = lambda d, c, **kw: sent.append(c)

        self.assertRaises(ControlError, driver.set_position, self.a_lock(), 50)
        self.assertEqual(sent, [])

    def test_locking_sends_the_one_command_there_is(self):
        sent = []
        driver = self.driver().SwitchBotDriver()
        driver._send = lambda d, c, **kw: sent.append(c)

        driver.lock(self.a_lock())

        self.assertEqual(sent, ['lock'])

    def test_the_hub_refuses_to_lock_something_that_is_not_a_lock(self):
        """Its own check, not the driver's. Two guards, tested separately.

        A driver that would happily take it is exactly the case the Hub's check
        exists for, so the double here says yes to everything.
        """
        import hub as hub_lib

        class WouldLockAnything(object):
            DRIVER_ID = 'anything'
            DRIVER_LABEL = 'Anything'
            locked = []

            @staticmethod
            def capabilities(device):
                return set([CAP_POWER])

            @staticmethod
            def commands(device):
                return []

            def lock(self, device):
                WouldLockAnything.locked.append(device.device_id)

        hub = hub_lib.Hub([WouldLockAnything()])
        plug = Device('WP1', name='Amp', driver='anything')

        self.assertRaises(ControlError, hub.lock, plug)
        self.assertEqual(WouldLockAnything.locked, [])

    def test_locking_something_that_is_not_a_lock_is_refused(self):
        sent = []
        driver = self.driver().SwitchBotDriver()
        driver._send = lambda d, c, **kw: sent.append(c)
        blind = Device('BT01', name='Blinds', driver='switchbot',
                       model='Blind Tilt')

        self.assertRaises(ControlError, driver.lock, blind)
        self.assertEqual(sent, [])

    # -- nothing in the house sweeps up the door ---------------------------

    def house(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        caps = {'LK1': {CAP_LOCK, CAP_STATE},
                'WP9ABC#1': {CAP_POWER, CAP_STATE}}
        self.recorder.capabilities = lambda d: caps[d.device_id]
        app.controller = self.recorder
        app._devices = [
            Device('LK1', name='Front Door', driver='switchbot',
                   model='Smart Lock Pro', cloud=True),
            Device('WP9ABC#1', name='Amp', driver='tuya', lan=True,
                   native_id='wp9abc'),
        ]
        app._scenes = []
        return app

    def test_switching_everything_off_does_not_reach_the_door(self):
        """The one that would matter most, and the easiest to get wrong."""
        app = self.house()

        app.power_all(False)

        self.assertEqual([c[:2] for c in self.recorder.calls],
                         [('turn', 'WP9ABC#1')])

    def test_a_scene_applied_to_everything_does_not_reach_the_door(self):
        import scenes as scene_lib

        app = self.house()
        app._scenes = [scene_lib.make_scene('All Off',
                                            power=scene_lib.POWER_OFF)]

        app.apply_scene_by_name('All Off', announce=False)

        self.assertEqual(
            [c for c in self.recorder.calls if c[1] == 'LK1'], [],
            'a scene reached the front door')

    def test_a_lock_is_not_offered_as_a_light(self):
        import scenes as scene_lib

        app = self.house()
        lock = app.device_by_id('LK1')

        self.assertFalse(scene_lib.is_a_light(lock, app.controller))

    def test_a_lock_is_not_even_asked_where_it_is(self):
        """Nothing here can act on the answer, so the request is waste.

        Not only waste: on SwitchBot every read is a cloud request against a
        daily allowance, and a bolt that is never skipped has nothing to say
        that would change what happens next.
        """
        import sequences as sequence_lib

        app = self.house()
        sequence = sequence_lib.make_sequence('Lock up', [
            {'kind': 'lock', 'driver': 'switchbot', 'target': 'Front Door'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Amp',
             'action': 'off'},
        ], skip_done=True)

        asked = app.states_for_skipping(sequence)

        self.assertEqual(sorted(asked), ['WP9ABC#1'],
                         'spent a request asking a door what it was doing')

    def test_a_lock_is_thrown_even_when_it_says_it_is_already_locked(self):
        """The skip rule stops at the front door, and this is the proof.

        Asserted through a whole run rather than through checkable(), because
        the predicate answering False is not the same as the bolt being thrown.
        """
        import sequences as sequence_lib

        app = self.house()
        self.recorder.lock = lambda d: self.recorder.calls.append(
            ('lock', d.device_id))
        self.recorder.states = {'LK1': {'lock': 'locked'}}
        app._sequences = [sequence_lib.make_sequence('Lock up', [
            {'kind': 'lock', 'driver': 'switchbot', 'target': 'Front Door'},
        ], skip_done=True)]

        app.run_sequence_by_name('Lock up', announce=False)

        self.assertEqual(self.recorder.calls, [('lock', 'LK1')],
                         'a front door was skipped on a reading')

    def test_a_lock_step_locks_and_sends_nothing_else(self):
        import sequences as sequence_lib

        app = self.house()
        self.recorder.lock = lambda d: self.recorder.calls.append(
            ('lock', d.device_id))
        app._sequences = [sequence_lib.make_sequence('Lock up', [
            {'kind': 'lock', 'driver': 'switchbot', 'target': 'Front Door'},
        ])]

        app.run_sequence_by_name('Lock up', announce=False)

        self.assertEqual(self.recorder.calls, [('lock', 'LK1')])

    # -- every way in arrives at the same gate -----------------------------

    def gated_house(self, allow_unlock):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {CAP_LOCK, CAP_UNLOCK, CAP_STATE}
        self.recorder.allow_unlock = allow_unlock
        self.recorder.lock = lambda d: self.recorder.calls.append(
            ('lock', d.device_id))

        def _unlock(device):
            # Stands in for Hub.unlock, gate and all, because the point of
            # these is that the callers reach a gate -- not which object it
            # happens to live on.
            if not allow_unlock:
                raise ControlError('Unlocking is switched off on this box. '
                                   'Settings -> ...')
            self.recorder.calls.append(('unlock', device.device_id))
        self.recorder.unlock = _unlock

        app.controller = self.recorder
        app._devices = [Device('LK1', name='Front Door', driver='switchbot',
                               model='Lock Vision', cloud=True)]
        app._scenes = []
        return app

    def test_a_sequence_cannot_open_a_door_the_box_may_not_open(self):
        """The path with no PIN and no person: a schedule, at four in the morning."""
        import sequences as sequence_lib

        app = self.gated_house(allow_unlock=False)
        app._sequences = [sequence_lib.make_sequence('Let them in', [
            {'kind': 'unlock', 'driver': 'switchbot', 'target': 'Front Door'},
        ])]

        app.run_sequence_by_name('Let them in', announce=False)

        self.assertEqual(self.recorder.calls, [], 'a schedule opened the door')

    def test_a_sequence_opens_it_where_the_box_is_allowed_to(self):
        import sequences as sequence_lib

        app = self.gated_house(allow_unlock=True)
        app._sequences = [sequence_lib.make_sequence('Let them in', [
            {'kind': 'unlock', 'driver': 'switchbot', 'target': 'Front Door'},
        ])]

        app.run_sequence_by_name('Let them in', announce=False)

        self.assertEqual(self.recorder.calls, [('unlock', 'LK1')])

    def test_an_unlock_step_is_never_skipped_as_already_done(self):
        """Same reason a lock is not, in the direction that matters more."""
        import sequences as sequence_lib

        step = sequence_lib.normalise_step(
            {'kind': 'unlock', 'target': 'Front Door'})

        self.assertFalse(sequence_lib.checkable(step))
        self.assertIsNone(
            sequence_lib.already_there(step, {'lock': 'unlocked'}))

    def test_an_unlock_step_shouts_in_a_sequence_listing(self):
        """A listing is read at a glance; this is the step that opens a door."""
        import sequences as sequence_lib

        step = sequence_lib.normalise_step(
            {'kind': 'unlock', 'target': 'Front Door'})

        self.assertEqual(sequence_lib.describe_step(step),
                         'Front Door: UNLOCK')

    def test_lock_and_unlock_are_two_kinds_rather_than_a_direction(self):
        """So a lock step cannot become an unlock by one word changing."""
        import sequences as sequence_lib

        self.assertNotEqual(sequence_lib.KIND_LOCK, sequence_lib.KIND_UNLOCK)
        locking = sequence_lib.normalise_step(
            {'kind': 'lock', 'target': 'Front Door', 'action': 'unlock'})

        self.assertEqual(locking['kind'], sequence_lib.KIND_LOCK)
        self.assertEqual(sequence_lib.describe_step(locking),
                         'Front Door: Lock')

    # -- what the bolt says ------------------------------------------------

    def test_a_bolt_reports_locked_unlocked_and_jammed(self):
        read = self.driver().SwitchBotDriver._state_from_status
        for raw, expected in (('locked', 'locked'), ('lock', 'locked'),
                              ('unlocked', 'unlocked'), ('unlock', 'unlocked'),
                              ('jammed', 'jammed')):
            state = read({'lockState': raw}, lock=True)
            self.assertEqual(state['lock'], expected, 'read %r wrong' % raw)

    def test_jammed_is_its_own_answer_and_not_a_kind_of_unlocked(self):
        """A bolt that fouled the strike plate has not locked, and has not
        simply been left open either."""
        read = self.driver().SwitchBotDriver._state_from_status
        state = read({'lockState': 'jammed'}, lock=True)

        self.assertEqual(state['lock'], 'jammed')
        self.assertNotEqual(state['lock'], 'unlocked')

    def test_the_door_and_the_battery_come_across_too(self):
        read = self.driver().SwitchBotDriver._state_from_status
        state = read({'lockState': 'locked', 'doorState': 'closed',
                      'battery': 84}, lock=True)

        self.assertEqual(state['door'], 'closed')
        self.assertEqual(state['battery'], 84)

    def test_an_open_door_is_reported_as_open(self):
        """A bolt thrown with the door open is the state worth seeing."""
        read = self.driver().SwitchBotDriver._state_from_status

        for raw in ('open', 'opened'):
            state = read({'lockState': 'locked', 'doorState': raw}, lock=True)
            self.assertEqual(state['door'], 'open', 'read %r wrong' % raw)
        for raw in ('close', 'closed'):
            state = read({'lockState': 'locked', 'doorState': raw}, lock=True)
            self.assertEqual(state['door'], 'closed', 'read %r wrong' % raw)

    def test_a_state_nothing_can_be_made_of_is_nothing(self):
        read = self.driver().SwitchBotDriver._state_from_status
        self.assertIsNone(read({'lockState': 'wibble'}, lock=True))
        self.assertIsNone(read({}, lock=True))

    # -- discovery ---------------------------------------------------------

    def test_every_deadbolt_switchbot_ships_is_recognised(self):
        """Matched on the word, because a list of spellings goes stale silently.

        Lock Vision is the one that made the point: bought, paired, and absent
        from a driver that held six exact names and not that one.
        """
        driver = self.driver()
        for model in ('Smart Lock', 'Smart Lock Pro', 'Smart Lock Ultra',
                      'Lock Pro', 'Lock Ultra', 'Lock Vision', 'Lock',
                      'lock vision'):
            self.assertTrue(driver.looks_like_a_lock(model),
                            '%r was not taken for a lock' % model)

    def test_nothing_else_on_the_account_is_taken_for_a_lock(self):
        """The Keypad is the nearest miss and does not carry the word."""
        driver = self.driver()
        for model in ('Blind Tilt', 'Curtain', 'Curtain3', 'Roller Shade',
                      'Bot', 'Keypad', 'Keypad Touch', 'Motion Sensor',
                      'Contact Sensor', 'Hub 2', 'Plug Mini (US)',
                      'Color Bulb', 'Strip Light', 'Meter', '', None):
            self.assertFalse(driver.looks_like_a_lock(model),
                             '%r was taken for a lock' % model)

    def test_a_lock_vision_is_adopted_and_locks(self):
        """End to end on the model actually on the door."""
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'LV1', 'deviceName': 'Front Door',
             'deviceType': 'Lock Vision'}])
        import switchbot_driver

        driver = switchbot_driver.SwitchBotDriver(transport=api)
        found, warnings = driver.discover()

        self.assertEqual([d.device_id for d in found], ['LV1'])
        self.assertEqual(warnings, [])
        self.assertEqual(driver.capabilities(found[0]),
                         set([CAP_LOCK, CAP_UNLOCK, CAP_STATE]))

        sent = []
        driver._send = lambda d, c, **kw: sent.append(c)
        driver.lock(found[0])
        self.assertEqual(sent, ['lock'])
        # And the rule holds on it like any other lock. This one matters more
        # than it reads: "turnOn" at this hardware is an open front door, and
        # it would not pass the gate on the way there.
        self.assertRaises(ControlError, driver.turn, found[0], True)

    def test_a_lock_on_the_account_is_adopted(self):
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'LK1', 'deviceName': 'Front Door',
             'deviceType': 'Smart Lock Pro'}])
        import switchbot_driver

        driver = switchbot_driver.SwitchBotDriver(transport=api)

        found, warnings = driver.discover()

        self.assertEqual([d.device_id for d in found], ['LK1'])
        self.assertEqual(found[0].model, 'Smart Lock Pro')
        self.assertEqual(warnings, [])

    # -- a lock is never skipped -------------------------------------------

    def test_a_lock_step_is_never_skipped_as_already_done(self):
        """It could be -- a bolt reports itself. The trade is upside down.

        A reading that wrongly says "already locked" leaves a front door open
        all night; throwing a bolt that is already thrown costs nothing.
        """
        import sequences as sequence_lib

        step = sequence_lib.normalise_step(
            {'kind': 'lock', 'target': 'Front Door'})

        self.assertFalse(sequence_lib.checkable(step))
        self.assertIsNone(sequence_lib.already_there(step, {'lock': 'locked'}))

    def test_a_lock_step_reads_as_one(self):
        import sequences as sequence_lib

        step = sequence_lib.normalise_step(
            {'kind': 'lock', 'target': 'Front Door'})

        self.assertEqual(sequence_lib.describe_step(step), 'Front Door: Lock')

    def test_a_lock_step_with_no_target_is_an_empty_slot(self):
        import sequences as sequence_lib

        self.assertEqual(
            sequence_lib.normalise_step({'kind': 'lock', 'target': ' '})['kind'],
            'none')


class TestWhatWeLastTold(unittest.TestCase):
    """The page showed 60% on every bulb and 50% on every blind.

    Not stale data -- invented data. State is only read when somebody pulls to
    refresh, so until then the sliders stood at a number nobody had chosen and
    it read across the room as the brightness.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'hub'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def hub(self):
        import hub as hub_lib

        self.driver = RecordingDriver()
        return hub_lib.Hub([self.driver])

    # -- the Hub remembering -----------------------------------------------

    def test_a_blind_told_to_shut_is_remembered_as_shut(self):
        hub = self.hub()
        blind = Device('BLIND#1', name='Blind One', driver='recorder')

        hub.set_position(blind, 0)

        self.assertEqual(hub.last_told['BLIND#1']['position'], 0)
        self.assertAlmostEqual(hub.last_told['BLIND#1']['at'], time.time(),
                               delta=5)

    def test_a_plug_told_to_switch_is_remembered_either_way(self):
        hub = self.hub()
        plug = Device('PLUG#1', name='Amp', driver='recorder')

        hub.turn(plug, True)
        self.assertEqual(hub.last_told['PLUG#1']['power'], 'on')
        hub.turn(plug, False)
        self.assertEqual(hub.last_told['PLUG#1']['power'], 'off')

    def test_a_brightness_is_remembered(self):
        hub = self.hub()
        bulb = Device('BULB#1', name='Lamp', driver='recorder')

        hub.set_brightness(bulb, 35)

        self.assertEqual(hub.last_told['BULB#1']['brightness'], 35)

    def test_a_write_that_failed_is_not_remembered_as_having_happened(self):
        """Remembering a failure as a success is the one thing it must not do."""
        hub = self.hub()
        blind = Device('BLIND#1', name='Blind One', driver='recorder')
        self.driver.fail = True

        self.assertRaises(ControlError, hub.set_position, blind, 0)
        self.assertNotIn('BLIND#1', hub.last_told)

    def test_the_latest_word_replaces_the_one_before_it(self):
        hub = self.hub()
        blind = Device('BLIND#1', name='Blind One', driver='recorder')

        hub.set_position(blind, 0)
        hub.set_position(blind, 100)

        self.assertEqual(hub.last_told['BLIND#1']['position'], 100)

    def test_one_device_keeps_several_kinds_of_word_at_once(self):
        hub = self.hub()
        bulb = Device('BULB#1', name='Lamp', driver='recorder')

        hub.turn(bulb, True)
        hub.set_brightness(bulb, 20)

        self.assertEqual(hub.last_told['BULB#1']['power'], 'on')
        self.assertEqual(hub.last_told['BULB#1']['brightness'], 20)


class RecordingDriver(object):
    """The smallest driver the Hub will talk to, for the remembering tests."""

    DRIVER_ID = 'recorder'
    DRIVER_LABEL = 'Recorder'

    def __init__(self):
        self.fail = False
        self.calls = []

    @staticmethod
    def capabilities(device):
        return set([CAP_POWER, CAP_BRIGHTNESS, CAP_POSITION, CAP_STATE])

    @staticmethod
    def commands(device):
        return []

    def _do(self, name, device, value):
        if self.fail:
            raise ControlError('%s would not take it' % device.name)
        self.calls.append((name, device.device_id, value))

    def turn(self, device, on):
        self._do('turn', device, on)

    def set_brightness(self, device, percent):
        self._do('brightness', device, percent)

    def set_position(self, device, percent):
        self._do('position', device, percent)

    def set_color(self, device, r, g, b):
        self._do('color', device, (r, g, b))

    def set_color_temp(self, device, kelvin):
        self._do('temp', device, kelvin)

    def get_state(self, device):
        return None

    def get_states(self, devices, timeout=3.0):
        return dict((d.device_id, None) for d in devices)


class TestSkippingWhatIsDone(unittest.TestCase):
    """Closing blinds that are already closed is a motor running for nothing."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.sequences = sequences

    def tearDown(self):
        clean_profile()

    def app(self, skip_done=True):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {'power', 'state', 'position'}
        app.controller = self.recorder
        app._devices = [
            Device('BLIND#1', name='Blind One', driver='switchbot'),
            Device('BLIND#2', name='Blind Two', driver='switchbot'),
            Device('WP9ABC#1', name='Amp', driver='tuya', lan=True,
                   native_id='wp9abc'),
        ]
        app._scenes = []
        app._sequences = [self.closing(skip_done)]
        return app

    def closing(self, skip_done=True):
        return self.sequences.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0'},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ], skip_done=skip_done)

    def shut(self, *device_ids):
        for device_id in device_ids:
            self.recorder.states[device_id] = {'position': 0}

    def open_at(self, device_id, percent):
        self.recorder.states[device_id] = {'position': percent}

    # -- the comparison itself ---------------------------------------------

    def test_a_blind_where_it_was_asked_to_be_is_already_there(self):
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': 'Blind One', 'action': '0'})

        self.assertIs(self.sequences.already_there(step, {'position': 0}), True)
        self.assertIs(self.sequences.already_there(step, {'position': 60}),
                      False)

    def test_a_blind_a_percent_or_two_out_counts_as_there(self):
        """A cover told to shut reports 0 most of the time and 1 sometimes."""
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': 'Blind One', 'action': '0'})
        edge = self.sequences.POSITION_TOLERANCE

        self.assertIs(self.sequences.already_there(step, {'position': edge}),
                      True)
        self.assertIs(self.sequences.already_there(step, {'position': edge + 1}),
                      False)

    def test_a_plug_already_off_is_already_there(self):
        step = self.sequences.normalise_step(
            {'kind': 'power', 'target': 'Amp', 'action': 'off'})

        self.assertIs(self.sequences.already_there(step, {'power': 'off'}), True)
        self.assertIs(self.sequences.already_there(step, {'power': 'on'}), False)

    def test_what_cannot_be_answered_is_never_a_yes(self):
        """A blind left open because a bulb lied is the thing to avoid."""
        cases = [
            # A toggle is asking for the other one, whatever it is now.
            ({'kind': 'power', 'target': 'Amp', 'action': 'toggle'},
             {'power': 'off'}),
            # Infrared is never confirmable.
            ({'kind': 'command', 'target': 'Amp', 'action': 'TV power'},
             {'power': 'off'}),
            # A scene is a judgement, not a comparison.
            ({'kind': 'scene', 'target': 'All Off'}, {'power': 'off'}),
            # Nothing was read.
            ({'kind': 'power', 'target': 'Amp', 'action': 'off'}, None),
            # Read, but says nothing about power.
            ({'kind': 'power', 'target': 'Amp', 'action': 'off'},
             {'battery': 90}),
            # A position step against a device that reports no position.
            ({'kind': 'position', 'target': 'Blind One', 'action': '0'},
             {'power': 'off'}),
        ]
        for raw, state in cases:
            step = self.sequences.normalise_step(raw)
            self.assertIsNone(self.sequences.already_there(step, state),
                              'answered for %r against %r' % (raw, state))

    def test_only_a_step_that_could_be_skipped_is_checkable(self):
        def step(raw):
            return self.sequences.normalise_step(raw)

        self.assertTrue(self.sequences.checkable(
            step({'kind': 'position', 'target': 'B', 'action': '0'})))
        self.assertTrue(self.sequences.checkable(
            step({'kind': 'power', 'target': 'B', 'action': 'off'})))
        self.assertFalse(self.sequences.checkable(
            step({'kind': 'power', 'target': 'B', 'action': 'toggle'})))
        self.assertFalse(self.sequences.checkable(
            step({'kind': 'scene', 'target': 'All Off'})))
        self.assertFalse(self.sequences.checkable(
            step({'kind': 'command', 'target': 'B', 'action': 'TV power'})))

    # -- running with it on ------------------------------------------------

    def test_blinds_already_shut_are_left_alone(self):
        app = self.app()
        self.shut('BLIND#1', 'BLIND#2')

        ran = app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual([c for c in self.recorder.calls
                          if c[0] == 'position'], [],
                         'ran the motors on blinds that were already shut')
        self.assertTrue(ran, 'reported as though it had no steps')

    def test_the_one_still_open_is_the_one_that_moves(self):
        app = self.app()
        self.shut('BLIND#1')
        self.open_at('BLIND#2', 80)

        app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual([c[:3] for c in self.recorder.calls
                          if c[0] == 'position'],
                         [('position', 'BLIND#2', 0)])

    def test_a_blind_that_will_not_say_is_closed_anyway(self):
        """Not knowing is not the same as knowing it is shut."""
        app = self.app()
        self.shut('BLIND#1')
        # BLIND#2 answers nothing at all.

        app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual([c[:3] for c in self.recorder.calls
                          if c[0] == 'position'],
                         [('position', 'BLIND#2', 0)])

    def test_one_step_over_several_devices_narrows_to_what_is_left(self):
        app = self.app()
        app._sequences = [self.sequences.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot',
             'target': self.sequences.TARGET_ALL, 'action': '0'},
        ], skip_done=True)]
        self.shut('BLIND#1')
        self.open_at('BLIND#2', 55)

        app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual([c[:3] for c in self.recorder.calls
                          if c[0] == 'position'],
                         [('position', 'BLIND#2', 0)])

    def test_a_skipped_step_does_not_pause_after_itself(self):
        """The pause is there to let an action land, and none happened."""
        app = self.app()
        app._sequences = [self.sequences.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0', 'pause': 8},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ], skip_done=True)]
        self.shut('BLIND#1')
        self.open_at('BLIND#2', 90)
        slept = []

        app.run_sequence(app.sequence_by_name('Blinds Down'), announce=False,
                         sleep_func=slept.append)

        self.assertEqual(slept, [], 'waited out a step that did not happen')

    def test_a_skipped_step_is_not_counted_as_done(self):
        app = self.app()
        self.shut('BLIND#1')
        self.open_at('BLIND#2', 90)
        flat = app.sequence_by_name('Blinds Down')

        done, errors = self.sequences.run(
            app, flat, states=self.recorder.states)

        self.assertEqual((done, errors), (1, []))

    # -- running with it off -----------------------------------------------

    def test_with_it_off_nothing_is_read_and_everything_runs(self):
        """The reading costs a round trip per device; do not spend it unasked."""
        app = self.app(skip_done=False)
        self.shut('BLIND#1', 'BLIND#2')
        asked = []
        real = self.recorder.get_states
        self.recorder.get_states = lambda devices, timeout=3.0: (
            asked.append(list(devices)) or real(devices, timeout))

        app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual(asked, [], 'read the devices without being asked to')
        self.assertEqual(len([c for c in self.recorder.calls
                              if c[0] == 'position']), 2)

    def test_only_the_devices_of_skippable_steps_are_read(self):
        """A request spent asking about an infrared blaster buys nothing."""
        app = self.app()
        app._devices.append(Device('EE:FF', name='Blaster',
                                   driver='broadlink', lan=True))
        sequence = self.sequences.make_sequence('Mixed', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0'},
            {'kind': 'command', 'driver': 'broadlink', 'target': 'Blaster',
             'action': 'TV power'},
        ], skip_done=True)

        asked = app.states_for_skipping(sequence)

        self.assertEqual(sorted(asked), ['BLIND#1'])

    def test_a_reading_that_fails_leaves_the_sequence_running_in_full(self):
        app = self.app()
        self.shut('BLIND#1', 'BLIND#2')

        def explode(devices, timeout=3.0):
            raise RuntimeError('the cloud is down')
        self.recorder.get_states = explode

        app.run_sequence_by_name('Blinds Down', announce=False)

        self.assertEqual(len([c for c in self.recorder.calls
                              if c[0] == 'position']), 2,
                         'a failed reading stopped the sequence doing its job')

    def test_a_blind_that_will_not_answer_is_named_with_what_we_told_it(self):
        """"It did not answer" alone leaves nothing to go on."""
        app = self.app()
        self.shut('BLIND#1')
        app.controller.last_told = {
            'BLIND#2': {'position': 0, 'at': time.time()}}
        del xbmc.LOG_LINES[:]

        app.run_sequence_by_name('Blinds Down', announce=False)

        logged = '\n'.join(message for _level, message in xbmc.LOG_LINES)
        self.assertIn('Could not read Blind Two', logged)
        self.assertIn('position 0', logged)

    def test_a_blind_with_nothing_told_to_it_says_that_instead(self):
        app = self.app()
        self.shut('BLIND#1')
        app.controller.last_told = {}
        del xbmc.LOG_LINES[:]

        app.run_sequence_by_name('Blinds Down', announce=False)

        logged = '\n'.join(message for _level, message in xbmc.LOG_LINES)
        self.assertIn('nothing has been set on it this session', logged)

    # -- what it says ------------------------------------------------------

    def test_the_flag_survives_being_saved_and_read_back(self):
        app = self.app()
        app.save_sequence(self.closing(skip_done=True))

        from paragon_home import ParagonHome
        after_restart = ParagonHome()

        self.assertTrue(
            after_restart.sequence_by_name('Blinds Down')['skip_done'],
            'the flag was dropped on the way to disk and back')

    def test_a_sequence_with_nothing_to_do_says_so(self):
        app = self.app()
        self.shut('BLIND#1', 'BLIND#2')
        xbmcgui.reset()

        app.run_sequence_by_name('Blinds Down', announce=True)

        said = ' '.join(str(note) for note in xbmcgui.NOTIFICATIONS)
        self.assertIn('nothing to do', said.lower())

    def test_a_partly_skipped_sequence_says_how_much_it_left_alone(self):
        app = self.app()
        self.shut('BLIND#1')
        self.open_at('BLIND#2', 90)
        xbmcgui.reset()

        app.run_sequence_by_name('Blinds Down', announce=True)

        said = ' '.join(str(note) for note in xbmcgui.NOTIFICATIONS)
        self.assertIn('1 already done', said)


class TestABeaconStepSaysHowLoud(unittest.TestCase):
    """Aryez: picking a beacon for a step should let the step set its
    volume. A clip step carries an optional volume, set before the clip so
    it starts at it; no volume leaves the beacon as it is, which is what
    every step written before this means."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'speeddial'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.seq = sequences

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.command_map = {'BE:01': ['Stop', 'goodnight'],
                                     'IR:01': ['TV Power']}
        app.controller = self.recorder
        app._devices = [
            Device('BE:01', name='Kitchen', driver='speaker', lan=True,
                   ip='10.0.0.60'),
            Device('IR:01', name='Hall Blaster', driver='broadlink',
                   lan=True, ip='10.0.0.11'),
        ]
        app._scenes = []
        return app

    def clip(self, **extra):
        step = {'kind': 'command', 'driver': 'speaker', 'target': 'BE:01',
                'action': 'goodnight'}
        step.update(extra)
        return step

    # -- what is written down ----------------------------------------------

    def test_the_volume_is_kept_clamped_and_described(self):
        normal = self.seq.normalise_step
        self.assertEqual(normal(self.clip(volume=40))['volume'], 40)
        self.assertEqual(normal(self.clip(volume='40.4'))['volume'], 40)
        self.assertEqual(normal(self.clip(volume=140))['volume'], 100)
        self.assertEqual(normal(self.clip(volume=-5))['volume'], 0)
        self.assertEqual(normal(self.clip(volume=0))['volume'], 0,
                         'silent is a volume, not no volume')
        self.assertEqual(
            self.seq.describe_step(normal(self.clip(volume=40)), 'Kitchen'),
            'Kitchen: goodnight at 40%')

    def test_no_volume_is_no_key_so_old_steps_are_unchanged(self):
        """A step written before this reads exactly as it did."""
        normal = self.seq.normalise_step
        for blank in ({}, {'volume': None}, {'volume': ''},
                      {'volume': 'loud'}, {'volume': True}):
            step = normal(self.clip(**blank))
            self.assertNotIn('volume', step, blank)
            self.assertEqual(step['action'], 'goodnight',
                             'a bad volume emptied the slot')
        self.assertEqual(
            self.seq.describe_step(normal(self.clip()), 'Kitchen'),
            'Kitchen: goodnight')

    def test_the_volume_survives_a_save_and_a_restart(self):
        from paragon_home import ParagonHome

        app = self.app()
        app.save_sequence(self.seq.make_sequence(
            'Bedtime', [self.clip(volume=30)]))

        after = ParagonHome().sequence_by_name('Bedtime')
        self.assertEqual(after['steps'][0]['volume'], 30)

    # -- what a run does ---------------------------------------------------

    def run_one(self, step):
        app = self.app()
        app._sequences = [self.seq.make_sequence('Bedtime', [step])]
        app.run_sequence_by_name('Bedtime', announce=False)
        return app.last_run('Bedtime')

    def test_the_volume_is_set_before_the_clip_plays(self):
        record = self.run_one(self.clip(volume=30))

        self.assertEqual(self.recorder.calls, [
            ('volume', 'BE:01', 30), ('command', 'BE:01', 'goodnight')])
        self.assertEqual(record['steps'][0]['outcome'], self.seq.DID)

    def test_a_step_with_no_volume_leaves_the_beacon_alone(self):
        self.run_one(self.clip())

        self.assertEqual(self.recorder.calls,
                         [('command', 'BE:01', 'goodnight')])

    def test_a_beacon_that_will_not_take_a_volume_still_plays(self):
        """No mpv on the Pi. The announcement is the point of the step, so
        it goes out; the run says it went out at the wrong volume rather
        than that it went fine."""
        from devices import ControlError

        def refuse(device, volume):
            raise ControlError('this beacon has no volume control')

        app = self.app()
        self.recorder.set_volume = refuse
        app._sequences = [self.seq.make_sequence('Bedtime',
                                                 [self.clip(volume=30)])]
        app.run_sequence_by_name('Bedtime', announce=False)
        record = app.last_run('Bedtime')

        self.assertEqual(self.recorder.calls,
                         [('command', 'BE:01', 'goodnight')],
                         'the clip was not played')
        entry = record['steps'][0]
        self.assertEqual(entry['outcome'], self.seq.FAILED)
        self.assertIn('volume was not set', entry['why'])
        self.assertIn('no volume control', entry['why'])

    # -- the menu ----------------------------------------------------------

    def pick(self, driver_id, *answers, **typed):
        import gui

        panel = gui.ControlPanel(self.app())
        xbmcgui.SELECT_QUEUE.extend(answers)
        xbmcgui.INPUT_QUEUE.extend(typed.get('typed', []))
        step = panel._step_device(driver_id)
        asked = [heading for heading, _o in xbmcgui.SELECT_CALLS]
        return step, asked

    def test_a_clip_asks_how_loud_and_keeps_the_answer(self):
        # Kitchen, goodnight (Stop is first), 50%, straight away.
        step, asked = self.pick('speaker', 1, 1, 2, 0)

        self.assertEqual(asked[-2:], ['How loud', 'When'])
        self.assertNotIn('after', step, 'straight away was stored as queued')
        self.assertEqual(step['action'], 'goodnight')
        self.assertEqual(step['volume'], 50)
        self.assertEqual(self.seq.normalise_step(step)['volume'], 50)

    def test_a_random_song_is_a_step_and_asks_how_loud(self):
        """The setting Aryez asked for: not a song, but a song at random
        each time the sequence runs. It is one of the beacon's commands, so
        it is picked like one, and it is as loud as the step says."""
        import gui

        app = self.app()
        self.recorder.command_map['BE:01'] = ['Stop', 'Random song',
                                              'goodnight']
        panel = gui.ControlPanel(app)
        # Kitchen, Random song, 75%, straight away.
        xbmcgui.SELECT_QUEUE.extend([1, 1, 3, 0])

        step = panel._step_device('speaker')

        self.assertEqual(step['action'], 'Random song')
        self.assertEqual(step['volume'], 75)
        self.assertEqual(
            self.seq.describe_step(self.seq.normalise_step(step), 'Kitchen'),
            'Kitchen: Random song at 75%')

    def test_in_turn_is_kept_and_described(self):
        normal = self.seq.normalise_step
        step = normal(self.clip(volume=25, after=True))
        self.assertTrue(step['after'])
        self.assertEqual(self.seq.describe_step(step, 'Kitchen'),
                         'Kitchen: goodnight at 25%, in turn')
        for other in ({}, {'after': False}, {'after': 'yes'}, {'after': 1}):
            self.assertNotIn('after', normal(self.clip(**other)), other)

    def test_a_step_in_turn_is_handed_to_the_beacon_with_its_volume(self):
        """Not set now and played now: queued, volume and all, so the clip
        still playing is neither cut off nor turned up."""
        record = self.run_one(self.clip(volume=25, after=True))

        self.assertEqual(self.recorder.calls,
                         [('queue', 'BE:01', 'goodnight', 25)])
        self.assertEqual(record['steps'][0]['outcome'], self.seq.DID)

    def test_three_steps_in_a_row_all_reach_the_beacon_in_order(self):
        app = self.app()
        app._sequences = [self.seq.make_sequence('Bedtime', [
            self.clip(action='goodnight', volume=25, after=True),
            self.clip(action='goodnight', volume=60, after=True),
            self.clip(action='Random song', volume=100, after=True)])]
        self.recorder.command_map['BE:01'] = ['Stop', 'Random song',
                                              'goodnight']

        app.run_sequence_by_name('Bedtime', announce=False)

        self.assertEqual(self.recorder.calls, [
            ('queue', 'BE:01', 'goodnight', 25),
            ('queue', 'BE:01', 'goodnight', 60),
            ('queue', 'BE:01', 'Random song', 100)])

    def test_after_what_is_playing_is_a_choice_in_the_menu(self):
        # Kitchen, goodnight, 25%, after what is playing.
        step, asked = self.pick('speaker', 1, 1, 1, 1)

        self.assertEqual(asked[-1], 'When')
        self.assertTrue(step['after'])
        self.assertEqual(step['volume'], 25)

    def test_backing_out_of_when_gives_up_on_the_step(self):
        step, _asked = self.pick('speaker', 1, 1, 1)
        self.assertIsNone(step)

    def test_leave_it_as_it_is_is_no_volume(self):
        step, _asked = self.pick('speaker', 1, 1, 0, 0)

        self.assertEqual(step['action'], 'goodnight')
        self.assertNotIn('volume', step)

    def test_a_volume_can_be_typed(self):
        step, _asked = self.pick('speaker', 1, 1, 5, 0, typed=['130'])

        self.assertEqual(step['volume'], 100)

    def test_backing_out_of_how_loud_gives_up_on_the_step(self):
        """Not a clip at whatever volume the beacon happens to be at: the
        question was asked, and not answered."""
        step, _asked = self.pick('speaker', 1, 1)
        self.assertIsNone(step)

        xbmcgui.reset()
        step, _asked = self.pick('speaker', 1, 1, 5, typed=[''])
        self.assertIsNone(step)

    def test_stop_and_a_blaster_are_not_asked(self):
        step, asked = self.pick('speaker', 1, 0)
        self.assertEqual(step['action'], 'Stop')
        self.assertNotIn('How loud', asked)
        self.assertNotIn('volume', step)

        xbmcgui.reset()
        step, asked = self.pick('broadlink', 1, 0)
        self.assertEqual(step['action'], 'TV Power')
        self.assertNotIn('How loud', asked)


class TestAStepForCertainDates(unittest.TestCase):
    """Aryez: "your rent is due today" in the bedtime sequence, heard only on
    the 1st. Any step can be for certain dates of the month; on other dates
    it is passed over -- pause and all -- and the run says "not today"
    rather than "already done", which is a different answer."""

    def setUp(self):
        import datetime

        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'speeddial'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.seq = sequences
        self.when = datetime.datetime(2026, 10, 1, 21, 30)
        self.seq.now = lambda: self.when
        self.slept = []

    def tearDown(self):
        clean_profile()

    def on(self, year, month, day):
        import datetime
        self.when = datetime.datetime(year, month, day, 21, 30)

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.command_map = {'BE:01': ['Stop', 'rent is due',
                                               'bedtime']}
        app.controller = self.recorder
        app._devices = [Device('BE:01', name='Beacon1', driver='speaker',
                               lan=True, ip='10.0.0.60')]
        app._scenes = []
        return app

    def clip(self, action, **extra):
        step = {'kind': 'command', 'driver': 'speaker', 'target': 'BE:01',
                'action': action}
        step.update(extra)
        return step

    def bedtime(self, app):
        app._sequences = [self.seq.make_sequence('Bedtime', [
            self.clip('rent is due', dates=[1], pause=5),
            self.clip('bedtime')])]
        app.run_sequence(app.sequence_by_name('Bedtime'), announce=True,
                         sleep_func=self.slept.append)
        return app.last_run('Bedtime')

    # -- what is written down ----------------------------------------------

    def test_dates_are_read_from_what_is_typed(self):
        clean = self.seq.clean_dates
        self.assertEqual(clean('1, 15, last'), [1, 15, 'last'])
        self.assertEqual(clean('15 1 1'), [1, 15])
        # 17 and 1 share a slot in a small set, and come out of one in the
        # order they went in: sorted, not left to the set.
        self.assertEqual(clean('17 1'), [1, 17])
        self.assertEqual(clean('31 32 0 -1 x'), [31])
        self.assertEqual(clean([1, 'last', True, None]), [1, 'last'])
        self.assertEqual(clean(''), [])
        self.assertEqual(clean(None), [])

    def test_dates_are_said_the_way_a_person_says_them(self):
        said = self.seq.describe_dates
        self.assertEqual(said([1]), 'the 1st')
        self.assertEqual(said([2, 3, 4]), 'the 2nd, 3rd and 4th')
        self.assertEqual(said([11, 12, 13]), 'the 11th, 12th and 13th')
        self.assertEqual(said([21, 22, 23, 31]),
                         'the 21st, 22nd, 23rd and 31st')
        self.assertEqual(said([1, 'last']), 'the 1st and last day')
        self.assertEqual(said([]), '')

    def test_the_last_day_is_whatever_this_month_has(self):
        import datetime

        due = lambda y, m, d: self.seq.due_on(
            {'dates': ['last']}, datetime.datetime(y, m, d))
        self.assertTrue(due(2026, 4, 30))
        self.assertFalse(due(2026, 4, 29))
        self.assertTrue(due(2026, 12, 31))
        self.assertTrue(due(2027, 2, 28))
        self.assertFalse(due(2028, 2, 28), '2028 is a leap year')
        self.assertTrue(due(2028, 2, 29))

    def test_a_step_for_a_date_and_one_for_every_day(self):
        import datetime

        first = datetime.datetime(2026, 10, 1)
        second = datetime.datetime(2026, 10, 2)
        self.assertTrue(self.seq.due_on({'dates': [1]}, first))
        self.assertFalse(self.seq.due_on({'dates': [1]}, second))
        self.assertTrue(self.seq.due_on({}, second))
        self.assertFalse(self.seq.due_on({'dates': [31]},
                                         datetime.datetime(2026, 4, 30)))

    def test_any_kind_of_step_keeps_its_dates_and_says_them(self):
        normal = self.seq.normalise_step
        clip = normal(self.clip('rent is due', dates='1'))
        self.assertEqual(clip['dates'], [1])
        self.assertEqual(self.seq.describe_step(clip, 'Beacon1'),
                         'Beacon1: rent is due (on the 1st)')
        power = normal({'kind': 'power', 'target': 'AA', 'action': 'on',
                        'dates': [1, 15]})
        self.assertEqual(power['dates'], [1, 15])
        self.assertNotIn('dates', normal({'kind': 'none', 'dates': [1]}))
        self.assertNotIn('dates', normal(self.clip('bedtime')),
                         'a step without dates grew some')
        self.assertNotIn('dates', normal(self.clip('bedtime', dates='x')))

    def test_the_dates_survive_a_save_and_a_restart(self):
        from paragon_home import ParagonHome

        app = self.app()
        app.save_sequence(self.seq.make_sequence(
            'Bedtime', [self.clip('rent is due', dates=[1, 'last'])]))

        after = ParagonHome().sequence_by_name('Bedtime')
        self.assertEqual(after['steps'][0]['dates'], [1, 'last'])

    # -- what a run does ---------------------------------------------------

    def test_on_the_1st_it_plays(self):
        self.on(2026, 10, 1)
        record = self.bedtime(self.app())

        self.assertEqual(self.recorder.calls, [
            ('command', 'BE:01', 'rent is due'),
            ('command', 'BE:01', 'bedtime')])
        self.assertEqual(self.slept, [5])
        self.assertEqual([e['outcome'] for e in record['steps']],
                         [self.seq.DID, self.seq.DID])

    def test_on_any_other_day_it_is_passed_over_pause_and_all(self):
        self.on(2026, 10, 2)
        record = self.bedtime(self.app())

        self.assertEqual(self.recorder.calls,
                         [('command', 'BE:01', 'bedtime')])
        self.assertEqual(self.slept, [], 'the pause after it still ran')
        rent = record['steps'][0]
        self.assertEqual(rent['outcome'], self.seq.NOT_TODAY)
        self.assertEqual(rent['why'], 'Only on the 1st')
        self.assertEqual(record[self.seq.NOT_TODAY], 1)
        self.assertEqual(record[self.seq.SKIPPED], 0,
                         'not today was counted as already done')
        self.assertIn('1 not today', self.seq.describe_run(record))
        self.assertNotIn('already done', self.seq.describe_run(record))

    def test_a_sequence_with_nothing_for_today_says_so(self):
        self.on(2026, 10, 2)
        app = self.app()
        app._sequences = [self.seq.make_sequence('Rent', [
            self.clip('rent is due', dates=[1])])]
        xbmcgui.reset()

        ran = app.run_sequence(app.sequence_by_name('Rent'), announce=True)

        self.assertTrue(ran, 'a sequence that did as asked reads as not run')
        said = ' '.join(str(note) for note in xbmcgui.NOTIFICATIONS)
        self.assertIn('nothing for today', said)
        self.assertNotIn('no steps yet', said)

    # -- the menu ----------------------------------------------------------

    def saved_bedtime(self, app):
        sequence = self.seq.make_sequence('Bedtime', [
            self.clip('rent is due'), self.clip('bedtime')])
        app.save_sequence(sequence)
        return app.sequence_by_name('Bedtime')

    def test_dates_are_typed_in_and_can_be_cleared(self):
        import gui

        app = self.app()
        sequence = self.saved_bedtime(app)
        panel = gui.ControlPanel(app)

        xbmcgui.INPUT_QUEUE.append('1, last')
        panel._ask_dates(sequence, 0)
        self.assertEqual(app.sequence_by_name('Bedtime')['steps'][0]['dates'],
                         [1, 'last'])

        xbmcgui.INPUT_QUEUE.append('nonsense')
        panel._ask_dates(app.sequence_by_name('Bedtime'), 0)
        self.assertEqual(app.sequence_by_name('Bedtime')['steps'][0]['dates'],
                         [1, 'last'], 'nonsense replaced the dates')

        xbmcgui.INPUT_QUEUE.append('')
        panel._ask_dates(app.sequence_by_name('Bedtime'), 0)
        self.assertNotIn('dates',
                         app.sequence_by_name('Bedtime')['steps'][0])

    def test_the_editor_offers_it_and_a_new_clip_keeps_the_dates(self):
        import gui

        app = self.app()
        sequence = self.saved_bedtime(app)
        sequence['steps'][0]['dates'] = [1]
        app.save_sequence(sequence)
        sequence = app.sequence_by_name('Bedtime')
        panel = gui.ControlPanel(app)

        panel.edit_step(sequence, 0)  # nothing queued: backs out
        rows = xbmcgui.SELECT_CALLS[-1][1]
        self.assertIn('Only on certain dates: the 1st', rows)
        beacon = rows.index('Beacon')

        # Beacon, Beacon1, "bedtime" (Stop, rent is due, bedtime), leave the
        # volume, straight away.
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([beacon, 1, 2, 0, 0])
        panel.edit_step(app.sequence_by_name('Bedtime'), 0)

        step = app.sequence_by_name('Bedtime')['steps'][0]
        self.assertEqual(step['action'], 'bedtime')
        self.assertEqual(step['dates'], [1], 'a new clip lost its dates')


class TestTonightsVersionOfASequence(unittest.TestCase):
    """Aryez: Bedtime Alpha, Bedtime Omega and Bedtime Delta, and one Bedtime
    to press -- the one for the day's rerack. The name is the link; the day
    is Paragon Home's weekly table. Bedtime looks ahead: from 8 pm it is
    tomorrow's, before 8 pm today's. Every other family keeps the evening
    rule -- until the day's Initial Shutdown it is still the evening before."""

    # Monday 28 September 2026 onwards.
    WEEK = ['Alpha', 'Delta', 'Omega', '', 'Gamma', '', '']

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'reracks',
                     'gui', 'speeddial'):
            if name in sys.modules:
                del sys.modules[name]
        import reracks
        import sequences

        self.seq = sequences
        self.reracks = reracks
        self.at(2026, 9, 28, 21, 30)  # Monday evening: Bedtime is Tuesday's
        self.seq.now = lambda: self.when

    def tearDown(self):
        clean_profile()

    def at(self, *when):
        import datetime
        self.when = datetime.datetime(*when)

    def app(self, names=('Bedtime Alpha', 'Bedtime Omega', 'Bedtime Delta',
                         'Wind Down Alpha', 'Wind Down Delta')):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        app.controller = self.recorder
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app._scenes = []
        # Each version switches the lamp its own way, so a run says which.
        app._sequences = [self.seq.make_sequence(name, [
            {'kind': 'power', 'target': 'AA:BB',
             'action': ('off' if name.endswith('Delta') else 'on')
             if name != 'Bedtime' else 'toggle'}]) for name in names]
        app._week = list(self.WEEK)
        app._week_follows_tv = False
        return app

    # -- the rules ---------------------------------------------------------

    def test_a_version_is_a_name_ending_in_a_preset(self):
        split = self.reracks.split_variant
        self.assertEqual(split('Bedtime Alpha'), ('Bedtime', 'Alpha'))
        self.assertEqual(split('wind down delta'), ('wind down', 'Delta'))
        self.assertEqual(split('Alpha'), ('Alpha', ''))
        self.assertEqual(split('Bedtime Alphas'), ('Bedtime Alphas', ''))

    def test_a_family_needs_two_versions_or_a_plain_one(self):
        groups = self.reracks.variant_groups
        named = lambda *names: [{'name': n} for n in names]
        self.assertEqual(
            groups(named('Bedtime Alpha', 'Bedtime Delta'))['bedtime']
            ['variants'], {'Alpha': 'Bedtime Alpha', 'Delta': 'Bedtime Delta'})
        self.assertEqual(groups(named('Bedtime', 'Bedtime Omega'))
                         ['bedtime']['plain'], 'Bedtime')
        self.assertEqual(groups(named('Project Delta')), {},
                         'a lone name with a Greek letter became a family')

    def test_the_evening_runs_until_the_days_initial_shutdown(self):
        import paragon_tv

        starts = paragon_tv.SHUTDOWN_TIMES
        evening = lambda: self.reracks.evening_rerack(self.WEEK, self.when,
                                                      starts)
        self.at(2026, 9, 28, 21, 30)   # Monday, Alpha
        self.assertEqual(evening(), 'Alpha')
        self.at(2026, 9, 29, 0, 15)    # Tuesday is Delta, from 03:30
        self.assertEqual(evening(), 'Alpha', 'midnight ended the evening')
        self.at(2026, 9, 29, 3, 45)
        self.assertEqual(evening(), 'Delta')
        self.at(2026, 9, 28, 0, 20)    # Monday is Alpha, from 00:30
        self.assertEqual(evening(), '', "Sunday's evening has no rerack")
        self.at(2026, 9, 28, 0, 40)
        self.assertEqual(evening(), 'Alpha')
        self.at(2026, 10, 1, 3, 59)    # Thursday has none: 04:00
        self.assertEqual(evening(), 'Omega')
        self.at(2026, 10, 1, 4, 1)
        self.assertEqual(evening(), '')

    def test_bedtime_looks_ahead_from_eight(self):
        """Aryez's table: Monday 7:30 pm is Monday's; Monday 9:30 pm, Tuesday
        12:15 am and Tuesday 3 pm are all Tuesday's; Tuesday 8 pm is
        Wednesday's."""
        bedtime = lambda: self.reracks.bedtime_rerack(self.WEEK, self.when)
        self.at(2026, 9, 28, 19, 59)
        self.assertEqual(bedtime(), 'Alpha')
        self.at(2026, 9, 28, 20, 0)
        self.assertEqual(bedtime(), 'Delta', '8:00 pm was not look-ahead')
        self.at(2026, 9, 28, 23, 59)
        self.assertEqual(bedtime(), 'Delta')
        self.at(2026, 9, 29, 0, 15)
        self.assertEqual(bedtime(), 'Delta', 'after midnight looked back')
        self.at(2026, 9, 29, 15, 0)
        self.assertEqual(bedtime(), 'Delta')
        self.at(2026, 9, 29, 20, 0)
        self.assertEqual(bedtime(), 'Omega')
        self.at(2026, 10, 4, 21, 0)    # Sunday night is Monday's
        self.assertEqual(bedtime(), 'Alpha', 'the week did not wrap')

    def test_only_bedtime_looks_ahead(self):
        import paragon_tv

        family = lambda base: self.reracks.family_rerack(
            base, self.WEEK, self.when, paragon_tv.SHUTDOWN_TIMES)
        self.assertEqual(family('Bedtime'), 'Delta')
        self.assertEqual(family(' BEDTIME '), 'Delta')
        self.assertEqual(family('Wind Down'), 'Alpha',
                         'another family took the 8 pm rule')
        self.at(2026, 9, 29, 0, 15)    # before Tuesday's 03:30 shutdown
        self.assertEqual(family('Wind Down'), 'Alpha')
        self.assertEqual(family('Bedtime'), 'Delta')

    # -- picking and running -----------------------------------------------

    def test_bedtime_is_the_version_for_the_day_it_leads_into(self):
        app = self.app()
        self.assertEqual(app.sequence_for_today('Bedtime')['name'],
                         'Bedtime Delta')
        self.assertEqual(app.sequence_for_today('Wind Down')['name'],
                         'Wind Down Alpha')
        self.at(2026, 9, 28, 19, 0)
        self.assertEqual(app.sequence_for_today('bedtime')['name'],
                         'Bedtime Alpha')
        self.at(2026, 9, 29, 21, 0)
        self.assertEqual(app.sequence_for_today('Bedtime')['name'],
                         'Bedtime Omega')
        self.at(2026, 9, 30, 0, 45)    # Wednesday's, after midnight too
        self.assertEqual(app.sequence_for_today('Bedtime')['name'],
                         'Bedtime Omega')
        self.assertEqual(app.sequence_for_today('Bedtime Omega')['name'],
                         'Bedtime Omega', 'a named version stopped being '
                                          'runnable by name')

    def test_a_day_with_no_version_runs_the_plain_one_or_says_so(self):
        self.at(2026, 10, 1, 21, 0)    # Thursday night: Friday's Gamma
        app = self.app()
        self.assertIsNone(app.sequence_for_today('Bedtime'))
        xbmcgui.reset()
        self.assertFalse(app.run_sequence_by_name('Bedtime'))
        said = ' '.join(str(note) for note in xbmcgui.NOTIFICATIONS)
        self.assertIn('No Bedtime for Gamma', said)

        app = self.app(names=('Bedtime', 'Bedtime Alpha'))
        self.assertEqual(app.sequence_for_today('Bedtime')['name'], 'Bedtime')

    def test_running_it_by_name_runs_tonights(self):
        app = self.app()
        self.assertTrue(app.run_sequence_by_name('Bedtime', announce=False))
        self.assertEqual(self.recorder.calls, [('turn', 'AA:BB', False)])
        self.assertIsNotNone(app.last_run('Bedtime Delta'))
        self.assertIsNone(app.last_run('Bedtime'))

        self.at(2026, 9, 28, 19, 0)
        del self.recorder.calls[:]
        app.run_sequence_by_name('Bedtime', announce=False)
        self.assertEqual(self.recorder.calls, [('turn', 'AA:BB', True)])

    def test_a_dial_slot_or_phrase_for_bedtime_looks_ahead_too(self):
        app = self.app()
        found = app.sequence_for_step({'kind': 'sequence',
                                       'target': 'Bedtime'}, 'Dial 3')
        self.assertEqual(found['name'], 'Bedtime Delta')



class TestSkippingOneRun(unittest.TestCase):
    """Aryez: Rising is due at seven as part of the Delta rerack, I wake up on
    my own at a quarter to, and I want to skip that one run and keep the rest
    of the day. One run: the same sequence later in the day, and everything
    else, still happen."""

    MONDAY = (2026, 10, 5)      # Delta; Tuesday is Alpha

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'paragon_tv', 'reracks',
                     'sequences', 'remote', 'gui', 'speeddial'):
            if name in sys.modules:
                del sys.modules[name]
        import reracks
        import remote
        import sequences

        self.reracks = reracks
        self.remote = remote
        self.seq = sequences
        self.at(6, 45)
        self.seq.now = lambda: self.when

    def tearDown(self):
        clean_profile()

    def at(self, hour, minute, day=0):
        self.when = datetime.datetime(*self.MONDAY) + datetime.timedelta(
            days=day, hours=hour, minutes=minute)

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        app.controller = self.recorder
        app._devices = [Device('LAMP', name='Lamp', lan=True),
                        Device('FAN', name='Fan', lan=True),
                        Device('POT', name='Pot', lan=True)]
        app._scenes = []
        switch = lambda device: [{'kind': 'power', 'target': device,
                                  'action': 'on'}]
        app._sequences = [
            self.seq.make_sequence('Rising', switch('LAMP')),
            self.seq.make_sequence('Lunch', switch('FAN')),
            self.seq.make_sequence('Coffee', switch('POT'), time='06:50',
                                   days=list(range(7))),
            self.seq.make_sequence('Movie', switch('FAN')),
        ]
        app._reracks = self.reracks.normalise_all([
            self.reracks.make_rerack('Delta', [
                {}, {'sequence': 'Rising', 'time': '07:00'}, {}, {},
                {'sequence': 'Lunch', 'time': '12:00'}, {},
                {'sequence': 'Rising', 'time': '18:00'}]),
            self.reracks.make_rerack('Alpha', [
                {}, {'sequence': 'Rising', 'time': '06:30'}]),
        ])
        app._week = ['Delta', 'Alpha', '', '', '', '', '']
        app._week_follows_tv = False
        return app

    def upcoming(self, app):
        return [(run['sequence'], run['at'], run['rerack'],
                 run['when'].weekday()) for run in app.upcoming_runs()]

    def key(self, app, sequence, at_time):
        for run in app.upcoming_runs():
            if (run['sequence'], run['at']) == (sequence, at_time):
                return run['key']
        self.fail('%s at %s is not upcoming' % (sequence, at_time))

    def switched(self):
        return [call[1] for call in self.recorder.calls]

    def run_phases(self, app, hour, minute, day=0):
        self.at(hour, minute, day)
        return app.run_due_phases(now=self.when)

    # -- what is coming ------------------------------------------------------

    def test_the_upcoming_runs_are_the_ones_the_schedule_would_make(self):
        """Today's rerack and tomorrow's, which differ, and own times, in the
        order they will happen."""
        app = self.app()
        self.assertEqual(self.upcoming(app), [
            ('Coffee', '06:50', '', 0), ('Rising', '07:00', 'Delta', 0),
            ('Lunch', '12:00', 'Delta', 0), ('Rising', '18:00', 'Delta', 0),
            ('Rising', '06:30', 'Alpha', 1), ('Coffee', '06:50', '', 1)])

        self.run_phases(app, 7, 0)
        self.at(7, 0)
        self.assertNotIn(('Rising', '07:00', 'Delta', 0), self.upcoming(app),
                         'a run that has happened was still offered')
        self.at(12, 30)
        self.assertEqual(self.upcoming(app)[0], ('Rising', '18:00', 'Delta', 0))

    def test_a_sequence_with_days_of_its_own_runs_on_those_days_only(self):
        app = self.app()
        app._sequences.append(self.seq.make_sequence(
            'Bins', [{'kind': 'power', 'target': 'POT', 'action': 'on'}],
            time='07:30', days=[1]))
        self.assertEqual([(sequence, day) for sequence, at, _r, day
                          in self.upcoming(app) if sequence == 'Bins'],
                         [('Bins', 1)])

    def test_a_satellite_has_nothing_to_skip(self):
        """It runs no schedule; the master does."""
        app = self.app()
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        self.assertEqual(app.upcoming_runs(), [])

    # -- skipping ------------------------------------------------------------

    def test_a_skipped_phase_is_passed_over_and_the_rest_of_the_day_runs(self):
        app = self.app()
        self.assertEqual(app.skip_run(self.key(app, 'Rising', '07:00'))
                         ['sequence'], 'Rising')

        self.assertEqual(self.run_phases(app, 7, 0), [])
        self.assertEqual(self.switched(), [])
        self.assertEqual(self.run_phases(app, 7, 1), [],
                         'the skipped run came due again a minute later')
        self.assertEqual(app.run_skips, {}, 'the skip was not used up')

        self.run_phases(app, 12, 0)
        self.assertEqual(self.switched(), ['FAN'])
        self.run_phases(app, 18, 0)
        self.assertEqual(self.switched(), ['FAN', 'LAMP'],
                         "Rising's evening run was skipped with the morning's")

    def test_a_sequences_own_time_can_be_skipped_too(self):
        app = self.app()
        app.skip_run(self.key(app, 'Coffee', '06:50'))

        self.at(6, 50)
        self.assertEqual(app.run_due_sequences(now=self.when), [])
        self.at(6, 51)
        self.assertEqual(app.run_due_sequences(now=self.when), [])
        self.assertEqual(self.switched(), [])

        self.at(6, 50, day=1)
        self.assertEqual(app.run_due_sequences(now=self.when), ['Coffee'])
        self.assertEqual(self.switched(), ['POT'])

    def test_only_a_run_still_to_come_can_be_skipped(self):
        """The key is the run the phone was shown. One that has happened, or
        that the schedule has since moved, is not quietly applied elsewhere."""
        app = self.app()
        key = self.key(app, 'Rising', '07:00')
        self.at(7, 5)
        self.assertIsNone(app.skip_run(key))
        self.assertIsNone(app.skip_run('phase|Delta#2 2026-10-05 07:30'))
        self.assertEqual(app.run_skips, {})

    def test_a_skip_can_be_taken_back(self):
        app = self.app()
        key = self.key(app, 'Rising', '07:00')
        app.skip_run(key)
        self.assertEqual(app.unskip_run(key)['sequence'], 'Rising')
        self.assertIsNone(app.unskip_run(key))

        self.run_phases(app, 7, 0)
        self.assertEqual(self.switched(), ['LAMP'])

    def test_a_skip_outlives_a_restart(self):
        app = self.app()
        app.skip_run(self.key(app, 'Rising', '07:00'))

        app = self.app()
        self.assertTrue([run for run in app.upcoming_runs()
                         if run['at'] == '07:00'][0]['skipped'])
        self.run_phases(app, 7, 0)
        self.assertEqual(self.switched(), [])

    def test_a_skip_for_a_day_gone_is_cleared(self):
        app = self.app()
        app.run_skips['phase|Delta#2 2026-10-04 07:00'] = {
            'sequence': 'Rising', 'date': '2026-10-04', 'at': '07:00'}
        app.skip_run(self.key(app, 'Rising', '07:00'))
        self.assertEqual(sorted(entry['date']
                                for entry in app.run_skips.values()),
                         ['2026-10-05'])

    # -- the phone ------------------------------------------------------------

    def tiles(self, app):
        return dict((tile['name'], tile)
                    for tile in self.remote._sequence_tiles(app, time.time()))

    def test_a_tile_says_when_it_next_runs_by_itself(self):
        app = self.app()
        tiles = self.tiles(app)
        self.assertEqual(tiles['Rising']['next']['text'],
                         'Runs 7:00 am today (Delta)')
        self.assertEqual(tiles['Rising']['next']['offer'],
                         'Skip next run - 7:00 am today')
        self.assertEqual(tiles['Coffee']['next']['text'], 'Runs 6:50 am today')
        self.assertEqual(tiles['Lunch']['next']['text'],
                         'Runs 12:00 pm today (Delta)')
        self.assertIsNone(tiles['Movie']['next'], 'an unscheduled sequence '
                                                  'claimed a next run')
        # Run by a rerack, not by a clock of its own -- so not "only when you
        # run it", which is still true of Movie.
        self.assertEqual(tiles['Rising']['schedule'], 'in the Delta rerack')
        self.assertEqual(tiles['Coffee']['schedule'], 'every day at 06:50')
        self.assertEqual(tiles['Movie']['schedule'], 'only when you run it')

        # One with a clock of its own keeps saying so, rerack or not.
        app._reracks[[r['name'] for r in app._reracks].index('Delta')][
            'phases'][3] = {'sequence': 'Coffee', 'time': '09:00'}
        self.assertEqual(self.tiles(app)['Coffee']['schedule'],
                         'every day at 06:50')

        self.at(19, 0)
        self.assertEqual(self.tiles(app)['Rising']['next']['text'],
                         'Runs 6:30 am tomorrow (Alpha)')

    def test_a_skipped_run_says_so_and_offers_it_back(self):
        app = self.app()
        app.skip_run(self.key(app, 'Rising', '07:00'))
        rising = self.tiles(app)['Rising']['next']
        self.assertTrue(rising['skipped'])
        self.assertEqual(rising['text'], 'Skipping 7:00 am today (Delta)')
        self.assertEqual(rising['offer'], "Don't skip - run at 7:00 am today")
        self.assertEqual(rising['ask'], 'Run Rising at 7:00 am today after all?')

    def test_the_phone_skips_the_run_it_was_shown(self):
        app = self.app()
        shown = self.tiles(app)['Rising']['next']
        self.assertEqual(shown['ask'], 'Skip Rising at 7:00 am today? The '
                                       'rest of the Delta rerack still runs.')

        said = self.remote.perform(app, 'skip_run', {'name': 'Rising',
                                                     'key': shown['key']})
        self.assertEqual(said, {'ok': True, 'message':
                                'Rising will not run at 7:00 am today'})
        self.assertTrue(self.tiles(app)['Rising']['next']['skipped'])

        said = self.remote.perform(app, 'unskip_run', {'name': 'Rising',
                                                       'key': shown['key']})
        self.assertEqual(said, {'ok': True, 'message':
                                'Rising will run at 7:00 am after all'})
        self.assertFalse(self.tiles(app)['Rising']['next']['skipped'])
        said = self.remote.perform(app, 'unskip_run', {'name': 'Rising',
                                                       'key': shown['key']})
        self.assertEqual(said, {'ok': False,
                                'message': 'That run was not being skipped'})

        self.at(7, 5)
        said = self.remote.perform(app, 'skip_run', {'name': 'Rising',
                                                     'key': shown['key']})
        self.assertFalse(said['ok'])
        self.assertIn('already happened or moved', said['message'])

    def test_a_satellite_phone_is_sent_to_the_master(self):
        app = self.app()
        key = self.key(app, 'Rising', '07:00')
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        said = self.remote.perform(app, 'skip_run', {'key': key})
        self.assertFalse(said['ok'])
        self.assertIn('master box', said['message'])
        self.assertEqual(app.run_skips, {})

    def test_a_family_tile_offers_whichever_version_runs_next(self):
        """A phase names "Rising Delta" itself; the tile is "Rising"."""
        app = self.app()
        app._sequences[0] = self.seq.make_sequence('Rising Delta')
        app._sequences.append(self.seq.make_sequence('Rising Alpha'))
        app._reracks[[r['name'] for r in app._reracks].index('Delta')][
            'phases'][1]['sequence'] = 'Rising Delta'
        app._reracks[[r['name'] for r in app._reracks].index('Alpha')][
            'phases'][1]['sequence'] = 'Rising Alpha'
        rising = self.tiles(app)['Rising']['next']
        self.assertEqual(rising['sequence'], 'Rising Delta')
        self.assertEqual(rising['text'], 'Runs 7:00 am today (Delta)')
        # Monday evening: a press is still Delta's, but what runs next is
        # Tuesday's Alpha phase, which names the other version.
        self.at(19, 0)
        rising = self.tiles(app)['Rising']['next']
        self.assertEqual(rising['sequence'], 'Rising Alpha')
        self.assertEqual(rising['text'], 'Runs 6:30 am tomorrow (Alpha)')

    def test_a_schedule_that_cannot_be_read_leaves_the_tiles_standing(self):
        """Without their next run, but there to be pressed."""
        app = self.app()

        def broken(now=None):
            raise ValueError('no')
        app.upcoming_runs = broken
        tiles = self.tiles(app)
        self.assertEqual(sorted(tiles), ['Coffee', 'Lunch', 'Movie', 'Rising'])
        self.assertIsNone(tiles['Rising']['next'])

    def test_times_are_said_the_way_a_clock_says_them(self):
        clock = self.remote._clock
        self.assertEqual([clock(t) for t in ('00:30', '07:00', '12:00',
                                             '13:05', '23:59')],
                         ['12:30 am', '7:00 am', '12:00 pm', '1:05 pm',
                          '11:59 pm'])


class TestTheBeaconWatch(unittest.TestCase):
    """Aryez: Paragon Home says when a beacon goes offline, as Transit does
    for a box -- once, again every few minutes while it stays gone, and when
    it is back with how long it was away. Only on the master."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'beaconwatch', 'service'):
            if name in sys.modules:
                del sys.modules[name]
        import beaconwatch

        self.beaconwatch = beaconwatch
        self.now = [1000.0]

    def tearDown(self):
        clean_profile()

    def watch(self, repeat=5):
        return self.beaconwatch.BeaconWatch(repeat, clock=lambda: self.now[0])

    def round(self, watch, answered, minutes=1):
        self.now[0] += minutes * 60
        return watch.check([('B1', 'Beacon1', answered)])

    def test_two_missed_answers_in_a_row_are_an_alert(self):
        watch = self.watch()
        self.assertEqual(self.round(watch, False), [],
                         'one missed answer was called offline')
        self.assertEqual(self.round(watch, True), [])
        self.assertEqual(self.round(watch, False), [])
        self.assertEqual(self.round(watch, False), ['Beacon1 is offline'])
        self.assertEqual(self.round(watch, False), [], 'said it twice')

    def test_it_is_reminded_while_gone_and_told_when_back(self):
        watch = self.watch(repeat=5)
        self.round(watch, False)
        self.assertEqual(self.round(watch, False), ['Beacon1 is offline'])
        for _ in range(4):
            self.assertEqual(self.round(watch, False), [])
        # five minutes after the alert; gone since the first missed answer
        self.assertEqual(self.round(watch, False),
                         ['Beacon1 is still offline: Current Downtime 6 minutes'])
        self.round(watch, False)
        self.assertEqual(self.round(watch, True),
                         ['Beacon1 is back online: Total Downtime 8 minutes'])
        self.assertEqual(self.round(watch, True), [])

    def test_no_reminders_when_set_to_never(self):
        watch = self.watch(repeat=0)
        self.round(watch, False)
        self.round(watch, False)
        said = [self.round(watch, False) for _ in range(20)]
        self.assertEqual([line for lines in said for line in lines], [])
        self.assertEqual(self.round(watch, True),
                         ['Beacon1 is back online: Total Downtime 22 minutes'])

    def test_a_single_miss_then_an_answer_says_nothing(self):
        watch = self.watch()
        self.round(watch, False)
        self.assertEqual(self.round(watch, True), [],
                         'back online after never being offline')

    def test_a_beacon_taken_off_the_list_is_forgotten(self):
        watch = self.watch()
        self.round(watch, False)
        self.round(watch, False)
        self.now[0] += 60
        self.assertEqual(watch.check([]), [])
        self.assertEqual(self.round(watch, True), [],
                         'a beacon added back was said to be back online')

    def test_minutes_read_as_words(self):
        self.assertEqual(self.beaconwatch.minutes(30), '1 minute')
        self.assertEqual(self.beaconwatch.minutes(61), '1 minute')
        self.assertEqual(self.beaconwatch.minutes(150), '3 minutes')

    # -- the service's side ---------------------------------------------------

    def poller(self, answers):
        import service
        from speaker_lan import SpeakerError

        class Transport(object):
            asked = []

            def status(self, ip, port):
                Transport.asked.append((ip, port))
                if not answers.get(ip, True):
                    raise SpeakerError('timed out')
                return {}

        svc = service.GoveeService()
        svc._app = self.app_with_beacons()
        poller = service.BeaconPoller(svc, transport=Transport())
        poller.watch.clock = lambda: self.now[0]
        return svc, poller, Transport

    def app_with_beacons(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [
            Device('B1', name='Beacon1', driver='speaker', ip='10.0.0.60',
                   driver_data={'port': 9000}),
            Device('B2', name='Beacon2', driver='speaker', ip='10.0.0.61'),
            Device('B3', name='Unplaced', driver='speaker', ip=''),
            Device('B4', name='Off', driver='speaker', ip='10.0.0.63',
                   enabled=False),
            Device('LAMP', name='Hall Lamp', ip='10.0.0.70', lan=True)]
        return app

    def test_each_beacon_is_asked_on_its_own_port(self):
        svc, poller, transport = self.poller({})
        poller.poll()
        self.assertEqual(transport.asked,
                         [('10.0.0.60', 9000), ('10.0.0.61', 8766)])

    def test_the_alert_is_shown_from_the_service_loop_for_30_seconds(self):
        import addon_utils

        svc, poller, _ = self.poller({'10.0.0.61': False})
        svc._beacons = poller
        shown = []
        addon_utils.force_notify = lambda message, heading=None, millis=4000, \
            icon=None: shown.append((message, millis))
        for _ in range(2):
            self.now[0] += 60
            poller.poll()
        self.assertEqual(shown, [], 'shown from the thread, not the loop')
        svc._check_beacons()
        self.assertEqual(shown, [('Beacon2 is offline', 30000)])
        svc._check_beacons()
        self.assertEqual(len(shown), 1, 'shown twice')

    def test_a_satellite_watches_no_beacons(self):
        svc, poller, transport = self.poller({'10.0.0.61': False})
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        self.assertEqual(poller.beacons(), [])
        poller.poll()
        self.assertEqual(transport.asked, [])

    def test_the_alerts_can_be_switched_off(self):
        svc, poller, transport = self.poller({'10.0.0.61': False})
        xbmcaddon.SETTINGS['beacon_alerts'] = 'false'
        poller.poll()
        self.assertEqual(transport.asked, [])

    def test_the_reminder_follows_its_setting(self):
        svc, poller, _ = self.poller({'10.0.0.61': False})
        xbmcaddon.SETTINGS['beacon_alert_repeat'] = '0'
        poller.poll()
        self.assertEqual(poller.watch.repeat, 0)
        xbmcaddon.SETTINGS['beacon_alert_repeat'] = '10'
        poller.poll()
        self.assertEqual(poller.watch.repeat, 600)


class TestTheDoorWatch(unittest.TestCase):
    """Aryez: every time the door is unlocked -- by key, keypad or app, not by
    Paragon Home -- a beacon says something, except in quiet hours; and a
    jammed bolt says so too. The lock is read, never driven."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'doorwatch',
                     'remote', 'gui', 'service'):
            if name in sys.modules:
                del sys.modules[name]
        import doorwatch
        import sequences

        self.doorwatch = doorwatch
        self.seq = sequences
        self.when = datetime.datetime(2026, 10, 8, 18, 30)
        self.seq.now = lambda: self.when

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        caps = {'LK1': {CAP_LOCK, CAP_STATE}, 'LK2': {CAP_LOCK, CAP_STATE},
                'LAMP': {CAP_POWER, CAP_STATE}}
        self.recorder.capabilities = lambda d: caps[d.device_id]
        app.controller = self.recorder
        app._devices = [
            Device('LK1', name='Front Door', driver='switchbot',
                   model='Smart Lock Pro', cloud=True),
            Device('LK2', name='Back Door', driver='switchbot',
                   model='Smart Lock Pro', cloud=True),
            Device('LAMP', name='Hall Lamp', lan=True)]
        app._scenes = []
        lamp = lambda action: [{'kind': 'power', 'target': 'LAMP',
                                'action': action}]
        app._sequences = [
            self.seq.make_sequence('Welcome Home', lamp('on'),
                                   door={'device': 'LK1', 'on': 'unlocked'}),
            self.seq.make_sequence('Door Jammed', lamp('toggle'),
                                   door={'device': 'LK1', 'on': 'jammed'}),
            self.seq.make_sequence('Goodnight', lamp('off')),
        ]
        return app

    def quiet(self, start='00:00', end='06:00'):
        xbmcaddon.SETTINGS['door_quiet'] = 'true'
        xbmcaddon.SETTINGS['door_quiet_from'] = start
        xbmcaddon.SETTINGS['door_quiet_to'] = end

    # -- the change, not the state -----------------------------------------

    def test_a_door_is_announced_when_it_becomes_unlocked(self):
        watch = self.doorwatch.DoorWatch()
        read = lambda lock: watch.readings({'LK1': {'lock': lock}})
        self.assertEqual(read('unlocked'), [],
                         'Kodi starting with the door unlocked announced it')
        self.assertEqual(read('locked'), [])
        self.assertEqual(read('unlocked'), [('LK1', 'unlocked')])
        self.assertEqual(read('unlocked'), [], 'announced again while it '
                                               'stayed unlocked')
        self.assertEqual(read('jammed'), [('LK1', 'jammed')])
        self.assertEqual(read('unlocked'), [('LK1', 'unlocked')])
        self.assertEqual(read('locked'), [])

    def test_a_missed_reading_is_not_a_door_that_moved(self):
        """The internet blinking must not announce the door."""
        watch = self.doorwatch.DoorWatch()
        watch.readings({'LK1': {'lock': 'unlocked'}})
        self.assertEqual(watch.readings({'LK1': None}), [])
        self.assertEqual(watch.readings({'LK1': {'battery': 80}}), [])
        self.assertEqual(watch.readings({'LK1': {'lock': 'unlocked'}}), [])
        # And the reading after a missed one is compared with the last real
        # one, so an unlock either side of a blink is still an unlock.
        watch.readings({'LK1': {'lock': 'locked'}})
        watch.readings({'LK1': None})
        self.assertEqual(watch.readings({'LK1': {'lock': 'unlocked'}}),
                         [('LK1', 'unlocked')])

    def test_a_lock_watched_again_starts_from_a_fresh_reading(self):
        watch = self.doorwatch.DoorWatch()
        watch.readings({'LK1': {'lock': 'locked'}, 'LK2': {'lock': 'locked'}})
        watch.forget(keep=['LK2'])
        self.assertEqual(watch.readings({'LK1': {'lock': 'unlocked'},
                                         'LK2': {'lock': 'unlocked'}}),
                         [('LK2', 'unlocked')])

    # -- a sequence a door runs ----------------------------------------------

    def test_a_door_is_half_a_trigger_or_none(self):
        clean = self.seq.clean_door
        self.assertEqual(clean({'device': ' LK1 ', 'on': 'Unlocked'}),
                         {'device': 'LK1', 'on': 'unlocked'})
        self.assertIsNone(clean({'device': 'LK1'}))
        self.assertIsNone(clean({'on': 'jammed'}))
        self.assertIsNone(clean({'device': 'LK1', 'on': 'opened'}))
        self.assertIsNone(self.seq.make_sequence('Plain')['door'])
        self.assertEqual(self.seq.normalise(
            {'name': 'X', 'door': {'device': 'LK1', 'on': 'jammed'}})['door'],
            {'device': 'LK1', 'on': 'jammed'})

    def test_quiet_hours_take_in_the_start_and_not_the_end(self):
        quiet = self.seq.in_quiet_hours
        at = lambda h, m: datetime.datetime(2026, 10, 8, h, m)
        self.assertEqual([quiet(at(h, m), '00:00', '06:00') for h, m in
                          ((0, 0), (5, 59), (6, 0), (23, 59), (12, 0))],
                         [True, True, False, False, False])
        # Round midnight.
        self.assertEqual([quiet(at(h, m), '22:00', '07:00') for h, m in
                          ((22, 0), (23, 30), (3, 0), (6, 59), (7, 0),
                           (21, 59))],
                         [True, True, True, True, False, False])
        self.assertFalse(quiet(at(3, 0), '06:00', '06:00'),
                         'the same time twice silenced the whole day')
        self.assertFalse(quiet(at(3, 0), '', '06:00'))

    def test_only_the_locks_a_sequence_waits_on_are_watched(self):
        app = self.app()
        self.assertEqual([d.device_id for d in app.watched_locks()], ['LK1'])
        app._sequences = [app._sequences[2]]
        self.assertEqual(app.watched_locks(), [],
                         'a lock nothing waits on would cost requests')

    def test_a_satellite_does_not_watch_the_door(self):
        """The master does, so an unlock is announced once, not per box."""
        app = self.app()
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        self.assertEqual(app.watched_locks(), [])

    def test_something_that_is_not_a_lock_is_not_watched(self):
        app = self.app()
        app._sequences[0]['door'] = {'device': 'LAMP', 'on': 'unlocked'}
        self.assertEqual([d.device_id for d in app.watched_locks()], ['LK1'])

    def test_an_unlocked_door_runs_its_sequence(self):
        app = self.app()
        self.assertEqual(app.door_event('LK1', 'unlocked'), ['Welcome Home'])
        self.assertEqual(self.recorder.calls, [('turn', 'LAMP', True)])
        self.assertEqual(app.door_event('LK2', 'unlocked'), [],
                         'the back door ran the front door\'s sequence')

    def test_a_jam_runs_its_sequence_and_says_so_on_the_television(self):
        app = self.app()
        self.assertEqual(app.door_event('LK1', 'jammed'), ['Door Jammed'])
        said = ' '.join(str(note) for note in xbmcgui.NOTIFICATIONS)
        self.assertIn('Front Door is JAMMED', said)

    def test_quiet_hours_hold_back_an_unlock(self):
        app = self.app()
        self.quiet()
        self.when = datetime.datetime(2026, 10, 9, 3, 0)
        self.assertEqual(app.door_event('LK1', 'unlocked'), [])
        self.assertEqual(self.recorder.calls, [])

        self.when = datetime.datetime(2026, 10, 9, 6, 0)
        self.assertEqual(app.door_event('LK1', 'unlocked'), ['Welcome Home'])

    def test_quiet_hours_switched_off_hold_back_nothing(self):
        app = self.app()
        self.quiet()
        xbmcaddon.SETTINGS['door_quiet'] = 'false'
        self.when = datetime.datetime(2026, 10, 9, 3, 0)
        self.assertEqual(app.door_event('LK1', 'unlocked'), ['Welcome Home'])

    def test_a_jam_is_not_held_back_by_quiet_hours(self):
        """A bolt that did not throw at two in the morning is the one most
        worth hearing about."""
        app = self.app()
        self.quiet()
        self.when = datetime.datetime(2026, 10, 9, 2, 0)
        self.assertEqual(app.door_event('LK1', 'jammed'), ['Door Jammed'])

    def test_a_lock_that_cannot_be_read_reads_as_nothing(self):
        app = self.app()
        self.recorder.states['LK1'] = {'lock': 'locked'}

        def broken(device):
            if device.device_id == 'LK2':
                raise IOError('no route to SwitchBot')
            return self.recorder.states.get(device.device_id)
        self.recorder.get_state = broken
        locks = [app.device_by_id('LK1'), app.device_by_id('LK2')]
        self.assertEqual(app.read_locks(locks),
                         {'LK1': {'lock': 'locked'}, 'LK2': None})

    # -- the service ---------------------------------------------------------

    def service(self, app):
        import service

        svc = service.GoveeService()
        svc._app = app
        return svc

    def test_the_watch_reads_the_door_and_the_loop_runs_what_changed(self):
        app = self.app()
        svc = self.service(app)
        self.recorder.states['LK1'] = {'lock': 'locked'}
        self.assertEqual(svc._door.poll(), [])
        self.recorder.states['LK1'] = {'lock': 'unlocked'}
        self.assertEqual(svc._door.poll(), [('LK1', 'unlocked')])
        self.assertEqual(self.recorder.calls, [],
                         'the watch ran the sequence off the loop')

        self.assertEqual(svc._check_door(), ['Welcome Home'])
        self.assertEqual(self.recorder.calls, [('turn', 'LAMP', True)])
        self.assertEqual(svc._check_door(), [], 'run twice for one unlock')

    def test_a_door_watched_again_does_not_announce_what_it_missed(self):
        """Take the door off Welcome Home, unlock it, put the door back: an
        unlock nobody was watching for is not announced hours later."""
        app = self.app()
        svc = self.service(app)
        door = app._sequences[0]['door']
        jam = app._sequences[1]['door']
        self.recorder.states['LK1'] = {'lock': 'locked'}
        svc._door.poll()

        app._sequences[0]['door'] = app._sequences[1]['door'] = None
        svc._door.poll()
        self.recorder.states['LK1'] = {'lock': 'unlocked'}
        app._sequences[0]['door'], app._sequences[1]['door'] = door, jam
        self.assertEqual(svc._door.poll(), [])

    def test_the_watch_stops_with_the_service(self):
        """Kodi closing must not leave a thread asking SwitchBot."""
        svc = self.service(self.app())
        svc._door.start()
        thread = svc._door._thread
        self.assertTrue(thread.is_alive())
        svc._door.stop()
        thread.join(2)
        self.assertFalse(thread.is_alive(), 'still watching after stop')

    def test_the_watch_asks_nothing_when_nothing_waits_on_a_door(self):
        """SwitchBot counts every request."""
        app = self.app()
        app._sequences = [app._sequences[2]]
        asked = []
        self.recorder.get_state = lambda device: asked.append(device) or None
        self.assertEqual(self.service(app)._door.poll(), [])
        self.assertEqual(asked, [])

    # -- where it is set and seen -------------------------------------------

    def test_the_menu_sets_and_clears_a_door(self):
        import gui

        app = self.app()
        panel = gui.ControlPanel(app)
        sequence = app._sequences[2]
        # Not on a door, Front Door unlocks, Front Door jams, Back Door ...
        xbmcgui.SELECT_QUEUE.append(4)
        panel._edit_sequence_door(sequence)
        self.assertEqual(sequence['door'], {'device': 'LK2', 'on': 'jammed'})
        self.assertEqual(panel._door_label(sequence), 'when Back Door jams')
        xbmcgui.SELECT_QUEUE.append(0)
        panel._edit_sequence_door(sequence)
        self.assertIsNone(sequence['door'])
        self.assertEqual(panel._door_label(sequence), 'no')

    def test_the_phone_says_which_door_runs_a_sequence(self):
        import remote

        app = self.app()
        tiles = dict((tile['name'], tile)
                     for tile in remote._sequence_tiles(app, time.time()))
        self.assertEqual(tiles['Welcome Home']['schedule'],
                         'when Front Door unlocks')
        self.assertEqual(tiles['Door Jammed']['schedule'],
                         'when Front Door jams')
        self.assertEqual(tiles['Goodnight']['schedule'],
                         'only when you run it')


class TestTheEmergencyStop(unittest.TestCase):
    """Aryez, 05:01: Rising running back to back, and the phone could stop
    only the run in front of it. One button that stops everything Paragon
    Home is doing by itself, and keeps it stopped long enough to matter."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'reracks',
                     'remote', 'service', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import reracks
        import remote
        import sequences

        self.seq = sequences
        self.reracks = reracks
        self.remote = remote
        self.when = datetime.datetime(2026, 10, 9, 6, 59, 30)  # a Friday
        self.seq.now = lambda: self.when

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        caps = {'LAMP': {CAP_POWER, CAP_STATE}, 'FAN': {CAP_POWER, CAP_STATE},
                'BEACON': {CAP_COMMANDS, CAP_STATE, 'playback'},
                'LK1': {CAP_LOCK, CAP_STATE}}
        self.recorder.capabilities = lambda d: caps[d.device_id]
        app.controller = self.recorder
        app._devices = [Device('LAMP', name='Lamp', lan=True),
                        Device('FAN', name='Fan', lan=True),
                        Device('BEACON', name='Bedroom', driver='speaker'),
                        Device('LK1', name='Front Door', driver='switchbot',
                               cloud=True)]
        app._scenes = []
        on = lambda device: {'kind': 'power', 'target': device,
                             'action': 'on'}
        app._sequences = [
            self.seq.make_sequence('Rising', [on('LAMP'), on('FAN'),
                                              on('LAMP')]),
            self.seq.make_sequence('Coffee', [on('FAN')], time='07:00',
                                   days=list(range(7))),
            self.seq.make_sequence('Welcome', [on('LAMP')],
                                   door={'device': 'LK1', 'on': 'unlocked'}),
        ]
        app._reracks = self.reracks.normalise_all([
            self.reracks.make_rerack('Alpha', [
                {}, {'sequence': 'Rising', 'time': '07:00'}])])
        app._week = ['Alpha'] * 7
        app._week_follows_tv = False
        app._phase_state = set()
        return app

    def at(self, hour, minute, second=0):
        self.when = datetime.datetime(2026, 10, 9, hour, minute, second)
        return self.when

    def turned(self):
        return [call[1] for call in self.recorder.calls if call[0] == 'turn']

    # -- what it stops --------------------------------------------------------

    def test_a_running_sequence_stops_before_its_next_step(self):
        app = self.app()
        real = self.recorder.turn

        def pressed_during_the_first_step(device, on):
            real(device, on)
            if len(self.recorder.calls) == 1:
                app.emergency_stop()
        self.recorder.turn = pressed_during_the_first_step
        app.run_sequence(app.sequence_by_name('Rising'), announce=False)
        self.assertEqual(self.turned(), ['LAMP'])

    def test_a_stop_pressed_during_a_pause_takes_the_next_step_away(self):
        app = self.app()
        app._sequences[0]['steps'][0]['pause'] = 5
        app.run_sequence(app.sequence_by_name('Rising'), announce=False,
                         sleep_func=lambda seconds: app.emergency_stop())
        self.assertEqual(self.turned(), ['LAMP'])

    def test_kodi_closing_still_stops_a_sequence_part_way(self):
        """The stop is checked before each step alongside the caller's own
        check -- the service's "is Kodi closing" -- not instead of it."""
        app = self.app()
        app.run_sequence(app.sequence_by_name('Rising'), announce=False,
                         on_step=lambda index, step: index == 0)
        self.assertEqual(self.turned(), ['LAMP'])

    def test_a_beacon_that_cannot_be_reached_does_not_stop_the_stop(self):
        app = self.app()
        app._devices.insert(0, Device('BEACON2', name='Kitchen',
                                      driver='speaker'))
        caps = self.recorder.capabilities
        self.recorder.capabilities = lambda d: (
            {CAP_COMMANDS, 'playback'} if d.device_id == 'BEACON2' else caps(d))
        real = self.recorder.send_command

        def unplugged(device, name):
            if device.device_id == 'BEACON2':
                raise ControlError('Kitchen is not answering')
            return real(device, name)
        self.recorder.send_command = unplugged
        app.emergency_stop()
        self.assertTrue(app.held())
        self.assertEqual(self.recorder.calls, [('command', 'BEACON', 'Stop')])

    def test_a_sequence_started_after_the_stop_runs_whole(self):
        """The stop is for what was going, not a switch that stays thrown."""
        app = self.app()
        app.emergency_stop()
        app.run_sequence(app.sequence_by_name('Rising'), announce=False)
        self.assertEqual(self.turned(), ['LAMP', 'FAN', 'LAMP'])

    def test_waiting_sequences_are_dropped_and_beacons_go_quiet(self):
        app = self.app()
        app.defer_sequence('Rising', 1, 600)
        app.defer_sequence('Coffee', 1, 900)
        app.emergency_stop()
        self.assertEqual(app.pending_sequences, [])
        self.assertEqual(self.recorder.calls, [('command', 'BEACON', 'Stop')],
                         'only beacons are told to stop, and nothing else is '
                         'touched')

    # -- and keeps it stopped -------------------------------------------------

    def test_nothing_runs_by_itself_for_fifteen_minutes(self):
        app = self.app()
        until = app.emergency_stop()
        self.assertEqual(until, datetime.datetime(2026, 10, 9, 7, 14, 30))
        self.at(7, 0)
        self.assertEqual(app.run_due_phases(now=self.when), [])
        self.assertEqual(app.run_due_sequences(now=self.when), [])
        self.assertEqual(app.door_event('LK1', 'unlocked'), [])
        self.assertEqual(self.recorder.calls,
                         [('command', 'BEACON', 'Stop')])
        self.at(7, 14, 29)
        self.assertTrue(app.held())
        self.at(7, 14, 30)
        self.assertFalse(app.held(), 'still held at the minute it let go')

    def test_what_came_due_while_stopped_is_not_run_late(self):
        app = self.app()
        app.emergency_stop(minutes=1)
        self.at(7, 0)
        app.run_due_phases(now=self.when)
        app.run_due_sequences(now=self.when)
        self.at(7, 2)
        self.assertFalse(app.held())
        self.assertEqual(app.run_due_phases(now=self.when), [])
        self.assertEqual(app.run_due_sequences(now=self.when), [])
        self.assertEqual(self.turned(), [])

    def test_the_phone_does_not_promise_a_run_the_stop_will_pass_over(self):
        app = self.app()
        self.at(6, 50)
        app.emergency_stop(minutes=5)          # until 06:55
        self.assertEqual([(r['sequence'], r['at']) for r in
                          app.upcoming_runs()][:2],
                         [('Rising', '07:00'), ('Coffee', '07:00')])
        app.emergency_stop(minutes=30)         # until 07:20
        self.assertEqual([(r['sequence'], r['at'], r['when'].day) for r in
                          app.upcoming_runs()][:1], [('Rising', '07:00', 10)],
                         "a run inside the stop was still offered")

    def test_running_one_by_hand_still_works(self):
        app = self.app()
        app.emergency_stop()
        self.assertTrue(app.run_sequence_by_name('Coffee', announce=False))
        self.assertEqual(self.turned(), ['FAN'])

    def test_it_can_be_let_go_early_and_outlives_a_restart(self):
        app = self.app()
        app.emergency_stop()
        self.assertTrue(self.app().held(), 'a restart let it go')
        self.assertTrue(app.let_go())
        self.assertFalse(app.held())
        self.assertFalse(app.let_go())
        self.at(7, 0)
        self.assertEqual(app.run_due_phases(now=self.when), ['Alpha phase 2'])

    def test_the_service_stops_waiting_out_a_pause(self):
        import service

        app = self.app()
        svc = service.GoveeService()
        svc._app = app
        ticks = []

        def tick():
            ticks.append(1)
            if len(ticks) == 2:
                app.emergency_stop()
        svc._tick = tick
        self.assertFalse(svc._pause(30))
        self.assertEqual(len(ticks), 2, 'the pause was sat out after a stop')

    # -- the phone ------------------------------------------------------------

    def test_the_phone_stops_everything_and_lets_go(self):
        app = self.app()
        said = self.remote.perform(app, 'stop_all', {})
        self.assertEqual(said, {'ok': True, 'message':
                                'Stopped. Nothing runs by itself until '
                                '7:14 am'})
        self.assertEqual(self.remote._held_until(app), '7:14 am')
        self.assertEqual(self.remote.perform(app, 'let_go', {}),
                         {'ok': True, 'message': 'Running by itself again'})
        self.assertEqual(self.remote._held_until(app), '')
        self.assertEqual(self.remote.perform(app, 'let_go', {}),
                         {'ok': True, 'message': 'Nothing was stopped'})

    def test_a_satellite_phone_is_sent_to_the_master(self):
        app = self.app()
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        said = self.remote.perform(app, 'stop_all', {})
        self.assertFalse(said['ok'])
        self.assertIn('master box', said['message'])
        self.assertFalse(app.held())


class TestHourlyTimeChecks(unittest.TestCase):
    """Aryez: recorded time checks -- AJAX 9AM, AJAX 10AM ... AJAX MIDNIGHT --
    every hour on the hour from nine in the morning to midnight, on beacon3.
    One sequence, run every hour, playing the clip for the hour it runs at;
    not sixteen sequences."""

    CLIPS = ['Stop', 'AJAX 1AM', 'AJAX 9AM', 'AJAX 10AM', 'AJAX 12PM',
             'AJAX 3PM', 'AJAX 9PM', 'AJAX MIDNIGHT', 'AJAX WELCOME HOME',
             '5PM V1', '12AM V2']

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'remote',
                     'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import remote
        import sequences

        self.seq = sequences
        self.remote = remote
        self.at(8, 45)
        self.seq.now = lambda: self.when

    def tearDown(self):
        clean_profile()

    def at(self, hour, minute, day=0):
        self.when = datetime.datetime(2026, 10, 19, hour, minute) + \
            datetime.timedelta(days=day)
        return self.when

    def app(self, **step):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {CAP_COMMANDS, CAP_STATE,
                                                'playback'}
        self.recorder.command_map = {'BE:03': list(self.CLIPS)}
        app.controller = self.recorder
        app._devices = [Device('BE:03', name='beacon3', driver='speaker',
                               lan=True, ip='10.0.0.189')]
        app._scenes = []
        clip = {'kind': 'command', 'driver': 'speaker', 'target': 'BE:03',
                'action': 'AJAX {hour}'}
        clip.update(step)
        app._sequences = [self.seq.make_sequence(
            'Time Check', [clip], days=list(range(7)),
            hourly={'from': '09:00', 'to': '00:00'})]
        app._reracks = []
        return app

    def played(self):
        return [call[2] for call in self.recorder.calls
                if call[0] in ('command', 'queue')]

    def run_at(self, app, hour, minute, day=0):
        return app.run_due_sequences(now=self.at(hour, minute, day))

    # -- every hour --------------------------------------------------------

    def test_nine_until_midnight_is_sixteen_times(self):
        times = self.seq.hourly_times({'from': '09:00', 'to': '00:00'})
        self.assertEqual(len(times), 16)
        self.assertEqual((times[0], times[3], times[-1]),
                         ('09:00', '12:00', '00:00'))
        self.assertEqual(self.seq.hourly_times(
            {'from': '22:00', 'to': '01:00'}),
            ['22:00', '23:00', '00:00', '01:00'])
        self.assertEqual(self.seq.hourly_times(
            {'from': '09:30', 'to': '11:30'}), ['09:30', '10:30', '11:30'])
        self.assertEqual(self.seq.hourly_times(
            {'from': '07:00', 'to': '07:00'}), ['07:00'])

    def test_an_hourly_window_is_kept_said_and_needs_both_ends(self):
        made = self.app()._sequences[0]
        self.assertEqual(made['hourly'], {'from': '09:00', 'to': '00:00'})
        self.assertTrue(self.seq.scheduled(made))
        self.assertEqual(self.seq.describe_schedule(made),
                         'every day, every hour 09:00 to 00:00')
        self.assertIsNone(self.seq.normalise(
            {'name': 'X', 'hourly': {'from': '9am'}})['hourly'])
        self.assertEqual(self.seq.normalise(
            {'name': 'X', 'hourly': {'from': '9am', 'to': 'midnight?'}}
        )['hourly'], None)
        self.assertIsNone(self.seq.normalise(
            {'name': 'X', 'hourly': '09:00'})['hourly'],
            'a hand-edited window that is not a pair was not dropped')
        no_days = self.seq.make_sequence('Y', hourly={'from': '09:00',
                                                      'to': '10:00'})
        self.assertFalse(self.seq.scheduled(no_days))

    def test_it_runs_on_every_hour_of_the_window_and_only_then(self):
        app = self.app()
        self.assertEqual(self.run_at(app, 8, 59), [])
        self.assertEqual(self.run_at(app, 9, 0), ['Time Check'])
        self.assertEqual(self.run_at(app, 9, 1), [],
                         'nine o\'clock ran twice')
        self.assertEqual(self.run_at(app, 10, 0), ['Time Check'],
                         'nine o\'clock having run stopped ten')
        self.assertEqual(self.run_at(app, 0, 0, day=1), ['Time Check'])
        self.assertEqual(self.run_at(app, 1, 0, day=1), [],
                         'it ran past the end of the window')

    def test_after_a_long_pause_it_runs_once_for_the_later_hour(self):
        # Busy with another sequence from before nine until after ten: both
        # hours are inside the allowance, and only ten o'clock is worth saying.
        app = self.app()
        self.recorder.command_map['BE:03'].append('AJAX 10AM')
        self.assertEqual(app.run_due_sequences(now=self.at(10, 2),
                                               grace=2 * 3600),
                         ['Time Check'])
        self.assertEqual(self.run_at(app, 10, 3), [],
                         'ten o\'clock was still owed after the catch-up')
        self.assertEqual(self.played(), ['AJAX 10AM'])

    # -- the clip for the hour ------------------------------------------------

    def test_it_plays_the_clip_for_the_hour_it_runs_at(self):
        app = self.app()
        for hour, day in ((9, 0), (12, 0), (21, 0), (0, 1)):
            self.run_at(app, hour, 0, day)
        self.assertEqual(self.played(), ['AJAX 9AM', 'AJAX 12PM',
                                         'AJAX 9PM', 'AJAX MIDNIGHT'])

    def test_queued_and_with_a_volume_it_is_still_the_hours_clip(self):
        app = self.app(after=True, volume=60)
        self.run_at(app, 15, 0)
        self.assertEqual(self.recorder.calls,
                         [('queue', 'BE:03', 'AJAX 3PM', 60)])

    def test_an_hour_with_no_clip_says_which_is_missing(self):
        app = self.app()
        app._sequences[0]['hourly'] = {'from': '09:00', 'to': '11:00'}
        self.run_at(app, 11, 0)
        record = app.last_run('Time Check')
        self.assertEqual(self.played(), [])
        self.assertEqual(record['steps'][0]['outcome'], self.seq.FAILED)
        self.assertIn('beacon3 has no AJAX 11AM', record['steps'][0]['why'])

    def test_a_set_is_found_by_its_names(self):
        sets = self.seq.hour_clip_sets
        self.assertEqual(sets(self.CLIPS), [('AJAX', 'AJAX {hour}')])
        self.assertEqual(sets(['AJAX 9AM', 'Chime 10PM']), [],
                         'one clip with an hour in it was taken for a set')
        self.assertEqual(sets(['9AM', '10AM']), [('', '{hour}')])

    def test_an_hour_is_matched_however_it_is_spelt(self):
        clip = self.seq.clip_for_hour
        self.assertEqual(clip('AJAX {hour}', ['ajax 9 am'], 9), 'ajax 9 am')
        self.assertEqual(clip('AJAX {hour}', ['AJAX 12AM'], 0), 'AJAX 12AM')
        self.assertEqual(clip('AJAX {hour}', ['AJAX NOON'], 12), 'AJAX NOON')
        self.assertEqual(clip('AJAX {hour}', ['AJAX 1PM'], 1), None,
                         'one in the morning played one in the afternoon')
        self.assertEqual(clip('AJAX {hour}', ['AJAX 11PM', 'AJAX 1PM'], 13),
                         'AJAX 1PM')

    def test_the_step_reads_as_the_hour(self):
        step = self.app()._sequences[0]['steps'][0]
        self.assertEqual(self.seq.describe_step(step, 'beacon3'),
                         'beacon3: AJAX (the hour)')

    # -- skipping, the phone, the menu ------------------------------------------

    def test_one_hour_can_be_skipped_and_the_next_still_runs(self):
        app = self.app()
        self.at(14, 30)
        key = [run['key'] for run in app.upcoming_runs()
               if run['at'] == '15:00'][0]
        app.skip_run(key)
        self.run_at(app, 15, 0)
        self.run_at(app, 16, 0)
        self.assertEqual(self.played(), [], 'the skipped hour played')
        self.assertEqual(self.recorder.calls, [])
        self.recorder.command_map['BE:03'].append('AJAX 4PM')
        self.run_at(app, 16, 0, day=1)
        self.assertEqual(self.played(), ['AJAX 4PM'])

    def test_the_phone_shows_the_next_hour(self):
        app = self.app()
        self.at(14, 30)
        tile = self.remote._sequence_tiles(app, time.time())[0]
        self.assertEqual(tile['next']['text'], 'Runs 3:00 pm today')
        self.assertEqual(tile['schedule'],
                         'every day, every hour 09:00 to 00:00')

    def test_the_menu_offers_the_set_first(self):
        import gui

        panel = gui.ControlPanel(self.app())
        # beacon3, the set, leave the volume, straight away.
        xbmcgui.SELECT_QUEUE.extend([1, 0, 0, 0])
        step = panel._step_device('speaker')
        offered = [options for heading, options in xbmcgui.SELECT_CALLS
                   if heading == 'What should it do'][0]
        self.assertEqual(offered[0], 'AJAX (the clip for the hour)')
        self.assertEqual(step['action'], 'AJAX {hour}')

    def test_the_menu_sets_and_clears_an_hourly_window(self):
        import gui

        app = self.app()
        panel = gui.ControlPanel(app)
        sequence = self.seq.make_sequence('Chime', time='07:00')
        xbmcgui.INPUT_QUEUE.extend(['9am', 'midnight'])
        panel._edit_sequence_hourly(sequence)
        self.assertIsNone(sequence['hourly'], 'an unreadable end was kept')
        xbmcgui.INPUT_QUEUE.extend(['9am', '00:00'])
        panel._edit_sequence_hourly(sequence)
        self.assertEqual(sequence['hourly'], {'from': '09:00', 'to': '00:00'})
        self.assertEqual(sequence['time'], '', 'one time and every hour both')
        xbmcgui.INPUT_QUEUE.append('6pm')
        panel._edit_sequence_time(sequence)
        self.assertIsNone(sequence['hourly'])
        self.assertEqual(sequence['time'], '18:00')

class TestWhatHappenedOnTheLastRun(unittest.TestCase):
    """Knowing the difference between "already done" and "did not happen".

    All of it was already going to the Kodi log, which is on one box, needs a
    file manager to read, and is exactly no use for the 07:00 run nobody
    watched.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'speeddial'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.seq = sequences

    def tearDown(self):
        clean_profile()

    def app(self, fail_on=None):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController(fail_on=fail_on)
        self.recorder.capabilities = lambda d: {CAP_POWER, CAP_POSITION,
                                                CAP_STATE}
        app.controller = self.recorder
        app._devices = [
            Device('BLIND#1', name='Blind One', driver='switchbot'),
            Device('BLIND#2', name='Blind Two', driver='switchbot'),
        ]
        app._scenes = []
        return app

    def blinds(self, skip_done=False):
        return self.seq.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0'},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ], skip_done=skip_done)

    # -- the record ---------------------------------------------------------

    def test_a_run_records_what_became_of_every_step(self):
        app = self.app()
        app._sequences = [self.blinds()]

        app.run_sequence_by_name('Blinds Down', announce=False)

        record = app.last_run('Blinds Down')
        self.assertEqual([e['outcome'] for e in record['steps']],
                         [self.seq.DID, self.seq.DID])
        self.assertEqual(record['done'], 2)
        self.assertEqual(record['failed'], 0)

    def test_a_skipped_step_is_recorded_as_skipped_not_as_missing(self):
        """The whole question: already shut, or never closed?"""
        app = self.app()
        app._sequences = [self.blinds(skip_done=True)]
        self.recorder.states = {'BLIND#1': {'position': 0}}

        app.run_sequence_by_name('Blinds Down', announce=False)

        record = app.last_run('Blinds Down')
        self.assertEqual([e['outcome'] for e in record['steps']],
                         [self.seq.SKIPPED, self.seq.DID])
        self.assertEqual(record['skipped'], 1)
        self.assertEqual(record['done'], 1)

    def test_a_failed_step_records_why(self):
        """"FAILED" on its own is what the log already said."""
        app = self.app(fail_on={'BLIND#2'})
        app._sequences = [self.blinds()]

        app.run_sequence_by_name('Blinds Down', announce=False)

        record = app.last_run('Blinds Down')
        failed = [e for e in record['steps']
                  if e['outcome'] == self.seq.FAILED]
        self.assertEqual(len(failed), 1)
        self.assertIn('unreachable', failed[0]['why'])
        self.assertEqual(record['failed'], 1)

    def test_a_step_is_recorded_by_the_device_name_not_its_id(self):
        """Read back months later by somebody who does not know the ids.

        Targeted by id on purpose. A step written by name records that name
        whether or not anything looks the device up, so a fixture that names
        its devices cannot tell the two apart.
        """
        app = self.app()
        app._sequences = [self.seq.make_sequence('By id', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'BLIND#1',
             'action': '0'},
        ])]

        app.run_sequence_by_name('By id', announce=False)

        self.assertEqual(app.last_run('By id')['steps'][0]['what'],
                         'Blind One: 0% open')

    def test_a_step_that_raises_something_unexpected_records_why_too(self):
        """Not every failure is a ControlError, and the odd one matters most."""
        app = self.app()
        app._sequences = [self.blinds()]

        def _explode(device, percent):
            raise RuntimeError('the cloud fell over')
        self.recorder.set_position = _explode

        app.run_sequence_by_name('Blinds Down', announce=False)

        record = app.last_run('Blinds Down')
        self.assertEqual(record['failed'], 2)
        self.assertIn('the cloud fell over', record['steps'][0]['why'])

    def test_a_record_survives_the_session_that_made_it(self):
        app = self.app()
        app._sequences = [self.blinds()]
        app.run_sequence_by_name('Blinds Down', announce=False)

        from paragon_home import ParagonHome

        self.assertEqual(ParagonHome().last_run('Blinds Down')['done'], 2)

    def test_a_second_run_replaces_the_first(self):
        app = self.app()
        app._sequences = [self.blinds()]
        app.run_sequence_by_name('Blinds Down', announce=False)
        self.recorder.fail_on = {'BLIND#1', 'BLIND#2'}

        app.run_sequence_by_name('Blinds Down', announce=False)

        record = app.last_run('Blinds Down')
        self.assertEqual(len(record['steps']), 2, 'the runs were stacked')
        self.assertEqual(record['failed'], 2)

    def test_a_sequence_that_has_never_run_has_no_record(self):
        app = self.app()

        self.assertIsNone(app.last_run('Blinds Down'))
        self.assertEqual(self.seq.describe_run(None), '')

    def test_a_run_of_nothing_is_not_recorded(self):
        """It would replace a real answer with "0 steps"."""
        app = self.app()
        app._sequences = [self.seq.make_sequence('Empty')]

        app.run_sequence_by_name('Empty', announce=False)

        self.assertIsNone(app.last_run('Empty'))

    def test_deleting_a_sequence_takes_its_record_with_it(self):
        app = self.app()
        app.save_sequence(self.blinds())
        app.run_sequence_by_name('Blinds Down', announce=False)

        app.delete_sequence(app.sequence_by_name('Blinds Down'))

        self.assertIsNone(app.last_run('Blinds Down'))

    def test_the_file_does_not_grow_without_bound(self):
        app = self.app()

        for number in range(app.MAX_RUNS + 10):
            app.record_run('Run %d' % number,
                           [{'n': 1, 'what': 'x', 'outcome': self.seq.DID,
                             'why': ''}],
                           now=1000.0 + number)

        runs = app.runs
        self.assertEqual(len(runs), app.MAX_RUNS)
        # The newest kept, the oldest dropped.
        self.assertIn('Run %d' % (app.MAX_RUNS + 9), runs)
        self.assertNotIn('Run 0', runs)

    # -- where it is read ---------------------------------------------------

    def test_the_menus_list_every_step_with_what_became_of_it(self):
        """The screen that answers "which bit did not", not just "did it"."""
        import gui

        app = self.app(fail_on={'BLIND#2'})
        app._sequences = [self.blinds()]
        app.run_sequence_by_name('Blinds Down', announce=False)
        xbmcgui.reset()

        gui.ControlPanel(app).show_last_run('Blinds Down')

        said = xbmcgui.OK_DIALOGS[-1][1]
        self.assertIn('1. Blind One: 0% open  --  done', said)
        self.assertIn('2. Blind Two: 0% open  --  FAILED', said)
        self.assertIn('unreachable', said, 'the reason was dropped')

    def test_the_menus_say_so_when_it_has_never_run(self):
        import gui

        app = self.app()
        xbmcgui.reset()

        gui.ControlPanel(app).show_last_run('Blinds Down')

        self.assertEqual(xbmcgui.OK_DIALOGS, [])
        self.assertIn('has not run yet',
                      ' '.join(str(n) for n in xbmcgui.NOTIFICATIONS))

    def test_the_sequence_list_flags_a_failure_without_opening_anything(self):
        """"Did the seven o'clock one work" should be answerable by looking."""
        import gui

        app = self.app(fail_on={'BLIND#1', 'BLIND#2'})
        app.save_sequence(self.blinds())
        app.run_sequence_by_name('Blinds Down', announce=False)
        panel = gui.ControlPanel(app)
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.append(-1)     # look at the list, then back out

        panel.sequence_menu()

        offered = xbmcgui.SELECT_CALLS[-1][1]
        self.assertTrue(any('[2 FAILED]' in row for row in offered),
                        'the list said nothing: %r' % (offered,))

    def test_a_clean_run_puts_no_warning_on_the_list(self):
        import gui

        app = self.app()
        app.save_sequence(self.blinds())
        app.run_sequence_by_name('Blinds Down', announce=False)
        panel = gui.ControlPanel(app)
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.append(-1)

        panel.sequence_menu()

        offered = xbmcgui.SELECT_CALLS[-1][1]
        self.assertFalse(any('FAILED' in row for row in offered))

    # -- a long pause is one run, not three ---------------------------------

    def test_a_resumed_sequence_appends_rather_than_starting_over(self):
        """Twelve minutes in the middle does not make it two runs."""
        app = self.app()
        slow = self.seq.make_sequence('Blinds Down', [
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind One',
             'action': '0', 'pause': 600},
            {'kind': 'position', 'driver': 'switchbot', 'target': 'Blind Two',
             'action': '0'},
        ])
        app._sequences = [slow]

        app.run_sequence_by_name('Blinds Down', announce=False)
        halfway = app.last_run('Blinds Down')
        self.assertEqual(len(halfway['steps']), 1)
        self.assertTrue(halfway['waiting'], 'the wait was not recorded')

        app.run_due_resumes(now=time.time() + 601)

        record = app.last_run('Blinds Down')
        self.assertEqual([e['outcome'] for e in record['steps']],
                         [self.seq.DID, self.seq.DID])
        self.assertFalse(record['waiting'])

    # -- how it reads -------------------------------------------------------

    def test_a_run_says_its_counts_rather_than_a_verdict(self):
        said = self.seq.describe_run(
            {'at': 1000.0, 'steps': [1, 2, 3], 'done': 2, 'skipped': 1,
             'failed': 0}, now=1000.0 + 3700)

        self.assertEqual(said, '2 done, 1 already done  (1 hour ago)')

    def test_a_failure_is_shouted_in_the_summary(self):
        said = self.seq.describe_run(
            {'at': 1000.0, 'steps': [1], 'done': 0, 'skipped': 0,
             'failed': 1}, now=1000.0 + 30)

        self.assertIn('1 FAILED', said)

    def test_a_run_still_waiting_says_so(self):
        said = self.seq.describe_run(
            {'at': 1000.0, 'steps': [1], 'done': 1, 'waiting': True},
            now=1000.0 + 30)

        self.assertIn('still waiting', said)

    def test_how_long_ago_is_said_the_way_a_person_would(self):
        when = self.seq.describe_when
        self.assertEqual(when(1000.0, now=1000.0 + 10), 'just now')
        self.assertEqual(when(1000.0, now=1000.0 + 600), '10 min ago')
        self.assertEqual(when(1000.0, now=1000.0 + 3700), '1 hour ago')
        self.assertEqual(when(1000.0, now=1000.0 + 7300), '2 hours ago')
        self.assertEqual(when(1000.0, now=1000.0 + 90000), '1 day ago')
        self.assertEqual(when(None), 'at some point')

    def test_a_clock_that_went_backwards_does_not_read_as_the_future(self):
        """Handled by the same check that handles a run a minute old."""
        self.assertEqual(self.seq.describe_when(2000.0, now=1000.0),
                         'just now')


class TestTheSpeedDial(unittest.TestCase):
    """Ten things worth one press, each of them a sequence step.

    The design is the reuse: a slot holds a step, so every kind a step can be
    is already a kind a slot can be, and running one goes through the sequence
    engine rather than round it. These are mostly about that holding.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'speeddial',
                     'gui', 'remote'):
            if name in sys.modules:
                del sys.modules[name]
        import speeddial

        self.dial_lib = speeddial

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {CAP_POWER, CAP_LOCK,
                                                CAP_UNLOCK, CAP_STATE}
        self.recorder.lock = lambda d: self.recorder.calls.append(
            ('lock', d.device_id))
        app.controller = self.recorder
        app._devices = [
            Device('WP9ABC#1', name='Office Plug', driver='tuya', lan=True,
                   native_id='wp9abc'),
            Device('LK1', name='Front Door', driver='switchbot',
                   model='Lock Vision', cloud=True),
        ]
        app._scenes = [scene_lib.make_scene('All Off',
                                            power=scene_lib.POWER_OFF)]
        app._sequences = []
        return app

    def a_step(self, **raw):
        import sequences as sequence_lib

        return sequence_lib.normalise_step(raw)

    # -- shape -------------------------------------------------------------

    def test_a_dial_always_has_ten_slots(self):
        """Numbered and fixed, like the sequence steps and the Transit slots."""
        self.assertEqual(len(self.dial_lib.normalise([])),
                         self.dial_lib.SLOT_COUNT)
        self.assertEqual(self.dial_lib.SLOT_COUNT, 10)

    def test_a_file_with_too_many_or_too_few_is_trimmed_and_padded(self):
        short = self.dial_lib.normalise([{'step': {'kind': 'scene',
                                                   'target': 'All Off'}}])
        long = self.dial_lib.normalise([{'step': {'kind': 'scene',
                                                  'target': 'All Off'}}] * 20)

        self.assertEqual(len(short), 10)
        self.assertEqual(len(long), 10)
        self.assertTrue(self.dial_lib.is_filled(short[0]))
        self.assertFalse(self.dial_lib.is_filled(short[1]))

    def test_a_slot_can_be_anything_a_step_can_be(self):
        """The whole point of a slot being a step rather than its own thing."""
        for raw in ({'kind': 'scene', 'target': 'All Off'},
                    {'kind': 'sequence', 'target': 'Wind Down'},
                    {'kind': 'power', 'target': 'Office Plug', 'action': 'on'},
                    {'kind': 'position', 'target': 'Blind', 'action': '0'},
                    {'kind': 'command', 'target': 'Blaster',
                     'action': 'TV power'},
                    {'kind': 'lock', 'target': 'Front Door'},
                    {'kind': 'unlock', 'target': 'Front Door'}):
            slot = self.dial_lib.normalise_slot({'step': raw})
            self.assertTrue(self.dial_lib.is_filled(slot),
                            'a slot would not hold %r' % raw)

    def test_a_label_with_nothing_behind_it_is_an_empty_slot(self):
        """A button that says a word and does nothing reads as broken."""
        slot = self.dial_lib.normalise_slot({'label': 'Coffee', 'step': None})

        self.assertFalse(self.dial_lib.is_filled(slot))
        self.assertEqual(slot['label'], '')

    def test_a_long_label_is_cut_to_something_a_button_can_hold(self):
        slot = self.dial_lib.normalise_slot({
            'label': 'x' * 100,
            'step': {'kind': 'scene', 'target': 'All Off'}})

        self.assertEqual(len(slot['label']), self.dial_lib.MAX_LABEL)

    def test_rubbish_in_the_file_becomes_empty_slots_not_an_error(self):
        dial = self.dial_lib.normalise(['nonsense', None, 42,
                                        {'step': {'kind': 'wibble'}}])

        self.assertEqual(len(dial), 10)
        self.assertEqual(self.dial_lib.filled(dial), [])

    # -- what a button says ------------------------------------------------

    def test_a_slot_with_no_name_says_what_it_does(self):
        """So it works the moment it is filled, before anyone names it."""
        slot = self.dial_lib.normalise_slot(
            {'step': {'kind': 'scene', 'target': 'All Off'}})

        self.assertEqual(self.dial_lib.label_for(slot), 'Scene: All Off')

    def test_a_named_slot_says_its_name(self):
        slot = self.dial_lib.normalise_slot(
            {'label': 'Lights out', 'step': {'kind': 'scene',
                                             'target': 'All Off'}})

        self.assertEqual(self.dial_lib.label_for(slot), 'Lights out')

    def test_a_device_slot_is_named_by_the_device_not_its_id(self):
        app = self.app()
        app._dial = self.dial_lib.normalise([
            {'step': {'kind': 'power', 'driver': 'tuya',
                      'target': 'WP9ABC#1', 'action': 'off'}}])

        self.assertEqual(app.dial_label(app.dial[0]), 'Office Plug: Off')

    def test_an_empty_slot_has_nothing_to_say(self):
        self.assertEqual(self.dial_lib.label_for(self.dial_lib.empty_slot()),
                         '')

    def test_the_menu_row_counts_what_is_set(self):
        dial = self.dial_lib.normalise([
            {'step': {'kind': 'scene', 'target': 'All Off'}}])

        self.assertEqual(self.dial_lib.describe(dial), '1 of 10 set')
        self.assertEqual(self.dial_lib.describe(self.dial_lib.normalise([])),
                         'nothing set yet')

    def test_the_numbers_stay_put_when_a_slot_is_cleared(self):
        """A thumb learns a position, so position three stays position three."""
        dial = self.dial_lib.normalise([
            {'step': {'kind': 'scene', 'target': 'All Off'}},
            {'step': {'kind': 'power', 'target': 'Office Plug',
                      'action': 'on'}},
            {'step': {'kind': 'lock', 'target': 'Front Door'}},
        ])
        dial[1] = self.dial_lib.empty_slot()

        self.assertEqual([number for number, _s in self.dial_lib.filled(dial)],
                         [1, 3])

    # -- moving them about --------------------------------------------------

    def three_set(self):
        return self.dial_lib.normalise([
            {'label': 'One', 'step': {'kind': 'scene', 'target': 'All Off'}},
            {'label': 'Two', 'step': {'kind': 'lock', 'target': 'Front Door'}},
            {'label': 'Three', 'step': {'kind': 'power', 'driver': 'tuya',
                                        'target': 'WP9ABC#1',
                                        'action': 'on'}},
        ])

    def names(self, dial):
        return [slot['label'] for slot in dial]

    def test_a_slot_moved_up_pulls_the_others_down(self):
        moved = self.dial_lib.move(self.three_set(), 2, 0)

        self.assertEqual(self.names(moved)[:3], ['Three', 'One', 'Two'])

    def test_a_slot_moved_down_pulls_the_others_up(self):
        moved = self.dial_lib.move(self.three_set(), 0, 2)

        self.assertEqual(self.names(moved)[:3], ['Two', 'Three', 'One'])

    def test_moving_never_changes_how_many_slots_there_are(self):
        """As many before as after, however far a slot travels."""
        last = self.dial_lib.SLOT_COUNT - 1
        moved = self.dial_lib.move(self.three_set(), 0, last)

        self.assertEqual(len(moved), self.dial_lib.SLOT_COUNT)
        self.assertEqual(moved[last]['label'], 'One',
                         'a slot can travel the whole length of the dial')

    def test_a_slot_can_be_moved_into_an_empty_position(self):
        """Which is how a dial with a gap at the top gets reordered at all."""
        moved = self.dial_lib.move(self.three_set(), 1, 5)

        self.assertEqual(self.names(moved)[:6],
                         ['One', 'Three', '', '', '', 'Two'])

    def test_a_move_that_goes_nowhere_gives_back_what_it_was_given(self):
        dial = self.three_set()

        for frm, to in ((0, 0), (-1, 2), (0, 99), (99, 0), (2, -5)):
            self.assertEqual(self.names(self.dial_lib.move(dial, frm, to)),
                             self.names(dial),
                             'move(%r, %r) changed something' % (frm, to))

    def test_moving_leaves_the_original_alone(self):
        """So a caller that backs out of the move still has what it had."""
        dial = self.three_set()

        self.dial_lib.move(dial, 0, 4)

        self.assertEqual(self.names(dial)[:3], ['One', 'Two', 'Three'])

    def test_what_a_slot_holds_travels_with_it(self):
        """Not just its name -- the step is the whole point of the slot."""
        moved = self.dial_lib.move(self.three_set(), 2, 0)

        self.assertEqual(moved[0]['step']['kind'], 'power')
        self.assertEqual(moved[0]['step']['target'], 'WP9ABC#1')

    def test_a_reordered_dial_survives_being_saved(self):
        app = self.app()
        app.save_dial(self.dial_lib.move(self.three_set(), 2, 0))

        from paragon_home import ParagonHome

        self.assertEqual(self.names(ParagonHome().dial)[:3],
                         ['Three', 'One', 'Two'])

    def test_the_moved_slot_is_what_the_new_number_now_presses(self):
        """The whole point: the numbers are positions, not identities."""
        app = self.app()
        app.save_dial(self.dial_lib.move(self.three_set(), 2, 0))

        app.run_dial_slot(1, announce=False)

        self.assertEqual([c[:3] for c in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True)])

    def test_a_move_made_in_the_menus_is_saved(self):
        """The move screen is where the reordering actually happens.

        move() being right is not the same as the menus calling it and keeping
        the answer -- a reorder that vanished on the next visit would look like
        the move never worked.
        """
        import gui

        app = self.app()
        app.save_dial(self.three_set())
        panel = gui.ControlPanel(app)
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.append(0)      # move slot 3 to the top

        panel._move_dial_slot(2)

        from paragon_home import ParagonHome
        self.assertEqual(self.names(ParagonHome().dial)[:3],
                         ['Three', 'One', 'Two'])

    def test_backing_out_of_the_move_screen_changes_nothing(self):
        import gui

        app = self.app()
        app.save_dial(self.three_set())
        panel = gui.ControlPanel(app)

        for answer in (-1, 2):              # backed out, and "move it to itself"
            xbmcgui.reset()
            xbmcgui.SELECT_QUEUE.append(answer)
            panel._move_dial_slot(2)

            from paragon_home import ParagonHome
            self.assertEqual(self.names(ParagonHome().dial)[:3],
                             ['One', 'Two', 'Three'],
                             'answering %r moved something' % answer)

    def test_the_move_screen_marks_the_slot_being_moved(self):
        """"Above the bedtime one" is the question; "position 6" is not."""
        import gui

        app = self.app()
        app._dial = self.three_set()
        panel = gui.ControlPanel(app)

        labels = panel._dial_labels(app.dial)

        self.assertEqual(labels[0], '1.  One')
        self.assertEqual(labels[3], '4.  Empty',
                         'empty slots are where a slot can be moved to')
        self.assertEqual(len(labels), self.dial_lib.SLOT_COUNT)

    # -- pressing one ------------------------------------------------------

    def test_pressing_a_slot_does_what_it_holds(self):
        app = self.app()
        app._dial = self.dial_lib.normalise([
            {'step': {'kind': 'power', 'driver': 'tuya',
                      'target': 'WP9ABC#1', 'action': 'off'}}])

        self.assertTrue(app.run_dial_slot(1, announce=False))
        self.assertEqual([c[:3] for c in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)])

    def test_pressing_an_empty_slot_does_nothing_and_says_nothing(self):
        """Not even a notification. An empty slot is not a failed one.

        Without the guard it would reach the sequence engine, which would
        correctly find no steps and say so -- "Speed dial has no steps yet" is
        an answer to a question nobody asked.
        """
        app = self.app()
        xbmcgui.reset()

        self.assertFalse(app.run_dial_slot(4, announce=True))

        self.assertEqual(self.recorder.calls, [])
        self.assertEqual(xbmcgui.NOTIFICATIONS, [])

    def test_slot_zero_does_not_run_the_last_slot(self):
        """Python counts from the other end; a dial does not have a slot 0.

        The only slot filled is the last one, so dial[0 - 1] is the one thing
        that would fire if the guard went.
        """
        app = self.app()
        app._dial = self.dial_lib.normalise(
            [{'step': None}] * (self.dial_lib.SLOT_COUNT - 1)
            + [{'step': {'kind': 'power', 'driver': 'tuya',
                         'target': 'WP9ABC#1', 'action': 'off'}}])

        self.assertFalse(app.run_dial_slot(0, announce=False))
        self.assertEqual(self.recorder.calls, [],
                         'slot 0 reached the last slot')

    def test_a_slot_number_past_the_last_one_is_refused(self):
        """One past the end included: the off-by-one is the whole risk here."""
        app = self.app()

        for number in (0, -1, self.dial_lib.SLOT_COUNT + 1, 99):
            self.assertFalse(app.run_dial_slot(number, announce=False),
                             'slot %r ran' % number)

    def test_a_slot_holding_a_sequence_runs_the_whole_sequence(self):
        """Through expand, like anywhere else -- not a second way of running one."""
        import sequences as sequence_lib

        app = self.app()
        app._sequences = [sequence_lib.make_sequence('Wind Down', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#1',
             'action': 'off'},
            {'kind': 'lock', 'driver': 'switchbot', 'target': 'Front Door'},
        ])]
        app._dial = self.dial_lib.normalise([
            {'step': {'kind': 'sequence', 'target': 'Wind Down'}}])

        app.run_dial_slot(1, announce=False)

        self.assertEqual([c[:2] for c in self.recorder.calls],
                         [('turn', 'WP9ABC#1'), ('lock', 'LK1')])

    def test_a_slot_that_unlocks_is_gated_like_everything_else(self):
        """A dial press must not be a way round the box's permission."""
        app = self.app()
        opened = []

        def _unlock(device):
            raise ControlError('Unlocking is switched off on this box.')
        self.recorder.unlock = _unlock
        app._dial = self.dial_lib.normalise([
            {'step': {'kind': 'unlock', 'driver': 'switchbot',
                      'target': 'Front Door'}}])

        app.run_dial_slot(1, announce=False)

        self.assertEqual(opened, [])
        self.assertEqual(self.recorder.calls, [])

    def test_a_slot_survives_being_saved_and_read_back(self):
        app = self.app()
        dial = self.dial_lib.normalise([
            {'label': 'Plugs', 'step': {'kind': 'power', 'driver': 'tuya',
                                        'target': 'WP9ABC#1',
                                        'action': 'off'}}])
        app.save_dial(dial)

        from paragon_home import ParagonHome
        after_restart = ParagonHome()

        self.assertEqual(after_restart.dial[0]['label'], 'Plugs')
        self.assertTrue(self.dial_lib.is_filled(after_restart.dial[0]))

    def test_a_satellite_keeps_the_master_dial_rather_than_its_own(self):
        """Eight buttons disagreeing with the menus above them is worse than none."""
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        xbmcaddon.SETTINGS['master_ip'] = '10.0.0.1'
        app = self.app()

        saved = app.save_dial(self.dial_lib.normalise([
            {'step': {'kind': 'scene', 'target': 'All Off'}}]))

        self.assertFalse(saved)
        xbmcaddon.reset()


class TestThePhraseBook(unittest.TestCase):
    """A list of phrases somebody wrote down, and nothing cleverer.

    "Make me a coffee" runs barista because it says so in a file. "I'm
    thirsty" does nothing, on purpose: a closed list is a list that can be
    read back, so the answer to "why did that happen" is always a line
    somebody put there.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'voice',
                     'speeddial', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import voice

        self.voice = voice

    def tearDown(self):
        clean_profile()

    def book(self, *entries):
        return self.voice.normalise_book(list(entries))

    def coffee(self, *phrases):
        return {'phrases': list(phrases),
                'step': {'kind': 'sequence', 'target': 'barista'}}

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {CAP_POWER, CAP_LOCK,
                                                CAP_UNLOCK, CAP_STATE}
        self.recorder.lock = lambda d: self.recorder.calls.append(
            ('lock', d.device_id))
        self.recorder.unlock = lambda d: self.recorder.calls.append(
            ('unlock', d.device_id))
        app.controller = self.recorder
        app._devices = [
            Device('WP9ABC#1', name='Coffee Maker', driver='tuya', lan=True,
                   native_id='wp9abc'),
            Device('LK1', name='Front Door', driver='switchbot',
                   model='Lock Vision', cloud=True),
        ]
        app._scenes = [scene_lib.make_scene('All Off',
                                            power=scene_lib.POWER_OFF)]
        app._sequences = []
        return app

    # -- what counts as the same phrase ------------------------------------

    def test_case_punctuation_and_spacing_are_not_different_phrases(self):
        """All three are decisions a recogniser makes and a person does not."""
        book = self.book(self.coffee('make me a coffee'))

        for said in ('Make me a coffee', 'make me a coffee.',
                     '  MAKE  me a coffee!! ', 'Make, me a coffee'):
            self.assertIsNotNone(self.voice.match(book, said),
                                 '%r did not match' % said)

    def test_politeness_at_either_end_is_not_part_of_the_phrase(self):
        book = self.book(self.coffee('make me a coffee'))

        for said in ('make me a coffee please', 'please make me a coffee',
                     'make me a coffee thanks'):
            self.assertIsNotNone(self.voice.match(book, said),
                                 '%r did not match' % said)

    def test_politeness_inside_a_phrase_is_left_alone(self):
        """"Say please now" keeps its please; the word is filler only at the ends.

        Asserted on normalise itself rather than through a match. Through a
        match, a version that stripped the word everywhere would still match a
        phrase against itself -- both sides mangled the same way -- and the
        test would pass while the phrase book quietly answered to the wrong
        words.
        """
        self.assertEqual(self.voice.normalise('say please now'),
                         'say please now')
        self.assertEqual(self.voice.normalise('Please, say please now!'),
                         'say please now')

    def test_nothing_is_matched_by_being_close(self):
        """The whole design: no nearest match, and no part of one.

        A house that acts on an approximation of what it heard does something
        nobody asked for, and the way you find that out is the time it was the
        door.
        """
        book = self.book(self.coffee('make me a coffee'))

        for said in ("I'm thirsty", 'coffee', 'make me a coffee now',
                     'could you make me a coffee', 'make'):
            self.assertIsNone(self.voice.match(book, said),
                              '%r matched something' % said)

    def test_an_empty_phrase_matches_nothing_rather_than_everything(self):
        book = self.book(self.coffee('make me a coffee'))

        for said in ('', '   ', '...', None, 'please'):
            self.assertIsNone(self.voice.match(book, said),
                              '%r matched' % said)

    # -- the book ----------------------------------------------------------

    def test_several_ways_of_asking_reach_one_action(self):
        """Aliases are the trick that makes an exact match usable at all."""
        book = self.book(self.coffee('make me a coffee', 'make coffee',
                                     'start the coffee'))

        self.assertEqual(len(book), 1)
        for said in ('make me a coffee', 'make coffee', 'start the coffee'):
            self.assertEqual(self.voice.match(book, said)['step']['target'],
                             'barista')

    def test_a_phrase_with_nothing_behind_it_is_not_kept(self):
        """It would be a phrase the house appears to know and then ignores."""
        book = self.book({'phrases': ['do the thing'], 'step': None})

        self.assertEqual(book, [])

    def test_an_action_nobody_can_ask_for_is_not_kept(self):
        book = self.book({'phrases': [],
                          'step': {'kind': 'scene', 'target': 'All Off'}})

        self.assertEqual(book, [])

    def test_one_entry_needs_both_halves_to_survive_on_its_own(self):
        """normalise_entry promises this, so it is held to it directly.

        Through normalise_book both halves look tested, because the book drops
        an entry with no phrases for its own reasons. Each is the other's
        alibi there; here neither has one.
        """
        scene = {'kind': 'scene', 'target': 'All Off'}

        self.assertIsNone(self.voice.normalise_entry({'phrases': [],
                                                      'step': scene}))
        self.assertIsNone(self.voice.normalise_entry({'phrases': ['lights out'],
                                                      'step': None}))
        self.assertIsNotNone(self.voice.normalise_entry(
            {'phrases': ['lights out'], 'step': scene}))

    def test_a_phrase_claimed_twice_belongs_to_the_first_that_claimed_it(self):
        """Decided by the file, once, so every box agrees on what fires."""
        book = self.book(
            self.coffee('make me a coffee'),
            {'phrases': ['make me a coffee', 'lights out'],
             'step': {'kind': 'scene', 'target': 'All Off'}})

        self.assertEqual(self.voice.match(book, 'make me a coffee')['step'
                                                                    ]['target'],
                         'barista')
        # The loser keeps its other phrases rather than vanishing.
        self.assertEqual(self.voice.match(book, 'lights out')['step']['target'],
                         'All Off')

    def test_an_entry_left_with_no_phrases_of_its_own_is_dropped(self):
        book = self.book(self.coffee('make me a coffee'),
                         self.coffee('Make me a coffee'))

        self.assertEqual(len(book), 1)

    def test_rubbish_in_the_file_is_ignored_rather_than_believed(self):
        book = self.voice.normalise_book(
            ['nonsense', None, 42, {'phrases': 'make coffee',
                                    'step': {'kind': 'sequence',
                                             'target': 'barista'}}])

        self.assertEqual(len(book), 1, 'a bare string phrase was refused')
        self.assertEqual(book[0]['phrases'], ['make coffee'])

    def test_the_menu_row_counts_phrases_and_actions_apart(self):
        """Three ways to ask for two things is not three things."""
        self.assertEqual(self.voice.describe([]), 'nothing said yet')
        self.assertEqual(
            self.voice.describe(self.book(self.coffee('a', 'b'))),
            '2 phrases, 1 action')
        self.assertEqual(
            self.voice.describe(self.book(self.coffee('a'))), '1 phrase')

    # -- doing what was said -----------------------------------------------

    def test_a_known_phrase_runs_what_it_was_taught(self):
        app = self.app()
        app._phrases = self.book(
            {'phrases': ['lights out'],
             'step': {'kind': 'power', 'driver': 'tuya',
                      'target': 'Coffee Maker', 'action': 'off'}})

        ran, message = app.run_phrase('Lights out!', announce=False)

        self.assertTrue(ran)
        self.assertEqual([c[:3] for c in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)])
        self.assertIn('Coffee Maker', message)

    def test_a_phrase_holding_a_sequence_runs_it_under_its_own_name(self):
        """The same rule the speed dial needed, and for the same reason.

        A long pause is written down by name, so a phrase that ran a sequence
        under the words somebody said would lose everything after the pause.
        """
        import sequences as sequence_lib

        app = self.app()
        app._sequences = [sequence_lib.make_sequence('barista', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'on', 'pause': 720},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'off'}])]
        app._phrases = self.book(self.coffee('make me a coffee'))

        app.run_phrase('make me a coffee', announce=False,
                       sleep_func=lambda seconds: None)

        self.assertIsNotNone(app.pending_for('barista'),
                             'the wait was filed under something else')
        self.assertEqual([e['name'] for e in app.pending_sequences],
                         ['barista'])

    def test_an_unknown_phrase_does_nothing_and_says_so(self):
        app = self.app()
        app._phrases = self.book(self.coffee('make me a coffee'))

        ran, message = app.run_phrase("I'm thirsty", announce=False)

        self.assertFalse(ran)
        self.assertEqual(self.recorder.calls, [])
        self.assertIn('thirsty', message)

    def test_an_unknown_phrase_is_written_down_to_be_taught_later(self):
        """The list that makes the book converge on what is really said."""
        app = self.app()
        app._phrases = self.book(self.coffee('make me a coffee'))

        app.run_phrase('make me one coffee', announce=False, now=1000.0)

        self.assertEqual([e['text'] for e in app.unheard],
                         ['make me one coffee'])

    def test_a_miss_said_again_is_counted_not_listed_twice(self):
        """Said once it was a slip; said five times it is a phrase to add."""
        app = self.app()
        app._phrases = []

        for _ in range(3):
            app.run_phrase('make me one coffee', announce=False, now=1000.0)

        self.assertEqual(len(app.unheard), 1)
        self.assertEqual(app.unheard[0]['count'], 3)

    def test_the_newest_miss_comes_first(self):
        app = self.app()
        app._phrases = []

        app.run_phrase('one', announce=False, now=1000.0)
        app.run_phrase('two', announce=False, now=1001.0)

        self.assertEqual([e['text'] for e in app.unheard], ['two', 'one'])

    def test_the_misses_do_not_grow_without_bound(self):
        app = self.app()
        app._phrases = []

        for number in range(self.voice.MAX_UNHEARD + 10):
            app.run_phrase('phrase number %d' % number, announce=False,
                           now=1000.0 + number)

        self.assertEqual(len(app.unheard), self.voice.MAX_UNHEARD)

    def test_a_known_phrase_is_not_written_down_as_a_miss(self):
        app = self.app()
        app._phrases = self.book(
            {'phrases': ['lights out'],
             'step': {'kind': 'scene', 'target': 'All Off'}})

        app.run_phrase('lights out', announce=False)

        self.assertEqual(app.unheard, [])

    def test_a_miss_survives_the_session_that_heard_it(self):
        """Whatever is listening writes these from its own interpreter."""
        from paragon_home import ParagonHome

        app = self.app()
        app._phrases = []
        app.run_phrase('make me one coffee', announce=False, now=1000.0)

        self.assertEqual([e['text'] for e in ParagonHome().unheard],
                         ['make me one coffee'])

    # -- the door ----------------------------------------------------------

    def test_a_phrase_will_not_unlock_a_door(self):
        """A phrase is not a PIN: anyone within earshot is authenticated.

        Tested apart from the picker refusing to offer it, because two guards
        covering each other is two guards neither of which is tested. This one
        is the guard that holds for a file edited by hand or copied from
        another box.
        """
        app = self.app()
        app._phrases = self.book(
            {'phrases': ['open the front door'],
             'step': {'kind': 'unlock', 'driver': 'switchbot',
                      'target': 'Front Door'}})

        ran, message = app.run_phrase('open the front door', announce=False)

        self.assertFalse(ran)
        self.assertEqual(self.recorder.calls, [], 'the door was opened')
        self.assertIn('unlock', message.lower())

    def test_a_phrase_may_still_lock_a_door(self):
        """Refusing both would be safety theatre: locking harms nobody."""
        app = self.app()
        app._phrases = self.book(
            {'phrases': ['lock up'],
             'step': {'kind': 'lock', 'driver': 'switchbot',
                      'target': 'Front Door'}})

        ran, _message = app.run_phrase('lock up', announce=False)

        self.assertTrue(ran)
        self.assertEqual(self.recorder.calls, [('lock', 'LK1')])

    def test_the_picker_does_not_offer_unlocking_either(self):
        """The other guard, tested on its own for the same reason."""
        import gui

        app = self.app()
        panel = gui.ControlPanel(app)
        panel._step_device = lambda driver_id: {
            'kind': 'unlock', 'driver': 'switchbot', 'target': 'Front Door'}
        xbmcgui.SELECT_QUEUE.append(1)      # a driver, whichever it is

        self.assertIsNone(panel._pick_phrase_step('does what'))


class FakeSpeaker(object):
    """A Paragon speaker Pi, in-process: answers the hello, lists, plays.

    Speaks the same wire format as tools/paragon_speaker.py so the transport
    is exercised for real, on loopback, without a subprocess. What it "plays"
    is recorded rather than heard.
    """

    def __init__(self, name='Kitchen Speaker', device_id='AA:BB:CC:DD:EE:01',
                 clips=None, answer_hello=True):
        import speaker_lan

        self.name = name
        self.device_id = device_id
        self.clips = list(clips if clips is not None else
                          ['hardboiled complete', 'goodnight'])
        self.answer_hello = answer_hello
        self.played = []
        self.hellos = 0
        self.refuse_play = False
        # What is "playing" now, so a play or a stop can say what it ended.
        self.playing = None
        self.stops = 0
        # A 200 with this body instead of {"ok": true, ...} on /stop.
        self.stop_answer = None
        # How many hellos to ignore before answering: a Pi busy playing
        # something misses a datagram, and the search must not give up.
        self.miss_hellos = 0
        # A 200 with this body instead of {"ok": true}, for holding the
        # transport to its contract rather than to this fake's good manners.
        self.play_answer = None
        self.pause_answer = None
        # The player half: whether pause and volume work on this one (mpv
        # or not), and what it would report.
        self.controls = True
        self.volume = 100
        self.paused = False
        self.elapsed = 12.0
        self.duration = 180.0
        self.volumes = []
        # The songs folder. None is a Pi on the older script, which sends no
        # "songs" and reads a shuffle as a play with no clip named. A list
        # is the newer one; a shuffle takes them in turn, so a test knows
        # which it will get.
        self.songs = None
        self.shuffles = []
        # The queue: False is a Pi on a script older than it, which answers
        # /queue as a path it has never heard of.
        self.can_queue = True
        self.queued = []
        # Every /queue that arrived, accepted or not.
        self.queue_requests = 0
        # The hello: with the lists in it, as the older script sends, or
        # saying to fetch them from /clips, as the newer one does. And a
        # /clips that fails, for a beacon found but unable to list.
        self.lists_in_hello = True
        self.clips_fail = False
        self.clips_asked = 0

        speaker = self

        class _Handler(BaseHTTPRequestHandler):
            def _send(self, code, payload):
                body = json.dumps(payload).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == '/clips':
                    speaker.clips_asked += 1
                    if speaker.clips_fail:
                        self._send(500, {'error': 'disk trouble'})
                    else:
                        self._send(200, speaker.listing())
                elif self.path == '/status':
                    playing = speaker.playing
                    self._send(200, {
                        'playing': playing,
                        'paused': speaker.paused if playing else False,
                        'elapsed': speaker.elapsed if playing else None,
                        'duration': speaker.duration if playing else None,
                        'volume': speaker.volume,
                        'controls': speaker.controls})
                else:
                    self._send(404, {'error': 'no such path'})

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length).decode('utf-8')
                                  or '{}')
                name = body.get('clip')
                if self.path == '/queue':
                    speaker.queue_requests += 1
                    if not speaker.can_queue:
                        self._send(404, {'error': 'no such path'})
                        return
                    if body.get('shuffle') is True:
                        name = (speaker.songs or [None])[0]
                    if name not in speaker.listing()['clips']:
                        self._send(404, {'ok': False,
                                         'error': 'no clip called "%s"'
                                                  % name})
                        return
                    speaker.queued.append((name, body.get('volume')))
                    self._send(200, {'ok': True, 'error': '',
                                     'playing': name, 'started': False})
                    return
                if self.path == '/play' and body.get('shuffle') is True:
                    if speaker.songs is None:
                        self._send(400, {'error': 'no clip named'})
                        return
                    if not speaker.songs:
                        self._send(404, {'ok': False,
                                         'error': 'no songs in /songs'})
                        return
                    name = speaker.songs[len(speaker.shuffles)
                                         % len(speaker.songs)]
                    speaker.shuffles.append(name)
                    stopped, speaker.playing = speaker.playing, name
                    speaker.played.append(name)
                    self._send(200, {'ok': True, 'error': '',
                                     'stopped': stopped, 'playing': name})
                    return
                if self.path in ('/pause', '/resume'):
                    if speaker.pause_answer is not None:
                        self._send(200, speaker.pause_answer)
                    elif not speaker.controls:
                        self._send(409, {'ok': False,
                                         'error': 'this beacon cannot pause: '
                                                  'install mpv'})
                    elif speaker.playing is None:
                        self._send(409, {'ok': False,
                                         'error': 'nothing is playing'})
                    else:
                        speaker.paused = self.path == '/pause'
                        self._send(200, {'ok': True,
                                         'paused': speaker.paused})
                    return
                if self.path == '/volume':
                    if not speaker.controls:
                        self._send(409, {'ok': False,
                                         'error': 'this beacon has no volume '
                                                  'control: install mpv'})
                        return
                    # As it came, unclamped: the driver clamps before the
                    # wire, and a fake that clamped too would cover for a
                    # driver that stopped.
                    try:
                        volume = int(body.get('volume'))
                    except (TypeError, ValueError):
                        self._send(400, {'ok': False, 'error': 'volume?'})
                        return
                    speaker.volume = volume
                    speaker.volumes.append(volume)
                    self._send(200, {'ok': True, 'volume': volume})
                    return
                if self.path == '/stop' and speaker.stop_answer is not None:
                    self._send(200, speaker.stop_answer)
                elif self.path == '/stop':
                    speaker.stops += 1
                    stopped, speaker.playing = speaker.playing, None
                    self._send(200, {'ok': True, 'stopped': stopped})
                elif self.path != '/play':
                    self._send(404, {'error': 'no such path'})
                elif speaker.play_answer is not None:
                    self._send(200, speaker.play_answer)
                elif speaker.refuse_play:
                    self._send(503, {'ok': False,
                                     'error': 'nothing installed can play it'})
                elif name not in speaker.listing()['clips']:
                    self._send(404, {'ok': False,
                                     'error': 'no clip called "%s"' % name})
                else:
                    stopped, speaker.playing = speaker.playing, name
                    speaker.played.append(name)
                    self._send(200, {'ok': True, 'error': '',
                                     'stopped': stopped})

            def log_message(self, fmt, *args):
                pass

        self.http = HTTPServer(('127.0.0.1', 0), _Handler)
        self.port = self.http.server_address[1]
        self.http_thread = threading.Thread(target=self.http.serve_forever)
        self.http_thread.daemon = True
        self.http_thread.start()

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.discovery_port = self.sock.getsockname()[1]
        self.sock.settimeout(0.2)
        self.running = True
        self.udp_thread = threading.Thread(target=self._serve_hello)
        self.udp_thread.daemon = True
        self.udp_thread.start()
        self.HELLO = speaker_lan.HELLO

    def listing(self):
        """What /clips and the hello say: every name, and which are songs."""
        said = {'clips': list(self.clips) + list(self.songs or [])}
        if self.songs is not None:
            said['songs'] = list(self.songs)
        return said

    def _serve_hello(self):
        while self.running:
            try:
                data, sender = self.sock.recvfrom(4096)
            except socket.error:
                continue
            if data.strip() != self.HELLO:
                continue
            self.hellos += 1
            if not self.answer_hello:
                continue
            if self.miss_hellos > 0:
                self.miss_hellos -= 1
                continue
            hello = {'paragon': 'speaker', 'id': self.device_id,
                     'name': self.name, 'port': self.port}
            if self.lists_in_hello:
                hello.update(self.listing())
            else:
                hello['listing'] = 'http'
            reply = json.dumps(hello)
            try:
                self.sock.sendto(reply.encode('utf-8'), sender)
            except socket.error:
                pass

    def close(self):
        self.running = False
        self.udp_thread.join(2.0)
        self.sock.close()
        self.http.shutdown()
        self.http.server_close()
        self.http_thread.join(2.0)


class TestTheSpeaker(unittest.TestCase):
    """A speaker is a blaster that emits sound.

    No state, nothing to switch, a set of named things it can emit and a step
    that says "emit this one on that device". So it claims the capability the
    blaster claims, and its clips are its commands -- which is what lets the
    step picker, the sequence editor, the speed dial, a phrase and the
    last-run record all work on it without knowing that it is one.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        # Not 'devices': the driver raises devices.ControlError, and this
        # module imported that class at the top. Reloading devices here would
        # make the driver raise a second, unrelated ControlError class that
        # every assertRaises below fails to recognise.
        for name in ('addon_utils', 'paragon_home', 'speaker_driver',
                     'speaker_lan', 'hub', 'gui', 'satellite'):
            if name in sys.modules:
                del sys.modules[name]
        self.pi = FakeSpeaker()
        self.addCleanup(self.pi.close)
        import speaker_lan

        self.lan = speaker_lan

    def tearDown(self):
        clean_profile()

    def transport(self):
        return self.lan.SpeakerTransport(bind_address='127.0.0.1',
                                         timeout=2.0)

    def driver(self, clips=None):
        """The driver, discovering on loopback rather than by broadcast."""
        from speaker_driver import SpeakerDriver

        transport = self.transport()
        targets = [('127.0.0.1', self.pi.discovery_port)]
        real = transport.discover
        transport.discover = lambda timeout=3.0: real(timeout=min(timeout, 0.6),
                                                     targets=targets)
        self.saved = []
        return SpeakerDriver(transport=transport,
                             clips=clips if clips is not None else {},
                             save_clips=lambda: self.saved.append(True))

    def device(self, clips=None):
        return Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': self.pi.port})

    # -- discovery ---------------------------------------------------------

    def test_a_search_finds_the_speaker_with_its_name_and_its_clips(self):
        driver = self.driver()

        devices, warnings = driver.discover(timeout=0.6)

        self.assertEqual(warnings, [])
        self.assertEqual([d.name for d in devices], ['Kitchen Speaker'])
        self.assertEqual(devices[0].device_id, 'AA:BB:CC:DD:EE:01')
        self.assertEqual(devices[0].driver, 'speaker')
        self.assertEqual(devices[0].driver_data.get('port'), self.pi.port,
                         'the command port did not travel with the device')
        self.assertEqual(driver.commands(devices[0]),
                         ['Stop', 'hardboiled complete', 'goodnight'])

    # -- songs -------------------------------------------------------------

    def test_a_newer_beacon_is_listed_over_http(self):
        self.pi.lists_in_hello = False
        self.pi.songs = ['Stargazer']
        driver = self.driver()

        devices, warnings = driver.discover(timeout=0.6)

        self.assertEqual(warnings, [])
        self.assertEqual(self.pi.clips_asked, 1)
        self.assertEqual(driver.commands(devices[0]),
                         ['Stop', 'Random song', 'hardboiled complete',
                          'goodnight', 'Stargazer'])
        self.assertEqual(driver.songs(devices[0]), ['Stargazer'])

    def test_an_older_beacon_is_not_asked_again(self):
        """Its hello already had the lists: one round trip is enough."""
        driver = self.driver()
        driver.discover(timeout=0.6)
        self.assertEqual(self.pi.clips_asked, 0)

    def test_a_beacon_that_cannot_list_keeps_what_it_had(self):
        """Found, and said so; its clips not wiped because one request
        failed -- a step naming a song must not stop working over it."""
        self.pi.lists_in_hello = False
        self.pi.clips_fail = True
        known = {self.pi.device_id: ['goodnight', 'Stargazer'],
                 '#songs': {self.pi.device_id: ['Stargazer']}}
        driver = self.driver(clips=known)

        devices, warnings = driver.discover(timeout=0.6)

        self.assertEqual([d.name for d in devices], ['Kitchen Speaker'])
        self.assertEqual(len(warnings), 1)
        self.assertIn('did not list its clips', warnings[0])
        self.assertEqual(driver.commands(devices[0]),
                         ['Stop', 'Random song', 'goodnight', 'Stargazer'])
        self.assertEqual(self.saved, [])

    def test_an_older_beacon_with_a_long_list_is_read_whole(self):
        """The older script sends every name in its hello. Five hundred
        songs is over 8 KB -- which the search used to cut short, and a
        hello cut short is not JSON."""
        self.pi.songs = ['Song number %03d with a longish name' % n
                         for n in range(500)]
        driver = self.driver()

        devices, warnings = driver.discover(timeout=0.6)

        self.assertEqual([d.name for d in devices], ['Kitchen Speaker'])
        self.assertEqual(len(driver.songs(devices[0])), 500)

    def test_a_beacon_with_songs_offers_a_random_one(self):
        """Stop, Random song, the phrases, then the songs -- and the songs
        written down apart, in the same file, for the card and satellites."""
        self.pi.songs = ['Stargazer', 'First Flight']
        driver = self.driver()

        devices, _warnings = driver.discover(timeout=0.6)

        self.assertEqual(driver.commands(devices[0]),
                         ['Stop', 'Random song', 'hardboiled complete',
                          'goodnight', 'Stargazer', 'First Flight'])
        self.assertEqual(driver.songs(devices[0]),
                         ['Stargazer', 'First Flight'])
        self.assertEqual(driver.clips['#songs'],
                         {self.pi.device_id: ['Stargazer', 'First Flight']})
        self.assertEqual(self.saved, [True])

    def test_no_songs_no_random_song(self):
        """A row that could only fail is not offered: an older Pi, or one
        with an empty songs folder."""
        for songs in (None, []):
            self.pi.songs = songs
            driver = self.driver()
            devices, _warnings = driver.discover(timeout=0.6)
            self.assertNotIn('Random song', driver.commands(devices[0]))
            self.assertEqual(driver.songs(devices[0]), [])

    def test_a_file_named_like_a_verb_does_not_shadow_it(self):
        self.pi.clips = ['Random song', 'goodnight']
        self.pi.songs = ['Random song', 'Stargazer']
        driver = self.driver()

        devices, _warnings = driver.discover(timeout=0.6)

        self.assertEqual(driver.commands(devices[0]),
                         ['Stop', 'Random song', 'goodnight', 'Stargazer'])
        self.assertEqual(driver.songs(devices[0]), ['Stargazer'])

    def test_random_song_asks_the_beacon_to_pick(self):
        """The Pi picks, from its folder as it is now -- a song copied on
        this morning is in the draw without a search."""
        self.pi.songs = ['Stargazer', 'First Flight']
        driver = self.driver()
        driver.discover(timeout=0.6)
        self.pi.songs.append('New Today')

        for _ in range(3):
            self.assertTrue(driver.send_command(self.device(), 'Random song'))

        self.assertEqual(self.pi.shuffles,
                         ['Stargazer', 'First Flight', 'New Today'])
        self.assertEqual(self.pi.playing, 'New Today')

    def test_random_song_on_an_older_pi_says_what_to_do(self):
        """It sends no songs, so Random song is not offered -- but a step
        written while it had them still names it."""
        self.pi.songs = None
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.send_command(self.device(), 'Random song')

        self.assertIn('Kitchen Speaker', str(caught.exception))
        self.assertIn('copy the new paragon_speaker.py', str(caught.exception))

    def test_random_song_with_an_empty_folder_says_so(self):
        self.pi.songs = []
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.send_command(self.device(), 'Random song')

        self.assertIn('no songs', str(caught.exception))
        self.assertNotIn('copy the new', str(caught.exception))

    def test_a_song_plays_by_name(self):
        self.pi.songs = ['Stargazer']
        driver = self.driver()
        driver.discover(timeout=0.6)

        driver.send_command(self.device(), 'Stargazer')

        self.assertEqual(self.pi.played, ['Stargazer'])

    def test_test_connection_counts_and_writes_down_the_songs(self):
        self.pi.songs = ['Stargazer']
        driver = self.driver()

        ok, message = driver.test_connection(self.device())

        self.assertTrue(ok)
        self.assertIn('2 clip(s) and 1 song(s)', message)
        self.assertEqual(driver.songs(self.device()), ['Stargazer'])
        self.assertEqual(self.saved, [True])

    def test_new_songs_alone_are_written_down(self):
        """Songs copied on, phrases unchanged: still a change worth saving,
        or the card and the satellites never hear of them."""
        self.pi.songs = ['Stargazer']
        driver = self.driver(clips={self.pi.device_id: [
            'hardboiled complete', 'goodnight', 'Stargazer']})

        driver.test_connection(self.device())

        self.assertEqual(self.saved, [True], 'the new songs were not saved')
        self.assertEqual(driver.songs(self.device()), ['Stargazer'])

    def test_a_clip_is_queued_with_its_volume(self):
        driver = self.driver()
        driver.discover(timeout=0.6)

        driver.queue_command(self.device(), 'goodnight', 25)

        self.assertEqual(self.pi.queued, [('goodnight', 25)])
        self.assertEqual(self.pi.played, [], 'queued, and played at once too')

    def test_a_random_song_is_queued_as_a_shuffle(self):
        self.pi.songs = ['Stargazer']
        driver = self.driver()
        driver.discover(timeout=0.6)

        driver.queue_command(self.device(), 'Random song')

        self.assertEqual(self.pi.queued, [('Stargazer', None)])

    def test_stop_and_an_unknown_clip_are_refused_before_the_wire(self):
        driver = self.driver()
        driver.discover(timeout=0.6)

        for name, why in (('Stop', 'cannot wait its turn'),
                          ('nope', 'no clip called "nope"')):
            with self.assertRaises(ControlError) as caught:
                driver.queue_command(self.device(), name)
            self.assertIn(why, str(caught.exception))
        # Refused here, not by the Pi: the Pi says the same words, and a
        # test that only read the words could not tell which one refused.
        self.assertEqual(self.pi.queue_requests, 0)

    def test_an_older_pi_says_to_update_rather_than_cutting_in(self):
        """Falling back to playing straight away would cut off exactly what
        the step was told to wait for."""
        self.pi.can_queue = False
        driver = self.driver()
        driver.discover(timeout=0.6)

        with self.assertRaises(ControlError) as caught:
            driver.queue_command(self.device(), 'goodnight')

        self.assertIn('copy the new paragon_speaker.py', str(caught.exception))
        self.assertEqual(self.pi.played, [])

    def test_the_hub_queues_only_on_a_player(self):
        from devices import build_hub

        hub = build_hub({'log_func': lambda m: None, 'speaker_clips': {},
                         'save_speaker_clips': lambda: None})
        blaster = Device('IR:01', name='Hall Blaster', driver='broadlink')

        with self.assertRaises(ControlError) as caught:
            hub.queue_command(blaster, 'TV Power')
        self.assertIn('does not play anything', str(caught.exception))

    def test_the_songs_travel_in_the_clip_file(self):
        """One file carries both, so a satellite copying it gets the songs
        and a reload picks them up."""
        from paragon_home import ParagonHome
        import addon_utils as utils

        app = ParagonHome()
        app.reload_changed()
        utils.write_json(app.CLIP_FILE, {
            'AA:BB': ['goodnight', 'Stargazer'],
            '#songs': {'AA:BB': ['Stargazer']}})
        app.reload_changed()
        beacon = Device('AA:BB', name='Kitchen', driver='speaker')

        self.assertEqual(app.controller.songs(beacon), ['Stargazer'])
        self.assertEqual(app.controller.commands(beacon),
                         ['Stop', 'Random song', 'goodnight', 'Stargazer'])

    def test_a_search_writes_the_clip_list_down(self):
        """So the menus can offer clips with no network call, and so that a
        satellite gets them with everything else."""
        driver = self.driver()

        driver.discover(timeout=0.6)

        self.assertEqual(self.saved, [True])
        self.assertEqual(driver.clips['AA:BB:CC:DD:EE:01'],
                         ['hardboiled complete', 'goodnight'])

    def test_a_file_dropped_on_the_pi_appears_after_the_next_search(self):
        """The whole point of the clip list living on the Pi."""
        driver = self.driver()
        driver.discover(timeout=0.6)
        self.saved[:] = []

        self.pi.clips.append('eggs are done')
        devices, _w = driver.discover(timeout=0.6)

        self.assertIn('eggs are done', driver.commands(devices[0]))
        self.assertEqual(self.saved, [True], 'the new clip was not saved')

    def test_a_search_that_changes_nothing_does_not_write(self):
        driver = self.driver()
        driver.discover(timeout=0.6)
        self.saved[:] = []

        driver.discover(timeout=0.6)

        self.assertEqual(self.saved, [])

    def test_a_search_that_finds_nothing_says_nothing_wrong(self):
        """Silence is not an error; a house without speakers is normal."""
        self.pi.answer_hello = False
        driver = self.driver()

        devices, warnings = driver.discover(timeout=0.4)

        self.assertEqual(devices, [])
        self.assertEqual(warnings, [])

    def test_a_pi_that_misses_the_first_hello_is_still_found(self):
        """UDP has no retransmission, so one hello is one chance. A Pi busy
        playing something misses a datagram; the search asks again."""
        self.pi.miss_hellos = 1
        driver = self.driver()

        devices, _w = driver.discover(timeout=0.9)

        self.assertEqual([d.name for d in devices], ['Kitchen Speaker'])
        self.assertGreaterEqual(self.pi.hellos, 2, 'the hello went out once')

    def test_only_a_speaker_s_reply_counts_as_a_speaker(self):
        """The discovery port is a broadcast port; other things answer."""
        for wrong in (b'not json', b'{"paragon": "toaster", "id": "X"}',
                      b'{"paragon": "speaker"}', b'[]', b'{"id": "X"}'):
            self.assertIsNone(self.lan.parse_hello(wrong, '10.0.0.5'),
                              '%r was taken for a speaker' % wrong)

    def test_a_reply_is_read_strictly_but_forgivingly(self):
        entry = self.lan.parse_hello(
            b'{"paragon": "speaker", "id": "aa:bb", "name": " Hall ",'
            b' "port": "9000", "clips": ["one", "", "one", 2, "two"]}',
            '10.0.0.5')

        self.assertEqual(entry['id'], 'AA:BB')
        self.assertEqual(entry['name'], 'Hall')
        self.assertEqual(entry['port'], 9000)
        self.assertEqual(entry['ip'], '10.0.0.5')
        self.assertEqual(entry['clips'], ['one', '2', 'two'])

    # -- playing -----------------------------------------------------------

    def test_a_clip_is_played_by_name(self):
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['hardboiled complete']})

        self.assertTrue(driver.send_command(self.device(),
                                            'hardboiled complete'))

        self.assertEqual(self.pi.played, ['hardboiled complete'])

    def test_a_clip_the_speaker_does_not_have_is_refused_by_name(self):
        """Before anything goes on the wire, and naming both halves.

        The Pi would refuse it too, as HTTP 404. This is what stands between
        a sequence and a message that was renamed on the Pi last week, and it
        says which clip on which speaker rather than a status code.
        """
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        with self.assertRaises(ControlError) as caught:
            driver.send_command(self.device(), 'hardboiled complete')

        self.assertIn('Kitchen Speaker', str(caught.exception))
        self.assertIn('hardboiled complete', str(caught.exception))
        self.assertEqual(self.pi.played, [], 'it went on the wire anyway')

    def test_a_speaker_that_cannot_play_says_so_in_its_own_words(self):
        """The Pi's reason reaches the last-run record, not a status code."""
        self.pi.refuse_play = True
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        with self.assertRaises(ControlError) as caught:
            driver.send_command(self.device(), 'goodnight')

        self.assertIn('nothing installed can play', str(caught.exception))
        self.assertIn('Kitchen Speaker', str(caught.exception))

    def test_a_200_that_does_not_say_ok_is_not_a_play(self):
        """The contract is {"ok": true}, not "anything with a 200 on it".
        Something else on the port -- a captive portal, a stale service --
        answering 200 must not be reported as a message delivered."""
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        for body in ([], {'ok': False, 'error': ''}, {'played': True}):
            self.pi.play_answer = body
            with self.assertRaises(ControlError, msg=repr(body)):
                driver.send_command(self.device(), 'goodnight')

    def test_a_speaker_that_is_off_fails_by_name(self):
        """An unplugged Pi fails the way an unplugged plug fails."""
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})
        gone = Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': _free_port()})

        with self.assertRaises(ControlError) as caught:
            driver.send_command(gone, 'goodnight')

        self.assertIn('Kitchen Speaker', str(caught.exception))
        self.assertEqual(self.pi.played, [])

    def test_playing_does_not_wait_for_the_clip_to_end(self):
        """That is what a pause on the step is for."""
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        started = time.time()
        driver.send_command(self.device(), 'goodnight')

        self.assertLess(time.time() - started, 1.0)

    def test_a_speaker_claims_commands_playback_and_state(self):
        """Commands, so the step picker takes it; playback, so the Beacons
        tab does; state, so it says what it is playing -- and so a beacon
        that gave no reading is looked for. No power: nothing is a switch."""
        from devices import CAP_PLAYBACK

        driver = self.driver()
        caps = driver.capabilities(self.device())

        self.assertEqual(caps, set([CAP_COMMANDS, CAP_STATE, CAP_PLAYBACK]))

    def test_a_speaker_cannot_be_switched(self):
        driver = self.driver()

        for verb in (lambda: driver.turn(self.device(), True),
                     lambda: driver.set_brightness(self.device(), 50)):
            self.assertRaises(ControlError, verb)

    # -- the player half ---------------------------------------------------

    def hub(self):
        import hub as hub_mod

        driver = self.driver()
        blaster = FakeBlaster(devices=[Device('RM:01', name='Hall Blaster',
                                              driver='blaster')])
        return hub_mod.Hub(drivers=[driver, blaster]), driver

    def test_a_beacon_says_what_it_is_playing_and_how_far_in(self):
        driver = self.driver()
        self.pi.playing = 'goodnight'
        self.pi.paused = True
        self.pi.elapsed = 62.4
        self.pi.volume = 40

        state = driver.get_state(self.device())

        # This stand-in speaks the older script, which says nothing about
        # free space: None, not a guess.
        self.assertEqual(state, {'playing': 'goodnight', 'paused': True,
                                 'elapsed': 62.4, 'duration': 180.0,
                                 'volume': 40, 'controls': True,
                                 'free': None, 'queued': []})

    def test_a_silent_beacon_reports_silence_not_nothing(self):
        """Silence is a reading. None is a beacon that did not answer, and
        that is the one the hub goes looking for."""
        driver = self.driver()

        state = driver.get_state(self.device())

        self.assertEqual(state['playing'], None)
        self.assertEqual(state['paused'], False)
        self.assertIsNone(state['elapsed'])
        self.assertEqual(state['volume'], 100)

    def test_a_beacon_that_is_off_gives_no_reading(self):
        driver = self.driver()
        gone = Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': _free_port()})

        self.assertIsNone(driver.get_state(gone))

    def test_a_status_is_read_strictly(self):
        """Numbers as numbers: a position that is a string is a progress
        bar that does nothing."""
        self.assertEqual(
            self.lan.clean_status({'playing': ' goodnight ', 'paused': 1,
                                   'elapsed': '3.5', 'duration': 'x',
                                   'volume': '40.4', 'controls': 'yes'}),
            {'playing': 'goodnight', 'paused': True, 'elapsed': 3.5,
             'duration': None, 'volume': 40, 'controls': True,
             'free': None, 'queued': []})
        self.assertEqual(
            self.lan.clean_status({'playing': '', 'paused': True,
                                   'elapsed': 9, 'volume': None}),
            {'playing': None, 'paused': False, 'elapsed': None,
             'duration': None, 'volume': None, 'controls': False,
             'free': None, 'queued': []})
        self.assertIsNone(self.lan.clean_status(['not', 'a', 'dict']))

    def test_the_free_space_is_read_as_whole_bytes(self):
        """Room left on the Pi, for the card. None from an older script,
        and from anything that is not a count of bytes."""
        free = lambda value: self.lan.clean_status({'free': value})['free']
        self.assertEqual(free(25769803776), 25769803776)
        self.assertEqual(free('1024'), 1024)
        self.assertEqual(free(0), 0, 'a full card is a size, not no answer')
        for bad in (None, -1, 'lots', True, [1]):
            self.assertIsNone(free(bad), bad)
        self.assertIsNone(self.lan.clean_status({})['free'],
                          'an older script said something')

    def test_the_free_space_is_said_in_the_units_df_uses(self):
        """So the card and `df -h ~/aurora` agree when checked."""
        from devices import describe_free, describe_state

        gib = 1024 ** 3
        self.assertEqual(describe_free(24 * gib + gib // 2), '24 GB')
        self.assertEqual(describe_free(10 * gib), '10 GB')
        self.assertEqual(describe_free(int(3.46 * gib)), '3.5 GB')
        self.assertEqual(describe_free(gib), '1.0 GB')
        self.assertEqual(describe_free(512 * 1024 ** 2), '512 MB')
        self.assertEqual(describe_free(0), '0 MB')
        self.assertIn('Free space: 24 GB',
                      describe_state({'playing': None, 'free': 24 * gib}))
        self.assertFalse([line for line in
                          describe_state({'playing': None, 'free': None})
                          if 'Free' in line])

    def test_pause_and_resume_reach_the_beacon_through_the_hub(self):
        hub, _driver = self.hub()
        self.pi.playing = 'goodnight'

        self.assertTrue(hub.pause(self.device()))
        self.assertTrue(self.pi.paused)
        self.assertTrue(hub.resume(self.device()))
        self.assertFalse(self.pi.paused)

    def test_pausing_silence_says_so_by_name(self):
        hub, _driver = self.hub()

        with self.assertRaises(ControlError) as caught:
            hub.pause(self.device())

        self.assertIn('Kitchen Speaker', str(caught.exception))
        self.assertIn('nothing is playing', str(caught.exception))

    def test_a_200_that_does_not_say_ok_is_not_a_pause(self):
        hub, _driver = self.hub()
        self.pi.playing = 'goodnight'
        self.pi.pause_answer = {'error': 'no'}

        with self.assertRaises(ControlError) as caught:
            hub.pause(self.device())
        self.assertIn('did not pause', str(caught.exception))

    def test_a_beacon_without_mpv_says_what_to_install(self):
        hub, _driver = self.hub()
        self.pi.controls = False
        self.pi.playing = 'goodnight'

        with self.assertRaises(ControlError) as caught:
            hub.pause(self.device())
        self.assertIn('install mpv', str(caught.exception))
        with self.assertRaises(ControlError) as caught:
            hub.set_volume(self.device(), 40)
        self.assertIn('install mpv', str(caught.exception))
        self.assertFalse(_driver.get_state(self.device())['controls'])

    def test_the_volume_is_set_clamped_and_remembered(self):
        hub, _driver = self.hub()

        self.assertEqual(hub.set_volume(self.device(), 40), 40)
        self.assertEqual(hub.set_volume(self.device(), 140), 100)
        self.assertEqual(hub.set_volume(self.device(), -3), 0)
        self.assertEqual(hub.set_volume(self.device(), '55.6'), 56)

        self.assertEqual(self.pi.volumes, [40, 100, 0, 56])
        self.assertEqual(hub.last_told[self.pi.device_id]['volume'], 56)
        with self.assertRaises(ControlError):
            hub.set_volume(self.device(), 'loud')

    def test_a_blaster_is_refused_the_player_verbs_by_the_hub(self):
        """Refused in the Hub, by capability, so a blaster's driver never
        has to know the verbs exist."""
        hub, _driver = self.hub()
        blaster = Device('RM:01', name='Hall Blaster', driver='blaster')

        for verb in (lambda: hub.pause(blaster), lambda: hub.resume(blaster),
                     lambda: hub.set_volume(blaster, 50)):
            with self.assertRaises(ControlError) as caught:
                verb()
            self.assertIn('does not play anything', str(caught.exception))

    def test_a_dead_beacon_fails_the_player_verbs_by_name(self):
        hub, _driver = self.hub()
        gone = Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': _free_port()})

        for verb in (lambda: hub.pause(gone), lambda: hub.resume(gone),
                     lambda: hub.set_volume(gone, 50)):
            with self.assertRaises(ControlError) as caught:
                verb()
            self.assertIn('Kitchen Speaker', str(caught.exception))

    def test_a_beacon_that_gave_no_reading_is_looked_for(self):
        """Recorded at an address nothing answers on; found by the search
        at the one it has; read from there."""
        hub, _driver = self.hub()
        self.pi.playing = 'goodnight'
        moved = Device(self.pi.device_id, name='Kitchen Speaker',
                       driver='speaker', ip='127.0.0.1', lan=True,
                       driver_data={'port': _free_port()})
        # The search says the beacon is on 127.0.0.1, which is where the
        # stale entry already points; the port is what is wrong. So give
        # the entry a different address, and let the search correct both
        # the address and, through the entry's port, nothing else: what is
        # checked is that a beacon nobody could read is re-read after the
        # search, on the address the search gave.
        moved.ip = '127.0.0.2'
        moved.driver_data['port'] = self.pi.port

        states = hub.get_states([moved])

        self.assertEqual(moved.ip, '127.0.0.1')
        self.assertEqual(states[self.pi.device_id]['playing'], 'goodnight')

    def test_status_reads_as_words(self):
        from devices import describe_state

        self.assertEqual(
            describe_state({'playing': 'goodnight', 'paused': False,
                            'elapsed': 62.4, 'duration': 3725,
                            'volume': 40, 'controls': True}),
            ['Playing: goodnight (1:02 of 1:02:05)', 'Volume: 40%'])
        self.assertEqual(
            describe_state({'playing': 'goodnight', 'paused': True,
                            'elapsed': 5, 'duration': None,
                            'volume': None}),
            ['Paused: goodnight (0:05 in)'])
        self.assertEqual(describe_state({'playing': None, 'volume': 100}),
                         ['Silent', 'Volume: 100%'])

    # -- stopping ----------------------------------------------------------

    def test_stop_is_the_first_command_on_every_speaker(self):
        """A step, a dial slot and a phrase, like any clip -- and there even
        when the folder is empty, because a stop needs no clips."""
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        self.assertEqual(driver.commands(self.device()), [STOP, 'goodnight'])
        self.assertEqual(driver.commands(Device('NO:CLIPS', driver='speaker')),
                         [STOP])

    def test_stop_reaches_the_speaker_and_plays_nothing(self):
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})
        self.pi.playing = 'goodnight'

        self.assertTrue(driver.send_command(self.device(), STOP))

        self.assertEqual(self.pi.stops, 1)
        self.assertEqual(self.pi.played, [], 'stop played something')
        self.assertIsNone(self.pi.playing)

    def test_stopping_silence_is_not_a_fault(self):
        """A sequence that ends with Stop must not fail for arriving to
        nothing playing."""
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        self.assertTrue(driver.send_command(self.device(), STOP))
        self.assertEqual(self.pi.stops, 1)

    def test_stop_on_a_dead_speaker_fails_by_name(self):
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})
        gone = Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': _free_port()})

        with self.assertRaises(ControlError) as caught:
            driver.send_command(gone, STOP)

        self.assertIn('Kitchen Speaker', str(caught.exception))

    def test_a_200_that_does_not_say_ok_is_not_a_stop(self):
        """The same contract play is held to. Something else answering 200
        on the port must not be reported as the music having stopped."""
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['goodnight']})

        for body in ([], {'ok': False}, {'stopped': 'goodnight'}):
            self.pi.stop_answer = body
            with self.assertRaises(ControlError, msg=repr(body)):
                driver.send_command(self.device(), STOP)

    def test_a_clip_named_stop_cannot_shadow_the_verb(self):
        """The verb wins. A file called Stop.wav is hidden, not fought over:
        two rows both reading Stop, one of which plays something, is worse
        than one clip that cannot be reached."""
        from speaker_driver import STOP

        driver = self.driver({'AA:BB:CC:DD:EE:01': ['Stop', 'goodnight']})
        self.pi.clips = ['Stop', 'goodnight']

        self.assertEqual(driver.commands(self.device()), [STOP, 'goodnight'])
        driver.send_command(self.device(), STOP)
        self.assertEqual(self.pi.played, [], 'the clip played, not the verb')
        self.assertEqual(self.pi.stops, 1)

    def test_playing_over_something_replaces_it(self):
        """Not queued behind it. An announcement lands when it was sent,
        not after an hour of whatever album was on."""
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['album', 'eggs done']})
        self.pi.clips = ['album', 'eggs done']

        driver.send_command(self.device(), 'album')
        driver.send_command(self.device(), 'eggs done')

        self.assertEqual(self.pi.played, ['album', 'eggs done'])
        self.assertEqual(self.pi.playing, 'eggs done')

    # -- test connection ---------------------------------------------------

    def test_test_connection_asks_over_the_path_a_command_takes(self):
        """The hello proves the Pi is there; this proves HTTP, which is what
        play goes through -- and it refreshes the clips while it is there."""
        driver = self.driver({'AA:BB:CC:DD:EE:01': ['stale']})

        ok, message = driver.test_connection(self.device())

        self.assertTrue(ok)
        self.assertIn('hardboiled complete', message)
        self.assertEqual(driver.commands(self.device()),
                         ['Stop', 'hardboiled complete', 'goodnight'])
        self.assertEqual(self.saved, [True])

    def test_test_connection_on_a_dead_speaker_reports_rather_than_raises(self):
        driver = self.driver()
        gone = Device(self.pi.device_id, name='Kitchen Speaker',
                      driver='speaker', ip='127.0.0.1', lan=True,
                      driver_data={'port': _free_port()})

        ok, message = driver.test_connection(gone)

        self.assertFalse(ok)
        self.assertIn('127.0.0.1', message)

    # -- through the hub and the menus -------------------------------------

    def test_the_hub_builds_a_speaker_driver(self):
        from devices import build_hub

        hub = build_hub({'log_func': lambda m: None, 'speaker_clips': {},
                         'save_speaker_clips': lambda: None})

        self.assertIsNotNone(hub.driver('speaker'))
        self.assertEqual(hub.driver('speaker').DRIVER_LABEL, 'Beacon')

    def test_the_hub_hands_the_driver_the_app_s_clip_dict(self):
        """The very dict, so a search saves without a round trip."""
        from devices import build_hub

        clips = {}
        hub = build_hub({'log_func': lambda m: None, 'speaker_clips': clips,
                         'save_speaker_clips': lambda: None})

        self.assertIs(hub.driver('speaker').clips, clips)

    def test_a_clip_is_a_step_in_the_picker_and_reads_as_one(self):
        """The row that makes the whole thing worth building:
        "Kitchen Speaker: hardboiled complete", picked, not typed."""
        import gui
        import sequences as sequence_lib
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController(caps=['commands'])
        recorder.command_map = {self.pi.device_id: ['hardboiled complete',
                                                    'goodnight']}
        app.controller = recorder
        app._devices = [self.device()]
        panel = gui.ControlPanel(app)

        # Which speaker, then which clip.
        xbmcgui.SELECT_QUEUE.extend([1, 0])
        step = panel._step_device('speaker')

        self.assertEqual(step['kind'], sequence_lib.KIND_COMMAND)
        self.assertEqual(step['target'], self.pi.device_id)
        self.assertEqual(step['action'], 'hardboiled complete')
        self.assertEqual(
            sequence_lib.describe_step(step, 'Kitchen Speaker'),
            'Kitchen Speaker: hardboiled complete')

    def test_a_speaker_s_menu_offers_clips_and_no_learning(self):
        """A speaker emits what it was given. A Learn row would say no."""
        import gui
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController(caps=['commands'])
        recorder.command_map = {self.pi.device_id: ['goodnight']}
        app.controller = recorder
        app._devices = [self.device()]
        panel = gui.ControlPanel(app)

        _row, labels = menu_row(lambda: panel._edit_device(self.device()),
                                'Clips')
        self.assertIn('Clips (1)...', labels)
        self.assertNotIn('Commands (1 learned)...', labels)

        xbmcgui.reset()
        _row, labels = menu_row(lambda: panel.command_menu(self.device()),
                                'goodnight')
        self.assertIn('Test connection', labels)
        self.assertNotIn('Learn a new command...', labels)
        self.assertNotIn('Learn an RF command...', labels)

    def test_a_blaster_s_menu_still_offers_learning(self):
        """The narrowing must not cost the Broadlink its Learn rows."""
        import gui
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController(caps=['commands'])
        blaster = Device('EE:FF', name='Bedroom RM', driver='broadlink',
                         lan=True)
        recorder.command_map = {'EE:FF': ['TV power']}
        app.controller = recorder
        app._devices = [blaster]
        panel = gui.ControlPanel(app)

        _row, labels = menu_row(lambda: panel._edit_device(blaster),
                                'Commands')
        self.assertIn('Commands (1 learned)...', labels)

    def test_a_satellite_copies_the_clip_lists_down(self):
        """A step naming a clip is checked against the list before the wire,
        so a satellite without it would refuse every announcement."""
        import satellite

        self.assertIn('speaker_clips.json', satellite.SHARED_FILES)

    def test_the_app_reloads_clips_another_process_wrote(self):
        """The service searches; the menus must see the new clip."""
        from paragon_home import ParagonHome
        import addon_utils as utils

        app = ParagonHome()
        app.reload_changed()
        utils.write_json(app.CLIP_FILE, {'AA:BB': ['new one']})

        app.reload_changed()

        self.assertEqual(app._clips, {'AA:BB': ['new one']})
        self.assertIs(app.controller.driver('speaker').clips, app._clips)


def as_on_the_pi():
    """The environment to run the beacon script in: this one, less what a
    Pi does not have. The container these tests were written in sets
    PYTHONUNBUFFERED, which made every print arrive at once -- and so hid
    that under systemd none of the script's log reached the journal."""
    env = dict(os.environ)
    env.pop('PYTHONUNBUFFERED', None)
    return env


class TestTheSongFolder(unittest.TestCase):
    """The Pi script's song folder, in-process: where it is, and that a name
    is looked up in it rather than joined onto it."""

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'paragon_speaker_under_test',
            os.path.join(ROOT, 'tools', 'paragon_speaker.py'))
        self.pi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pi)
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.clips = os.path.join(self.folder, 'aurora')
        os.makedirs(os.path.join(self.clips, 'songs'))

    def speaker(self, songs=None):
        return self.pi.Speaker('Kitchen', self.clips, 0, 'AA', log=lambda m: 0,
                               songs=songs)

    def test_the_songs_can_live_somewhere_else(self):
        elsewhere = os.path.join(self.folder, 'music')
        os.makedirs(elsewhere)
        with open(os.path.join(elsewhere, 'Stargazer.mp3'), 'wb') as handle:
            handle.write(b'x')
        with open(os.path.join(self.clips, 'songs', 'Ignored.mp3'),
                  'wb') as handle:
            handle.write(b'x')

        self.assertEqual(self.speaker(songs=elsewhere).song_names(),
                         ['Stargazer'])
        self.assertEqual(self.speaker().song_names(), ['Ignored'])

    def test_a_song_name_is_looked_up_never_joined(self):
        with open(os.path.join(self.clips, 'songs', 'Stargazer.mp3'),
                  'wb') as handle:
            handle.write(b'x')
        speaker = self.speaker()

        self.assertEqual(speaker.path_for('Stargazer'),
                         os.path.join(self.clips, 'songs', 'Stargazer.mp3'))
        for sneaky in ('../aurora/songs/Stargazer', 'songs/Stargazer',
                       '../../etc/passwd'):
            self.assertIsNone(speaker.path_for(sneaky), sneaky)

    def test_a_phrase_and_a_song_of_one_name_is_the_phrase(self):
        """The phrase is what the step was written for; a song that happens
        to share its name must not start playing instead."""
        for where in (self.clips, os.path.join(self.clips, 'songs')):
            with open(os.path.join(where, 'goodnight.mp3'), 'wb') as handle:
                handle.write(b'x')

        self.assertEqual(self.speaker().path_for('goodnight'),
                         os.path.join(self.clips, 'goodnight.mp3'))

    def test_the_songs_folder_is_not_a_phrase(self):
        self.assertEqual(self.speaker().folder.names(), [])


class TestTheBeaconQueue(unittest.TestCase):
    """Aryez: three beacon steps in a row, and only the last was heard --
    each one cut off the one before. A clip can now wait its turn. The Pi's
    queue, in-process, with a player whose "has it finished" the test
    decides, so the order and the one-second grace are checked exactly."""

    class Player(object):
        controls = True
        replaces = True

        def __init__(self):
            self.now = None
            self.log = []

        def can_play(self, path):
            return True

        def play(self, path):
            self.now = os.path.splitext(os.path.basename(path))[0]
            self.log.append(('play', self.now))

        def playing(self):
            return self.now is not None

        def finish(self):
            self.now = None

        def stop(self):
            was, self.now = self.now, None
            return was is not None

        def set_volume(self, volume):
            self.log.append(('volume', volume))

        def status(self):
            return {}

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'paragon_speaker_under_test',
            os.path.join(ROOT, 'tools', 'paragon_speaker.py'))
        self.pi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pi)
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        os.makedirs(os.path.join(self.folder, 'songs'))
        for name in ('one.wav', 'two.wav', 'songs/Stargazer.mp3'):
            with open(os.path.join(self.folder, name), 'wb') as handle:
                handle.write(b'x')
        self.player = self.Player()
        self.said = []
        self.speaker = self.pi.Speaker('Kitchen', self.folder, 0, 'AA',
                                       log=self.said.append,
                                       player=self.player)

    def later(self, seconds=None):
        """A moment past the grace after the last start."""
        return self.speaker._started_at + (seconds if seconds is not None
                                           else self.pi.START_GRACE + 0.1)

    def test_with_nothing_playing_it_starts_at_once_at_its_volume(self):
        self.assertEqual(self.speaker.enqueue('one', 25), (200, 'playing', True))
        self.assertEqual(self.player.log, [('volume', 25), ('play', 'one')])

    def test_each_waits_for_the_one_before_and_brings_its_own_volume(self):
        self.speaker.enqueue('one', 25)
        self.assertEqual(self.speaker.enqueue('two', 60)[2], False)
        self.assertEqual(self.speaker.enqueue('Stargazer', 100)[2], False)
        self.assertEqual(self.speaker.status()['queued'], ['two', 'Stargazer'])

        # Still playing: nothing moves, however long it has been.
        self.assertIsNone(self.speaker.advance(now=self.later(60)))
        self.player.finish()
        self.assertEqual(self.speaker.advance(now=self.later()), 'two')
        self.player.finish()
        self.assertEqual(self.speaker.advance(now=self.later()), 'Stargazer')
        self.player.finish()
        self.assertIsNone(self.speaker.advance(now=self.later()))

        self.assertEqual(self.player.log, [
            ('volume', 25), ('play', 'one'),
            ('volume', 60), ('play', 'two'),
            ('volume', 100), ('play', 'Stargazer')])
        self.assertEqual(self.speaker.status()['queued'], [])

    def test_a_clip_just_started_is_not_taken_for_finished(self):
        """mpv reports itself idle until the file it was handed opens. A
        queue that believed it would play every clip for a blink."""
        started = time.time()
        self.speaker.enqueue('one')
        self.speaker.enqueue('two')
        self.player.finish()  # what mpv says in the first instant

        # Measured on the clock, not from the speaker's own note of when it
        # started -- a note never written would pass a test read from it.
        self.assertIsNone(self.speaker.advance(now=started + 0.5))
        self.assertEqual(
            self.speaker.advance(now=started + self.pi.START_GRACE + 0.5),
            'two')

    def test_a_clip_queued_between_two_waits_behind_the_rest(self):
        """The last one has ended and the watcher has not started the next
        yet: a clip queued in that gap goes to the back, not the front."""
        self.speaker.enqueue('one')
        self.speaker.enqueue('two')
        self.player.finish()

        self.assertEqual(self.speaker.enqueue('Stargazer')[2], False)
        self.assertEqual(self.speaker.status()['queued'], ['two', 'Stargazer'])
        self.assertEqual(self.speaker.advance(now=self.later()), 'two')

    def test_no_volume_leaves_the_volume_alone(self):
        self.speaker.enqueue('one')
        self.assertEqual(self.player.log, [('play', 'one')])

    def test_stop_and_a_play_straight_away_let_the_queue_go(self):
        self.speaker.enqueue('one')
        self.speaker.enqueue('two')
        self.speaker.stop()
        self.assertEqual(self.speaker.status()['queued'], [])

        self.speaker.enqueue('one')
        self.speaker.enqueue('two')
        self.speaker.play('Stargazer')
        self.assertEqual(self.speaker.status()['queued'], [],
                         'a clip played straight away left a queue behind')
        self.assertEqual(self.player.now, 'Stargazer')

    def test_a_name_that_is_not_here_is_refused_now(self):
        self.speaker.enqueue('one')

        status, message, started = self.speaker.enqueue('nope')

        self.assertEqual(status, 404)
        self.assertIn('no clip called "nope"', message)
        self.assertEqual(self.speaker.status()['queued'], [])

    def test_the_watcher_starts_the_next_one(self):
        """serve_queue, the thread main starts, doing its job."""
        import threading

        self.speaker.enqueue('one')
        self.speaker.enqueue('two')
        self.speaker._started_at -= self.pi.START_GRACE + 1
        self.player.finish()
        stop = threading.Event()
        watcher = threading.Thread(target=self.pi.serve_queue,
                                   args=(self.speaker, stop, 0.02))
        watcher.start()
        try:
            deadline = time.time() + 2
            while time.time() < deadline and self.player.now != 'two':
                time.sleep(0.02)
        finally:
            stop.set()
            watcher.join(2)
        self.assertEqual(self.player.now, 'two')


class TestThePiListener(unittest.TestCase):
    """tools/paragon_speaker.py, run as the Pi runs it, against the real
    transport -- so the two halves of the wire are held to each other."""

    def setUp(self):
        clean_profile()
        for name in ('addon_utils', 'speaker_driver', 'speaker_lan'):
            if name in sys.modules:
                del sys.modules[name]
        self.folder = tempfile.mkdtemp()
        self.log = os.path.join(self.folder, 'played.log')
        # A "player" that writes what it was handed. What matters is that
        # the right file reached a player, not that anything was heard.
        # Logs the file it was handed, then stays alive as a real player
        # would for the length of the track, so that "the last one was
        # stopped" is a fact about a process and not about a log line.
        self.player = os.path.join(self.folder, 'player.sh')
        self.pids = os.path.join(self.folder, 'pids.log')
        # It stays a shell rather than exec-ing the sleep, so it can trap
        # TERM: a player asked politely logs that it was, and ends its own
        # child. One that is SIGKILLed logs nothing. aplay on a SIGKILL can
        # leave ALSA mid-buffer with a pop, so polite-first is worth holding.
        self.signals = os.path.join(self.folder, 'signals.log')
        with open(self.player, 'w') as handle:
            handle.write(
                '#!/bin/sh\necho "$1" >> "%s"\necho $$ >> "%s"\n'
                'trap \'echo term >> "%s"; kill $child 2>/dev/null; '
                'exit 0\' TERM\n'
                'sleep 60 & child=$!\nwait $child\n'
                % (self.log, self.pids, self.signals))
        os.chmod(self.player, 0o755)
        self.clips = os.path.join(self.folder, 'clips')
        os.makedirs(self.clips)
        for name in ('hardboiled complete.wav', 'goodnight.mp3',
                     'notes.txt', 'Thumbs.db'):
            with open(os.path.join(self.clips, name), 'wb') as handle:
                handle.write(b'x')
        self.discovery_port = _free_port()
        self.port = _free_port()
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, 'tools', 'paragon_speaker.py'),
             '--name', 'Kitchen Speaker', '--folder', self.clips,
             '--port', str(self.port), '--discovery-port',
             str(self.discovery_port), '--id', 'AA:BB:CC:DD:EE:01',
             '--player', self.player,
             # No mpv: this class is the Pi that has not had it installed,
             # and must still play and stop exactly as it always did.
             '--mpv', os.path.join(self.folder, 'no-such-mpv')],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=as_on_the_pi())
        self.addCleanup(self._stop)
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                socket.create_connection(('127.0.0.1', self.port),
                                         timeout=0.2).close()
                break
            except socket.error:
                time.sleep(0.05)
        import speaker_lan

        self.transport = speaker_lan.SpeakerTransport(
            bind_address='127.0.0.1', timeout=2.0)

    def _stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
        # Whatever the listener left playing must not outlive it. Reaped here
        # too so a failing test cannot leave a sleep behind.
        for pid in self._player_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(self.folder, ignore_errors=True)
        clean_profile()

    def _player_pids(self):
        try:
            with open(self.pids) as handle:
                return [int(line) for line in handle if line.strip()]
        except (IOError, OSError):
            return []

    def _alive(self, pid):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _wait_for_pids(self, count, seconds=3):
        deadline = time.time() + seconds
        while time.time() < deadline and len(self._player_pids()) < count:
            time.sleep(0.05)
        return self._player_pids()

    # -- songs -------------------------------------------------------------

    def _songs(self, *names):
        folder = os.path.join(self.clips, 'songs')
        for name in names:
            with open(os.path.join(folder, name), 'wb') as handle:
                handle.write(b'x')
        return folder

    def _played_lines(self, count, seconds=3):
        deadline = time.time() + seconds
        lines = []
        while time.time() < deadline:
            try:
                with open(self.log) as handle:
                    lines = [line.strip() for line in handle if line.strip()]
            except (IOError, OSError):
                lines = []
            if len(lines) >= count:
                break
            time.sleep(0.05)
        return lines

    def test_the_songs_folder_is_made_inside_the_clip_folder(self):
        """So `scp -r aurora` copies the phrases and the songs in one go,
        and there is somewhere obvious to put the first song."""
        self.assertTrue(os.path.isdir(os.path.join(self.clips, 'songs')))

    def test_songs_are_listed_apart_from_the_phrases(self):
        """Every name it will play, phrases first, and which are songs. A
        song with a phrase's name is the phrase: it plays first, so it is
        not offered as a song."""
        self._songs('Stargazer.mp3', 'First Flight.mp3', 'goodnight.mp3',
                    'cover.jpg')

        listing = self.transport.listing('127.0.0.1', self.port)
        self.assertEqual(listing['clips'], ['goodnight', 'hardboiled complete',
                                            'First Flight', 'Stargazer'])
        self.assertEqual(listing['songs'], ['First Flight', 'Stargazer'])


    def test_a_song_plays_by_name_from_the_songs_folder(self):
        folder = self._songs('Stargazer.mp3')

        self.transport.play('127.0.0.1', self.port, 'Stargazer')

        self.assertEqual(self._played_lines(1),
                         [os.path.join(folder, 'Stargazer.mp3')])

    def test_a_random_song_is_a_song_and_never_the_last_one(self):
        folder = self._songs('Stargazer.mp3', 'First Flight.mp3')

        picked = [self.transport.shuffle('127.0.0.1', self.port)
                  for _ in range(6)]

        self.assertTrue(set(picked) <= set(['Stargazer', 'First Flight']),
                        'a shuffle played a phrase: %r' % picked)
        for before, after in zip(picked, picked[1:]):
            self.assertNotEqual(before, after, 'the same song twice running')
        # Six plays in a row each end the one before, and a player ended
        # early may not have logged; the last one is left running.
        wanted = os.path.join(folder, picked[-1] + '.mp3')
        deadline = time.time() + 3
        while time.time() < deadline:
            played = self._played_lines(1)
            if played and played[-1] == wanted:
                break
            time.sleep(0.05)
        self.assertEqual(played[-1], wanted)

    def test_one_song_is_played_every_time(self):
        """Never the last one -- unless it is the only one."""
        self._songs('Stargazer.mp3')

        self.assertEqual([self.transport.shuffle('127.0.0.1', self.port)
                          for _ in range(3)], ['Stargazer'] * 3)

    def test_no_songs_says_where_to_put_them(self):
        with self.assertRaises(self._speaker_error()) as caught:
            self.transport.shuffle('127.0.0.1', self.port)

        self.assertIn('no songs in', str(caught.exception))
        self.assertIn(os.path.join(self.clips, 'songs'),
                      str(caught.exception))

    def _speaker_error(self):
        import speaker_lan
        return speaker_lan.SpeakerError

    def test_a_clip_can_be_queued_over_http(self):
        """The wire half, against the real script: the first starts, the
        next waits and is listed, and Stop lets the queue go."""
        self._songs('Stargazer.mp3')

        first = self.transport.queue('127.0.0.1', self.port, name='goodnight')
        then = self.transport.queue('127.0.0.1', self.port, shuffle=True,
                                    volume=100)

        self.assertEqual((first, then), ('goodnight', 'Stargazer'))
        status = self.transport.status('127.0.0.1', self.port)
        self.assertEqual(status['playing'], 'goodnight')
        self.assertEqual(status['queued'], ['Stargazer'])
        self.transport.stop('127.0.0.1', self.port)
        self.assertEqual(
            self.transport.status('127.0.0.1', self.port)['queued'], [])

    def test_a_queued_volume_that_is_not_one_is_refused(self):
        with self.assertRaises(self._speaker_error()) as caught:
            self.transport._call('127.0.0.1', self.port, '/queue',
                                 {'clip': 'goodnight', 'volume': 'loud'})
        self.assertIn('0-100', str(caught.exception))

    def test_the_real_listener_answers_the_real_search(self):
        found = self.transport.discover(
            timeout=0.6, targets=[('127.0.0.1', self.discovery_port)])

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['name'], 'Kitchen Speaker')
        self.assertEqual(found[0]['port'], self.port)
        # No lists in the hello any more -- see the next test -- and it
        # says to ask for them.
        self.assertFalse(found[0]['listed'])
        self.assertEqual(found[0]['clips'], [])

    def test_a_search_gets_the_clips_over_http_however_many_songs(self):
        """beacon1 had some five hundred songs: a hello carrying every
        name was 21 KB, cut to 8 KB by the search and no longer JSON, and
        past 64 KB it could not be sent at all. The hello says who it is;
        the lists come from /clips."""
        from speaker_driver import SpeakerDriver

        names = ['Song number %03d with a longish name' % n
                 for n in range(2000)]
        for name in names:
            with open(os.path.join(self.clips, 'songs', name + '.mp3'),
                      'wb') as handle:
                handle.write(b'x')
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(2)
        try:
            sock.sendto(b'PARAGON_SPEAKER?', ('127.0.0.1',
                                                self.discovery_port))
            hello = sock.recvfrom(65535)[0]
        finally:
            sock.close()
        self.assertLess(len(hello), 512, 'the hello grew with the library')

        transport = self.transport
        real = transport.discover
        transport.discover = lambda timeout=3.0: real(
            timeout=0.6, targets=[('127.0.0.1', self.discovery_port)])
        saved = []
        driver = SpeakerDriver(transport=transport, clips={},
                               save_clips=lambda: saved.append(True))

        devices, warnings = driver.discover(timeout=0.6)

        self.assertEqual(warnings, [])
        self.assertEqual(len(devices), 1)
        self.assertEqual(driver.songs(devices[0]), sorted(names))
        self.assertEqual(driver.commands(devices[0])[:4],
                         ['Stop', 'Random song', 'goodnight',
                          'hardboiled complete'])
        self.assertEqual(saved, [True])

    def test_the_real_listener_plays_the_file_the_name_points_at(self):
        self.transport.play('127.0.0.1', self.port, 'hardboiled complete')

        deadline = time.time() + 3
        while time.time() < deadline and not os.path.exists(self.log):
            time.sleep(0.05)
        with open(self.log) as handle:
            played = handle.read().strip()
        self.assertEqual(played,
                         os.path.join(self.clips, 'hardboiled complete.wav'))

    def test_the_listener_answers_the_hello_and_nothing_else(self):
        """The discovery port is a broadcast port. Answering every datagram
        that lands on it would make the Pi a reply-to-anything on the LAN."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.6)
        try:
            for junk in (b'hello?', b'PARAGON_SPEAKER', b'{"paragon":"x"}',
                         b''):
                sock.sendto(junk, ('127.0.0.1', self.discovery_port))
            with self.assertRaises(socket.timeout):
                sock.recvfrom(4096)
            sock.sendto(b'PARAGON_SPEAKER?', ('127.0.0.1',
                                                self.discovery_port))
            data, _sender = sock.recvfrom(4096)
        finally:
            sock.close()
        self.assertEqual(json.loads(data.decode('utf-8'))['paragon'],
                         'speaker')

    def test_playing_a_second_clip_ends_the_first_one_s_player(self):
        """One thing at a time, and it is the process that ends -- the
        sound stops, not only the bookkeeping."""
        self.transport.play('127.0.0.1', self.port, 'hardboiled complete')
        first = self._wait_for_pids(1)[0]
        self.assertTrue(self._alive(first), 'the first player never ran')

        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pids = self._wait_for_pids(2)

        self.assertEqual(len(pids), 2)
        deadline = time.time() + 2
        while time.time() < deadline and self._alive(first):
            time.sleep(0.05)
        self.assertFalse(self._alive(first), 'the first clip kept playing')
        self.assertTrue(self._alive(pids[1]), 'the second one did not')

    def test_stop_ends_the_player_and_says_what_it_ended(self):
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pid = self._wait_for_pids(1)[0]

        stopped = self.transport.stop('127.0.0.1', self.port)

        self.assertEqual(stopped, 'goodnight')
        deadline = time.time() + 2
        while time.time() < deadline and self._alive(pid):
            time.sleep(0.05)
        self.assertFalse(self._alive(pid), 'stop left it playing')

    def test_stop_asks_politely_before_it_kills(self):
        """TERM first, so a player can end cleanly; KILL only for one that
        ignores it. A player that was SIGKILLed never runs its trap."""
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pid = self._wait_for_pids(1)[0]

        self.transport.stop('127.0.0.1', self.port)

        deadline = time.time() + 2
        while time.time() < deadline and not os.path.exists(self.signals):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.signals),
                        'the player was killed without being asked')
        with open(self.signals) as handle:
            self.assertEqual(handle.read().strip(), 'term')
        self.assertFalse(self._alive(pid))

    def test_stopping_silence_says_nothing_was_stopped(self):
        self.assertIsNone(self.transport.stop('127.0.0.1', self.port))

    def test_a_clip_that_cannot_be_played_does_not_cost_the_music(self):
        """A refused request must not stop what was playing."""
        import speaker_lan

        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pid = self._wait_for_pids(1)[0]

        with self.assertRaises(speaker_lan.SpeakerError):
            self.transport.play('127.0.0.1', self.port, 'no such clip')

        self.assertTrue(self._alive(pid), 'a 404 stopped the music')

    def test_stopping_the_listener_stops_the_player_too(self):
        """systemctl stop sends SIGTERM. Left to itself Python exits on the
        spot with the player still running and nothing that can end it."""
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pid = self._wait_for_pids(1)[0]
        self.assertTrue(self._alive(pid))

        self.proc.terminate()
        self.proc.wait(timeout=3)

        deadline = time.time() + 2
        while time.time() < deadline and self._alive(pid):
            time.sleep(0.05)
        self.assertFalse(self._alive(pid),
                         'the service stopped and the music did not')

    def test_a_name_is_looked_up_never_joined_onto_a_path(self):
        """A request for a path is a request for a clip that does not exist."""
        import speaker_lan

        for name in ('../player.sh', '/etc/passwd', 'notes', 'goodnight.mp3'):
            with self.assertRaises(speaker_lan.SpeakerError) as caught:
                self.transport.play('127.0.0.1', self.port, name)
            self.assertIn('404', str(caught.exception), name)
        self.assertFalse(os.path.exists(self.log), 'something was played')

    def test_without_mpv_it_says_so_and_offers_no_controls(self):
        import speaker_lan

        state = self.transport.status('127.0.0.1', self.port)
        self.assertFalse(state['controls'])
        self.assertIsNone(state['playing'])

        self.transport.play('127.0.0.1', self.port, 'goodnight')
        self._wait_for_pids(1)
        state = self.transport.status('127.0.0.1', self.port)
        self.assertEqual(state['playing'], 'goodnight')
        self.assertFalse(state['controls'])
        self.assertIsNone(state['elapsed'])

        for call in (lambda: self.transport.pause('127.0.0.1', self.port),
                     lambda: self.transport.set_volume('127.0.0.1',
                                                       self.port, 40)):
            with self.assertRaises(speaker_lan.SpeakerError) as caught:
                call()
            self.assertIn('install mpv', str(caught.exception))


class TestTheBeaconPlayer(unittest.TestCase):
    """tools/paragon_speaker.py driving mpv -- a stand-in that speaks mpv's
    control protocol, so what is checked is the conversation the script
    has with a player, held to the same transport the add-on uses."""

    def setUp(self):
        clean_profile()
        for name in ('addon_utils', 'speaker_driver', 'speaker_lan'):
            if name in sys.modules:
                del sys.modules[name]
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.clips = os.path.join(self.folder, 'clips')
        os.makedirs(self.clips)
        for name in ('hardboiled complete.wav', 'goodnight.mp3'):
            with open(os.path.join(self.clips, name), 'wb') as handle:
                handle.write(b'x')
        self.log = os.path.join(self.folder, 'mpv.log')
        self.pidfile = os.path.join(self.folder, 'mpv.pid')
        self.discovery_port = _free_port()
        self.port = _free_port()
        self.proc = None
        self.start()
        import speaker_lan

        self.transport = speaker_lan.SpeakerTransport(
            bind_address='127.0.0.1', timeout=2.0)
        self.lan = speaker_lan

    def start(self):
        env = dict(as_on_the_pi(), FAKE_MPV_LOG=self.log,
                   FAKE_MPV_PID=self.pidfile)
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, 'tools', 'paragon_speaker.py'),
             '--name', 'Kitchen', '--folder', self.clips,
             '--port', str(self.port), '--discovery-port',
             str(self.discovery_port), '--id', 'AA:BB:CC:DD:EE:01',
             '--mpv', '%s %s' % (sys.executable,
                                 os.path.join(ROOT, 'tests', 'fake_mpv.py'))],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.addCleanup(self._stop)
        deadline = time.time() + 8
        while time.time() < deadline:
            try:
                socket.create_connection(('127.0.0.1', self.port),
                                         timeout=0.2).close()
                return
            except socket.error:
                time.sleep(0.05)
        out = self.proc.communicate(timeout=2)[0].decode('utf-8', 'replace') \
            if self.proc.poll() is not None else '(still running)'
        self.fail('the listener never came up: %s' % out)

    def _stop(self):
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
        for pid in self._mpv_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        clean_profile()

    def _mpv_pids(self):
        try:
            with open(self.pidfile) as handle:
                return [int(line) for line in handle if line.strip()]
        except (IOError, OSError):
            return []

    def _played(self):
        try:
            with open(self.log) as handle:
                return [line.strip() for line in handle if line.strip()]
        except (IOError, OSError):
            return []

    def _alive(self, pid):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def status(self):
        return self.transport.status('127.0.0.1', self.port)

    def test_the_log_arrives_while_it_runs_not_when_it_stops(self):
        """On beacon1, `journalctl -u paragon-speaker` showed systemd's
        "Started" and nothing of the script's own -- not the song count, not
        a single "Playing". Under systemd its output is a pipe, and print()
        into a pipe sits in a buffer until the process ends; a kill loses it
        altogether. Read here from a pipe, while it is still running."""
        import threading

        seen = []
        found = threading.Event()

        def read():
            for raw in iter(self.proc.stdout.readline, b''):
                seen.append(raw.decode('utf-8', 'replace').rstrip())
                if 'Taking commands on HTTP' in seen[-1]:
                    found.set()
                    return

        reader = threading.Thread(target=read)
        reader.daemon = True
        reader.start()

        self.assertTrue(found.wait(5),
                        'nothing of the startup log reached the pipe while '
                        'it ran: %r' % seen)
        self.assertTrue([line for line in seen
                         if line.startswith('Playing through')], seen)

    def test_a_stop_that_reaches_mpv_first_is_still_a_clean_stop(self):
        """On beacon1: `systemctl restart` logged a ConnectionResetError and
        exit status 1 every time. systemd signals the whole service -- mpv
        too -- and mpv went first, so the script's own tidy-up asked a dead
        mpv whether it was playing and fell over. A player that has gone is
        a player that is not playing."""
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        pids = self._mpv_pids()
        self.assertTrue(pids, 'the stand-in mpv never started')
        for pid in pids:
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 3
        while time.time() < deadline and not all(self._ended(pid)
                                                 for pid in pids):
            time.sleep(0.05)

        # Still answering while its player is gone, rather than a 500.
        state = self.status()
        self.assertIsNone(state['playing'])

        self.proc.send_signal(signal.SIGTERM)
        out = self.proc.communicate(timeout=5)[0].decode('utf-8', 'replace')
        self.assertEqual(self.proc.returncode, 0, out[-800:])
        self.assertNotIn('Traceback', out)

    @staticmethod
    def _ended(pid):
        """Exited, whether or not the script has reaped it yet -- which it
        will not have, having not noticed. _alive counts a zombie as alive,
        and a test of "mpv outlived the listener" wants exactly that."""
        try:
            with open('/proc/%d/stat' % pid) as handle:
                return handle.read().split(')')[-1].split()[0] == 'Z'
        except (IOError, OSError):
            return True

    def test_it_says_how_much_room_is_left_for_clips(self):
        """The free space on the drive the clip folder is on, as a count of
        bytes -- asked of the real script, as the Pi runs it."""
        expected = shutil.disk_usage(self.clips).free
        free = self.status()['free']

        self.assertIsInstance(free, int)
        # Near rather than equal: something else on this machine may write
        # between the two readings.
        self.assertLess(abs(free - expected), 256 * 1024 ** 2)

    def test_it_plays_through_mpv_and_offers_controls(self):
        state = self.status()
        self.assertTrue(state['controls'])
        self.assertIsNone(state['playing'])
        self.assertEqual(state['volume'], 100)

        self.transport.play('127.0.0.1', self.port, 'goodnight')

        self.assertEqual(self._played(),
                         [os.path.join(self.clips, 'goodnight.mp3')])
        state = self.status()
        self.assertEqual(state['playing'], 'goodnight')
        self.assertFalse(state['paused'])
        self.assertEqual(state['duration'], 180.0)
        self.assertIsNotNone(state['elapsed'])

    def test_a_second_clip_replaces_the_first_in_the_same_player(self):
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        self.transport.play('127.0.0.1', self.port, 'hardboiled complete')

        self.assertEqual(self._played(), [
            os.path.join(self.clips, 'goodnight.mp3'),
            os.path.join(self.clips, 'hardboiled complete.wav')])
        self.assertEqual(self.status()['playing'], 'hardboiled complete')
        self.assertEqual(len(self._mpv_pids()), 1, 'a second mpv was started')

    def test_pause_holds_the_position_and_resume_lets_it_go(self):
        self.transport.play('127.0.0.1', self.port, 'goodnight')

        self.assertTrue(self.transport.pause('127.0.0.1', self.port))
        state = self.status()
        self.assertTrue(state['paused'])
        held = state['elapsed']
        time.sleep(0.3)
        self.assertEqual(self.status()['elapsed'], held,
                         'paused and still moving')

        self.assertTrue(self.transport.resume('127.0.0.1', self.port))
        time.sleep(0.3)
        state = self.status()
        self.assertFalse(state['paused'])
        self.assertGreater(state['elapsed'], held)

    def test_pausing_silence_is_refused_with_the_reason(self):
        with self.assertRaises(self.lan.SpeakerError) as caught:
            self.transport.pause('127.0.0.1', self.port)
        self.assertIn('409', str(caught.exception))
        self.assertIn('nothing is playing', str(caught.exception))

    def test_stop_ends_it_and_says_what_it_ended(self):
        self.transport.play('127.0.0.1', self.port, 'goodnight')
        self.transport.pause('127.0.0.1', self.port)

        self.assertEqual(self.transport.stop('127.0.0.1', self.port),
                         'goodnight')
        state = self.status()
        self.assertIsNone(state['playing'])
        # Silence is not paused, whatever the player's flag was left at.
        self.assertFalse(state['paused'])
        self.assertIsNone(state['elapsed'])
        self.assertEqual(self._played()[-1], '<stop>')
        self.assertIsNone(self.transport.stop('127.0.0.1', self.port))
        # On the wire itself, not through the transport's cleaning: the
        # Pi's /status is its own contract, and anything else reading it
        # should not have to know a player's pause flag outlives the file.
        raw = self.transport._call('127.0.0.1', self.port, '/status')
        self.assertEqual((raw['playing'], raw['paused'], raw['elapsed']),
                         (None, False, None))

    def test_the_volume_is_set_and_survives_a_restart(self):
        """Kept in a dotfile in the clip folder, which is not a clip."""
        self.assertEqual(self.transport.set_volume('127.0.0.1', self.port,
                                                   40), 40)
        self.assertEqual(self.status()['volume'], 40)
        self.assertEqual(self.transport.clips('127.0.0.1', self.port),
                         ['goodnight', 'hardboiled complete'])

        self.proc.terminate()
        self.proc.wait(timeout=3)
        self.start()

        self.assertEqual(self.status()['volume'], 40)

    def test_a_volume_that_is_not_one_is_refused(self):
        with self.assertRaises(self.lan.SpeakerError) as caught:
            self.transport._call('127.0.0.1', self.port, '/volume',
                                 {'volume': 'loud'})
        self.assertIn('400', str(caught.exception))
        self.assertEqual(self.transport.set_volume('127.0.0.1', self.port,
                                                   250), 100)

    def test_stopping_the_listener_ends_mpv_with_it(self):
        pids = self._mpv_pids()
        self.assertEqual(len(pids), 1)
        self.assertTrue(self._alive(pids[0]))

        self.proc.terminate()
        self.proc.wait(timeout=3)

        deadline = time.time() + 3
        while time.time() < deadline and self._alive(pids[0]):
            time.sleep(0.05)
        self.assertFalse(self._alive(pids[0]), 'mpv outlived the listener')


class TestLongPauses(unittest.TestCase):
    """A twelve-minute brew must not be twelve minutes nothing else can run.

    The coffee maker is the case these were written for: switch on, wait, switch
    off. The wait is the whole sequence, and before this it was a wait the box
    spent unable to do anything else.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'remote'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.sequences = sequences
        # Nothing in this class may sleep. Every long pause here is meant to be
        # handed back, so a real sleep means the deferral has stopped working
        # -- and a test that sleeps for the twelve real minutes it was asked to
        # is a test that hangs rather than fails. That is not hypothetical: it
        # is exactly what the first revert-check of this work did, and it took
        # the whole run down with it.
        self.slept = []
        sequences.time_module.sleep = self._never_sleep

    def _never_sleep(self, seconds):
        self.slept.append(seconds)
        raise AssertionError('slept %ss instead of handing the wait back'
                             % seconds)

    def tearDown(self):
        clean_profile()
        self.sequences.time_module.sleep = _real_sleep

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        self.recorder.capabilities = lambda d: {'power', 'state'}
        app.controller = self.recorder
        app._devices = [
            Device('WP9ABC#1', name='Coffee Maker', driver='tuya', lan=True,
                   native_id='wp9abc'),
            Device('WP9ABC#2', name='Lamp', driver='tuya', lan=True,
                   native_id='wp9abd'),
        ]
        app._scenes = []
        return app

    def coffee(self):
        """On, brew for twelve minutes, off."""
        return self.sequences.make_sequence('Coffee', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'on', 'pause': 720},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'off'},
        ])

    # -- the runner --------------------------------------------------------

    def test_a_long_pause_is_handed_back_rather_than_slept(self):
        app = self.app()
        slept, deferred = [], []

        done, errors = self.sequences.run(
            app, self.coffee(), sleep_func=slept.append,
            defer=lambda index, seconds: deferred.append((index, seconds)))

        self.assertEqual(slept, [], 'sat through the brew')
        self.assertEqual(deferred, [(1, 720)])
        # Only the switch-on ran. The switch-off is owed, not done.
        self.assertEqual((done, errors), (1, []))
        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1')])

    def test_a_caller_with_nowhere_to_write_it_down_still_sleeps(self):
        """No defer means the old behaviour, exactly."""
        app = self.app()
        slept = []
        # sleep_func is given, so the class-wide guard is not reached.

        done, _errors = self.sequences.run(app, self.coffee(),
                                           sleep_func=slept.append)

        self.assertEqual(slept, [720])
        self.assertEqual(done, 2)

    def test_a_short_pause_is_slept_even_when_it_could_be_handed_back(self):
        """An amplifier coming up is a wait of seconds; scheduling it is worse."""
        app = self.app()
        slept, deferred = [], []
        sequence = self.sequences.make_sequence('Quick', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
             'action': 'on', 'pause': 5},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'on'},
        ])

        done, _errors = self.sequences.run(
            app, sequence, sleep_func=slept.append,
            defer=lambda index, seconds: deferred.append((index, seconds)))

        self.assertEqual(slept, [5])
        self.assertEqual(deferred, [])
        self.assertEqual(done, 2)

    def test_the_line_between_the_two_is_the_stated_one(self):
        """At the threshold it defers; a second under it, it sleeps."""
        limit = self.sequences.LONG_PAUSE_SECONDS
        for pause, expect_defer in ((limit - 1, False), (limit, True)):
            app = self.app()
            slept, deferred = [], []
            sequence = self.sequences.make_sequence('Edge', [
                {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
                 'action': 'on', 'pause': pause},
                {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
                 'action': 'off'},
            ])

            self.sequences.run(
                app, sequence, sleep_func=slept.append,
                defer=lambda index, seconds: deferred.append((index, seconds)))

            self.assertEqual(bool(deferred), expect_defer,
                             'pause of %ds went the wrong way' % pause)
            self.assertEqual(bool(slept), not expect_defer,
                             'pause of %ds went the wrong way' % pause)

    def test_a_long_pause_with_nothing_after_it_is_not_worth_coming_back_for(self):
        """Fourteen empty slots follow every real step. None of them is work."""
        app = self.app()
        slept, deferred = [], []
        sequence = self.sequences.make_sequence('Trailing', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
             'action': 'on', 'pause': 900},
        ])

        self.sequences.run(
            app, sequence, sleep_func=slept.append,
            defer=lambda index, seconds: deferred.append((index, seconds)))

        self.assertEqual(deferred, [], 'came back to run nothing')
        self.assertEqual(slept, [900])

    def test_starting_part_way_through_runs_only_what_is_left(self):
        app = self.app()

        done, errors = self.sequences.run(app, self.coffee(), start=1)

        self.assertEqual((done, errors), (1, []))
        # The switch-off, and not a second switch-on.
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)])

    def test_the_resume_point_counts_slots_not_filled_steps(self):
        """An empty slot in the middle must not shift where it picks up."""
        app = self.app()
        sequence = self.sequences.make_sequence('Gapped')
        sequence['steps'][0] = self.sequences.normalise_step(
            {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
             'action': 'on', 'pause': 600})
        sequence['steps'][4] = self.sequences.normalise_step(
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'off'})
        deferred = []

        self.sequences.run(app, sequence, sleep_func=lambda s: None,
                           defer=lambda i, s: deferred.append((i, s)))

        # Slot 1, not step 2: the gap is part of the count.
        self.assertEqual(deferred, [(1, 600)])
        self.recorder.calls[:] = []
        self.sequences.run(app, sequence, start=1)
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)])

    # -- how a wait is said ------------------------------------------------

    # -- what is owed, and when --------------------------------------------

    def test_running_the_coffee_writes_down_what_is_still_owed(self):
        app = self.app()
        app._sequences = [self.coffee()]

        app.run_sequence(self.coffee(), announce=False, defer=True)

        waiting = app.pending_for('Coffee')
        self.assertIsNotNone(waiting, 'nothing was written down')
        self.assertEqual(waiting['step'], 1)
        self.assertAlmostEqual(waiting['at'] - time.time(), 720, delta=5)

    def test_what_is_owed_survives_the_session_that_owed_it(self):
        """A Kodi restart must not be what leaves the coffee maker heating."""
        app = self.app()
        app.run_sequence(self.coffee(), announce=False, defer=True)

        from paragon_home import ParagonHome
        after_restart = ParagonHome()

        self.assertIsNotNone(after_restart.pending_for('Coffee'))

    def test_only_what_has_finished_waiting_comes_due(self):
        app = self.app()
        app.defer_sequence('Coffee', 1, 720, now=1000.0)
        app.defer_sequence('Bread', 3, 60, now=1000.0)

        self.assertEqual([e['name'] for e in app.due_resumes(now=1000.0)], [])
        self.assertEqual([e['name'] for e in app.due_resumes(now=1061.0)],
                         ['Bread'])
        self.assertEqual(
            sorted(e['name'] for e in app.due_resumes(now=1721.0)),
            ['Bread', 'Coffee'])

    def test_the_tail_runs_when_the_wait_is_over_and_then_is_not_owed(self):
        app = self.app()
        app._sequences = [self.coffee()]
        app.run_sequence(self.coffee(), announce=False, defer=True)
        self.recorder.calls[:] = []

        ran = app.run_due_resumes(now=time.time() + 721)

        self.assertEqual(ran, ['Coffee'])
        # The switch-off, and only it.
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)])
        self.assertIsNone(app.pending_for('Coffee'),
                          'still owed after it was paid')

    def test_a_tail_that_is_not_due_yet_does_not_run(self):
        app = self.app()
        app._sequences = [self.coffee()]
        app.run_sequence(self.coffee(), announce=False, defer=True)
        self.recorder.calls[:] = []

        ran = app.run_due_resumes(now=time.time() + 60)

        self.assertEqual(ran, [])
        self.assertEqual(self.recorder.calls, [])
        self.assertIsNotNone(app.pending_for('Coffee'))

    def test_a_sequence_waits_once_however_often_it_is_deferred(self):
        """Two entries would be one tail owed to two openings."""
        app = self.app()
        app.defer_sequence('Coffee', 1, 720, now=1000.0)
        app.defer_sequence('Coffee', 1, 720, now=1100.0)

        self.assertEqual(len(app.pending_sequences), 1)
        self.assertEqual(app.pending_for('Coffee')['at'], 1820.0)

    def test_stopping_a_waiting_sequence_means_its_tail_never_runs(self):
        app = self.app()
        app._sequences = [self.coffee()]
        app.run_sequence(self.coffee(), announce=False, defer=True)
        self.recorder.calls[:] = []

        self.assertTrue(app.cancel_pending('Coffee'))
        ran = app.run_due_resumes(now=time.time() + 721)

        self.assertEqual(ran, [])
        self.assertEqual(self.recorder.calls, [])
        self.assertFalse(app.cancel_pending('Coffee'), 'stopped twice')

    # -- pressed from the speed dial ---------------------------------------
    #
    # A slot holding a sequence used to run it wrapped in a one-step sequence
    # named after the button -- "Sequence: Coffee". The name is the key a long
    # pause is written down under, and the key the resume looks up, so the
    # tail was owed to a name that is not a sequence and was dropped fifteen
    # minutes later. The first half ran, the second half never did, and the
    # only trace was two lines in the log.

    def dial_holding(self, app, target):
        """A dial whose first slot runs the sequence called `target`."""
        import speeddial as dial_lib

        app._dial = dial_lib.normalise(
            [{'step': {'kind': 'sequence', 'target': target}}])
        return app

    def test_a_dial_press_that_waits_finishes_when_the_wait_is_over(self):
        """The whole bug, in one test: press, wait, and the tail must run."""
        app = self.dial_holding(self.app(), 'Coffee')
        app._sequences = [self.coffee()]

        self.assertTrue(app.run_dial_slot(1, announce=False))
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True)], 'the brew did not start')
        self.recorder.calls[:] = []

        ran = app.run_due_resumes(now=time.time() + 721)

        self.assertEqual(ran, ['Coffee'])
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', False)],
                         'the coffee maker was left on')

    def test_a_dial_press_waits_under_the_sequence_s_own_name(self):
        """Which is what the countdown, a press to stop, and the resume use.

        Asserted apart from the tail running, because a name that is merely
        consistent with itself would pass that one: it is findable by the name
        the rest of the add-on knows that matters.
        """
        app = self.dial_holding(self.app(), 'Coffee')
        app._sequences = [self.coffee()]

        app.run_dial_slot(1, announce=False)

        self.assertIsNotNone(app.pending_for('Coffee'),
                             'the wait was invisible to everything that asks')
        self.assertEqual([e['name'] for e in app.pending_sequences], ['Coffee'])

    def test_what_a_dial_press_did_is_recorded_against_the_sequence(self):
        """Last run is looked up by sequence name, so it has to be that."""
        app = self.dial_holding(self.app(), 'Coffee')
        app._sequences = [self.coffee()]

        app.run_dial_slot(1, announce=False)

        self.assertIsNotNone(app.last_run('Coffee'))
        self.assertEqual([r for r in app.runs if r != 'Coffee'], [])

    def test_a_slot_naming_a_sequence_that_is_gone_still_says_so(self):
        """The wrapper is kept for that case, so the step reports it.

        Unwrapping a slot whose sequence cannot be found would leave nothing
        to run and nothing to explain why, which is the one thing worse than
        the failure itself.
        """
        app = self.dial_holding(self.app(), 'Coffee')
        app._sequences = []

        app.run_dial_slot(1, announce=False)

        self.assertEqual(self.recorder.calls, [])
        record = app.last_run('Sequence: Coffee')
        self.assertIsNotNone(record, 'the failure was not written down')
        self.assertEqual(record['failed'], 1)
        self.assertIn('Coffee', record['steps'][0]['why'])

    def test_a_slot_that_is_not_a_sequence_is_unaffected(self):
        """Only a slot holding a sequence is unwrapped; the rest are as they were."""
        import speeddial as dial_lib

        app = self.app()
        app._sequences = []
        app._dial = dial_lib.normalise([{'step': {
            'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
            'action': 'on'}}])

        self.assertTrue(app.run_dial_slot(1, announce=False))

        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#2', True)])

    def test_a_device_slot_is_not_answered_by_a_sequence_of_the_same_name(self):
        """What the kind check is for, and it is not hypothetical.

        A step's target is a device name, a scene name or a sequence name
        depending on its kind, and nothing stops the same word being two of
        those -- a "Lamp" sequence beside a lamp. Looking the target up as a
        sequence without first asking what kind of step it is would switch on
        whatever that sequence switches on, from a button that says Lamp.
        """
        import speeddial as dial_lib

        app = self.app()
        app._sequences = [self.sequences.make_sequence('Lamp', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'on'}])]
        app._dial = dial_lib.normalise([{'step': {
            'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
            'action': 'on'}}])

        app.run_dial_slot(1, announce=False)

        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#2', True)],
                         'the sequence called Lamp answered for the lamp')

    def test_a_tail_owed_to_a_deleted_sequence_is_dropped_quietly(self):
        app = self.app()
        app._sequences = []
        app.defer_sequence('Coffee', 1, 1, now=1000.0)

        ran = app.run_due_resumes(now=1002.0)

        self.assertEqual(ran, [])
        self.assertIsNone(app.pending_for('Coffee'),
                          'left owed for ever by a sequence that is gone')

    def test_pressing_a_waiting_sequence_again_does_not_restart_it(self):
        """Twice pressed would switch the coffee maker on a second time."""
        app = self.app()
        app._sequences = [self.coffee()]
        app.run_sequence(self.coffee(), announce=False, defer=True)
        first = app.pending_for('Coffee')['at']
        self.recorder.calls[:] = []

        started = app.run_sequence_by_name('Coffee', announce=False)

        self.assertFalse(started)
        self.assertEqual(self.recorder.calls, [])
        self.assertEqual(app.pending_for('Coffee')['at'], first,
                         'the wait was pushed back by a press that did nothing')

    def test_nonsense_in_the_file_is_ignored_rather_than_believed(self):
        app = self.app()
        utils = sys.modules['addon_utils']
        utils.write_json(self.sequences.PENDING_FILE, [
            {'name': 'Coffee', 'step': 1, 'at': 1000.0},
            {'name': '', 'step': 1, 'at': 1000.0},
            {'name': 'Bad step', 'step': 'soon', 'at': 1000.0},
            {'name': 'Bad time', 'step': 1, 'at': 'later'},
            {'name': 'Backwards', 'step': -2, 'at': 1000.0},
            'not even a row',
        ])

        self.assertEqual([e['name'] for e in app.pending_sequences], ['Coffee'])

    # -- the paths that reach it -------------------------------------------

    def test_the_menus_hand_a_long_pause_back_rather_than_freezing(self):
        """A progress dialog cannot even be cancelled during a sleep."""
        import gui

        app = self.app()
        app._sequences = [self.coffee()]
        panel = gui.ControlPanel(app)

        # The class-wide guard is what makes this a real assertion: if the
        # menus stop deferring, this call sleeps for twelve minutes and the
        # guard turns that into a failure instead of a hang.
        panel.run_sequence(app.sequence_by_name('Coffee'))

        self.assertIsNotNone(app.pending_for('Coffee'),
                             'the menus slept through the brew')
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True)])

    def test_opening_a_waiting_sequence_offers_to_stop_it(self):
        """Pressing it again must not switch the coffee maker on a second time."""
        import gui

        app = self.app()
        app._sequences = [self.coffee()]
        panel = gui.ControlPanel(app)
        panel.run_sequence(app.sequence_by_name('Coffee'))
        self.recorder.calls[:] = []
        xbmcgui.YESNO_QUEUE.append(True)

        panel.run_sequence(app.sequence_by_name('Coffee'))

        self.assertEqual(self.recorder.calls, [], 'it started again')
        self.assertIsNone(app.pending_for('Coffee'), 'the stop did nothing')

    def test_a_scheduled_brew_defers_like_one_started_by_hand(self):
        """The coffee is on a clock at seven, not pressed. It must defer too."""
        app = self.app()
        morning = self.coffee()
        morning['time'] = '07:00'
        morning['days'] = [0, 1, 2, 3, 4]
        app._sequences = [morning]

        ran = app.run_due_sequences(
            now=datetime.datetime(2026, 8, 24, 7, 0))   # a Monday

        self.assertEqual(ran, ['Coffee'])
        # Switched on, and the switch-off written down rather than slept for.
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True)])
        self.assertIsNotNone(app.pending_for('Coffee'))

    def test_a_phase_sequence_defers_too(self):
        """A rerack phase runs a sequence; it is the same sequence either way."""
        import reracks as rerack_lib

        app = self.app()
        app._sequences = [self.coffee()]
        app._reracks = rerack_lib.normalise_all([
            rerack_lib.make_rerack('Alpha', [
                {'sequence': 'Coffee', 'time': '07:00'}])])
        app._week = ['Alpha'] * 7
        app._phase_state = set()

        ran = app.run_due_phases(now=datetime.datetime(2026, 8, 24, 7, 0))

        self.assertEqual(ran, ['Alpha phase 1'], 'the phase never fired')
        self.assertIsNotNone(app.pending_for('Coffee'),
                             'a phase slept through the brew')

    def test_a_tail_that_hits_another_long_pause_waits_again(self):
        """Three steps and two brews: the second wait must be written down too."""
        app = self.app()
        twice = self.sequences.make_sequence('Two brews', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'on', 'pause': 720},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Coffee Maker',
             'action': 'off', 'pause': 600},
            {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
             'action': 'on'},
        ])
        app._sequences = [twice]

        app.run_sequence_by_name('Two brews', announce=False)
        first = app.pending_for('Two brews')
        app.run_due_resumes(now=time.time() + 721)
        second = app.pending_for('Two brews')

        self.assertEqual(first['step'], 1)
        self.assertEqual(second['step'], 2, 'the second wait was lost')
        # The lamp is still owed, so it has not been switched on yet.
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True),
                          ('turn', 'WP9ABC#1', False)])

        app.run_due_resumes(now=time.time() + 1400)

        self.assertIsNone(app.pending_for('Two brews'))
        self.assertEqual(self.recorder.calls[-1][:3],
                         ('turn', 'WP9ABC#2', True))

    # -- the whole point ---------------------------------------------------

    def test_another_sequence_runs_while_the_coffee_brews(self):
        """The reason any of this exists."""
        app = self.app()
        lamp = self.sequences.make_sequence('Lamp on', [
            {'kind': 'power', 'driver': 'tuya', 'target': 'Lamp',
             'action': 'on'},
        ])
        app._sequences = [self.coffee(), lamp]

        app.run_sequence_by_name('Coffee', announce=False)
        # Mid-brew, and nothing about the box says no.
        started = app.run_sequence_by_name('Lamp on', announce=False)

        self.assertTrue(started, 'the brew was still holding the box')
        self.assertEqual([call[:3] for call in self.recorder.calls],
                         [('turn', 'WP9ABC#1', True),
                          ('turn', 'WP9ABC#2', True)])
        # And the coffee maker is still owed its switch-off.
        self.assertIsNotNone(app.pending_for('Coffee'))

    def test_a_wait_is_said_the_way_a_person_would_say_it(self):
        said = self.sequences.describe_wait
        self.assertEqual(said(720), '12 minutes')
        self.assertEqual(said(60), '1 minute')
        self.assertEqual(said(90), '1 min 30 sec')
        self.assertEqual(said(45), '45 seconds')
        self.assertEqual(said(1), '1 second')
        self.assertEqual(said(0), '0 seconds')


class TestReracks(unittest.TestCase):
    """A day laid out in nine phases, each holding a sequence."""

    SATURDAY = datetime.datetime(2026, 8, 22, 7, 0)     # a Saturday
    THURSDAY = datetime.datetime(2026, 8, 20, 7, 0)

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'paragon_tv', 'reracks',
                     'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import reracks

        self.reracks = reracks

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome
        import sequences

        app = ParagonHome()
        self.recorder = RecordingController()
        # A Govee lamp, so a light: colour and brightness, not just a switch.
        self.recorder.capabilities = lambda d: set(
            ['power', 'brightness', 'color', 'color_temp', 'state'])
        app.controller = self.recorder
        app._devices = [Device('AA:BB', name='Lamp', driver='govee',
                               lan=True)]
        app._scenes = [scene_lib.make_scene('Warshade', targets=['AA:BB'])]
        app._sequences = [
            sequences.make_sequence('Curtain Up',
                                    [{'kind': 'scene', 'target': 'Warshade'}]),
            sequences.make_sequence('Wind Down',
                                    [{'kind': 'power', 'target': 'AA:BB',
                                      'action': 'off'}]),
        ]
        return app

    def alpha(self, follow_tv=False):
        return self.reracks.make_rerack('Alpha', [
            {},
            {'sequence': 'Curtain Up', 'time': '07:00'},
            {'sequence': 'Wind Down', 'time': '23:30'},
            {},
            {'sequence': 'Curtain Up', 'time': '17:00'},
        ], follow_tv=follow_tv)

    def with_alpha(self, follow_tv=False, days=('Alpha',) * 7):
        app = self.app()
        app._reracks = self.reracks.normalise_all([self.alpha(follow_tv)])
        app._week = list(days)
        app._phase_state = set()
        return app

    # -- shape -------------------------------------------------------------

    def test_every_preset_paragon_tv_has_exists_here_too(self):
        """As Paragon TV's do. An empty one costs nothing.

        Ten of them: Paragon TV grew Zeta, and a day set to it has to find a
        rerack of the same name or the two stop lining up.
        """
        import paragon_tv

        presets = self.reracks.default_reracks()

        self.assertEqual([p['name'] for p in presets],
                         list(self.reracks.PRESET_NAMES))
        self.assertEqual(list(self.reracks.PRESET_NAMES),
                         list(paragon_tv.PRESET_NAMES))
        self.assertIn('Zeta', self.reracks.PRESET_NAMES)

    def test_a_phase_runs_once_however_long_the_history(self):
        """Aryez, 05:00: Rising ran five times back to back until the box was
        rebooted. Three weeks of "already ran" marks had built up, the save
        kept the last two hundred sorted -- Alpha's sort first -- and threw
        away the mark it had just written. Every look inside the catch-up
        window ran the phase again."""
        import datetime as dt

        app = self.with_alpha()
        first = dt.date(2026, 7, 25)
        for day in range(28):
            date = (first + dt.timedelta(days=day)).strftime('%Y-%m-%d')
            for rerack in ('Delta', 'Omega'):
                for phase in range(1, 6):
                    app.phase_state.add('%s#%d %s 05:00' % (rerack, phase, date))
        self.assertGreater(len(app.phase_state), 200)

        runs = [app.run_due_phases(
            now=self.SATURDAY + dt.timedelta(seconds=seconds))
            for seconds in (0, 5, 10, 60, 240)]
        self.assertEqual(runs, [['Alpha phase 2'], [], [], [], []])
        self.assertEqual(len(self.recorder.calls), 1)

        # And after a restart, from the file alone.
        again = self.with_alpha()
        again._phase_state = None
        self.assertEqual(again.run_due_phases(
            now=self.SATURDAY + dt.timedelta(seconds=30)), [])

    def test_old_marks_are_cleared_by_their_date(self):
        import datetime as dt

        today = dt.date(2026, 10, 9)
        marks = ['Alpha#5 2026-10-09 05:00', 'Zeta#2 2026-10-06 06:40',
                 'Alpha#1 2026-10-05 03:00', 'Omega#9 2026-09-30 21:00',
                 'not a mark']
        self.assertEqual(self.reracks.recent_marks(marks, today),
                         ['Alpha#5 2026-10-09 05:00',
                          'Zeta#2 2026-10-06 06:40'])

    def test_a_rerack_always_has_nine_phases(self):
        rerack = self.reracks.make_rerack('Alpha')

        self.assertEqual(len(rerack['phases']), 9)
        self.assertTrue(all(not p['sequence'] for p in rerack['phases']))

    def test_a_file_missing_presets_still_opens_on_all_nine(self):
        """A hand-edited or older file should not lose the familiar order."""
        presets = self.reracks.normalise_all([self.alpha()])

        self.assertEqual([p['name'] for p in presets],
                         list(self.reracks.PRESET_NAMES))
        self.assertEqual(len(self.reracks.filled_phases(presets[0])), 3)

    def test_an_unrecognised_preset_name_is_dropped(self):
        presets = self.reracks.normalise_all(
            [self.reracks.make_rerack('Rogue')])

        self.assertNotIn('Rogue', [p['name'] for p in presets])

    def test_a_phase_with_no_sequence_does_nothing_whatever_else_it_holds(self):
        phase = self.reracks.normalise_phase({'time': '07:00',
                                              'sequence': '  '})

        self.assertEqual(phase, {'time': '', 'sequence': ''})

    # -- the reuse this exists for -----------------------------------------

    def test_one_sequence_can_sit_in_several_phases_of_a_day(self):
        """The whole point: written once, used at several points in a day."""
        rerack = self.alpha()

        self.assertEqual(self.reracks.used_by([rerack], 'Curtain Up'),
                         ['Alpha phase 2', 'Alpha phase 5'])

    def test_each_of_those_phases_runs_at_its_own_time(self):
        app = self.with_alpha()

        morning = app.run_due_phases(now=self.SATURDAY)
        evening = app.run_due_phases(now=self.SATURDAY.replace(hour=17))

        self.assertEqual(morning, ['Alpha phase 2'])
        self.assertEqual(evening, ['Alpha phase 5'])

    # -- the week ----------------------------------------------------------

    def test_a_day_with_no_rerack_runs_nothing(self):
        app = self.with_alpha(days=('', '', '', '', '', '', ''))

        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])

    def test_only_the_day_that_has_it_runs_it(self):
        app = self.with_alpha(days=('Alpha', '', '', '', '', '', ''))

        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])
        # Monday
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY + datetime.timedelta(days=2)),
            ['Alpha phase 2'])

    def test_the_week_survives_a_restart(self):
        app = self.with_alpha(days=('', '', '', '', '', 'Alpha', ''))
        app.save_reracks()

        from paragon_home import ParagonHome
        again = ParagonHome()

        self.assertEqual(again.week[5], 'Alpha')
        self.assertEqual(len(again.reracks),
                         len(self.reracks.PRESET_NAMES))
        self.assertEqual(len(self.reracks.filled_phases(again.reracks[0])), 3)

    # -- firing ------------------------------------------------------------

    def test_a_phase_runs_once_a_day(self):
        app = self.with_alpha()

        app.run_due_phases(now=self.SATURDAY)

        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY
                               + datetime.timedelta(minutes=2)), [])

    def test_a_restart_does_not_repeat_a_phase(self):
        app = self.with_alpha()
        app.save_reracks()
        app.run_due_phases(now=self.SATURDAY)

        from paragon_home import ParagonHome
        again = ParagonHome()
        again.controller = self.recorder
        again._sequences = app._sequences

        self.assertEqual(again.run_due_phases(now=self.SATURDAY), [])

    def test_a_phase_naming_a_missing_sequence_says_so_and_carries_on(self):
        app = self.with_alpha()
        app._sequences = [s for s in app._sequences
                          if s['name'] != 'Curtain Up']

        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])
        # And it does not keep retrying it every tick.
        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])

    def test_the_sequence_actually_runs(self):
        app = self.with_alpha()

        app.run_due_phases(now=self.SATURDAY)

        self.assertEqual([call[:2] for call in self.recorder.calls],
                         [('turn', 'AA:BB')])

    # -- matching the week to Paragon TV ------------------------------------

    def test_matching_the_week_reads_paragon_tv_every_time(self):
        """A copy would drift; this cannot, because it is never ours."""
        self.install_tv(SaturdayPreset='1', MondayPreset='0')
        app = self.with_alpha(days=('', '', '', '', '', '', ''))
        app.set_week_follows_tv(True)

        self.assertEqual(app.effective_week()[5], 'Alpha')
        self.assertEqual(app.run_due_phases(now=self.SATURDAY),
                         ['Alpha phase 2'])

    def test_a_day_changed_in_paragon_tv_changes_here_with_nothing_pressed(self):
        self.install_tv(SaturdayPreset='0')
        app = self.with_alpha(days=('', '', '', '', '', '', ''))
        app.set_week_follows_tv(True)
        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])

        xbmcaddon.FOREIGN['script.paragontv']['SaturdayPreset'] = '1'

        self.assertEqual(app.run_due_phases(now=self.SATURDAY),
                         ['Alpha phase 2'])

    def test_our_own_days_are_kept_and_come_back(self):
        """Matching is a mode, not a one-way change to the table."""
        self.install_tv(SaturdayPreset='0')
        app = self.with_alpha(days=('', '', '', '', '', 'Alpha', ''))
        app.set_week_follows_tv(True)

        self.assertEqual(app.effective_week()[5], '')

        app.set_week_follows_tv(False)
        self.assertEqual(app.effective_week()[5], 'Alpha')

    def test_a_day_cannot_be_changed_while_the_week_is_matched(self):
        """It is not ours to change; changing it would silently do nothing."""
        self.install_tv()
        app = self.with_alpha(days=('', '', '', '', '', '', ''))
        app.set_week_follows_tv(True)

        app.set_day(5, 'Omega')

        self.assertEqual(app.week[5], '')

    def test_copying_the_week_takes_it_once_and_leaves_it_editable(self):
        """The other half: a starting point rather than a permanent link."""
        self.install_tv(SaturdayPreset='2', MondayPreset='1')
        app = self.with_alpha(days=('', '', '', '', '', '', ''))

        taken = app.copy_week_from_tv()

        self.assertEqual(taken, 2)
        self.assertEqual(app.week[0], 'Alpha')
        self.assertEqual(app.week[5], 'Omega')

        # And it stays put when Paragon TV moves on.
        xbmcaddon.FOREIGN['script.paragontv']['SaturdayPreset'] = '0'
        self.assertEqual(app.week[5], 'Omega')

    def test_matching_with_paragon_tv_switched_off_gives_a_blank_week(self):
        self.install_tv(EnablePresetSystem='false')
        app = self.with_alpha()
        app.set_week_follows_tv(True)

        self.assertEqual(app.effective_week(), ['' for _ in range(7)])
        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])

    def test_matching_without_paragon_tv_gives_a_blank_week(self):
        app = self.with_alpha()
        app.set_week_follows_tv(True)

        self.assertEqual(app.effective_week(), ['' for _ in range(7)])

    def test_whether_the_week_is_matched_survives_a_restart(self):
        self.install_tv()
        app = self.with_alpha()
        app.set_week_follows_tv(True)

        from paragon_home import ParagonHome

        self.assertTrue(ParagonHome().week_follows_tv)

    def test_reading_one_of_the_three_does_not_discard_another(self):
        """They share a file, and any of them can be asked for first."""
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._week = ['Alpha'] * 7

        following = app.week_follows_tv      # was clobbering the week

        self.assertFalse(following)
        self.assertEqual(app.week, ['Alpha'] * 7)

    # -- where the times come from -----------------------------------------

    def install_tv(self, **settings):
        # Paragon TV computes its times from a hardcoded anchor and offsets.
        # Alpha anchors at 03:00, so its phase 2 is 03:40 and its phase 5
        # is 04:45.
        base = {'EnablePresetSystem': 'true', 'SaturdayPreset': '1'}
        base.update(settings)
        xbmcaddon.install('script.paragontv', base)

    def test_its_own_times_need_no_paragon_tv_at_all(self):
        app = self.with_alpha(follow_tv=False)

        self.assertEqual(app.run_due_phases(now=self.SATURDAY),
                         ['Alpha phase 2'])

    def test_following_paragon_tv_takes_the_matching_presets_times(self):
        """Alpha here lines up with Alpha there, which is why the names match."""
        self.install_tv()
        app = self.with_alpha(follow_tv=True)

        # Its own phase 2 was 07:00; Paragon TV's Alpha phase 2 is 03:40.
        self.assertEqual(app.run_due_phases(now=self.SATURDAY), [])
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=3, minute=40)),
            ['Alpha phase 2'])

    def test_a_phase_paragon_tv_has_no_time_for_does_not_run(self):
        """Falling back to a stale local time would fire it at an hour
        nobody set."""
        self.install_tv()
        app = self.with_alpha(follow_tv=True)

        # Phase 3 has a local time of 23:30 and no Paragon TV time.
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=23, minute=30)),
            [])

    def test_a_phase_can_hold_the_lights_back_past_the_television(self):
        """The case the per-phase switch exists for.

        Phase 5 runs the lights at 07:00 of its own accord while phases 6
        onward take the television's word -- one rerack doing both, which is
        the ordinary arrangement rather than an exotic one.
        """
        xbmcaddon.install('script.paragontv', {
            'EnablePresetSystem': 'true', 'SaturdayPreset': '1'})
        app = self.app()
        app._reracks = self.reracks.normalise_all([
            self.reracks.make_rerack('Alpha', [
                {}, {}, {}, {},
                {'sequence': 'Curtain Up', 'time': '06:00'},
                {'sequence': 'Wind Down'},
            ])])
        app._week = ['Alpha'] * 7
        app._phase_state = set()

        # Paragon TV wakes at its own Alpha phase 5 of 04:45. Not ours.
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=4, minute=45)),
            [])
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=6, minute=0)),
            ['Alpha phase 5'])
        # And phase 6 goes when the television goes, at 07:15.
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=7, minute=15)),
            ['Alpha phase 6'])

    def test_a_phase_with_its_own_time_ignores_paragon_tv_entirely(self):
        self.install_tv()          # Alpha phase 2 is 03:40 there
        app = self.with_alpha(follow_tv=False)   # and 07:00 here

        self.assertEqual(app.run_due_phases(now=self.SATURDAY),
                         ['Alpha phase 2'])
        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=9)), [])

    def test_a_rerack_that_used_to_follow_tv_now_has_blank_phase_times(self):
        """The switch moved to the phase, so following became "no time"."""
        carried = self.reracks.normalise(
            {'name': 'Alpha', 'follow_tv': True,
             'phases': [{'sequence': 'Curtain Up', 'time': '07:00'}]})

        self.assertEqual(carried['phases'][0]['time'], '')
        self.assertTrue(self.reracks.follows_tv(carried['phases'][0]))
        self.assertNotIn('follow_tv', carried)

    def test_following_paragon_tv_with_it_switched_off_runs_nothing(self):
        self.install_tv(EnablePresetSystem='false')
        app = self.with_alpha(follow_tv=True)

        self.assertEqual(
            app.run_due_phases(now=self.SATURDAY.replace(hour=9)), [])

    def test_following_paragon_tv_without_it_installed_runs_nothing(self):
        app = self.with_alpha(follow_tv=True)

        for hour in (7, 9, 17, 19):
            self.assertEqual(
                app.run_due_phases(now=self.SATURDAY.replace(hour=hour)), [])


class TestAdoptingTheOldId(unittest.TestCase):
    """Kodi files saved data under the add-on id, and the id changed.

    Without this, updating an existing installation would open to an empty
    house: no devices, no scenes, no sequences, and a Tuya key to go and
    fetch again.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'paragon_home'):
            if name in sys.modules:
                del sys.modules[name]
        self.old = os.path.join(tempfile.gettempdir(), 'paragon-old-profile')
        if os.path.isdir(self.old):
            shutil.rmtree(self.old)
        os.makedirs(self.old)

    def tearDown(self):
        clean_profile()
        if os.path.isdir(self.old):
            shutil.rmtree(self.old)

    def install_old(self, files):
        for name, payload in files.items():
            handle = open(os.path.join(self.old, name), 'w')
            try:
                handle.write(payload)
            finally:
                handle.close()
        xbmcaddon.install('script.paragon.govee', {}, profile=self.old)

    def test_everything_saved_under_the_old_id_comes_across(self):
        self.install_old({
            'devices.json': '[{"device_id": "AA:BB", "name": "Hall Lamp"}]',
            'scenes.json': '[{"name": "Warshade"}]',
            'sequences.json': '[{"name": "Ignition"}]',
            'rerack_presets.json': '{"week": ["Alpha"]}',
            'tuya_keys.json': '{"wp9abc": "0123456789abcdef"}',
            'broadlink_codes.json': '{"EE:FF": {"TV power": "26"}}',
            'palette.json': '[{"name": "Paragon Purple"}]',
            'settings.xml': '<settings />',
        })
        import addon_utils

        taken = addon_utils.adopt_legacy_profile()

        self.assertEqual(len(taken), 8)
        from paragon_home import ParagonHome
        app = ParagonHome()
        self.assertEqual(app.devices[0].name, 'Hall Lamp')
        self.assertIsNotNone(app.scene_by_name('Warshade'))
        self.assertIsNotNone(app.sequence_by_name('Ignition'))

    def test_the_old_folder_is_left_exactly_as_it_was(self):
        """A copy, never a move: the older installation still works."""
        self.install_old({'devices.json': '[]', 'scenes.json': '[]'})
        import addon_utils

        addon_utils.adopt_legacy_profile()

        self.assertTrue(os.path.exists(
            os.path.join(self.old, 'devices.json')))

    def test_nothing_is_taken_when_there_is_already_something_here(self):
        """Only ever on a fresh install, so it cannot overwrite live data."""
        import addon_utils

        addon_utils.write_json('devices.json',
                               [{'device_id': 'CC:DD', 'name': 'Mine'}])
        self.install_old({'devices.json':
                          '[{"device_id": "AA:BB", "name": "Theirs"}]'})

        self.assertEqual(addon_utils.adopt_legacy_profile(), [])

        from paragon_home import ParagonHome
        self.assertEqual(ParagonHome().devices[0].name, 'Mine')

    def test_a_file_already_here_is_not_overwritten(self):
        import addon_utils

        addon_utils.write_json('scenes.json', [{'name': 'Kept'}])
        self.install_old({'devices.json': '[]',
                          'scenes.json': '[{"name": "Replaced"}]'})

        taken = addon_utils.adopt_legacy_profile()

        self.assertIn('devices.json', taken)
        self.assertNotIn('scenes.json', taken)

    def test_nothing_happens_when_the_old_add_on_is_gone(self):
        import addon_utils

        self.assertEqual(addon_utils.adopt_legacy_profile(), [])

    def test_only_our_own_kinds_of_file_are_taken(self):
        self.install_old({'devices.json': '[]', 'notes.txt': 'hello',
                          'icon.png': 'x'})
        import addon_utils

        taken = addon_utils.adopt_legacy_profile()

        self.assertEqual(taken, ['devices.json'])


class TestParagonTV(unittest.TestCase):
    """Reading Paragon TV's own Sequence schedule, exactly as it reads it."""

    SATURDAY = datetime.datetime(2026, 8, 22, 18, 0)
    THURSDAY = datetime.datetime(2026, 8, 20, 18, 0)

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'paragon_home', 'paragon_tv', 'sequences'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def install_tv(self, **settings):
        """Paragon TV as Kodi would present it, with its own settings."""
        # No phase times: Paragon TV computes them from a hardcoded anchor
        # and offsets, and the settings fields are a disabled copy.
        base = {'EnablePresetSystem': 'true',
                # The index of the preset, which is what the setting holds.
                'SaturdayPreset': '1',        # Alpha
                'ThursdayPreset': '6'}        # Sigma, a satellite preset
        base.update(settings)
        xbmcaddon.install('script.paragontv', base)
        import paragon_tv
        return paragon_tv

    def test_it_notices_when_paragon_tv_is_not_installed(self):
        import paragon_tv

        self.assertFalse(paragon_tv.installed())
        self.assertFalse(paragon_tv.enabled())
        self.assertEqual(paragon_tv.todays_preset(self.SATURDAY), '')

    def test_a_day_setting_holds_an_index_and_not_a_name(self):
        """Reading it as a name would silently find nothing at all."""
        tv = self.install_tv()

        self.assertEqual(tv.todays_preset(self.SATURDAY), 'Alpha')
        self.assertEqual(tv.preset_for_day(3), 'Sigma')

    def test_a_day_set_to_none_has_no_preset(self):
        tv = self.install_tv(SaturdayPreset='0')

        self.assertEqual(tv.todays_preset(self.SATURDAY), '')

    def test_an_index_out_of_range_is_no_preset_rather_than_a_crash(self):
        for value in ('99', '-1', 'Alpha', ''):
            tv = self.install_tv(SaturdayPreset=value)
            self.assertEqual(tv.todays_preset(self.SATURDAY), '',
                             'accepted %r as a preset index' % value)

    def test_phase_times_are_the_anchor_plus_its_offsets(self):
        """Alpha anchors at 03:00 and its first offset is 40 minutes."""
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Alpha', 1), '03:00')
        self.assertEqual(tv.phase_time('Alpha', 2), '03:40')
        self.assertEqual(tv.phase_time('Alpha', 9), '17:45')

    def test_the_computed_times_match_paragon_tvs_own_log(self):
        """Delta, taken from a line Paragon TV printed on the real box."""
        tv = self.install_tv()

        self.assertEqual(
            tv.compute_phase_times('Delta'),
            {1: '05:00', 2: '05:40', 3: '06:00', 4: '06:05', 5: '06:45',
             6: '12:15', 7: '13:45', 8: '17:15', 9: '17:45'})

    def test_a_stored_phase_time_is_ignored(self):
        """Paragon TV's own settings fields are disabled copies, not sources."""
        tv = self.install_tv(AlphaPhase2Time='23:59')

        self.assertEqual(tv.phase_time('Alpha', 2), '03:40')

    def test_an_offset_crossing_midnight_wraps(self):
        """Alpha anchors at 03:00 and its last offset is 885 minutes."""
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Alpha', 9), '17:45')
        self.assertEqual(tv.compute_phase_times('Omega')[9], '20:30')

    def test_a_satellite_has_neither_a_maintenance_phase_nor_a_push(self):
        """Both belong to the master alone, so neither has a time at all.

        Maintenance is work done once for everyone; the push is by definition
        what a master does TO a satellite. A satellite anchors at phase 2 and
        its offsets step over phase 4.
        """
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Sigma', 1), '')
        self.assertEqual(tv.phase_time('Sigma', 2), '04:25')
        self.assertEqual(tv.phase_time('Sigma', 3), '04:35')
        self.assertEqual(tv.phase_time('Sigma', 4), '')
        self.assertEqual(tv.phase_time('Sigma', 5), '04:45')

    def test_no_satellite_anywhere_has_a_push_or_a_maintenance_phase(self):
        """The masters keep both, so this is a property of being a satellite
        rather than something true of Sigma by accident.

        Phases 1 and 4 are named here rather than read from
        MASTER_ONLY_PHASES. A test that asks the code which phases to check
        agrees with the code by construction and can never disagree with it.
        """
        tv = self.install_tv()

        for preset in tv.PRESET_NAMES:
            satellite = preset in tv.SATELLITE_PRESETS
            for phase in (1, 4):                 # maintenance, push
                self.assertEqual(
                    not tv.phase_time(preset, phase), satellite,
                    '%s phase %d' % (preset, phase))

    def test_dropping_the_push_left_every_other_satellite_phase_alone(self):
        """The offsets shifted along one when the push came out of them, so
        the thing to check is that nothing else moved with it."""
        tv = self.install_tv()

        self.assertEqual(
            tv.compute_phase_times('Zeta'),
            {2: '06:20', 3: '06:40', 5: '06:55', 6: '12:15', 7: '13:45',
             8: '17:15', 9: '17:55'})

    def test_omicron_keeps_omegas_clock_from_the_first_wake_on(self):
        """The second master and satellite pair, kept together the same way.

        Omicron differs from Sigma in that it already started up after its
        master had pushed, so the two part only over the maintenance window
        rather than over the startup as well.
        """
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Omicron', 1), '')     # no maintenance
        self.assertEqual(tv.phase_time('Omicron', 4), '')     # no push
        for phase in range(5, 10):
            self.assertEqual(
                tv.phase_time('Omicron', phase), tv.phase_time('Omega', phase),
                'phase %d differs between Omega and its satellite' % phase)

    def test_omegas_evening_block(self):
        """Pinned outright, being the half of the day that was reset."""
        tv = self.install_tv()

        self.assertEqual(
            [tv.phase_time('Omega', p) for p in range(6, 10)],
            ['10:15', '19:15', '19:45', '20:30'])

    def test_moving_omega_left_its_morning_and_alpha_alone(self):
        """Only phases 7 to 10 moved, and only on the Omega pair."""
        tv = self.install_tv()

        self.assertEqual(
            [tv.shutdown_time('Omega')]
            + [tv.phase_time('Omega', p) for p in range(1, 6)],
            ['01:30', '05:00', '05:40', '06:00', '06:05', '06:45'])
        self.assertEqual(
            [tv.phase_time('Alpha', p) for p in range(6, 10)],
            ['07:15', '16:15', '17:15', '17:45'])

    def test_sigma_keeps_alphas_clock_from_the_first_wake_on(self):
        """Master and satellite share the whole viewing day. They part only
        over the early phases, where the two boxes have different work."""
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Sigma', 1), '')      # no maintenance
        for phase in range(5, 10):
            self.assertEqual(
                tv.phase_time('Sigma', phase), tv.phase_time('Alpha', phase),
                'phase %d differs between Alpha and its satellite' % phase)

    def test_sigma_starts_up_after_its_master_has_pushed(self):
        """The reason the two part early. A satellite that starts before the
        push comes up on yesterday's channels and goes down again before
        today's have arrived."""
        tv = self.install_tv()

        self.assertGreater(tv.phase_time('Sigma', 2),   # its first startup
                           tv.phase_time('Alpha', 4))   # the master's push

    def test_no_two_phases_of_a_preset_share_a_time(self):
        """Paragon TV checks its phases down an elif chain, so two phases at
        the same minute means the second one never runs at all.

        Omicron, Theta and Lambda used to share 06:25 between their first
        shutdown and their push. Taking the push off satellites altogether
        took that with it, so this can be strict about every phase that has
        a time at all.
        """
        tv = self.install_tv()

        for preset in tv.PRESET_NAMES:
            times = [t for t in [tv.shutdown_time(preset)]
                     + [tv.phase_time(preset, p) for p in range(1, 10)] if t]
            self.assertEqual(sorted(times), sorted(set(times)),
                             '%s has two phases at the same minute'
                             % preset)

    def test_zeta_is_the_tenth_preset(self):
        """Paragon TV grew one, and a day set to it must find a rerack."""
        tv = self.install_tv(SaturdayPreset='10')

        self.assertEqual(tv.todays_preset(self.SATURDAY), 'Zeta')
        # A satellite, so phase 2 is the anchor itself.
        self.assertEqual(tv.phase_time('Zeta', 1), '')
        self.assertEqual(tv.phase_time('Zeta', 2), '06:20')
        self.assertEqual(tv.phase_time('Zeta', 3), '06:40')

    def test_satellite_mode_means_today_cannot_be_known_from_here(self):
        """Paragon TV asks the master over SSH; there is nothing local to read."""
        tv = self.install_tv(SatelliteMode='true')

        self.assertEqual(tv.todays_preset(self.SATURDAY), '')
        self.assertEqual(tv.week(), ['' for _ in range(7)])
        self.assertIn('Satellite Mode', tv.report('Alpha', self.SATURDAY))
        # Its phase times are still knowable, because they are not per-box.
        self.assertEqual(tv.phase_time('Alpha', 2), '03:40')

    def tv_source(self, anchors=None, shutdowns=None):
        """A Paragon TV folder whose ptv_preset_timer.py holds this mirror's
        own tables, with any anchors or shutdowns given changed -- Paragon TV
        having moved since the mirror was written."""
        import paragon_tv as mirror

        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        lib = os.path.join(folder, 'resources', 'lib')
        os.makedirs(lib)
        anchor_times = dict(mirror.ANCHOR_TIMES, **(anchors or {}))
        shutdown_times = dict(mirror.SHUTDOWN_TIMES, **(shutdowns or {}))
        handle = open(os.path.join(lib, 'ptv_preset_timer.py'), 'w')
        try:
            handle.write('class PresetTimer(object):\n'
                         '    def __init__(self):\n'
                         '        self.satellite_phases = %r\n'
                         '        self.phase_offsets = %r\n'
                         '        self.anchor_times = %r\n'
                         '        self.shutdown_times = %r\n'
                         % (mirror.SATELLITE_PHASES, mirror.PHASE_OFFSETS,
                            anchor_times, shutdown_times))
        finally:
            handle.close()
        return folder

    def test_drift_is_checked_against_paragon_tvs_source(self):
        """Paragon TV runs off the tables in its source. The time fields on
        its settings page are a disabled copy it ignores and Kodi never
        purges, so a stale one there is not drift; a source that moved is."""
        tv = self.install_tv()
        xbmcaddon.install('script.paragontv', xbmcaddon.FOREIGN[
            'script.paragontv'], path=self.tv_source())
        self.assertIn("These match Paragon TV's own schedule",
                      tv.report('Alpha', self.SATURDAY))

        tv = self.install_tv(AlphaPhase2Time='06:00')
        xbmcaddon.install('script.paragontv', xbmcaddon.FOREIGN[
            'script.paragontv'], path=self.tv_source())
        text = tv.report('Alpha', self.SATURDAY)
        self.assertNotIn('no longer agree', text,
                         'a stale settings copy was taken for drift')

        xbmcaddon.install('script.paragontv', xbmcaddon.FOREIGN[
            'script.paragontv'], path=self.tv_source(
                anchors={'Alpha': '04:00'}, shutdowns={'Alpha': '00:45'}))
        text = tv.report('Alpha', self.SATURDAY)
        self.assertIn('no longer agree', text)
        self.assertIn('Phase 1: Paragon TV runs 04:00, this says 03:00', text)
        self.assertIn('Initial shutdown: Paragon TV runs 00:45, '
                      'this says 00:30', text)

    def test_an_unreadable_source_says_it_could_not_be_checked(self):
        tv = self.install_tv()
        xbmcaddon.install('script.paragontv', xbmcaddon.FOREIGN[
            'script.paragontv'], path=tempfile.mkdtemp())
        text = tv.report('Alpha', self.SATURDAY)
        self.assertIn('could not be read from its source', text)
        self.assertNotIn('no longer agree', text)

    def test_a_phase_number_out_of_range_has_no_time(self):
        tv = self.install_tv()

        self.assertEqual(tv.phase_time('Alpha', 0), '')
        self.assertEqual(tv.phase_time('Alpha', 10), '')

    def test_the_status_says_what_today_holds(self):
        tv = self.install_tv()

        text = tv.status(self.SATURDAY)

        self.assertIn('Alpha', text)
        self.assertIn('03:00', text)          # its anchor
        self.assertIn('03:40', text)          # anchor + its first offset
        self.assertIn('maintenance', text)

    def test_the_status_says_when_there_is_nothing_to_say(self):
        import paragon_tv
        self.assertIn('not installed', paragon_tv.status(self.SATURDAY))

        tv = self.install_tv(EnablePresetSystem='false')
        self.assertIn('switched off', tv.status(self.SATURDAY))

        tv = self.install_tv(SaturdayPreset='0')
        self.assertIn('no preset scheduled', tv.status(self.SATURDAY))

    def test_the_report_names_which_of_the_four_things_went_wrong(self):
        """"No time for it" is true and says nothing about why."""
        import paragon_tv

        # 1. Not there at all.
        self.assertIn('not installed', paragon_tv.report('Alpha',
                                                         self.SATURDAY))

        # 2. There, but switched off.
        tv = self.install_tv(EnablePresetSystem='false')
        self.assertIn('OFF', tv.report('Alpha', self.SATURDAY))

        # 3. On, but a preset Paragon Home has no timings for -- which is
        #    what a new preset in Paragon TV would look like from here.
        tv = self.install_tv()
        text = tv.report('Kappa', self.SATURDAY)
        self.assertIn('None at all', text)

        # 4. On, with a preset it does know.
        text = tv.report('Alpha', self.SATURDAY)
        self.assertIn('03:40', text)
        self.assertNotIn('None at all', text)

    def _paragon_tv_declaring(self, settings_xml, **settings):
        """A Paragon TV whose own settings page declares what is given.

        The point is a build whose scheme differs from the published one --
        which is exactly what turned up in practice, and is invisible from
        here unless something reads the settings page itself.
        """
        root = os.path.join(tempfile.gettempdir(), 'fake-paragontv')
        resources = os.path.join(root, 'resources')
        if os.path.isdir(root):
            shutil.rmtree(root)
        os.makedirs(resources)
        handle = open(os.path.join(resources, 'settings.xml'), 'w')
        try:
            handle.write(settings_xml)
        finally:
            handle.close()
        self.addCleanup(shutil.rmtree, root, True)

        base = {'EnablePresetSystem': 'true', 'SaturdayPreset': '1'}
        base.update(settings)
        xbmcaddon.install('script.paragontv', base, path=root)
        import paragon_tv
        return paragon_tv

    def test_it_reports_the_names_the_installed_build_actually_uses(self):
        """When a build stores its times some other way, say so with names."""
        tv = self._paragon_tv_declaring(
            '<settings>'
            '<setting id="EnablePresetSystem" type="bool"/>'
            '<setting id="KappaAnchorTime" type="time"/>'
            '<setting id="KappaPhase2Offset" type="number"/>'
            '</settings>')

        text = tv.report('Kappa', self.SATURDAY)

        self.assertIn('KappaAnchorTime', text)
        self.assertIn('KappaPhase2Offset', text)

    def test_it_says_when_the_build_mentions_the_preset_nowhere(self):
        tv = self._paragon_tv_declaring(
            '<settings><setting id="EnablePresetSystem" type="bool"/>'
            '</settings>')

        self.assertIn('declares no setting mentioning Kappa',
                      tv.report('Kappa', self.SATURDAY))

    def test_an_unreadable_settings_page_is_not_mistaken_for_our_own(self):
        """An empty add-on path once joined to a relative one and read ours."""
        import paragon_tv

        xbmcaddon.install('script.paragontv',
                          {'EnablePresetSystem': 'true'})

        self.assertEqual(paragon_tv.setting_ids(), [])
        self.assertIn('could not be read',
                      paragon_tv.report('Kappa', self.SATURDAY))

    def test_the_report_lists_all_nine_phases_whether_set_or_not(self):
        tv = self.install_tv()

        text = tv.report('Sigma', self.SATURDAY)

        for phase in range(1, 10):
            self.assertIn('Phase %d' % phase, text)
        # Sigma is a satellite, so phase 1 is the one with nothing.
        self.assertIn('Phase 1  (none)', text)

    def test_the_report_says_what_today_runs(self):
        tv = self.install_tv()

        self.assertIn('Today it runs: Alpha',
                      tv.report('Alpha', self.SATURDAY))

    # -- a sequence following a phase ----------------------------------------

    def app(self, tv=None):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.recorder = RecordingController()
        # A Govee lamp, so a light: colour and brightness, not just a switch.
        self.recorder.capabilities = lambda d: set(
            ['power', 'brightness', 'color', 'color_temp', 'state'])
        app.controller = self.recorder
        app._devices = [Device('AA:BB', name='Lamp', driver='govee',
                               lan=True)]
        app._scenes = [scene_lib.make_scene('Warshade', targets=['AA:BB'])]
        return app

    def following(self, phase):
        import sequences

        return sequences.make_sequence(
            'Curtain Up', [{'kind': 'scene', 'target': 'Warshade'}],
            phase=phase)

    def test_a_sequence_can_hang_off_a_phase_instead_of_a_clock(self):
        self.install_tv()
        app = self.app()
        app._sequences = [self.following(2)]

        # Saturday is Alpha, whose phase 2 is 03:00 + 40 minutes.
        at_alpha_two = self.SATURDAY.replace(hour=3, minute=40)

        self.assertEqual(app.run_due_sequences(now=at_alpha_two),
                         ['Curtain Up'])

    def test_it_does_not_run_at_another_phases_time(self):
        self.install_tv()
        app = self.app()
        app._sequences = [self.following(2)]

        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=23, minute=30)),
            [])

    def test_it_follows_today_preset_rather_than_a_fixed_time(self):
        """The same sequence runs at a different hour on a different day."""
        # Omicron rather than the fixture's Sigma: Sigma keeps Alpha's clock
        # exactly now, so it can no longer show two days running at two
        # different hours. Omicron anchors at 06:15 and still can.
        self.install_tv(ThursdayPreset='7')
        app = self.app()
        app._sequences = [self.following(2)]

        # Thursday is Omicron, whose phase 2 is its anchor of 06:15 rather
        # than Alpha's 03:40.
        self.assertEqual(
            app.run_due_sequences(now=self.THURSDAY.replace(hour=3,
                                                            minute=40)), [])
        self.assertEqual(
            app.run_due_sequences(now=self.THURSDAY.replace(hour=6,
                                                            minute=15)),
            ['Curtain Up'])

    def test_it_does_not_run_on_a_day_with_no_preset(self):
        self.install_tv(SaturdayPreset='0')
        app = self.app()
        app._sequences = [self.following(2)]

        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=7)), [])

    def test_it_does_not_run_when_paragon_tv_is_switched_off(self):
        """Paragon TV's own master switch governs this too."""
        self.install_tv(EnablePresetSystem='false')
        app = self.app()
        app._sequences = [self.following(2)]

        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=7)), [])

    def test_it_does_nothing_at_all_without_paragon_tv(self):
        app = self.app()
        app._sequences = [self.following(2)]

        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=7)), [])

    def test_a_phase_a_satellite_preset_lacks_simply_never_comes_round(self):
        self.install_tv()
        app = self.app()
        app._sequences = [self.following(1)]      # maintenance

        # Thursday is Sigma, a satellite, which has no phase 1 at all.
        for hour in (4, 5, 6):
            self.assertEqual(
                app.run_due_sequences(now=self.THURSDAY.replace(hour=hour)),
                [], 'ran at %d on a satellite day' % hour)
        # Saturday is Alpha, whose phase 1 is its anchor of 03:00.
        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=3)),
            ['Curtain Up'])

    def test_it_still_runs_only_once_a_day(self):
        self.install_tv()
        app = self.app()
        app._sequences = [self.following(2)]
        at_seven = self.SATURDAY.replace(hour=7)

        app.run_due_sequences(now=at_seven)

        self.assertEqual(
            app.run_due_sequences(now=at_seven + datetime.timedelta(minutes=2)),
            [])

    def test_a_phase_that_moves_re_arms_the_sequence(self):
        """The record holds the time, so a phase that moved counts as new.

        Paragon TV's timings are hardcoded rather than settings now, so this
        moves the table itself -- which is what a Paragon TV update would do.
        """
        tv = self.install_tv()
        app = self.app()
        app._sequences = [self.following(2)]
        app.run_due_sequences(now=self.SATURDAY.replace(hour=3, minute=40))

        self.addCleanup(tv.ANCHOR_TIMES.__setitem__, 'Alpha',
                        tv.ANCHOR_TIMES['Alpha'])
        tv.ANCHOR_TIMES['Alpha'] = '07:20'          # phase 2 becomes 08:00

        self.assertEqual(
            app.run_due_sequences(now=self.SATURDAY.replace(hour=8)),
            ['Curtain Up'])

    def test_following_a_phase_reads_as_such(self):
        import sequences

        self.assertEqual(sequences.describe_schedule(self.following(3)),
                         'Paragon TV phase 3 (shut down)')

    def test_paragon_tv_settings_are_never_written_to(self):
        """A working television setup must not be disturbed by any of this."""
        tv = self.install_tv()
        before = dict(xbmcaddon.FOREIGN['script.paragontv'])
        app = self.app()
        app._sequences = [self.following(2)]

        app.run_due_sequences(now=self.SATURDAY.replace(hour=7))

        self.assertEqual(xbmcaddon.FOREIGN['script.paragontv'], before)


class TestHexColours(unittest.TestCase):
    """The Govee app hands out 8-digit codes, so pasting one must work."""

    def test_six_and_three_digit_forms(self):
        self.assertEqual(scene_lib.parse_hex_color('FF8800')[0], (255, 136, 0))
        self.assertEqual(scene_lib.parse_hex_color('#FF8800')[0], (255, 136, 0))
        self.assertEqual(scene_lib.parse_hex_color('f80')[0], (255, 136, 0))
        self.assertEqual(scene_lib.parse_hex_color(' ff 88 00 ')[0],
                         (255, 136, 0))

    def test_leading_ff_is_read_as_alpha_first(self):
        rgb, note = scene_lib.parse_hex_color('FFFF2896')
        self.assertEqual(rgb, (255, 40, 150))
        self.assertIn('AARRGGBB', note)

    def test_real_govee_codes(self):
        """Straight out of the Govee app.

        The RRGGBBAA reading of these would mean alphas of 7F and 3C -- bulbs
        at 50% and 23% transparency -- so AARRGGBB is the only sensible one.
        """
        rgb, note = scene_lib.parse_hex_color('FF3C447F')
        self.assertEqual(rgb, (60, 68, 127))     # deep slate blue
        self.assertIn('AARRGGBB', note)

        rgb, note = scene_lib.parse_hex_color('FF7F3C3C')
        self.assertEqual(rgb, (127, 60, 60))     # deep brick red
        self.assertIn('AARRGGBB', note)

    def test_a_govee_code_whose_last_byte_is_ff_still_reads_as_argb(self):
        """The ambiguous default has to match Govee, not just be a coin flip.

        A Govee colour with blue at full lands on FF at both ends, and the
        alpha-first default is what keeps that correct.
        """
        rgb, note = scene_lib.parse_hex_color('FF3C44FF')
        self.assertEqual(rgb, (60, 68, 255))
        self.assertIn('ambiguous', note)

    def test_trailing_ff_is_read_as_alpha_last(self):
        rgb, note = scene_lib.parse_hex_color('2896FFFF')
        self.assertEqual(rgb, (40, 150, 255))
        self.assertIn('RRGGBBAA', note)

    def test_ambiguous_codes_default_to_alpha_first_and_say_so(self):
        """FF at both ends, or neither, cannot be told apart."""
        rgb, note = scene_lib.parse_hex_color('FF00FFFF')
        self.assertEqual(rgb, (0, 255, 255))
        self.assertIn('ambiguous', note)

        rgb, note = scene_lib.parse_hex_color('8000FF80')
        self.assertEqual(rgb, (0, 255, 128))
        self.assertIn('ambiguous', note)

    def test_six_digit_codes_carry_no_note(self):
        """Nothing was inferred, so there is nothing to warn about."""
        self.assertEqual(scene_lib.parse_hex_color('FF8800')[1], '')

    def test_rubbish_is_rejected_with_a_reason(self):
        for bad in ('nope', 'FF88', '', None, 'GGGGGG', 'FF8800AABB'):
            rgb, reason = scene_lib.parse_hex_color(bad)
            self.assertIsNone(rgb, bad)
            self.assertTrue(reason)

    def test_the_error_mentions_both_accepted_lengths(self):
        _rgb, reason = scene_lib.parse_hex_color('FF88')
        self.assertIn('6 or 8', reason)


class TestColourMix(unittest.TestCase):
    """Several colours spread evenly but randomly over the lights."""

    @staticmethod
    def devices(count):
        return [Device('%02X' % i, name='Light %d' % i, lan=True)
                for i in range(count)]

    def test_even_split_over_many_lights(self):
        """25 lights and 3 colours must be 9/8/8, not whatever chance gives."""
        dealt = scene_lib.deal_colors(['R', 'G', 'B'], 25)
        counts = sorted([dealt.count(c) for c in ('R', 'G', 'B')])
        self.assertEqual(counts, [8, 8, 9])
        self.assertEqual(len(dealt), 25)

    def test_even_split_when_it_divides_exactly(self):
        dealt = scene_lib.deal_colors(['R', 'G'], 10)
        self.assertEqual(dealt.count('R'), 5)
        self.assertEqual(dealt.count('G'), 5)

    def test_more_colours_than_lights_uses_a_subset_once_each(self):
        dealt = scene_lib.deal_colors(['R', 'G', 'B', 'Y'], 2)
        self.assertEqual(len(dealt), 2)
        self.assertEqual(len(set(dealt)), 2)

    def test_the_spare_light_does_not_always_go_to_the_same_colour(self):
        """Repeat-and-truncate alone would hand it to the first colour every
        time, which is a visible bias over repeated applications."""
        winners = set()
        for _ in range(60):
            dealt = scene_lib.deal_colors(['R', 'G', 'B'], 25)
            winners.add([c for c in ('R', 'G', 'B') if dealt.count(c) == 9][0])
        self.assertEqual(winners, {'R', 'G', 'B'})

    def test_the_arrangement_changes_between_applications(self):
        first = scene_lib.deal_colors(['R', 'G', 'B'], 25)
        self.assertTrue(any(scene_lib.deal_colors(['R', 'G', 'B'], 25) != first
                            for _ in range(40)))

    def test_empty_inputs_are_handled(self):
        self.assertEqual(scene_lib.deal_colors([], 5), [])
        self.assertEqual(scene_lib.deal_colors(['R'], 0), [])

    def test_applying_a_mix_gives_every_light_one_of_the_colours(self):
        devices = self.devices(7)
        scene = scene_lib.make_scene(
            'Party', brightness=60, mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}])

        controller = RecordingController()
        applied, errors = scene_lib.apply_scene(controller, scene, devices)

        self.assertEqual(applied, 7)
        self.assertEqual(errors, [])
        colors = [c[2:] for c in controller.calls if c[0] == 'color']
        self.assertEqual(len(colors), 7)
        self.assertEqual(set(colors), {(255, 0, 0), (0, 0, 255)})
        # Even: 4 and 3, in some order.
        self.assertEqual(sorted([colors.count((255, 0, 0)),
                                 colors.count((0, 0, 255))]), [3, 4])

        # Brightness still applies to all of them.
        self.assertEqual(len([c for c in controller.calls
                              if c[0] == 'brightness']), 7)

    def test_applying_a_mix_does_not_write_back_into_the_scene(self):
        """The dealt colour is per-application, not a scene edit."""
        devices = self.devices(4)
        scene = scene_lib.make_scene(
            'Party', mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}])
        before = json.dumps(scene, sort_keys=True)

        scene_lib.apply_scene(RecordingController(), scene, devices)
        self.assertEqual(json.dumps(scene, sort_keys=True), before)

    def test_a_captured_per_light_entry_wins_over_the_mix(self):
        one, two = self.devices(2)
        scene = scene_lib.make_scene(
            'Party', mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]}],
            devices={one.device_id: {'power': 'on', 'brightness': 10,
                                     'mode': scene_lib.MODE_TEMP,
                                     'kelvin': 2200,
                                     'color': [255, 255, 255]}})

        controller = RecordingController()
        scene_lib.apply_scene(controller, scene, [one, two])

        self.assertIn(('temp', one.device_id, 2200), controller.calls)
        self.assertIn(('color', two.device_id, 255, 0, 0), controller.calls)

    def test_a_mix_survives_a_json_round_trip(self):
        scene = scene_lib.make_scene(
            'Party', mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}])
        restored = scene_lib.normalise(json.loads(json.dumps(scene)))

        self.assertEqual(restored['mode'], scene_lib.MODE_MIX)
        self.assertEqual([e['name'] for e in restored['colors']],
                         ['Red', 'Blue'])

    def test_a_mix_with_no_colours_degrades_to_leaving_colour_alone(self):
        scene = scene_lib.normalise({'name': 'Empty',
                                     'mode': scene_lib.MODE_MIX,
                                     'colors': []})
        self.assertEqual(scene['mode'], scene_lib.MODE_NONE)

    def test_bare_rgb_entries_are_accepted_and_named_by_hex(self):
        scene = scene_lib.normalise({'name': 'Hand edited',
                                     'mode': scene_lib.MODE_MIX,
                                     'colors': [[255, 40, 150], 'junk',
                                                {'color': [0, 255, 0]}]})
        self.assertEqual([e['name'] for e in scene['colors']],
                         ['#FF2896', '#00FF00'])

    def test_describe_mentions_the_mix(self):
        scene = scene_lib.make_scene(
            'Party', brightness=60, mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}])
        text = scene_lib.describe(scene)
        self.assertIn('mix of 2 colours', text)
        self.assertIn('60%', text)


class TestCycling(unittest.TestCase):
    """Stepping a mix scene through its colours on a timer."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'palette', 'scenes'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def build(self, count=4, interval=60):
        import scenes as fresh_scenes
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('%02X' % i, name='Light %d' % i, lan=True,
                               ip='10.0.0.%d' % (i + 1))
                        for i in range(count)]
        recorder = RecordingController()
        app.controller = recorder

        scene = fresh_scenes.make_scene(
            'Party', mode=fresh_scenes.MODE_MIX, cycle=interval,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Green', 'color': [0, 255, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}])
        app.save_scene(scene)
        return app, recorder, fresh_scenes

    def test_rotation_keeps_the_even_spread(self):
        import scenes as fresh_scenes

        ids = ['%02X' % i for i in range(25)]
        assignment = fresh_scenes.deal_assignment(3, ids)
        for _step in range(6):
            counts = sorted([list(assignment.values()).count(i)
                             for i in range(3)])
            self.assertEqual(counts, [8, 8, 9])
            assignment = fresh_scenes.rotate_assignment(assignment, 3)

    def test_rotation_moves_every_light_to_a_new_colour(self):
        import scenes as fresh_scenes

        before = fresh_scenes.deal_assignment(3, ['A', 'B', 'C', 'D'])
        after = fresh_scenes.rotate_assignment(before, 3)
        for key in before:
            self.assertNotEqual(before[key], after[key])

    def test_powering_off_stops_the_cycle(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        self.assertIsNotNone(app.read_cycle())

        app.power_all(False)

        self.assertIsNone(app.read_cycle())

    def test_powering_on_stops_the_cycle_too(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))

        app.power_all(True)

        self.assertIsNone(app.read_cycle())

    def test_setting_brightness_by_hand_stops_the_cycle(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))

        app.brightness_all(20)

        self.assertIsNone(app.read_cycle())

    def test_setting_a_colour_by_hand_stops_the_cycle(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))

        app.color_all([10, 20, 30])

        self.assertIsNone(app.read_cycle())

    def test_a_power_step_in_a_sequence_stops_the_cycle(self):
        """The reported case: a shutdown sequence run from Paragon TV."""
        import sequences as sequence_lib

        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        self.assertIsNotNone(app.read_cycle())

        sequence = sequence_lib.make_sequence('Shutdown', steps=[
            {'kind': sequence_lib.KIND_POWER, 'driver': 'govee',
             'target': sequence_lib.TARGET_ALL,
             'action': sequence_lib.ACTION_OFF}])
        app.run_sequence(sequence, announce=False)

        self.assertIsNone(app.read_cycle())

    def test_a_cycle_step_does_not_stop_its_own_cycle(self):
        """cycle_step goes to the scene engine directly, not through _each."""
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))

        self.assertTrue(app.cycle_step(now=1000.0))

        self.assertIsNotNone(app.read_cycle())

    def test_applying_a_cycling_scene_starts_the_cycle(self):
        app, _recorder, _lib = self.build()

        app.apply_scene(app.scene_by_name('Party'))

        state = app.read_cycle()
        self.assertIsNotNone(state)
        self.assertEqual(state['scene'], 'Party')
        self.assertEqual(state['interval'], 60)
        self.assertEqual(len(state['assignment']), 4)
        self.assertTrue(os.path.isfile(os.path.join(PROFILE, 'cycle.json')))

    def test_applying_a_plain_scene_stops_a_running_cycle(self):
        """Otherwise dimming for a film gets overwritten by the party."""
        app, _recorder, lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        self.assertIsNotNone(app.read_cycle())

        app.apply_scene(lib.make_scene('Movie Night', brightness=8,
                                       mode=lib.MODE_TEMP, kelvin=2000))
        self.assertIsNone(app.read_cycle())

    def test_a_step_advances_every_light_and_reschedules(self):
        app, recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        before = dict(app.read_cycle()['assignment'])
        del recorder.calls[:]

        self.assertTrue(app.cycle_step(now=1000.0))

        after = app.read_cycle()
        for key in before:
            self.assertNotEqual(before[key], after['assignment'][key])
        self.assertEqual(after['next_at'], 1000.0 + 60)

        colors = [c for c in recorder.calls if c[0] == 'color']
        self.assertEqual(len(colors), 4)

    def test_a_step_sends_only_the_colour(self):
        """Power and brightness are already where the last step left them."""
        app, recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        del recorder.calls[:]

        app.cycle_step(now=1000.0)

        kinds = set(c[0] for c in recorder.calls)
        self.assertEqual(kinds, set(['color']))
        self.assertEqual(len(recorder.calls), 4)

    def test_the_first_apply_still_sets_power_and_brightness(self):
        app, recorder, lib = self.build()
        scene = app.scene_by_name('Party')
        scene['brightness'] = 60
        app.save_scene(scene)
        del recorder.calls[:]

        app.apply_scene(app.scene_by_name('Party'))

        kinds = set(c[0] for c in recorder.calls)
        self.assertEqual(kinds, set(['turn', 'brightness', 'color']))

    def test_sends_are_paced_across_the_lights(self):
        """A burst of datagrams to every bulb at once gets dropped."""
        import scenes as fresh_scenes

        devices = [Device('%02X' % i, name='L%d' % i, lan=True)
                   for i in range(6)]
        gaps = []
        fresh_scenes.apply_scene(
            RecordingController(),
            fresh_scenes.make_scene('Solid', mode=fresh_scenes.MODE_COLOR,
                                    color=[1, 2, 3]),
            devices, sleep_func=lambda s: gaps.append(s))

        # One pause between each pair of lights, none before the first.
        self.assertEqual(len(gaps), 5)
        self.assertTrue(all(g > 0 for g in gaps))

    def test_pacing_can_be_switched_off(self):
        import scenes as fresh_scenes

        gaps = []
        fresh_scenes.apply_scene(
            RecordingController(),
            fresh_scenes.make_scene('Solid', mode=fresh_scenes.MODE_COLOR),
            [Device('AA', name='L', lan=True), Device('BB', name='M', lan=True)],
            gap=0, sleep_func=lambda s: gaps.append(s))
        self.assertEqual(gaps, [])

    def test_colours_only_still_honours_temperature_entries(self):
        import scenes as fresh_scenes

        controller = RecordingController()
        device = Device('AA', name='L', lan=True)
        fresh_scenes.apply_settings(
            controller, device,
            {'power': 'on', 'brightness': 50, 'mode': fresh_scenes.MODE_TEMP,
             'kelvin': 2700, 'color': [255, 255, 255]},
            colors_only=True)
        self.assertEqual(controller.calls, [('temp', 'AA', 2700)])

    def test_not_due_yet_means_no_step(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        state = app.read_cycle()

        self.assertIsNone(app.cycle_due(now=state['next_at'] - 1))
        self.assertIsNotNone(app.cycle_due(now=state['next_at']))

    def test_a_clock_jump_backwards_does_not_stall_for_hours(self):
        app, _recorder, _lib = self.build(interval=60)
        app.apply_scene(app.scene_by_name('Party'))
        state = app.read_cycle()

        # next_at far in the future relative to "now" -- a wrong clock, not a
        # cycle that genuinely has hours to wait.
        self.assertIsNotNone(app.cycle_due(now=state['next_at'] - 10000))

    def test_lights_added_after_the_cycle_started_are_dealt_in(self):
        app, recorder, _lib = self.build(count=3)
        app.apply_scene(app.scene_by_name('Party'))

        app._devices.append(Device('FF', name='Newcomer', lan=True,
                                   ip='10.0.0.9'))
        del recorder.calls[:]
        app.cycle_step(now=2000.0)

        self.assertIn('FF', app.read_cycle()['assignment'])
        self.assertEqual(len([c for c in recorder.calls if c[0] == 'color']), 4)

    def test_a_deleted_scene_stops_the_cycle_rather_than_erroring(self):
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))

        app._scenes = [s for s in app.scenes if s['name'] != 'Party']
        app.save_scenes()

        self.assertFalse(app.cycle_step(now=3000.0))
        self.assertIsNone(app.read_cycle())

    def test_stopping_leaves_the_lights_where_they_are(self):
        app, recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        del recorder.calls[:]

        self.assertEqual(app.stop_cycle(), 'Party')
        self.assertIsNone(app.read_cycle())
        self.assertEqual(recorder.calls, [])
        self.assertIsNone(app.stop_cycle())

    def test_a_cycle_survives_being_reloaded_from_disk(self):
        """The panel starts it; the service is a different process."""
        app, _recorder, _lib = self.build()
        app.apply_scene(app.scene_by_name('Party'))
        expected = dict(app.read_cycle()['assignment'])

        from paragon_home import ParagonHome
        service_side = ParagonHome()
        service_side._devices = app._devices
        service_side.controller = RecordingController()

        state = service_side.read_cycle()
        self.assertEqual(state['scene'], 'Party')
        self.assertEqual(state['assignment'], expected)

        service_side.cycle_step(now=4000.0)
        self.assertEqual(len([c for c in service_side.controller.calls
                              if c[0] == 'color']), 4)

    def test_cycle_is_only_kept_for_a_mix(self):
        import scenes as fresh_scenes

        scene = fresh_scenes.normalise({'name': 'Solid', 'cycle': 60,
                                        'mode': fresh_scenes.MODE_TEMP})
        self.assertEqual(scene['cycle'], 0)

        scene = fresh_scenes.normalise({
            'name': 'Party', 'cycle': 60, 'mode': fresh_scenes.MODE_MIX,
            'colors': [[255, 0, 0], [0, 0, 255]]})
        self.assertEqual(scene['cycle'], 60)

    def test_a_cycling_scene_survives_a_json_round_trip(self):
        app, _recorder, _lib = self.build()
        saved = json.load(open(os.path.join(PROFILE, 'scenes.json')))
        party = [s for s in saved if s['name'] == 'Party'][0]
        self.assertEqual(party['cycle'], 60)


class TestSceneCapture(unittest.TestCase):
    """Snapshotting the lights -- how a Govee Tap-to-Run gets into Kodi."""

    def test_state_to_settings_reads_a_temperature_bulb(self):
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 30, 'colorTem': 2200,
             'color': {'r': 0, 'g': 0, 'b': 0}})
        self.assertEqual(settings['mode'], scene_lib.MODE_TEMP)
        self.assertEqual(settings['kelvin'], 2200)
        self.assertEqual(settings['brightness'], 30)

    def test_state_to_settings_reads_a_colour_bulb(self):
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 80, 'colorTem': 0,
             'color': {'r': 255, 'g': 40, 'b': 10}})
        self.assertEqual(settings['mode'], scene_lib.MODE_COLOR)
        self.assertEqual(settings['color'], [255, 40, 10])

    def test_a_tinted_bulb_wins_over_a_stale_temperature(self):
        """Taking kelvin first would capture a pink bulb as white."""
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 60, 'colorTem': 3800,
             'color': {'r': 255, 'g': 40, 'b': 150}})
        self.assertEqual(settings['mode'], scene_lib.MODE_COLOR)
        self.assertEqual(settings['color'], [255, 40, 150])

    def test_white_rgb_beside_a_temperature_is_read_as_white(self):
        """A real H610A reading: 255,255,255 next to colorTem 3800."""
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 35, 'colorTem': 3800,
             'color': {'r': 255, 'g': 255, 'b': 255}})
        self.assertEqual(settings['mode'], scene_lib.MODE_TEMP)
        self.assertEqual(settings['kelvin'], 3800)

    def test_zero_rgb_beside_a_temperature_is_read_as_white(self):
        """A real H6008 reading: 0,0,0 next to colorTem 3800."""
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 1, 'colorTem': 3800,
             'color': {'r': 0, 'g': 0, 'b': 0}})
        self.assertEqual(settings['mode'], scene_lib.MODE_TEMP)

    def test_colour_with_no_temperature_is_kept(self):
        """A real H6008 reading: 141,95,255 with colorTem 0."""
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 1, 'colorTem': 0,
             'color': {'r': 141, 'g': 95, 'b': 255}})
        self.assertEqual(settings['mode'], scene_lib.MODE_COLOR)
        self.assertEqual(settings['color'], [141, 95, 255])

    def test_near_grey_is_not_mistaken_for_a_colour(self):
        settings = scene_lib.state_to_settings(
            {'power': 'on', 'brightness': 50, 'colorTem': 4000,
             'color': {'r': 250, 'g': 255, 'b': 248}})
        self.assertEqual(settings['mode'], scene_lib.MODE_TEMP)

    def test_state_to_settings_treats_off_as_off(self):
        settings = scene_lib.state_to_settings(
            {'power': 'off', 'brightness': 80, 'colorTem': 2700})
        self.assertEqual(settings['power'], scene_lib.POWER_OFF)

    def test_state_to_settings_rejects_unreadable_state(self):
        self.assertIsNone(scene_lib.state_to_settings(None))
        self.assertIsNone(scene_lib.state_to_settings({}))
        self.assertIsNone(scene_lib.state_to_settings({'power': 'unknown'}))

    def test_brightness_scale_is_detected_across_the_whole_capture(self):
        """One reading over 100 proves the 0-254 scale for every bulb."""
        wide = {'a': {'power': 'on', 'brightness': 203},
                'b': {'power': 'on', 'brightness': 51}}
        self.assertEqual(scene_lib.detect_brightness_scale(wide), 254)

        narrow = {'a': {'power': 'on', 'brightness': 80},
                  'b': {'power': 'on', 'brightness': 20}}
        self.assertEqual(scene_lib.detect_brightness_scale(narrow), 100)

        # Unreadable and absent entries must not confuse the detection.
        self.assertEqual(scene_lib.detect_brightness_scale(
            {'a': None, 'b': {'power': 'on'}, 'c': {'brightness': 'x'}}), 100)
        self.assertEqual(scene_lib.detect_brightness_scale({}), 100)

    def test_capture_rescales_every_bulb_once_the_scale_is_known(self):
        """The clamp symptom: two different levels both captured at 100%."""
        low = Device('AA:BB', name='Low', lan=True)
        high = Device('CC:DD', name='High', lan=True)
        states = {
            'AA:BB': {'power': 'on', 'brightness': 51, 'colorTem': 2700},
            'CC:DD': {'power': 'on', 'brightness': 203, 'colorTem': 2700},
        }
        scene, _c, _s = scene_lib.capture_scene('Wide', [low, high], states)

        self.assertEqual(scene['devices']['AA:BB']['brightness'], 20)
        self.assertEqual(scene['devices']['CC:DD']['brightness'], 80)

    def test_capture_leaves_documented_scale_readings_alone(self):
        low = Device('AA:BB', name='Low', lan=True)
        high = Device('CC:DD', name='High', lan=True)
        states = {
            'AA:BB': {'power': 'on', 'brightness': 20, 'colorTem': 2700},
            'CC:DD': {'power': 'on', 'brightness': 80, 'colorTem': 2700},
        }
        scene, _c, _s = scene_lib.capture_scene('Narrow', [low, high], states)

        self.assertEqual(scene['devices']['AA:BB']['brightness'], 20)
        self.assertEqual(scene['devices']['CC:DD']['brightness'], 80)

    def test_capture_skips_devices_that_did_not_answer(self):
        devices = [Device('AA:BB', name='One', lan=True),
                   Device('CC:DD', name='Two', lan=True)]
        states = {'AA:BB': {'power': 'on', 'brightness': 50, 'colorTem': 3000},
                  'CC:DD': None}

        scene, captured, skipped = scene_lib.capture_scene('Snap', devices,
                                                           states)
        self.assertEqual(captured, 1)
        self.assertEqual(skipped, ['Two'])
        self.assertEqual(scene['targets'], ['AA:BB'])

    def test_captured_scene_replays_each_light_differently(self):
        """The point of capture: one scene, 2 lights, 2 different states."""
        warm = Device('AA:BB', name='Warm', lan=True)
        red = Device('CC:DD', name='Red', lan=True)
        states = {
            'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200},
            'CC:DD': {'power': 'on', 'brightness': 80, 'colorTem': 0,
                      'color': {'r': 255, 'g': 40, 'b': 10}},
        }
        scene, _captured, _skipped = scene_lib.capture_scene(
            'Twilight', [warm, red], states)

        controller = RecordingController()
        applied, errors = scene_lib.apply_scene(controller, scene, [warm, red])

        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        self.assertIn(('brightness', 'AA:BB', 30), controller.calls)
        self.assertIn(('temp', 'AA:BB', 2200), controller.calls)
        self.assertIn(('brightness', 'CC:DD', 80), controller.calls)
        self.assertIn(('color', 'CC:DD', 255, 40, 10), controller.calls)

    def test_captured_off_lights_stay_off_on_replay(self):
        on = Device('AA:BB', name='On', lan=True)
        off = Device('CC:DD', name='Off', lan=True)
        states = {'AA:BB': {'power': 'on', 'brightness': 50, 'colorTem': 3000},
                  'CC:DD': {'power': 'off'}}
        scene, _c, _s = scene_lib.capture_scene('Mixed', [on, off], states)

        controller = RecordingController()
        scene_lib.apply_scene(controller, scene, [on, off])

        self.assertIn(('turn', 'CC:DD', False), controller.calls)
        self.assertNotIn(('brightness', 'CC:DD', 50), controller.calls)
        self.assertIn(('turn', 'AA:BB', True), controller.calls)

    def test_captured_scene_survives_a_json_round_trip(self):
        device = Device('AA:BB', name='One', lan=True)
        states = {'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200}}
        scene, _c, _s = scene_lib.capture_scene('Snap', [device], states)

        restored = scene_lib.normalise(json.loads(json.dumps(scene)))
        self.assertEqual(restored['devices']['AA:BB']['kelvin'], 2200)
        self.assertEqual(restored['devices']['AA:BB']['brightness'], 30)

    def test_normalise_clamps_per_device_entries_too(self):
        scene = scene_lib.normalise({
            'name': 'Hand edited',
            'devices': {'aa:bb': {'power': 'on', 'brightness': 9000,
                                  'mode': 'nonsense', 'kelvin': -5},
                        'cc:dd': 'not a dict'},
        })
        self.assertEqual(list(scene['devices'].keys()), ['AA:BB'])
        self.assertEqual(scene['devices']['AA:BB']['brightness'], 100)
        self.assertEqual(scene['devices']['AA:BB']['mode'],
                         scene_lib.MODE_NONE)
        self.assertEqual(scene['devices']['AA:BB']['kelvin'], 1500)

    def test_uniform_scenes_still_apply_to_devices_with_no_entry(self):
        """A device added after a capture falls back to the scene defaults."""
        known = Device('AA:BB', name='Known', lan=True)
        newcomer = Device('EE:FF', name='New', lan=True)
        scene = scene_lib.make_scene(
            'Mixed', brightness=55, mode=scene_lib.MODE_TEMP, kelvin=3000,
            devices={'AA:BB': {'power': 'on', 'brightness': 10,
                               'mode': scene_lib.MODE_TEMP, 'kelvin': 2000,
                               'color': [255, 255, 255]}})

        controller = RecordingController()
        scene_lib.apply_scene(controller, scene, [known, newcomer])

        self.assertIn(('brightness', 'AA:BB', 10), controller.calls)
        self.assertIn(('brightness', 'EE:FF', 55), controller.calls)
        self.assertIn(('temp', 'EE:FF', 3000), controller.calls)

    def test_describe_summarises_a_captured_scene(self):
        devices = [Device('AA:BB', name='One', lan=True),
                   Device('CC:DD', name='Two', lan=True)]
        states = {'AA:BB': {'power': 'on', 'brightness': 50, 'colorTem': 3000},
                  'CC:DD': {'power': 'off'}}
        scene, _c, _s = scene_lib.capture_scene('Snap', devices, states)
        text = scene_lib.describe(scene)
        self.assertIn('captured', text)
        self.assertIn('2 light(s)', text)
        self.assertIn('1 on', text)


class FakeRM(object):
    """A UDP socket that answers like a real Broadlink RM.

    Speaks the actual protocol -- checksums, AES, the auth key swap -- so the
    client is exercised against the wire format rather than against a mock of
    itself.
    """

    LEARNED = b'\x26\x00\x28\x00' + b'\x10' * 36

    def __init__(self, devtype=0x27c2, name='Lounge RM', new_framing=False):
        import broadlink_lan as bl

        self.bl = bl
        self.devtype = devtype
        # Which data payload layout this device accepts. Anything else is
        # refused with an error, exactly as the hardware does.
        self.new_framing = new_framing
        # Refuse every data command regardless of layout, to stand in for a
        # device that is genuinely failing rather than mismatched.
        self.refuse_all = False
        self.name = name
        self.mac = bytearray([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF])
        self.session_key = bytearray(range(0x10, 0x20))
        self.device_id = bytearray([1, 2, 3, 4])
        self.sent_codes = []
        self.learning = False
        # Radio. A Pro has it, a Mini does not, and the sweep does not lock
        # on instantly -- holds_before_lock is how many "still looking"
        # answers to give before saying found, so a test can exercise the
        # waiting rather than only the happy first poll.
        self.has_radio = True
        self.sweeping = False
        # What arrived on the RF-code verb, and whether this device will take
        # a frequency there at all. An older Pro answers the bare form only.
        self.rf_code_data = b''
        self.takes_frequency = True
        self.refuse_rf_code = False
        self.sweeps = 0
        self.cancels = 0
        self.holds_before_lock = 0

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve)
        self.thread.daemon = True
        self.thread.start()

    def close(self):
        self._stop.set()
        self.thread.join(timeout=2)
        self.sock.close()

    def _hello_reply(self):
        reply = bytearray(0x40 + len(self.name) + 1)
        reply[0x34] = self.devtype & 0xFF
        reply[0x35] = (self.devtype >> 8) & 0xFF
        reply[0x3A:0x40] = self.mac
        reply[0x40:0x40 + len(self.name)] = bytearray(self.name.encode())
        return bytes(reply)

    def _wrap(self, payload, key):
        from aes import AES

        payload = bytearray(payload)
        if len(payload) % 16:
            payload.extend(bytearray(16 - len(payload) % 16))
        packet = bytearray(0x38)
        packet.extend(bytearray(AES(key, self.bl.INITIAL_IV).encrypt(payload)))
        return bytes(packet)

    def _refuse(self, sender, code=0xFFFB):
        """Answer with a device error, the way a real one refuses."""
        error = bytearray(0x38)
        error[0x22] = code & 0xFF
        error[0x23] = (code >> 8) & 0xFF
        self.sock.sendto(bytes(error), sender)

    def _reply(self, data):
        """A data reply in whichever layout this device speaks."""
        import struct as _struct

        if self.new_framing:
            body = bytearray(_struct.pack('<I', 0)) + bytearray(data)
            payload = bytearray(_struct.pack('<H', len(body))) + body
        else:
            payload = bytearray(4) + bytearray(data)
        return self._wrap(payload, self.session_key)

    def _serve(self):
        from aes import AES

        while not self._stop.is_set():
            try:
                data, sender = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            raw = bytearray(data)
            if len(raw) == 0x30:                      # discovery hello
                self.sock.sendto(self._hello_reply(), sender)
                continue
            if len(raw) < 0x38:
                continue

            command = raw[0x26] | (raw[0x27] << 8)
            if command == self.bl.CMD_AUTH:
                key = self.bl.INITIAL_KEY
                payload = bytearray(0x40)
                payload[0x00:0x04] = self.device_id
                payload[0x04:0x14] = self.session_key
                self.sock.sendto(self._wrap(payload, key), sender)
                continue

            body = bytes(raw[0x38:])
            request = bytearray(
                AES(self.session_key, self.bl.INITIAL_IV).decrypt(body))

            if self.refuse_all:
                self._refuse(sender, code=0xFFF3)
                continue

            # Refuse the wrong payload layout, which is what a real device
            # does: it authenticates fine and then rejects every command.
            if self.new_framing:
                declared = request[0] | (request[1] << 8)
                if declared < 4 or declared > len(request):
                    self._refuse(sender)
                    continue
                verb, data = request[2], request[6:]
            else:
                if request[1] or request[2] or request[3]:
                    self._refuse(sender)
                    continue
                verb, data = request[0], request[4:]

            if verb == self.bl.DATA_SEND:
                self.sent_codes.append(bytes(data))
                self.sock.sendto(self._reply(bytearray(16)), sender)
            elif verb == self.bl.DATA_LEARN:
                self.learning = True
                self.sock.sendto(self._reply(bytearray(16)), sender)
            elif verb == self.bl.DATA_CHECK:
                if not self.learning:
                    self._refuse(sender, code=0xFFF9)
                else:
                    self.sock.sendto(self._reply(bytearray(self.LEARNED)),
                                     sender)
            elif verb == self.bl.DATA_LEARN_RF_SWEEP:
                if not self.has_radio:
                    # What a Mini does: authenticates, then refuses.
                    self._refuse(sender, code=0xFFF9)
                    continue
                self.sweeping = True
                self.sweeps += 1
                self.sock.sendto(self._reply(bytearray(16)), sender)
            elif verb == self.bl.DATA_CHECK_RF_FOUND:
                if not self.sweeping:
                    self._refuse(sender, code=0xFFF9)
                    continue
                # A real device answers zero until it locks on, rather than
                # erroring. `holds_before_lock` is how many of those to give.
                payload = bytearray(16)
                if self.holds_before_lock > 0:
                    self.holds_before_lock -= 1
                else:
                    payload[0] = 1
                self.sock.sendto(self._reply(payload), sender)
            elif verb == self.bl.DATA_LEARN_RF_CODE:
                if self.refuse_rf_code:
                    self._refuse(sender, code=0xFFF9)
                    continue
                if any(data) and not self.takes_frequency:
                    self._refuse(sender, code=0xFFF9)
                    continue
                self.rf_code_data = bytes(data)
                self.learning = True
                self.sock.sendto(self._reply(bytearray(16)), sender)
            elif verb == self.bl.DATA_CANCEL_RF_SWEEP:
                self.sweeping = False
                self.cancels += 1
                self.sock.sendto(self._reply(bytearray(16)), sender)


class TestBroadlinkProtocol(unittest.TestCase):
    """The RM client, against a device speaking the real wire format."""

    def setUp(self):
        self.device = FakeRM()
        self.addCleanup(self.device.close)
        import broadlink_lan as bl
        self.bl = bl
        # The fake listens on an ephemeral port; the real one is always 80.
        self._saved_port = bl.DEVICE_PORT
        bl.DEVICE_PORT = self.device.port

    def tearDown(self):
        self.bl.DEVICE_PORT = self._saved_port

    def session(self):
        session = self.bl.Session('127.0.0.1', self.device.mac,
                                  self.device.devtype, timeout=2.0)
        session.authenticate()
        return session

    def test_checksum_is_seeded_at_beaf(self):
        self.assertEqual(self.bl.checksum(b''), 0xBEAF)
        self.assertEqual(self.bl.checksum(b'\x01'), 0xBEB0)
        # Wraps at 16 bits rather than growing.
        self.assertEqual(self.bl.checksum(b'\xff' * 1000),
                         (0xBEAF + 255 * 1000) & 0xFFFF)

    def test_error_codes_are_decoded_as_signed(self):
        """0xffff is -1, which is what every reference calls it."""
        self.assertIn('Authentication failed', self.bl.error_text(0xFFFF))
        self.assertIn('-1', self.bl.error_text(0xFFFF))
        self.assertIn('You have been logged out', self.bl.error_text(0xFFFE))
        self.assertIn('Control key is expired', self.bl.error_text(0xFFF7))

    def test_an_unnamed_code_still_shows_its_signed_value(self):
        text = self.bl.error_text(0xFFF9)
        self.assertIn('-7', text)
        self.assertIn('0xfff9', text)

    def test_auth_errors_are_recognised_as_such(self):
        self.assertTrue(self.bl.is_auth_error(0xFFFF))
        self.assertTrue(self.bl.is_auth_error(0xFFF7))
        self.assertFalse(self.bl.is_auth_error(0xFFF9))
        self.assertFalse(self.bl.is_auth_error(0x000B))

    def test_an_auth_error_carries_the_unlock_advice(self):
        """The number alone tells the user nothing they can act on."""
        session = self.bl.Session('10.0.0.1', b'\x01\x02\x03\x04\x05\x06',
                                  0x27c2)
        reply = bytearray(0x38)
        reply[0x22] = 0xFF
        reply[0x23] = 0xFF

        with self.assertRaises(self.bl.BroadlinkError) as caught:
            session.parse_response(reply)

        message = str(caught.exception)
        self.assertIn('Authentication failed', message)
        self.assertIn('Lock device', message)

    def test_a_non_auth_error_does_not_blame_the_app_lock(self):
        session = self.bl.Session('10.0.0.1', b'\x01\x02\x03\x04\x05\x06',
                                  0x27c2)
        reply = bytearray(0x38)
        reply[0x22] = 0x0B

        with self.assertRaises(self.bl.BroadlinkError) as caught:
            session.parse_response(reply)
        self.assertNotIn('Lock device', str(caught.exception))

    def test_hello_is_48_bytes_with_a_valid_checksum(self):
        packet = bytearray(self.bl.build_hello('192.168.1.50', 4321))
        self.assertEqual(len(packet), 0x30)

        stored = packet[0x20] | (packet[0x21] << 8)
        packet[0x20] = packet[0x21] = 0
        self.assertEqual(self.bl.checksum(packet), stored)

    def test_hello_carries_the_local_address_and_port(self):
        packet = bytearray(self.bl.build_hello('192.168.1.50', 0x1234))
        self.assertEqual(list(packet[0x18:0x1c]), [192, 168, 1, 50])
        self.assertEqual(packet[0x1c], 0x34)
        self.assertEqual(packet[0x1d], 0x12)

    def test_a_packet_carries_the_magic_header_and_both_checksums(self):
        session = self.bl.Session('10.0.0.1', b'\x01\x02\x03\x04\x05\x06',
                                  0x27c2)
        packet = bytearray(session.build_packet(self.bl.CMD_DATA,
                                                bytearray([2, 0, 0, 0])))

        self.assertEqual(list(packet[0:4]), [0x5A, 0xA5, 0xAA, 0x55])
        self.assertEqual(packet[0x26], self.bl.CMD_DATA & 0xFF)
        stored = packet[0x20] | (packet[0x21] << 8)
        packet[0x20] = packet[0x21] = 0
        self.assertEqual(self.bl.checksum(packet), stored)

    def test_the_counter_advances_between_packets(self):
        session = self.bl.Session('10.0.0.1', b'\x01\x02\x03\x04\x05\x06',
                                  0x27c2)
        first = bytearray(session.build_packet(self.bl.CMD_DATA, b'\x02'))
        second = bytearray(session.build_packet(self.bl.CMD_DATA, b'\x02'))
        self.assertNotEqual(first[0x28:0x2a], second[0x28:0x2a])

    def test_discovery_finds_the_device(self):
        transport = self.bl.BroadlinkTransport(timeout=2.0)
        # The fake is bound to loopback, which a real 255.255.255.255
        # broadcast would never reach, so the hello is aimed there instead.
        saved = (self.bl.BROADCAST_ADDRESS, self.bl.BROADCAST_PORT)
        self.bl.BROADCAST_ADDRESS = '127.0.0.1'
        self.bl.BROADCAST_PORT = self.device.port
        try:
            found = [d for d in transport.discover(
                timeout=1.5, local_addresses=['127.0.0.1'])
                if d['mac'].startswith('FF:EE')]
        finally:
            (self.bl.BROADCAST_ADDRESS, self.bl.BROADCAST_PORT) = saved

        self.assertTrue(found, 'no Broadlink device discovered')
        self.assertEqual(found[0]['devtype'], 0x27c2)
        self.assertEqual(found[0]['label'], 'RM Mini 3')
        self.assertEqual(found[0]['name'], 'Lounge RM')

    def test_authentication_swaps_in_the_session_key(self):
        session = self.session()

        self.assertTrue(session.authenticated)
        self.assertEqual(bytearray(session.key), self.device.session_key)
        self.assertEqual(bytearray(session.device_id), self.device.device_id)
        self.assertNotEqual(bytearray(session.key),
                            bytearray(self.bl.INITIAL_KEY))

    def test_sending_a_code_reaches_the_device_intact(self):
        session = self.session()
        code = b'\x26\x00\x20\x00' + b'\x33' * 28

        session.send_code(code)
        self.assertEqual(len(self.device.sent_codes), 1)
        self.assertTrue(self.device.sent_codes[0].startswith(code))

    def test_learning_returns_the_captured_code(self):
        session = self.session()

        self.assertIsNone(session.check_learned())   # nothing pressed yet
        session.enter_learning()
        learned = session.check_learned()

        self.assertIsNotNone(learned)
        self.assertTrue(learned.startswith(b'\x26\x00'))

    def test_an_rf_code_is_learned_in_two_passes(self):
        """Sweep for the frequency, then listen on it. The code that comes
        back reads through the same check as infrared."""
        session = self.session()

        self.assertTrue(session.sweep_frequency())
        self.assertTrue(session.check_frequency())
        self.assertTrue(session.find_rf_packet())
        learned = session.check_learned()

        self.assertIsNotNone(learned)
        self.assertTrue(learned.startswith(b'\x26\x00'))

    def test_a_frequency_goes_on_the_wire_as_kilohertz(self):
        """433.92 MHz is 433920 kHz, little-endian, on the RF-code verb.

        The unit is the whole risk here: sent as megahertz the device would
        be told to listen on 433 kHz, and nothing about the failure would say
        so -- it would simply never hear the remote.
        """
        import struct as _struct

        session = self.session()
        session.find_rf_packet(433.92)

        # Padded out to the cipher's block size after the four bytes, which
        # is what python-broadlink puts on the wire too.
        self.assertEqual(self.device.rf_code_data[:4],
                         _struct.pack('<I', 433920))

    def test_no_frequency_sends_the_bare_form(self):
        """Which is the second half of a sweep, and every RF blaster takes it.

        Nothing but padding, so the bare form and a frequency of zero are the
        same thing on the wire. They never collide because a zero is not a
        frequency and is never sent as one.
        """
        session = self.session()
        session.find_rf_packet()

        self.assertFalse(any(self.device.rf_code_data))

    def test_a_blaster_that_only_takes_the_bare_form_refuses(self):
        self.device.takes_frequency = False
        session = self.session()

        self.assertRaises(self.bl.BroadlinkError,
                          session.find_rf_packet, 433.92)
        self.assertTrue(session.find_rf_packet())

    def test_the_sweep_answers_not_yet_rather_than_erroring(self):
        """Unlike the infrared check, which errors while it waits."""
        self.device.holds_before_lock = 2
        session = self.session()
        session.sweep_frequency()

        self.assertFalse(session.check_frequency())
        self.assertFalse(session.check_frequency())
        self.assertTrue(session.check_frequency())

    def test_a_blaster_with_no_radio_refuses_the_sweep(self):
        """What a Mini does: authenticates fine, then will not sweep."""
        self.device.has_radio = False
        session = self.session()

        self.assertRaises(self.bl.BroadlinkError, session.sweep_frequency)

    def test_cancelling_the_sweep_reaches_the_device(self):
        """A blaster left sweeping stays deaf to ordinary commands."""
        session = self.session()
        session.sweep_frequency()
        self.assertTrue(self.device.sweeping)

        session.cancel_sweep()

        self.assertFalse(self.device.sweeping)
        self.assertEqual(self.device.cancels, 1)

    def test_new_framing_is_length_prefixed(self):
        """<H length> + <I verb> + data, length covering verb and data."""
        import struct as _struct

        session = self.bl.Session('10.0.0.1', b'\x01' * 6, 0x5f36)
        self.assertTrue(session.new_framing)

        payload = bytearray(session.build_data_payload(self.bl.DATA_SEND,
                                                       b'\xAA\xBB'))
        self.assertEqual(_struct.unpack('<H', bytes(payload[0:2]))[0], 6)
        self.assertEqual(payload[2], self.bl.DATA_SEND)
        self.assertEqual(bytes(payload[6:]), b'\xAA\xBB')

    def test_old_framing_has_no_prefix(self):
        session = self.bl.Session('10.0.0.1', b'\x01' * 6, 0x2712)
        self.assertFalse(session.new_framing)

        payload = bytearray(session.build_data_payload(self.bl.DATA_SEND,
                                                       b'\xAA\xBB'))
        self.assertEqual(payload[0], self.bl.DATA_SEND)
        self.assertEqual(bytes(payload[4:]), b'\xAA\xBB')

    def test_the_framing_guess_comes_from_the_device_type(self):
        self.assertIn(0x5f36, self.bl.NEW_FRAMING_TYPES)
        self.assertNotIn(0x2712, self.bl.NEW_FRAMING_TYPES)


class TestBroadlinkNewFraming(unittest.TestCase):
    """A device wanting the newer payload layout, e.g. a later RM Mini 3."""

    def setUp(self):
        # devtype 0x27c2 is on the old list, but this unit wants the new
        # layout -- exactly the mismatch that hardware sold as "RM Mini 3"
        # produces, and the reason the guess has to be correctable.
        self.device = FakeRM(devtype=0x27c2, name='Bedroom RM',
                             new_framing=True)
        self.addCleanup(self.device.close)
        import broadlink_lan as bl
        self.bl = bl
        self._saved = bl.DEVICE_PORT
        bl.DEVICE_PORT = self.device.port

    def tearDown(self):
        self.bl.DEVICE_PORT = self._saved

    def session(self):
        session = self.bl.Session('127.0.0.1', self.device.mac,
                                  self.device.devtype, timeout=2.0)
        session.authenticate()
        return session

    def test_authentication_succeeds_even_with_the_wrong_framing_guess(self):
        """Auth is layout-independent, which is why only commands failed."""
        session = self.session()
        self.assertTrue(session.authenticated)
        self.assertFalse(session.new_framing)   # guessed wrong, on purpose

    def test_a_command_corrects_the_framing_and_succeeds(self):
        session = self.session()
        code = b'\x26\x00\x10\x00' + b'\x44' * 12

        session.send_code(code)

        self.assertTrue(session.new_framing, 'framing was not corrected')
        self.assertEqual(len(self.device.sent_codes), 1)
        self.assertTrue(self.device.sent_codes[0].startswith(code))

    def test_the_correction_sticks_for_later_commands(self):
        session = self.session()
        session.send_code(b'\x26\x00\x04\x00')
        session.send_code(b'\x26\x00\x04\x00')
        self.assertEqual(len(self.device.sent_codes), 2)

    def test_learning_works_once_the_framing_is_right(self):
        session = self.session()
        session.enter_learning()
        learned = session.check_learned()

        self.assertIsNotNone(learned)
        self.assertTrue(learned.startswith(b'\x26\x00'))

    def test_a_genuinely_broken_command_reports_the_original_error(self):
        """Retrying the other way must not disguise a real failure."""
        session = self.session()
        session.new_framing = True          # already correct

        # Neither layout will satisfy a device that is simply refusing.
        self.device.refuse_all = True
        with self.assertRaises(self.bl.BroadlinkError) as caught:
            session.send_code(b'\x26\x00')

        # The error reported is the first one, from the layout we believed in,
        # not whatever the speculative retry produced.
        self.assertIn('-13', str(caught.exception))
        self.assertTrue(session.new_framing, 'framing flipped on a real error')

    def test_a_device_error_is_raised_not_swallowed(self):
        session = self.session()
        error = bytearray(0x38)
        error[0x22] = 0x0B
        with self.assertRaises(self.bl.BroadlinkError):
            session.parse_response(error)

    def test_a_short_reply_is_rejected(self):
        session = self.session()
        with self.assertRaises(self.bl.BroadlinkError):
            session.parse_response(bytearray(4))

    def test_an_unreachable_device_reports_clearly(self):
        session = self.bl.Session('127.0.0.1', self.device.mac,
                                  self.device.devtype, timeout=0.3)
        saved = self.bl.DEVICE_PORT
        self.bl.DEVICE_PORT = 1        # nothing listening
        try:
            with self.assertRaises(self.bl.BroadlinkError) as caught:
                session.authenticate()
        finally:
            self.bl.DEVICE_PORT = saved
        self.assertIn('127.0.0.1', str(caught.exception))

    def test_unknown_device_types_still_get_a_label(self):
        self.assertEqual(self.bl.device_label(0x27c2), 'RM Mini 3')
        self.assertEqual(self.bl.device_label(0xABCD), 'Broadlink abcd')


class TestBroadlinkDriver(unittest.TestCase):
    """The driver, against the fake RM speaking the real protocol."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'broadlink_driver',
                     'broadlink_lan', 'hub'):
            if name in sys.modules:
                del sys.modules[name]

        self.rm = FakeRM()
        self.addCleanup(self.rm.close)
        import broadlink_lan as bl
        self.bl = bl
        self._saved = bl.DEVICE_PORT
        bl.DEVICE_PORT = self.rm.port
        self.addCleanup(self._restore)

    def _restore(self):
        self.bl.DEVICE_PORT = self._saved
        clean_profile()

    def driver(self, codes=None):
        from broadlink_driver import BroadlinkDriver

        self.saved = []
        return BroadlinkDriver(
            transport=self.bl.BroadlinkTransport(timeout=2.0),
            codes=codes if codes is not None else {},
            save_codes=lambda: self.saved.append(True))

    def device(self):
        return Device('FF:EE:DD:CC:BB:AA', name='Lounge RM',
                      driver='broadlink', ip='127.0.0.1', lan=True,
                      devtype=0x27c2)

    def test_a_frequency_reaches_the_blaster(self):
        import struct as _struct

        driver, device = self.driver(), self.device()

        self.assertTrue(driver.start_rf_capture(device, 433.92))
        self.assertEqual(self.rm.rf_code_data[:4],
                         _struct.pack('<I', 433920))

    def test_a_blaster_refusing_a_frequency_reports_rather_than_raises(self):
        """So the caller can sweep instead, which every RF blaster can do."""
        self.rm.takes_frequency = False
        driver, device = self.driver(), self.device()

        self.assertFalse(driver.start_rf_capture(device, 433.92))

    def test_a_refusal_with_no_frequency_asked_for_is_a_real_failure(self):
        """Nothing to fall back to there, so it raises rather than lying."""
        self.rm.refuse_rf_code = True
        driver, device = self.driver(), self.device()

        self.assertRaises(ControlError, driver.start_rf_capture, device)

    def test_an_rm_claims_commands_and_nothing_else(self):
        from devices import CAP_COLOR, CAP_COMMANDS, CAP_POWER

        caps = self.driver().capabilities(self.device())
        self.assertEqual(caps, set([CAP_COMMANDS]))
        self.assertNotIn(CAP_POWER, caps)
        self.assertNotIn(CAP_COLOR, caps)

    def test_the_state_verbs_refuse_rather_than_pretend(self):
        driver, device = self.driver(), self.device()
        for call in (lambda: driver.turn(device, True),
                     lambda: driver.set_brightness(device, 50),
                     lambda: driver.set_color(device, 1, 2, 3),
                     lambda: driver.set_color_temp(device, 2700)):
            self.assertRaises(ControlError, call)
        self.assertIsNone(driver.get_state(device))

    def test_learning_captures_a_code_and_saves_it(self):
        driver, device = self.driver(), self.device()

        driver.start_learning(device)
        code = driver.collect_learned(device)
        self.assertIsNotNone(code)
        self.assertTrue(code.startswith('2600'))

        self.assertTrue(driver.save_command(device, 'AVR Power', code))
        self.assertEqual(driver.commands(device), ['AVR Power'])
        self.assertTrue(self.saved, 'codes were not persisted')

    def test_an_rf_code_is_learned_and_saved_like_any_other(self):
        """The point of the whole thing: what comes out is an ordinary
        command, so scenes, sequences and the remote need no change."""
        driver, device = self.driver(), self.device()

        driver.start_rf_sweep(device)
        self.assertTrue(driver.rf_frequency_found(device))
        driver.start_rf_capture(device)
        code = driver.collect_learned(device)

        self.assertIsNotNone(code)
        self.assertTrue(driver.save_command(device, 'Blinds Open', code))
        self.assertEqual(driver.commands(device), ['Blinds Open'])

    def test_a_sweep_still_looking_reads_as_not_found(self):
        driver, device = self.driver(), self.device()
        self.rm.holds_before_lock = 1

        driver.start_rf_sweep(device)
        self.assertFalse(driver.rf_frequency_found(device))
        self.assertTrue(driver.rf_frequency_found(device))

    def test_a_mini_is_told_it_has_no_radio_rather_than_erroring(self):
        """The failure people will actually hit, so it says which it is."""
        driver, device = self.driver(), self.device()
        self.rm.has_radio = False

        try:
            driver.start_rf_sweep(device)
        except ControlError as exc:
            self.assertIn('Pro', str(exc))
            self.assertIn('Mini', str(exc))
        else:
            self.fail('a blaster with no radio swept anyway')

    def test_cancelling_a_sweep_never_raises(self):
        """It runs while something has already gone wrong; a throw here
        would replace the message explaining that."""
        driver, device = self.driver(), self.device()
        driver.start_rf_sweep(device)
        self.assertTrue(driver.cancel_rf_sweep(device))

        device_gone = Device('11:22:33:44:55:66', name='Unplugged',
                             driver='broadlink', ip='127.0.0.9', lan=True,
                             devtype=0x27c2)
        self.assertFalse(driver.cancel_rf_sweep(device_gone))

    def test_nothing_learned_yet_reads_as_still_waiting(self):
        driver, device = self.driver(), self.device()
        self.assertIsNone(driver.collect_learned(device))

    def test_a_learned_code_can_be_fired_back(self):
        driver, device = self.driver(), self.device()

        driver.start_learning(device)
        driver.save_command(device, 'AVR Power',
                            driver.collect_learned(device))
        driver.send_command(device, 'AVR Power')

        self.assertEqual(len(self.rm.sent_codes), 1)
        self.assertTrue(self.rm.sent_codes[0].startswith(b'\x26\x00'))

    def test_test_connection_reports_success(self):
        driver, device = self.driver(), self.device()
        ok, message = driver.test_connection(device)
        self.assertTrue(ok)
        self.assertIn('Lounge RM', message)

    def test_test_connection_explains_a_locked_device(self):
        """The RM Mini 3 case: discovered fine, refuses the handshake."""
        from broadlink_driver import BroadlinkDriver

        class Locked(object):
            def session(self, ip, mac, devtype):
                raise self_bl.BroadlinkError(
                    'Could not authenticate with %s.\n\n%s: %s\n\n%s'
                    % (ip, ip, self_bl.error_text(0xFFFF),
                       self_bl.AUTH_ADVICE))

            def forget_session(self, ip):
                pass

        self_bl = self.bl
        driver = BroadlinkDriver(transport=Locked())
        ok, message = driver.test_connection(self.device())

        self.assertFalse(ok)
        self.assertIn('Authentication failed', message)
        self.assertIn('Lock device', message)

    def test_an_unknown_command_is_refused_clearly(self):
        driver, device = self.driver(), self.device()
        with self.assertRaises(ControlError) as caught:
            driver.send_command(device, 'Nope')
        self.assertIn('Nope', str(caught.exception))

    def test_a_corrupt_saved_code_is_reported_not_sent(self):
        driver = self.driver(codes={'FF:EE:DD:CC:BB:AA':
                                    {'Bad': 'not hex at all'}})
        with self.assertRaises(ControlError):
            driver.send_command(self.device(), 'Bad')
        self.assertEqual(self.rm.sent_codes, [])

    def test_forgetting_a_command_persists(self):
        driver, device = self.driver(codes={'FF:EE:DD:CC:BB:AA':
                                            {'Old': '2600'}}), self.device()
        self.assertTrue(driver.forget_command(device, 'Old'))
        self.assertEqual(driver.commands(device), [])
        self.assertFalse(driver.forget_command(device, 'Old'))

    def test_mac_bytes_are_rebuilt_from_the_device_id_after_a_restart(self):
        """Nothing but device_id and devtype survives to disk."""
        driver = self.driver()
        restored = Device.from_dict(self.device().to_dict())
        self.assertFalse(hasattr(restored, 'mac_bytes'))
        self.assertEqual(restored.devtype, 0x27c2)

        session = driver._session(restored)
        self.assertEqual(bytearray(session.mac), self.rm.mac)

    def test_a_scene_action_fires_a_learned_code(self):
        """End to end: a scene reaching real protocol code."""
        import hub as hub_mod
        import scenes as fresh_scenes

        driver, device = self.driver(), self.device()
        driver.start_learning(device)
        driver.save_command(device, 'AVR Power',
                            driver.collect_learned(device))

        hub = hub_mod.Hub(drivers=[driver])
        scene = fresh_scenes.make_scene(
            'Movie Night', targets=['NOBODY'],
            actions=[{'device': 'FF:EE:DD:CC:BB:AA',
                      'command': 'AVR Power'}])

        _applied, errors = fresh_scenes.apply_scene(hub, scene, [device])
        self.assertEqual(errors, [])
        self.assertEqual(len(self.rm.sent_codes), 1)

    def test_discovery_builds_devices_the_registry_can_store(self):
        driver = self.driver()
        saved = (self.bl.BROADCAST_ADDRESS, self.bl.BROADCAST_PORT)
        self.bl.BROADCAST_ADDRESS = '127.0.0.1'
        self.bl.BROADCAST_PORT = self.rm.port
        try:
            found, warnings = driver.discover(timeout=1.5)
        finally:
            (self.bl.BROADCAST_ADDRESS, self.bl.BROADCAST_PORT) = saved

        self.assertEqual(warnings, [])
        rm = [d for d in found if d.device_id.startswith('FF:EE')]
        self.assertTrue(rm, 'RM not discovered')
        self.assertEqual(rm[0].driver, 'broadlink')
        self.assertEqual(rm[0].model, 'RM Mini 3')
        self.assertEqual(rm[0].devtype, 0x27c2)

        # And it round-trips through the device cache unchanged.
        restored = Device.from_dict(json.loads(json.dumps(rm[0].to_dict())))
        self.assertEqual(restored.driver, 'broadlink')
        self.assertEqual(restored.devtype, 0x27c2)

    def test_a_failed_search_becomes_a_warning_not_an_exception(self):
        from broadlink_driver import BroadlinkDriver

        class Broken(object):
            def discover(self, timeout=3.0):
                raise RuntimeError('no network')

        found, warnings = BroadlinkDriver(transport=Broken()).discover()
        self.assertEqual(found, [])
        self.assertTrue(any('no network' in w for w in warnings))


class TestTuyaDiscovery(unittest.TestCase):
    """Finding Tuya plugs, which announce themselves rather than answer."""

    @staticmethod
    def frame(payload, return_code=False):
        import struct as _struct
        import zlib as _zlib
        import tuya_lan as t

        if return_code:
            head = (_struct.pack('>4I', t.PREFIX, 0, 0, len(payload) + 12)
                    + _struct.pack('>I', 0))
        else:
            head = _struct.pack('>4I', t.PREFIX, 0, 0, len(payload) + 8)
        body = head + payload
        return (body + _struct.pack('>I', _zlib.crc32(body) & 0xFFFFFFFF)
                + _struct.pack('>I', t.SUFFIX))

    def test_a_clear_31_broadcast_is_understood(self):
        import tuya_lan as t

        payload = json.dumps({'gwId': 'wp9abc', 'ip': '10.0.0.55',
                              'version': '3.1'}).encode()
        for return_code in (False, True):
            found = t.parse_broadcast(self.frame(payload, return_code))
            self.assertEqual(found['device_id'], 'wp9abc')
            self.assertEqual(found['ip'], '10.0.0.55')
            self.assertEqual(found['version'], '3.1')

    def test_an_encrypted_33_broadcast_is_understood(self):
        import tuya_lan as t
        from aes import AESECB

        payload = AESECB(t.DISCOVERY_KEY).encrypt(json.dumps(
            {'gwId': 'wp9xyz', 'ip': '10.0.0.71',
             'version': '3.3'}).encode())
        for return_code in (False, True):
            found = t.parse_broadcast(self.frame(payload, return_code))
            self.assertEqual(found['device_id'], 'wp9xyz')
            self.assertEqual(found['version'], '3.3')

    def test_both_payload_offsets_are_tried(self):
        """Neither offset is announced, so guessing one would find nothing."""
        import tuya_lan as t

        payload = json.dumps({'gwId': 'a', 'ip': '1.2.3.4'}).encode()
        self.assertIsNotNone(t.parse_broadcast(self.frame(payload, False)))
        self.assertIsNotNone(t.parse_broadcast(self.frame(payload, True)))

    def test_rubbish_is_ignored(self):
        import tuya_lan as t

        for junk in (b'', b'short', b'garbage' * 10,
                     self.frame(b'not json at all')):
            self.assertIsNone(t.parse_broadcast(junk))

    def test_a_broadcast_without_an_id_is_ignored(self):
        import tuya_lan as t

        payload = json.dumps({'ip': '10.0.0.9'}).encode()
        self.assertIsNone(t.parse_broadcast(self.frame(payload)))

    def test_devid_is_accepted_as_well_as_gwid(self):
        import tuya_lan as t

        payload = json.dumps({'devId': 'alt', 'ip': '10.0.0.9'}).encode()
        self.assertEqual(t.parse_broadcast(self.frame(payload))['device_id'],
                         'alt')


class TestTuyaDiagnostics(unittest.TestCase):
    """Silence has several causes and they need different answers."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'diagnostics', 'tuya_lan'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    @staticmethod
    def report(**overrides):
        base = {'ports': {6666: 'listening', 6667: 'listening'},
                'raw': [], 'devices': [], 'listened': 8.0,
                'other_traffic': 0}
        base.update(overrides)
        return base

    def test_devices_heard_are_listed_with_their_protocol(self):
        import diagnostics

        text = diagnostics.tuya_summary(self.report(devices=[
            {'device_id': 'wp9abc', 'ip': '10.0.0.55', 'version': '3.3'}]))
        self.assertIn('wp9abc', text)
        self.assertIn('10.0.0.55', text)
        self.assertIn('3.3', text)

    def test_both_ports_blocked_blames_another_program(self):
        import diagnostics

        text = diagnostics.tuya_summary(self.report(
            ports={6666: 'could not bind: in use',
                   6667: 'could not bind: in use'}))
        self.assertIn('holding them', text)

    def test_silence_lists_the_causes_in_order(self):
        import diagnostics

        text = diagnostics.tuya_summary(self.report())
        self.assertIn('firewall', text)
        self.assertIn('different network', text)
        self.assertIn('GHome app', text)

    def test_traffic_that_is_not_tuya_is_its_own_verdict(self):
        import diagnostics

        text = diagnostics.tuya_summary(self.report(other_traffic=4))
        self.assertIn('none was a Tuya', text)

    def test_the_log_carries_raw_bytes_for_anything_unrecognised(self):
        import diagnostics

        lines = '\n'.join(diagnostics.tuya_lines(self.report(
            other_traffic=1,
            raw=[{'port': 6667, 'from': '10.0.0.55', 'bytes': 40,
                  'hex': 'deadbeef', 'parsed': False}])))
        self.assertIn('deadbeef', lines)
        self.assertIn('10.0.0.55', lines)
        self.assertIn('UDP 6666', lines)

    def test_a_probe_with_no_devices_still_reports_its_ports(self):
        import tuya_lan

        report = tuya_lan.probe(timeout=1.0)
        self.assertEqual(sorted(report['ports'].keys()), [6666, 6667])
        self.assertEqual(report['devices'], [])


class FakeTuyaPlug(object):
    """A Tuya plug that speaks the real wire protocol over loopback TCP.

    It is strict on purpose. The 3.3 rule that a status query carries no
    version header while a control does is the single easiest thing to get
    wrong in this protocol, and a lenient fake would accept both and prove
    nothing -- so a request framed the wrong way is answered with the same
    error a real device gives.
    """

    def __init__(self, key=b'0123456789abcdef', version='3.3', dps=None,
                 header_on_status_reply=True, envelope_replies=False):
        import tuya_lan

        self.tuya_lan = tuya_lan
        self.key = key
        self.version = version
        self.dps = dict(dps or {'1': False})
        self.header_on_status_reply = header_on_status_reply
        self.envelope_replies = envelope_replies
        self.requests = []
        self.connections = 0
        self.refuse = None
        self.negotiations = 0
        self.session_key = None
        self.crashed = None
        self.remote_nonce = None

        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(('127.0.0.1', 0))
        self.server.listen(5)
        self.server.settimeout(0.3)
        self.port = self.server.getsockname()[1]

        self.running = True
        self.thread = threading.Thread(target=self._serve)
        self.thread.daemon = True
        self.thread.start()

    # -- lifecycle ---------------------------------------------------------

    def close(self):
        self.running = False
        self.thread.join(2.0)
        self.server.close()

    def _serve(self):
        while self.running:
            try:
                conn, _addr = self.server.accept()
            except (socket.timeout, socket.error):
                continue
            self.connections += 1
            try:
                conn.settimeout(1.0)
                self.session_key = None
                # 3.4 negotiates a key before every command, so a connection
                # is a conversation rather than a single request -- and the
                # client is free to put two of its turns in one segment, so
                # this frames by declared length rather than by read.
                buffer = b''
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    buffer += data
                    while len(buffer) >= 16:
                        length = struct.unpack('>I', buffer[12:16])[0]
                        if len(buffer) < 16 + length:
                            break
                        packet, buffer = (buffer[:16 + length],
                                          buffer[16 + length:])
                        reply = self._handle(packet)
                        if reply:
                            conn.sendall(reply)
            except socket.error:
                pass
            except Exception as exc:  # surfaced by the test, not swallowed
                self.crashed = exc
            finally:
                try:
                    conn.close()
                except socket.error:
                    pass

    # -- protocol ----------------------------------------------------------

    @property
    def is_v34(self):
        return self.version.startswith('3.4')

    @property
    def tail(self):
        return 36 if self.is_v34 else 8

    def _cipher(self, key=None):
        from aes import AESECB

        return AESECB(key or self.key)

    def _handle(self, data):
        prefix, sequence, command, length = struct.unpack('>4I', data[0:16])
        assert prefix == self.tuya_lan.PREFIX
        payload = data[16:16 + length - self.tail]
        self.requests.append((command, payload))

        if self.is_v34:
            handshake = self._handshake(sequence, command, payload)
            if handshake is not None:
                return handshake

        if self.refuse is not None:
            return self._packet(sequence, command, b'device busy',
                                retcode=self.refuse)

        try:
            body = self._decode_request(command, payload)
        except ValueError:
            # A real device encrypts its error under its own key, so a client
            # whose key is wrong cannot read the reason either. Returning
            # plain text here would hand the client a legibility it does not
            # have on the wire.
            return self._packet(sequence, command,
                                self._encode_reply({'err': 'decrypt failed'}),
                                retcode=1)

        if command in (self.tuya_lan.CMD_STATUS, self.tuya_lan.CMD_STATUS_NEW):
            return self._packet(sequence, command,
                                self._encode_reply(self._reading()))

        dps = body.get('dps')
        if dps is None:
            dps = (body.get('data') or {}).get('dps') or {}
        for key, value in dps.items():
            self.dps[str(key)] = value
        return self._packet(sequence, command, b'')

    def _reading(self):
        body = {'dps': dict(self.dps)}
        if self.envelope_replies:
            return {'protocol': 4, 't': 1700000000, 'data': body}
        return body

    # -- 3.4 key negotiation ----------------------------------------------

    def _handshake(self, sequence, command, payload):
        """The three steps 3.4 requires before it will hear a command."""
        if command == self.tuya_lan.CMD_SESS_KEY_NEG_START:
            self.negotiations += 1
            self.local_nonce = self._cipher().decrypt(payload, unpad=False)[:16]
            self.remote_nonce = bytes(bytearray(range(0x40, 0x50)))
            proof = hmac.new(self.key, self.local_nonce,
                             hashlib.sha256).digest()
            # Deliberately without a return code: real 3.4 devices omit it
            # here and nothing in the header says so, which is exactly what
            # the client has to cope with.
            return self._packet(
                sequence, self.tuya_lan.CMD_SESS_KEY_NEG_RESP,
                self._cipher().encrypt(self.remote_nonce + proof),
                retcode=None)

        if command == self.tuya_lan.CMD_SESS_KEY_NEG_FINISH:
            given = self._cipher().decrypt(payload, unpad=False)[:32]
            expected = hmac.new(self.key, self.remote_nonce,
                                hashlib.sha256).digest()
            assert given == expected, 'client failed to prove it holds the key'
            mixed = bytearray(self.local_nonce)
            for index, byte in enumerate(bytearray(self.remote_nonce)):
                mixed[index] ^= byte
            self.session_key = self._cipher().encrypt(bytes(mixed), pad=False)
            return b''
        return None

    # -- payloads ----------------------------------------------------------

    def _decode_request(self, command, payload):
        if self.is_v34:
            assert self.session_key, 'command sent before the key was agreed'
            plain = self._cipher(self.session_key).decrypt(payload)
            headerless = command in self.tuya_lan.V34_HEADERLESS
            if headerless and plain[:3] == b'3.4':
                raise ValueError('a 3.4 status query carries no header')
            if not headerless:
                if plain[:3] != b'3.4':
                    raise ValueError('a 3.4 control needs the header')
                plain = plain[15:]
            return json.loads(plain.decode('utf-8'))

        if self.version.startswith('3.1'):
            if command == self.tuya_lan.CMD_STATUS:
                if payload[:3] == b'3.1':
                    raise ValueError('3.1 status queries are sent in clear')
                return json.loads(payload.decode('utf-8'))
            if payload[:3] != b'3.1':
                raise ValueError('3.1 controls need the version header')
            signature, encoded = payload[3:19], payload[19:]
            expected = hashlib.md5(
                b'data=' + encoded + b'||lpv=3.1||' + self.key
            ).hexdigest()[8:24].encode('utf-8')
            if signature != expected:
                raise ValueError('bad signature')
            return json.loads(
                self._cipher().decrypt(base64.b64decode(encoded))
                .decode('utf-8'))

        header = self.version[:3].encode('utf-8')
        if command == self.tuya_lan.CMD_STATUS:
            if payload[:3] == header:
                raise ValueError('status queries carry no version header')
        else:
            if payload[:3] != header:
                raise ValueError('controls need the version header')
            payload = payload[15:]
        return json.loads(self._cipher().decrypt(payload).decode('utf-8'))

    def _encode_reply(self, body):
        raw = json.dumps(body).encode('utf-8')
        if self.is_v34:
            return self._cipher(self.session_key).encrypt(
                b'3.4' + (b'\x00' * 12) + raw)
        if self.version.startswith('3.1'):
            encoded = base64.b64encode(self._cipher().encrypt(raw))
            signature = hashlib.md5(
                b'data=' + encoded + b'||lpv=3.1||' + self.key
            ).hexdigest()[8:24].encode('utf-8')
            return b'3.1' + signature + encoded
        encrypted = self._cipher().encrypt(raw)
        if not self.header_on_status_reply:
            return encrypted
        return self.version[:3].encode('utf-8') + (b'\x00' * 12) + encrypted

    def _packet(self, sequence, command, payload, retcode=0):
        """Frame a reply. retcode=None omits it, as 3.4 does mid-handshake."""
        head = bytearray()
        if retcode is not None:
            head.extend(struct.pack('>I', retcode))
        head.extend(payload)

        body = bytearray(struct.pack('>4I', self.tuya_lan.PREFIX, sequence,
                                     command, len(head) + self.tail))
        body.extend(head)
        if self.is_v34:
            key = self.session_key or self.key
            body.extend(hmac.new(key, bytes(body), hashlib.sha256).digest())
        else:
            body.extend(struct.pack(
                '>I', zlib.crc32(bytes(body)) & 0xFFFFFFFF))
        body.extend(struct.pack('>I', self.tuya_lan.SUFFIX))
        return bytes(body)


class TestTuyaDriver(unittest.TestCase):
    """A plug is discoverable long before it is controllable."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'tuya_driver',
                     'tuya_lan', 'hub'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def driver(self, keys=None):
        from tuya_driver import TuyaDriver

        self.saved = []
        return TuyaDriver(keys=keys if keys is not None else {},
                          save_keys=lambda: self.saved.append(True))

    def device(self):
        return Device('wp9abc', name='Lamp Plug', driver='tuya',
                      ip='10.0.0.55', lan=True, native_id='wp9abc')

    def test_a_plug_claims_power_and_state_only(self):
        from devices import CAP_COLOR, CAP_COMMANDS, CAP_POWER, CAP_STATE

        caps = self.driver().capabilities(self.device())
        self.assertEqual(caps, set([CAP_POWER, CAP_STATE]))
        self.assertNotIn(CAP_COLOR, caps)
        self.assertNotIn(CAP_COMMANDS, caps)

    def test_a_device_without_a_key_says_so_rather_than_looking_broken(self):
        driver, device = self.driver(), self.device()
        self.assertTrue(driver.needs_key(device))

        with self.assertRaises(ControlError) as caught:
            driver.turn(device, True)
        self.assertIn(device.name, str(caught.exception))

    def test_a_key_must_be_sixteen_characters(self):
        driver, device = self.driver(), self.device()

        self.assertFalse(driver.set_local_key(device, 'too short'))
        self.assertTrue(driver.needs_key(device))

        self.assertTrue(driver.set_local_key(device, 'a' * 16))
        self.assertFalse(driver.needs_key(device))
        self.assertTrue(self.saved, 'key was not persisted')

    def test_the_tuya_id_keeps_its_case(self):
        """Upper-casing a Tuya id would produce one the device disowns."""
        device = self.device()
        self.assertEqual(device.device_id, 'WP9ABC')   # for matching
        self.assertEqual(device.native_id, 'wp9abc')   # for the wire

        restored = Device.from_dict(json.loads(json.dumps(device.to_dict())))
        self.assertEqual(restored.native_id, 'wp9abc')

    def test_keys_are_stored_under_the_tuya_id(self):
        driver, device = self.driver(), self.device()
        driver.set_local_key(device, 'k' * 16)
        self.assertIn('wp9abc', driver.keys)

    def test_a_key_can_be_cleared(self):
        driver, device = self.driver(keys={'wp9abc': 'a' * 16}), self.device()
        self.assertFalse(driver.needs_key(device))
        self.assertTrue(driver.set_local_key(device, ''))
        self.assertTrue(driver.needs_key(device))

    def test_discovery_warns_about_unkeyed_devices(self):
        import tuya_lan as t
        from tuya_driver import TuyaDriver

        heard = [{'device_id': 'wp9abc', 'ip': '10.0.0.55', 'version': '3.3'}]
        saved_discover = t.discover
        t.discover = lambda timeout=6.0, log_func=None: heard
        try:
            found, warnings = TuyaDriver(keys={}).discover()
        finally:
            t.discover = saved_discover

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].driver, 'tuya')
        self.assertEqual(found[0].device_id, 'WP9ABC')
        self.assertTrue(any('local key' in w for w in warnings))

    def test_a_keyed_device_produces_no_warning(self):
        import tuya_lan as t
        from tuya_driver import TuyaDriver

        heard = [{'device_id': 'wp9abc', 'ip': '10.0.0.55', 'version': '3.3'}]
        saved_discover = t.discover
        t.discover = lambda timeout=6.0, log_func=None: heard
        try:
            _found, warnings = TuyaDriver(
                keys={'wp9abc': 'k' * 16}).discover()
        finally:
            t.discover = saved_discover
        self.assertEqual(warnings, [])

    def test_a_blocked_listen_port_becomes_a_warning(self):
        import tuya_lan as t
        from tuya_driver import TuyaDriver

        saved_discover = t.discover

        def blocked(timeout=6.0, log_func=None):
            raise t.TuyaError('Could not listen on UDP 6666 or 6667.')

        t.discover = blocked
        try:
            found, warnings = TuyaDriver().discover()
        finally:
            t.discover = saved_discover

        self.assertEqual(found, [])
        self.assertTrue(any('6666' in w for w in warnings))

    def test_discovery_listens_longer_than_a_request_response_sweep(self):
        """Tuya devices announce on their own schedule; 3 seconds is not enough."""
        import tuya_lan as t
        from tuya_driver import TuyaDriver

        seen = []
        saved_discover = t.discover
        t.discover = lambda timeout=6.0, log_func=None: seen.append(timeout) or []
        try:
            TuyaDriver().discover(timeout=3.0)
        finally:
            t.discover = saved_discover
        self.assertGreaterEqual(seen[0], 6.0)

    def test_the_session_refuses_without_a_key(self):
        import tuya_lan as t

        session = t.Session('10.0.0.55', 'wp9abc', '', version='3.3')
        self.assertFalse(session.keyed)
        self.assertRaises(t.TuyaKeyMissing, session._cipher)

    def test_packet_framing_carries_the_prefix_and_crc(self):
        import struct as _struct
        import tuya_lan as t
        import zlib as _zlib

        session = t.Session('10.0.0.55', 'wp9abc', 'k' * 16)
        packet = bytearray(session.build_packet(t.CMD_STATUS, b'{}'))

        self.assertEqual(_struct.unpack('>I', bytes(packet[0:4]))[0], t.PREFIX)
        self.assertEqual(_struct.unpack('>I', bytes(packet[-4:]))[0], t.SUFFIX)
        body = bytes(packet[:-8])
        self.assertEqual(_struct.unpack('>I', bytes(packet[-8:-4]))[0],
                         _zlib.crc32(body) & 0xFFFFFFFF)

    def test_a_device_error_reply_is_raised(self):
        import struct as _struct
        import tuya_lan as t

        session = t.Session('10.0.0.55', 'wp9abc', 'k' * 16)
        reply = bytearray(_struct.pack('>4I', t.PREFIX, 1, 10, 0))
        reply.extend(_struct.pack('>I', 1))       # non-zero return code
        reply.extend(b'json obj data unvalid')
        reply.extend(bytearray(8))

        with self.assertRaises(t.TuyaError) as caught:
            session.parse_packet(reply)
        self.assertIn('error 1', str(caught.exception))


class TestTuyaControl(unittest.TestCase):
    """Switching a plug, against a device that speaks the real protocol."""

    KEY = '0123456789abcdef'
    WP9_DPS = {
        '1': False, '2': True, '3': False,   # the three mains outlets
        '7': True,                           # the USB bank
        '9': 0, '10': 0, '11': 0, '15': 0,   # countdown timers
        '38': 'last', '40': False,           # relay memory, child lock
    }

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'tuya_driver',
                     'tuya_lan', 'hub'):
            if name in sys.modules:
                del sys.modules[name]
        import tuya_lan

        self.tuya_lan = tuya_lan
        self.real_port = tuya_lan.CONTROL_PORT
        self.plug = None

    def tearDown(self):
        self.tuya_lan.CONTROL_PORT = self.real_port
        if self.plug is not None:
            crashed = self.plug.crashed
            self.plug.close()
            # A fake that died in its thread answers nothing, which surfaces
            # as a timeout and reads like a client bug. Fail on the real
            # cause instead.
            self.assertIsNone(crashed, 'the fake plug crashed: %r' % crashed)
        clean_profile()

    def start(self, **kwargs):
        kwargs.setdefault('key', self.KEY.encode('utf-8'))
        self.plug = FakeTuyaPlug(**kwargs)
        self.tuya_lan.CONTROL_PORT = self.plug.port
        return self.plug

    def driver(self, keys=None):
        from tuya_driver import TuyaDriver

        return TuyaDriver(keys=keys if keys is not None else
                          {'wp9abc': self.KEY}, timeout=3.0)

    def device(self, dp=None, version='3.3'):
        data = {'version': version}
        if dp:
            data['dp'] = dp
        return Device('wp9abc%s' % ('#%s' % dp if dp else ''),
                      name='Office Plug', driver='tuya', ip='127.0.0.1',
                      lan=True, native_id='wp9abc', driver_data=data)

    # -- the wire ----------------------------------------------------------

    def test_a_33_plug_switches_on_and_off(self):
        plug = self.start(dps={'1': False})
        driver = self.driver()

        driver.turn(self.device(), True)
        self.assertTrue(plug.dps['1'])

        driver.turn(self.device(), False)
        self.assertFalse(plug.dps['1'])

    def test_a_31_plug_switches_too(self):
        """3.1 signs its payloads and sends status in clear; 3.3 does neither."""
        plug = self.start(version='3.1', dps={'1': False})
        driver = self.driver()

        driver.turn(self.device(version='3.1'), True)
        self.assertTrue(plug.dps['1'])
        self.assertEqual(driver.get_state(self.device(version='3.1')),
                         {'power': 'on', 'dps': {'1': True}})

    def test_a_status_query_carries_no_version_header_on_33(self):
        """The rule that catches everyone, asserted rather than assumed.

        A 3.3 control needs the version header and a 3.3 status query must not
        have it. Sending the header on a query comes back as a device error,
        which reads exactly like a wrong key and is not one.
        """
        self.start(dps={'1': True})
        driver = self.driver()

        driver.turn(self.device(), False)
        driver.get_state(self.device())

        by_command = dict((command, payload)
                          for command, payload in self.plug.requests)
        self.assertEqual(by_command[self.tuya_lan.CMD_CONTROL][:3], b'3.3')
        self.assertNotEqual(by_command[self.tuya_lan.CMD_STATUS][:3], b'3.3')

    def test_a_reply_without_the_version_header_is_read_too(self):
        """Devices differ on whether a status reply is headered. Both work."""
        self.start(dps={'1': True}, header_on_status_reply=False)

        self.assertEqual(self.driver().get_state(self.device()),
                         {'power': 'on', 'dps': {'1': True}})

    def test_a_wrong_key_is_named_as_the_likely_cause(self):
        """An unreadable reply on this protocol means one thing."""
        self.start(dps={'1': True})
        driver = self.driver(keys={'wp9abc': 'ffffffffffffffff'})

        self.assertIsNone(driver.get_state(self.device()))
        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(), True)
        self.assertIn('local key', str(caught.exception).lower())

    def test_a_device_error_reaches_the_user_as_words(self):
        plug = self.start()
        plug.refuse = 1
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(), True)
        message = str(caught.exception)
        self.assertIn('Office Plug', message)
        self.assertIn('device busy', message)

    def test_a_reply_split_across_reads_is_reassembled(self):
        """TCP may cut anywhere; framing is by declared length, not by read."""
        packet = self.tuya_lan.Session(
            '127.0.0.1', 'wp9abc', self.KEY).build_packet(0x0A, b'payload')
        stream = b'\x00\x00' + packet + packet[:9]

        packets, leftover = self.tuya_lan.Session.split_packets(stream)
        self.assertEqual(len(packets), 1)
        self.assertEqual(packets[0], packet)
        self.assertEqual(leftover, packet[:9])

    def test_an_unsupported_version_says_which_and_why(self):
        self.start()
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(version='3.5'), True)
        message = str(caught.exception)
        self.assertIn('3.5', message)
        self.assertIn('GCM', message)

    # -- protocol 3.4 ------------------------------------------------------

    def test_a_34_plug_switches_after_negotiating_a_session_key(self):
        plug = self.start(version='3.4', dps={'1': False})
        driver = self.driver()

        driver.turn(self.device(version='3.4'), True)

        self.assertTrue(plug.dps['1'])
        self.assertEqual(plug.negotiations, 1)

    def test_a_34_status_read_comes_back(self):
        self.start(version='3.4', dps=self.WP9_DPS)

        state = self.driver().get_state(self.device(dp='2', version='3.4'))

        self.assertEqual(state['power'], 'on')

    def test_a_34_reading_wrapped_in_an_envelope_is_unwrapped(self):
        """3.4 sends {"data":{"dps":..}} where 3.3 sends {"dps":..} flat."""
        self.start(version='3.4', dps=self.WP9_DPS, envelope_replies=True)

        state = self.driver().get_state(self.device(dp='3', version='3.4'))

        self.assertEqual(state['power'], 'off')
        self.assertEqual(state['dps']['1'], False)

    def test_a_34_connection_negotiates_every_time(self):
        """The session key belongs to the connection, not to the device."""
        plug = self.start(version='3.4', dps={'1': False})
        driver = self.driver()

        driver.turn(self.device(version='3.4'), True)
        driver.turn(self.device(version='3.4'), False)

        self.assertEqual(plug.negotiations, 2)
        self.assertFalse(plug.dps['1'])

    def test_a_34_session_key_is_not_kept_after_the_connection(self):
        self.start(version='3.4', dps={'1': False})
        session = self.tuya_lan.Session('127.0.0.1', 'wp9abc', self.KEY,
                                        version='3.4')

        session.set_switch(True)

        self.assertIsNone(session.session_key)

    def test_a_34_wrong_key_fails_at_the_handshake_not_five_steps_later(self):
        """The HMAC is a definite answer where an unreadable reply is a guess."""
        self.start(version='3.4', dps={'1': False})
        driver = self.driver(keys={'wp9abc': 'ffffffffffffffff'})

        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(version='3.4'), True)
        self.assertIn('local key', str(caught.exception))

    def test_a_34_control_carries_the_header_inside_the_encryption(self):
        """The counter-intuitive one: 3.3 puts it outside, 3.4 puts it inside.

        Asserted from the client's own output rather than trusted, because
        getting this backwards produces a packet the device rejects with an
        error that reads like a wrong key.
        """
        self.start(version='3.4', dps={'1': False})
        session = self.tuya_lan.Session('127.0.0.1', 'wp9abc', self.KEY,
                                        version='3.4')
        session.session_key = self.KEY.encode('utf-8')

        control = session.build_command_payload(
            self.tuya_lan.CMD_CONTROL,
            session._body(self.tuya_lan.CMD_CONTROL, {'1': True}))
        query = session.build_command_payload(
            self.tuya_lan.CMD_STATUS, session._body(self.tuya_lan.CMD_STATUS))

        self.assertNotEqual(control[:3], b'3.4')
        from aes import AESECB
        cipher = AESECB(self.KEY.encode('utf-8'))
        self.assertEqual(cipher.decrypt(control)[:3], b'3.4')
        self.assertNotEqual(cipher.decrypt(query)[:3], b'3.4')

    def test_a_34_plug_splits_into_outlets_like_any_other(self):
        """The version changes the wire, not what the device turns out to be."""
        self.start(version='3.4', dps=self.WP9_DPS)

        found = self.driver()._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.4'})

        self.assertEqual([d.driver_data['dp'] for d in found],
                         ['all', '1', '2', '3', '7'])
        self.assertEqual(found[0].model, 'Tuya 3.4')

    def test_a_34_reply_without_a_return_code_is_read_correctly(self):
        """Nothing in the header says whether one is there; block size does."""
        session = self.tuya_lan.Session('127.0.0.1', 'wp9abc', self.KEY,
                                        version='3.4')
        blocks = b'x' * 64

        with_code = (struct.pack('>4I', self.tuya_lan.PREFIX, 1, 4,
                                 len(blocks) + 4 + 36)
                     + struct.pack('>I', 0) + blocks + b'z' * 36)
        without = (struct.pack('>4I', self.tuya_lan.PREFIX, 1, 4,
                               len(blocks) + 36) + blocks + b'z' * 36)

        self.assertEqual(session._reply_payload(with_code), (0, blocks))
        self.assertEqual(session._reply_payload(without), (0, blocks))

    # -- outlets -----------------------------------------------------------

    def test_a_multi_outlet_plug_is_listed_once_per_outlet(self):
        """A WP9 is four switches in a box, not one."""
        self.start(dps=self.WP9_DPS)
        driver = self.driver()

        found = driver._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.3'})

        self.assertEqual([d.driver_data['dp'] for d in found],
                         ['all', '1', '2', '3', '7'])
        self.assertEqual([d.name for d in found],
                         ['Tuya 9ABC All outlets', 'Tuya 9ABC Outlet 1',
                          'Tuya 9ABC Outlet 2', 'Tuya 9ABC Outlet 3',
                          'Tuya 9ABC USB'])
        # Countdowns, relay memory and the child lock are not outlets.
        for device in found:
            self.assertNotIn(device.driver_data['dp'],
                             ('9', '10', '11', '15', '38', '40'))

    def test_every_outlet_keeps_the_plug_id_for_the_wire(self):
        """The suffix is ours; the device would disown it."""
        self.start(dps=self.WP9_DPS)

        found = self.driver()._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.3'})

        self.assertEqual(set(d.native_id for d in found), set(['wp9abc']))
        self.assertEqual(len(set(d.device_id for d in found)), 5)

    def test_each_outlet_switches_only_itself(self):
        plug = self.start(dps=self.WP9_DPS)
        driver = self.driver()

        driver.turn(self.device(dp='2'), False)

        self.assertFalse(plug.dps['2'])
        self.assertFalse(plug.dps['1'])
        self.assertTrue(plug.dps['7'])

    # -- the whole plug ----------------------------------------------------

    def master(self, members=('1', '2', '3', '7'), version='3.4'):
        return Device('wp9abc#all', name='Office Plug', driver='tuya',
                      ip='127.0.0.1', lan=True, native_id='wp9abc',
                      driver_data={'version': version, 'dp': 'all',
                                   'members': list(members)})

    def test_the_whole_plug_switches_off_in_one_command(self):
        """A WP9 has no master relay; the app's "all off" is every outlet at
        once. One packet also means the outlets go together, not in sequence."""
        plug = self.start(version='3.4', dps=self.WP9_DPS)

        self.driver().turn(self.master(), False)

        self.assertEqual([plug.dps[dp] for dp in ('1', '2', '3', '7')],
                         [False, False, False, False])
        controls = [c for c, _p in plug.requests
                    if c == self.tuya_lan.CMD_CONTROL_NEW]
        self.assertEqual(len(controls), 1)

    def test_the_whole_plug_switches_on_too(self):
        plug = self.start(version='3.4', dps=self.WP9_DPS)

        self.driver().turn(self.master(), True)

        self.assertEqual([plug.dps[dp] for dp in ('1', '2', '3', '7')],
                         [True, True, True, True])

    def test_the_whole_plug_reads_as_on_when_anything_is_drawing_power(self):
        """Requiring all of them would call a plug with one outlet live off."""
        self.start(version='3.4',
                   dps={'1': False, '2': True, '3': False, '7': False})

        state = self.driver().get_state(self.master())

        self.assertEqual(state['power'], 'on')

    def test_the_whole_plug_reads_as_off_only_when_everything_is(self):
        self.start(version='3.4',
                   dps={'1': False, '2': False, '3': False, '7': False})

        self.assertEqual(self.driver().get_state(self.master())['power'],
                         'off')

    def test_a_master_saved_before_members_were_recorded_still_works(self):
        """It falls back to every socket datapoint Tuya defines.

        A plug ignores a datapoint it does not have, so the fallback is
        harmless where switching nothing at all would not be.
        """
        plug = self.start(version='3.4', dps=self.WP9_DPS)
        old = Device('wp9abc#all', name='Office Plug', driver='tuya',
                     ip='127.0.0.1', lan=True, native_id='wp9abc',
                     driver_data={'version': '3.4', 'dp': 'all'})

        self.driver().turn(old, False)

        self.assertEqual([plug.dps[dp] for dp in ('1', '2', '3', '7')],
                         [False, False, False, False])

    def test_a_group_command_uses_the_master_instead_of_every_outlet(self):
        """Same instruction to all of them, so one packet beats four."""
        from tuya_driver import TuyaDriver

        outlets = [self.device(dp=dp) for dp in ('1', '2', '3', '7')]
        collapsed = TuyaDriver.collapse([self.master()] + outlets)

        self.assertEqual([d.device_id for d in collapsed], ['WP9ABC#ALL'])

    def test_collapsing_leaves_outlets_of_a_plug_with_no_master_alone(self):
        from tuya_driver import TuyaDriver

        outlets = [self.device(dp=dp) for dp in ('1', '2')]
        self.assertEqual(TuyaDriver.collapse(outlets), outlets)

    def test_collapsing_never_touches_another_driver(self):
        from tuya_driver import TuyaDriver

        bulb = Device('AA:BB', name='Lamp', driver='govee')
        collapsed = TuyaDriver.collapse([self.master(), bulb])

        self.assertIn(bulb, collapsed)

    def test_collapsing_only_folds_the_plug_that_has_the_master(self):
        from tuya_driver import TuyaDriver

        other = Device('otherplug#1', name='Hall', driver='tuya',
                       native_id='otherplug', driver_data={'dp': '1'})
        collapsed = TuyaDriver.collapse(
            [self.master(), self.device(dp='2'), other])

        self.assertEqual([d.device_id for d in collapsed],
                         ['WP9ABC#ALL', 'OTHERPLUG#1'])

    def test_one_key_covers_every_outlet(self):
        """The key belongs to the plug, so it is not typed in four times."""
        self.start(dps=self.WP9_DPS)
        driver = self.driver(keys={})
        outlets = [self.device(dp=dp) for dp in ('1', '2', '3')]

        self.assertTrue(driver.set_local_key(outlets[0], self.KEY))
        for outlet in outlets:
            self.assertFalse(driver.needs_key(outlet))

    def test_outlets_of_one_plug_share_a_single_round_trip(self):
        """Three outlets, one conversation -- and one consistent reading."""
        plug = self.start(dps=self.WP9_DPS)
        driver = self.driver()
        outlets = [self.device(dp=dp) for dp in ('1', '2', '3')]

        states = driver.get_states(outlets)

        self.assertEqual(plug.connections, 1)
        self.assertEqual(states['WP9ABC#1'],
                         {'power': 'off', 'dps': plug.dps})
        self.assertEqual(states['WP9ABC#2']['power'], 'on')
        self.assertEqual(states['WP9ABC#3']['power'], 'off')

    def test_a_single_outlet_plug_stays_one_device(self):
        """A one-outlet plug should not be called "Outlet 1"."""
        self.start(dps={'1': False, '9': 0})

        found = self.driver()._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.3'})

        self.assertEqual(len(found), 1)
        self.assertNotIn('dp', found[0].driver_data)
        self.assertEqual(found[0].device_id, 'WP9ABC')

    def test_an_unkeyed_plug_is_listed_whole_rather_than_guessed_at(self):
        """Without a key it cannot be asked, and guessing would invent outlets."""
        self.start(dps=self.WP9_DPS)

        found = self.driver(keys={})._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.3'})

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].device_id, 'WP9ABC')

    def test_a_plug_that_will_not_answer_is_still_listed(self):
        plug = self.start(dps=self.WP9_DPS)
        plug.refuse = 1

        found = self.driver()._devices_for(
            {'device_id': 'wp9abc', 'ip': '127.0.0.1', 'version': '3.3'})

        self.assertEqual(len(found), 1)

    def test_an_entry_from_before_outlets_still_switches(self):
        """A devices.json written by v2.2 has no datapoint recorded."""
        plug = self.start(dps={'1': False})
        old = Device('wp9abc', name='Old Entry', driver='tuya',
                     ip='127.0.0.1', lan=True, native_id='wp9abc')

        self.driver().turn(old, True)

        self.assertTrue(plug.dps['1'])

    # -- power-cut memory --------------------------------------------------

    def test_the_power_cut_setting_is_read_from_the_plug(self):
        """Datapoint 38: what the relay does when mains power returns."""
        self.start(dps=dict(self.WP9_DPS, **{'38': 'last'}))

        value, options = self.driver().power_memory(self.device())

        self.assertEqual(value, 'last')
        self.assertEqual([v for _label, v in options],
                         ['power_off', 'power_on', 'last'])

    def test_the_power_cut_setting_can_be_changed(self):
        plug = self.start(dps=dict(self.WP9_DPS, **{'38': 'last'}))

        self.driver().set_power_memory(self.device(), 'power_off')

        self.assertEqual(plug.dps['38'], 'power_off')

    def test_a_plug_without_the_datapoint_says_so_rather_than_guessing(self):
        """Not every Tuya plug has a relay memory, and none is not "off"."""
        self.start(dps={'1': True, '2': False})

        value, options = self.driver().power_memory(self.device())

        self.assertIsNone(value)
        self.assertEqual(options, [])

    def test_an_unreadable_plug_does_not_invent_a_setting(self):
        plug = self.start(dps=self.WP9_DPS)
        plug.refuse = 1

        self.assertEqual(self.driver().power_memory(self.device()), (None, []))

    def test_a_value_the_plug_would_not_understand_is_refused_here(self):
        self.start(dps=self.WP9_DPS)

        with self.assertRaises(ControlError):
            self.driver().set_power_memory(self.device(), 'sideways')

    def test_the_setting_belongs_to_the_plug_not_to_one_outlet(self):
        """One relay memory in the box, however many sockets it has."""
        plug = self.start(dps=dict(self.WP9_DPS, **{'38': 'power_on'}))
        driver = self.driver()

        driver.set_power_memory(self.device(dp='2'), 'power_off')

        self.assertEqual(driver.power_memory(self.device(dp='3'))[0],
                         'power_off')
        self.assertEqual(plug.dps['38'], 'power_off')

    # -- test connection ---------------------------------------------------

    def test_test_connection_reports_what_it_found(self):
        self.start(dps=self.WP9_DPS)

        ok, message = self.driver().test_connection(self.device(dp='2'))

        self.assertTrue(ok)
        self.assertIn('on', message)

    def test_test_connection_explains_a_refusal(self):
        plug = self.start()
        plug.refuse = 1

        ok, message = self.driver().test_connection(self.device())

        self.assertFalse(ok)
        self.assertIn('device busy', message)


class FakeKasaPlug(object):
    """An HS103 that speaks the real Kasa protocol over loopback TCP.

    Strict about the framing difference on purpose: a TCP request without the
    4-byte length prefix is the classic way to get this wrong, and a real
    device answers it with silence rather than an error.
    """

    def __init__(self, alias='Office Lamp', model='HS103(US)',
                 relay_state=0, children=None, device_id='8006ABCD1234'):
        import kasa_lan

        self.kasa_lan = kasa_lan
        self.device_id = device_id
        self.info = {
            'sw_ver': '1.0.6 Build 210524 Rel.162228',
            'hw_ver': '2.0',
            'model': model,
            'deviceId': device_id,
            'alias': alias,
            'mac': 'AA:BB:CC:DD:EE:FF',
            'relay_state': relay_state,
        }
        if children is not None:
            self.info['children'] = children
            del self.info['relay_state']
        self.requests = []
        self.connections = 0
        self.err_code = 0
        self.crashed = None

        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(('127.0.0.1', 0))
        self.server.listen(5)
        self.server.settimeout(0.3)
        self.port = self.server.getsockname()[1]

        self.running = True
        self.thread = threading.Thread(target=self._serve)
        self.thread.daemon = True
        self.thread.start()

    def close(self):
        self.running = False
        self.thread.join(2.0)
        self.server.close()

    def _serve(self):
        while self.running:
            try:
                conn, _addr = self.server.accept()
            except (socket.timeout, socket.error):
                continue
            self.connections += 1
            try:
                conn.settimeout(1.0)
                data = conn.recv(8192)
                if data:
                    reply = self._handle(data)
                    if reply:
                        conn.sendall(reply)
            except socket.error:
                pass
            except Exception as exc:  # surfaced by the test, not swallowed
                self.crashed = exc
            finally:
                try:
                    conn.close()
                except socket.error:
                    pass

    def _handle(self, data):
        assert len(data) >= 4, 'TCP requests carry a 4-byte length prefix'
        length = struct.unpack('>I', data[:4])[0]
        assert length == len(data) - 4, 'declared length did not match'

        body = json.loads(self.kasa_lan.decrypt(data[4:]).decode('utf-8'))
        self.requests.append(body)

        system = body.get('system') or {}
        if 'get_sysinfo' in system:
            return self._reply({'system': {'get_sysinfo': dict(self.info)}})

        relay = system.get('set_relay_state')
        if relay is not None:
            if self.err_code:
                return self._reply({'system': {'set_relay_state': {
                    'err_code': self.err_code, 'err_msg': 'device busy'}}})
            self._apply(body, relay.get('state'))
            return self._reply(
                {'system': {'set_relay_state': {'err_code': 0}}})
        return self._reply({'system': {}})

    def _apply(self, body, state):
        wanted = list((body.get('context') or {}).get('child_ids') or [])
        if not wanted:
            self.info['relay_state'] = state
            return
        for child in self.info.get('children') or []:
            if self.device_id + child['id'] in wanted \
                    or child['id'] in wanted:
                child['state'] = state

    def _reply(self, body):
        payload = self.kasa_lan.encrypt(json.dumps(body))
        return struct.pack('>I', len(payload)) + payload


class TestNativeStrings(unittest.TestCase):
    """Text meeting binary in one HTTP request, which Python 2 will not do.

    Python 2's httplib joins the request headers into one string and then
    appends the body. One unicode header there makes the join unicode, and
    appending a binary body forces an implicit ascii decode of it -- which
    fails as "'ascii' codec can't decode byte 0xcc in position 0", pointing
    at the payload rather than at the header that caused it.

    A device address read back from devices.json is unicode on Python 2,
    because that is what json.load produces, so this is the ordinary case.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'compat', 'kasa_klap', 'govee_cloud'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def test_to_native_returns_the_interpreters_own_str(self):
        import compat

        self.assertIsInstance(compat.to_native(u'10.0.0.31'), str)
        self.assertIsInstance(compat.to_native(b'10.0.0.31'), str)

    def test_a_klap_request_url_is_never_text_beside_a_binary_body(self):
        import kasa_klap

        captured = {}

        class _Recorder(object):
            def __init__(self, url, data=None, headers=None):
                captured['url'] = url
                captured['data'] = data
                captured['headers'] = dict(headers or {})

            def add_header(self, key, value):
                captured['headers'][key] = value

        def refuse(request, timeout=None):
            raise kasa_klap.URLError('stop here')

        kasa_klap.Request = _Recorder
        kasa_klap.urlopen = refuse
        session = kasa_klap.Session(u'10.0.0.31', u'me@example.com',
                                    u'pw', port=80)

        self.assertRaises(kasa_klap.KlapError,
                          session._post, '/app/handshake1', b'\xcc' * 16)
        self.assertIsInstance(captured['url'], str)
        self.assertEqual(captured['data'], b'\xcc' * 16)
        for value in captured['headers'].values():
            self.assertIsInstance(value, str)

    def test_an_address_from_the_device_cache_is_made_native_at_the_door(self):
        import kasa_klap

        session = kasa_klap.Session(u'10.0.0.31', 'user', 'pw')

        self.assertIsInstance(session.ip, str)
        self.assertIsInstance(session.port, int)

    def test_a_govee_cloud_request_is_native_too(self):
        import govee_cloud

        captured = {}

        class _Recorder(object):
            def __init__(self, url, data=None, headers=None):
                captured['url'] = url
                captured['headers'] = dict(headers or {})

        def refuse(request, timeout=None, context=None):
            raise govee_cloud.URLError('stop here')

        govee_cloud.Request = _Recorder
        govee_cloud.urlopen = refuse
        client = govee_cloud.CloudTransport(api_key=u'a-key')

        self.assertRaises(govee_cloud.CloudError,
                          client._request, 'GET', u'https://example.test/x')
        self.assertIsInstance(captured['url'], str)
        for value in captured['headers'].values():
            self.assertIsInstance(value, str)


class TestKasaProtocol(unittest.TestCase):
    """The cipher and the two framings, which is most of this protocol."""

    def setUp(self):
        for name in ('kasa_lan', 'kasa_driver'):
            if name in sys.modules:
                del sys.modules[name]
        import kasa_lan
        self.kasa_lan = kasa_lan

    def test_the_cipher_round_trips(self):
        text = '{"system":{"set_relay_state":{"state":1}}}'
        self.assertEqual(
            self.kasa_lan.decrypt(self.kasa_lan.encrypt(text)).decode('utf-8'),
            text)

    def test_the_cipher_matches_the_published_prefix(self):
        """Every Kasa request starts {"system": and so encrypts identically.

        Pinned against the known bytes rather than only against my own
        decrypt, which would agree with itself however wrong it was.
        """
        encrypted = self.kasa_lan.encrypt('{"system":')
        self.assertEqual(''.join('%02x' % b for b in bytearray(encrypted)),
                         'd0f281f88bff9af7d5ef')

    def test_the_chain_runs_off_the_output_not_the_input(self):
        """Two identical plaintext bytes must not encrypt identically."""
        encrypted = bytearray(self.kasa_lan.encrypt('aa'))
        self.assertNotEqual(encrypted[0], encrypted[1])

    def test_tcp_framing_declares_the_length_and_udp_does_not(self):
        payload = 'ab'
        framed = self.kasa_lan.framed(payload)

        self.assertEqual(struct.unpack('>I', framed[:4])[0], len(payload))
        self.assertEqual(framed[4:], self.kasa_lan.encrypt(payload))

    def test_the_sweep_range_comes_from_devices_not_just_this_machine(self):
        """The fix for a search that found one plug and swept the wrong subnet.

        Working out which interface reaches the plugs is guesswork: a VPN, a
        container bridge or a hostname resolving somewhere unhelpful all give
        a confident wrong answer, and sweeping the wrong /24 looks exactly
        like sweeping the right one and finding nothing.
        """
        subnets = self.kasa_lan.sweep_subnets(
            local=['192.0.2.2'],            # a VPN address, reaches nothing
            found_ips=['10.0.0.25'],        # a plug the broadcast did find
            hints=['10.0.0.71'])            # a device already in the cache

        self.assertIn('10.0.0', subnets)

    def test_the_subnet_of_an_already_known_device_is_enough_on_its_own(self):
        """Even when the broadcast finds nothing and this host looks useless."""
        subnets = self.kasa_lan.sweep_subnets(
            local=[''], found_ips=[], hints=['10.0.0.71'])

        self.assertEqual(subnets, ['10.0.0'])

    def test_a_subnet_is_swept_once_however_many_devices_name_it(self):
        subnets = self.kasa_lan.sweep_subnets(
            local=['10.0.0.5'],
            found_ips=['10.0.0.25', '10.0.0.26'],
            hints=['10.0.0.71', '10.0.0.99'])

        self.assertEqual(subnets, ['10.0.0'])

    def test_loopback_and_rubbish_are_not_swept(self):
        subnets = self.kasa_lan.sweep_subnets(
            local=['127.0.0.1'], found_ips=['', 'not-an-address'],
            hints=[None])

        self.assertEqual(subnets, [])

    def test_sysinfo_without_an_id_is_not_a_device(self):
        self.assertIsNone(self.kasa_lan.parse_sysinfo({'alias': 'No id'}))

    def test_sysinfo_is_read_whether_wrapped_or_bare(self):
        bare = {'deviceId': '8006', 'alias': 'Lamp', 'relay_state': 1}
        wrapped = {'system': {'get_sysinfo': bare}}

        self.assertEqual(self.kasa_lan.parse_sysinfo(bare)['alias'], 'Lamp')
        self.assertEqual(self.kasa_lan.parse_sysinfo(wrapped)['alias'], 'Lamp')

    def test_a_child_id_is_made_whole_when_reported_relative(self):
        """Firmware differs on this and the device wants the whole one."""
        parsed = self.kasa_lan.parse_sysinfo({
            'deviceId': '8006ABCD',
            'children': [{'id': '00', 'alias': 'Left'},
                         {'id': '8006ABCD01', 'alias': 'Right'}],
        })

        self.assertEqual([c['id'] for c in parsed['children']],
                         ['8006ABCD00', '8006ABCD01'])


class FakeKasaResponder(object):
    """A Kasa plug answering discovery over UDP, on its own loopback address.

    `deaf_to_broadcast` models the failure that actually happens: an access
    point that drops broadcast traffic, so the plug never hears the search
    even though it is reachable and answers a datagram addressed to it.
    """

    def __init__(self, host, port, alias, deaf_to_broadcast=False):
        import kasa_lan

        self.kasa_lan = kasa_lan
        self.host = host
        self.alias = alias
        self.deaf_to_broadcast = deaf_to_broadcast
        self.asked = 0
        self.crashed = None

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind((host, port))
        self.sock.settimeout(0.2)

        self.running = True
        self.thread = threading.Thread(target=self._serve)
        self.thread.daemon = True
        self.thread.start()

    def close(self):
        self.running = False
        self.thread.join(2.0)
        self.sock.close()

    def _serve(self):
        while self.running:
            try:
                data, sender = self.sock.recvfrom(4096)
            except socket.error:
                continue
            try:
                self.asked += 1
                body = json.loads(
                    self.kasa_lan.decrypt(data).decode('utf-8'))
                if 'get_sysinfo' not in (body.get('system') or {}):
                    continue
                reply = {'system': {'get_sysinfo': {
                    'deviceId': '8006%s' % self.alias.replace(' ', ''),
                    'alias': self.alias, 'model': 'HS103(US)',
                    'sw_ver': '1.0.6', 'relay_state': 0}}}
                self.sock.sendto(self.kasa_lan.encrypt(json.dumps(reply)),
                                 sender)
            except Exception as exc:
                self.crashed = exc


class TestKasaDiscovery(unittest.TestCase):
    """Finding all of them, on a network that does not carry broadcast."""

    HOSTS = ['127.0.0.2', '127.0.0.3', '127.0.0.4']

    def setUp(self):
        for name in ('kasa_lan', 'kasa_driver'):
            if name in sys.modules:
                del sys.modules[name]
        import kasa_lan

        self.kasa_lan = kasa_lan
        self.port = _free_port()
        kasa_lan.PORT = self.port
        self.real_addresses = kasa_lan.local_addresses
        self.real_sweep = kasa_lan.sweep_addresses
        self.real_subnets = kasa_lan.sweep_subnets
        # The search runs on loopback, which the real helpers deliberately
        # refuse to sweep -- so both the subnet choice and the host list are
        # stood in for here.
        kasa_lan.local_addresses = lambda: ['127.0.0.1']
        kasa_lan.sweep_subnets = lambda local, found, hints: ['127.0.0']
        kasa_lan.sweep_addresses = lambda address: list(self.HOSTS)
        self.plugs = []

    def tearDown(self):
        for plug in self.plugs:
            crashed = plug.crashed
            plug.close()
            self.assertIsNone(crashed, 'a fake plug crashed: %r' % crashed)
        self.kasa_lan.local_addresses = self.real_addresses
        self.kasa_lan.sweep_addresses = self.real_sweep
        self.kasa_lan.sweep_subnets = self.real_subnets

    def start(self, *specs):
        for host, alias, deaf in specs:
            self.plugs.append(
                FakeKasaResponder(host, self.port, alias,
                                  deaf_to_broadcast=deaf))
        return self.plugs

    def test_every_plug_is_found_when_broadcast_does_not_reach_them(self):
        """The one that matters: three of four silent on broadcast.

        Loopback carries no broadcast at all, so every plug here is found by
        the sweep -- which is the point. A network that drops broadcast used
        to mean those devices simply never appeared.
        """
        self.start(('127.0.0.2', 'Tree', True), ('127.0.0.3', 'Lamp', True),
                   ('127.0.0.4', 'Fan', True))

        devices, report = self.kasa_lan.search(timeout=4.0)

        self.assertEqual(sorted(d['alias'] for d in devices),
                         ['Fan', 'Lamp', 'Tree'])
        self.assertEqual(report['sweep'], 3)

    def test_a_reply_to_a_send_is_not_thrown_away(self):
        """The bug this replaced: the socket that sent was closed at once.

        A device answers to the port the request came from, so closing that
        socket discarded every reply to it -- and the search found only the
        devices that happened to answer the one send from the socket that
        stayed open.
        """
        self.start(('127.0.0.2', 'Tree', True))

        devices, _report = self.kasa_lan.search(timeout=3.0)

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]['ip'], '127.0.0.2')

    def test_the_same_plug_answering_twice_is_listed_once(self):
        """Broadcast repeats, so a device is asked more than once."""
        self.start(('127.0.0.2', 'Tree', True))

        devices, _report = self.kasa_lan.search(timeout=3.0)

        self.assertGreater(self.plugs[0].asked, 1)
        self.assertEqual(len(devices), 1)

    def test_a_search_with_the_sweep_off_stays_on_broadcast(self):
        self.start(('127.0.0.2', 'Tree', True))

        devices, report = self.kasa_lan.search(timeout=2.0, sweep=False)

        self.assertEqual(devices, [])
        self.assertEqual(report['sweep'], 0)

    def test_a_pass_stops_once_everything_has_gone_quiet(self):
        """A search that found everything should not sit out its window."""
        self.start(('127.0.0.2', 'Tree', True))

        started = time.time()
        self.kasa_lan.search(timeout=20.0)
        elapsed = time.time() - started

        self.assertLess(elapsed, 12.0)

    def test_the_driver_says_when_broadcast_was_the_problem(self):
        """Silently working around it would hide a real network fault."""
        from kasa_driver import KasaDriver

        self.start(('127.0.0.2', 'Tree', True))

        devices, warnings = KasaDriver().discover(timeout=3.0)

        self.assertEqual(len(devices), 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn('dropping broadcast', warnings[0])


class _KlapHandler(BaseHTTPRequestHandler):
    """The device half of the KLAP handshake, written from the spec.

    Deliberately not sharing helpers with the client beyond the AES itself:
    if both sides computed their hashes with the same function, the tests
    would prove the two agree rather than that either is right.
    """

    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def _body(self):
        return self.rfile.read(int(self.headers.get('Content-Length') or 0))

    def _send(self, payload, code=200, cookie=None):
        self.send_response(code)
        self.send_header('Content-Length', str(len(payload)))
        if cookie:
            self.send_header('Set-Cookie', '%s=%s;TIMEOUT=1440'
                             % (kasa_klap.SESSION_COOKIE, cookie))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        plug = self.server.plug
        path = self.path.split('?')[0]
        body = self._body()

        if path == '/app/handshake1':
            if plug.refuse_handshake:
                return self._send(b'', code=403)
            plug.local_seed = body[:16]
            digest = plug.digest()
            proof = hashlib.sha256(
                plug.local_seed + plug.remote_seed + digest).digest() \
                if plug.scheme == 'v2' else \
                hashlib.sha256(plug.local_seed + digest).digest()
            return self._send(plug.remote_seed + proof, cookie='fake-session')

        if path == '/app/handshake2':
            digest = plug.digest()
            expected = hashlib.sha256(
                plug.remote_seed + plug.local_seed + digest).digest() \
                if plug.scheme == 'v2' else \
                hashlib.sha256(plug.remote_seed + digest).digest()
            assert body == expected, 'client failed handshake2'
            plug.cookie_seen = self.headers.get('Cookie') or ''
            plug.derive(digest)
            return self._send(b'')

        if path == '/app/request':
            assert plug.key, 'a request arrived before the handshake'
            plug.cookie_seen = self.headers.get('Cookie') or ''
            # The sequence travels in the URL and is part of the IV. A device
            # answers under the same one it was asked with, so this is read
            # rather than counted independently.
            sequence = int(self.path.split('seq=')[1])
            request = json.loads(plug.decrypt(body, sequence).decode('utf-8'))
            plug.requests.append(request)
            reply = json.dumps(plug.answer(request)).encode('utf-8')
            return self._send(plug.encrypt(reply, sequence))

        return self._send(b'', code=404)


class FakeKlapPlug(object):
    """An HS103 hardware v5, answering KLAP over HTTP."""

    def __init__(self, username='me@example.com', password='hunter2',
                 scheme='v1', relay_state=0):
        import kasa_klap as klap_module

        globals()['kasa_klap'] = klap_module
        self.username = username
        self.password = password
        self.scheme = scheme
        self.relay_state = relay_state
        self.remote_seed = bytes(bytearray(range(0x10, 0x20)))
        self.local_seed = b''
        self.key = b''
        self.iv = b''
        self.signature = b''
        self.requests = []
        self.cookie_seen = ''
        self.refuse_handshake = False

        self.server = HTTPServer(('127.0.0.1', 0), _KlapHandler)
        self.server.plug = self
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2.0)

    def digest(self):
        if self.scheme == 'v2':
            return hashlib.sha256(
                hashlib.sha1(self.username.encode()).digest()
                + hashlib.sha1(self.password.encode()).digest()).digest()
        return hashlib.md5(
            hashlib.md5(self.username.encode()).digest()
            + hashlib.md5(self.password.encode()).digest()).digest()

    def derive(self, digest):
        """The session key, worked out here rather than borrowed from the
        client -- otherwise the tests would only prove the two agree."""
        material = self.local_seed + self.remote_seed + digest
        self.key = hashlib.sha256(b'lsk' + material).digest()[:16]
        self.iv = hashlib.sha256(b'iv' + material).digest()[:12]
        self.signature = hashlib.sha256(b'ldk' + material).digest()[:28]

    def _cipher(self, sequence):
        from aes import AES

        return AES(self.key, self.iv + struct.pack('>i', sequence))

    def decrypt(self, body, sequence):
        plain = bytearray(self._cipher(sequence).decrypt(body[32:]))
        return bytes(plain[:len(plain) - plain[-1]])

    def encrypt(self, message, sequence):
        padding = 16 - (len(message) % 16)
        padded = message + bytes(bytearray([padding] * padding))
        ciphertext = self._cipher(sequence).encrypt(padded)
        signed = hashlib.sha256(
            self.signature + struct.pack('>i', sequence) + ciphertext).digest()
        return signed + ciphertext

    def answer(self, request):
        system = request.get('system') or {}
        if 'get_sysinfo' in system:
            return {'system': {'get_sysinfo': {
                'deviceId': '8006KLAP', 'alias': 'Christmas Tree',
                'model': 'HS103(US)', 'sw_ver': '1.1.3', 'hw_ver': '5.0',
                'relay_state': self.relay_state}}}
        relay = system.get('set_relay_state')
        if relay is not None:
            self.relay_state = relay.get('state')
            return {'system': {'set_relay_state': {'err_code': 0}}}
        return {'system': {}}


class TestKasaKlap(unittest.TestCase):
    """Later Kasa hardware: same model number, different protocol."""

    USER = 'me@example.com'
    PASSWORD = 'hunter2'

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'paragon_home', 'kasa_driver', 'kasa_lan',
                     'kasa_klap'):
            if name in sys.modules:
                del sys.modules[name]
        import kasa_klap

        self.klap = kasa_klap
        self.plug = None

    def tearDown(self):
        if self.plug is not None:
            self.plug.close()
        clean_profile()

    def start(self, **kwargs):
        kwargs.setdefault('username', self.USER)
        kwargs.setdefault('password', self.PASSWORD)
        self.plug = FakeKlapPlug(**kwargs)
        return self.plug

    def session(self, username=None, password=None):
        return self.klap.Session(
            '127.0.0.1',
            self.USER if username is None else username,
            self.PASSWORD if password is None else password,
            port=self.plug.port, timeout=5.0)

    # -- handshake ---------------------------------------------------------

    def test_the_handshake_agrees_a_key_and_a_command_goes_through(self):
        plug = self.start(relay_state=0)
        session = self.session()

        session.request({'system': {'set_relay_state': {'state': 1}}})

        self.assertEqual(plug.relay_state, 1)

    def test_the_hash_scheme_is_detected_rather_than_assumed(self):
        """The device never says which it uses; its handshake hash does."""
        self.start(scheme='v2')

        session = self.session()
        session.handshake()

        self.assertEqual(session.scheme, 'v2')

    def test_the_other_scheme_is_detected_too(self):
        self.start(scheme='v1')

        session = self.session()
        session.handshake()

        self.assertEqual(session.scheme, 'v1')

    def test_a_wrong_password_is_named_as_the_cause(self):
        self.start()

        with self.assertRaises(self.klap.KlapAuthError) as caught:
            self.session(password='wrong').handshake()
        message = str(caught.exception)
        self.assertIn('account it is registered to', message)

    def test_a_refused_handshake_is_an_auth_error_not_a_network_one(self):
        """HTTP 403 means the credentials, not the connection."""
        plug = self.start()
        plug.refuse_handshake = True

        with self.assertRaises(self.klap.KlapAuthError):
            self.session().handshake()

    def test_the_session_cookie_is_carried_after_the_handshake(self):
        plug = self.start()

        self.session().request({'system': {'get_sysinfo': {}}})

        self.assertIn(self.klap.SESSION_COOKIE, plug.cookie_seen)

    def test_an_unreachable_device_is_a_plain_reach_error(self):
        self.start()
        session = self.klap.Session('127.0.0.1', self.USER, self.PASSWORD,
                                    port=_free_port(), timeout=2.0)

        with self.assertRaises(self.klap.KlapError) as caught:
            session.handshake()
        self.assertIn('Could not reach', str(caught.exception))

    def test_a_plug_never_bound_to_an_account_is_handled(self):
        """Blank credentials are a real case, and the hash still settles it."""
        self.start(username='', password='')

        session = self.session(username='someone@example.com',
                               password='whatever')
        session.handshake()

        # The distinction that matters when some plugs work and others do
        # not: this one was reached without the account, so the account being
        # wrong would not have shown up here.
        self.assertFalse(session.used_account)

    def test_a_plug_reached_with_the_entered_account_says_so(self):
        """The other half of the same distinction."""
        self.start()

        session = self.session()
        session.handshake()

        self.assertTrue(session.used_account)

    def test_tp_links_own_setup_credentials_are_tried(self):
        """A device in setup state answers to those and nothing else."""
        self.start(username='kasa@tp-link.net', password='kasaSetup')

        session = self.session()
        session.handshake()

        self.assertFalse(session.used_account)

    def test_the_failure_message_has_real_line_breaks(self):
        """A quoted heredoc doubled the escape once; this pins it.

        The dialog is where a user reads this, and a literal backslash-n in
        the middle of a sentence is worse than no formatting at all.
        """
        self.start()

        with self.assertRaises(self.klap.KlapAuthError) as caught:
            self.session(password='wrong').handshake()
        message = str(caught.exception)

        self.assertIn('\n\n', message)
        self.assertNotIn('\\n', message)

    # -- through the driver ------------------------------------------------

    def driver(self, username=None, password=None):
        from kasa_driver import KasaDriver

        return KasaDriver(
            timeout=5.0,
            username=self.USER if username is None else username,
            password=self.PASSWORD if password is None else password)

    def klap_device(self):
        return Device('8006KLAP', name='Christmas Tree', driver='kasa',
                      ip='127.0.0.1', lan=True, native_id='8006KLAP',
                      driver_data={'protocol': 'klap',
                                   'http_port': self.plug.port})

    def test_a_klap_plug_switches_through_the_driver(self):
        plug = self.start(relay_state=0)

        self.driver().turn(self.klap_device(), True)

        self.assertEqual(plug.relay_state, 1)

    def test_a_klap_plug_reports_its_state(self):
        self.start(relay_state=1)

        self.assertEqual(self.driver().get_state(self.klap_device()),
                         {'power': 'on'})

    def test_without_credentials_it_says_what_is_needed_and_where(self):
        """Listed and honest, rather than hidden or looking broken."""
        self.start()

        with self.assertRaises(ControlError) as caught:
            self.driver(username='', password='').turn(self.klap_device(),
                                                       True)
        message = str(caught.exception)
        self.assertIn('TP-Link account', message)
        self.assertIn('Settings', message)
        self.assertIn('nothing is sent to TP-Link', message)

    def test_a_legacy_plug_is_untouched_by_any_of_this(self):
        """Hardware v2 must keep working with no account at all."""
        from kasa_driver import KasaDriver

        legacy = Device('8006OLD', name='Egg Maker', driver='kasa',
                        ip='10.0.0.25', lan=True, native_id='8006OLD',
                        driver_data={'protocol': 'legacy'})
        driver = KasaDriver(username='', password='')

        self.assertFalse(driver.is_klap(legacy))
        self.assertTrue(driver.is_klap(self.klap_device_stub()))

    def klap_device_stub(self):
        return Device('8006KLAP', name='Tree', driver='kasa',
                      driver_data={'protocol': 'klap'})

    def test_a_device_cached_before_klap_existed_is_treated_as_legacy(self):
        """A devices.json written by v2.7 records no protocol at all."""
        from kasa_driver import KasaDriver

        old = Device('8006OLD', name='Egg Maker', driver='kasa',
                     ip='10.0.0.25', lan=True, native_id='8006OLD')

        self.assertFalse(KasaDriver().is_klap(old))

    def test_discovery_warns_once_about_devices_needing_an_account(self):
        from kasa_driver import KasaDriver

        driver = KasaDriver(username='', password='')
        found = driver._devices_for({
            'device_id': '8006KLAP', 'ip': '10.0.0.31', 'model': 'HS103',
            'alias': '', 'children': [], 'protocol': 'klap', 'http_port': 80})

        self.assertEqual(len(found), 1)
        self.assertTrue(driver.is_klap(found[0]))
        # A KLAP announcement carries no alias, so a usable name is invented
        # rather than leaving the row blank.
        self.assertEqual(found[0].name, 'HS103 (KLAP)')

    # -- the cipher --------------------------------------------------------

    def test_each_request_uses_a_new_sequence_number(self):
        """The sequence is part of the IV, so reusing one repeats an IV."""
        session = self.klap.Encryption(b'a' * 16, b'b' * 16, b'c' * 16)

        _first, one = session.encrypt(b'{}')
        _second, two = session.encrypt(b'{}')

        self.assertEqual(two, one + 1)

    def test_the_sequence_stays_inside_a_signed_32_bit_range(self):
        """The device packs it as a signed int; overflowing would break it."""
        session = self.klap.Encryption(b'a' * 16, b'b' * 16, b'c' * 16)
        session.seq = 0x7FFFFFFF

        _body, sequence = session.encrypt(b'{}')

        self.assertEqual(sequence, -0x80000000)

    def test_a_payload_round_trips_through_the_cipher(self):
        session = self.klap.Encryption(b'a' * 16, b'b' * 16, b'c' * 16)
        mirror = self.klap.Encryption(b'a' * 16, b'b' * 16, b'c' * 16)

        body, _sequence = session.encrypt(b'{"system":{}}')
        mirror.seq = session.seq

        self.assertEqual(mirror.decrypt(body), b'{"system":{}}')

    def test_both_ends_derive_the_same_key_from_the_two_seeds(self):
        one = self.klap.Encryption(b'x' * 16, b'y' * 16, b'z' * 16)
        two = self.klap.Encryption(b'x' * 16, b'y' * 16, b'z' * 16)

        self.assertEqual(one.key, two.key)
        self.assertEqual(len(one.key), 16)
        self.assertEqual(len(one.iv), 12)


class TestKasaDiagnostics(unittest.TestCase):
    """A search that finds nothing has to say why, in order of likelihood."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'diagnostics', 'kasa_lan'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def summary(self, report):
        import diagnostics

        return diagnostics.kasa_summary(report)

    def test_devices_found_are_listed_with_what_to_do_next(self):
        text = self.summary({'devices': [
            {'alias': 'Office Lamp', 'ip': '10.0.0.9', 'model': 'HS103'}]})

        self.assertIn('Office Lamp', text)
        self.assertIn('10.0.0.9', text)
        self.assertIn('Refresh devices', text)

    def test_silence_names_the_causes_and_the_one_with_no_workaround(self):
        text = self.summary({'devices': [], 'listened': 6,
                             'addresses': ['10.0.0.5']})

        self.assertIn('different network', text)
        self.assertIn('firewall', text)
        # Closed firmware is the one outcome the add-on cannot fix, so it says
        # so rather than leaving the user retrying a search forever.
        self.assertIn('firmware has closed the local protocol', text)
        self.assertIn('cannot be worked around', text)
        self.assertIn('10.0.0.5', text)

    def test_a_sweep_that_never_ran_is_not_reported_as_one_that_found_nothing(self):
        """The two need opposite responses, so they must not read alike.

        A sweep that ran and found nothing means the plugs are not there. A
        sweep that never ran means the search could not tell which subnet to
        cover -- which is a fault in the search, not evidence about the plugs.
        """
        never = self.summary({'devices': [], 'broadcast': 0, 'subnets': [],
                              'addresses': ['192.0.2.2']})
        ran = self.summary({'devices': [], 'broadcast': 0,
                            'subnets': ['10.0.0'], 'sweep': 0, 'targets': 253,
                            'addresses': ['10.0.0.5']})

        self.assertIn('did not run', never)
        self.assertNotIn('did not run', ran)
        self.assertIn('10.0.0.0/24', ran)
        self.assertIn('253 hosts', ran)

    def test_a_sweep_that_covered_everything_says_what_is_left(self):
        text = self.summary({
            'devices': [{'alias': 'Egg Maker', 'ip': '10.0.0.25',
                         'model': 'HS103'}],
            'broadcast': 1, 'sweep': 0, 'subnets': ['10.0.0'],
            'targets': 253, 'addresses': ['10.0.0.5']})

        self.assertIn('found nothing further', text)
        self.assertIn('closed the local protocol', text)

    def test_a_send_failure_is_reported_rather_than_read_as_silence(self):
        text = self.summary({'devices': [], 'error': 'no interfaces'})

        self.assertIn('could not be sent', text)
        self.assertIn('no interfaces', text)


class TestBroadlinkDiagnostics(unittest.TestCase):
    """Mostly one question: is the blaster still where we wrote it down?

    The other searches ask whether a device is there at all. A blaster reports
    nothing between commands and has no state to read, so an address it has
    left is invisible until a sequence tries to use it at two in the morning
    and leaves an authentication timeout against an address nobody holds.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'diagnostics', 'broadlink_lan'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def compare(self, found, stored):
        import diagnostics

        return diagnostics.compare_blasters(
            found, dict((d.device_id.upper(), d) for d in stored))

    def summary(self, report):
        import diagnostics

        return diagnostics.broadlink_summary(report)

    def answered(self, mac, ip, label='RM4 Pro'):
        return {'mac': mac, 'ip': ip, 'label': label}

    def blaster(self, mac, ip, name='Office Broadlink'):
        return Device(mac, name=name, driver='broadlink', ip=ip, lan=True)

    # -- the comparison ----------------------------------------------------

    def test_a_blaster_at_a_new_address_is_reported_as_moved(self):
        """The finding the whole diagnostic exists for."""
        report = self.compare([self.answered('AA:BB:CC', '10.0.0.51')],
                              [self.blaster('AA:BB:CC', '10.0.0.233')])

        self.assertEqual(report['moved'],
                         [{'name': 'Office Broadlink', 'was': '10.0.0.233',
                           'now': '10.0.0.51'}])
        self.assertEqual(report['missing'], [])
        self.assertEqual(report['unchanged'], [])

    def test_a_blaster_where_it_should_be_is_not_reported_as_moved(self):
        """Or every search would read as a fault."""
        report = self.compare([self.answered('AA:BB:CC', '10.0.0.233')],
                              [self.blaster('AA:BB:CC', '10.0.0.233')])

        self.assertEqual(report['moved'], [])
        self.assertEqual(report['unchanged'],
                         [{'name': 'Office Broadlink', 'ip': '10.0.0.233'}])

    def test_a_blaster_that_did_not_answer_is_not_confused_with_a_moved_one(self):
        """They need opposite responses, so they must not read alike.

        A moved blaster is mended by a refresh. One that did not answer is
        not: a device that misses a search is kept as it was, on purpose, so
        its name and its learned codes survive a sleeping WiFi radio.
        """
        report = self.compare([], [self.blaster('AA:BB:CC', '10.0.0.233')])

        self.assertEqual(report['missing'],
                         [{'name': 'Office Broadlink', 'was': '10.0.0.233'}])
        self.assertEqual(report['moved'], [])

    def test_a_blaster_nobody_has_added_yet_is_its_own_finding(self):
        report = self.compare([self.answered('DD:EE:FF', '10.0.0.77')], [])

        self.assertEqual(len(report['unknown']), 1)
        self.assertEqual(report['unknown'][0]['ip'], '10.0.0.77')
        self.assertEqual(report['missing'], [])

    def test_the_mac_is_matched_whatever_case_it_arrives_in(self):
        """Discovery spells it upper, a file read back need not."""
        report = self.compare([self.answered('aa:bb:cc', '10.0.0.51')],
                              [self.blaster('AA:BB:CC', '10.0.0.233')])

        self.assertEqual(len(report['moved']), 1,
                         'the same blaster was taken for two')
        self.assertEqual(report['unknown'], [])

    def test_two_blasters_are_judged_apart(self):
        """One moving must not implicate the other."""
        report = self.compare(
            [self.answered('AA:BB:CC', '10.0.0.51'),
             self.answered('DD:EE:FF', '10.0.0.90')],
            [self.blaster('AA:BB:CC', '10.0.0.233', 'Office'),
             self.blaster('DD:EE:FF', '10.0.0.90', 'Living Room')])

        self.assertEqual([e['name'] for e in report['moved']], ['Office'])
        self.assertEqual([e['name'] for e in report['unchanged']],
                         ['Living Room'])

    # -- what it says ------------------------------------------------------

    def test_a_move_is_said_first_and_says_what_to_do(self):
        """Buried under a list of what is fine is how a finding gets missed."""
        text = self.summary({
            'moved': [{'name': 'Office Broadlink', 'was': '10.0.0.233',
                       'now': '10.0.0.51'}],
            'unchanged': [{'name': 'Living Room', 'ip': '10.0.0.90'}],
            'devices': [1, 2], 'addresses': ['10.0.0.5'], 'listened': 3})

        self.assertIn('HAS MOVED', text)
        self.assertIn('10.0.0.233', text)
        self.assertIn('10.0.0.51', text)
        self.assertIn('Refresh devices', text)
        self.assertLess(text.index('HAS MOVED'), text.index('Living Room'),
                        'the finding must come before the reassurance')

    def test_silence_from_one_blaster_says_a_refresh_will_not_mend_it(self):
        """Because the next thing anyone does is run one and believe it."""
        text = self.summary({
            'missing': [{'name': 'Office Broadlink', 'was': '10.0.0.233'}],
            'devices': [], 'addresses': ['10.0.0.5'], 'listened': 3})

        self.assertIn('did not answer', text)
        self.assertIn('will not mend', text)

    def test_silence_from_everything_names_the_causes(self):
        text = self.summary({'devices': [], 'addresses': ['10.0.0.5'],
                             'listened': 3, 'port': 80})

        self.assertIn('different network', text)
        self.assertIn('firewall', text)
        self.assertIn('UDP 80', text)
        self.assertIn('10.0.0.5', text)

    def test_a_send_failure_is_reported_rather_than_read_as_silence(self):
        text = self.summary({'devices': [], 'error': 'no interfaces'})

        self.assertIn('could not be sent', text)
        self.assertIn('no interfaces', text)
        self.assertNotIn('different network', text,
                         'a search that never ran is not evidence')

    def test_the_search_writes_nothing_down(self):
        """A diagnostic that repairs what it finds cannot be used to ask
        whether repair is needed."""
        import diagnostics
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [self.blaster('AA:BB:CC', '10.0.0.233')]
        app.save_devices()
        import addon_utils as utils

        before = utils.read_json('devices.json', default=None)
        self.assertTrue(before, 'nothing was written to compare against')

        class Moved(object):
            def __init__(self, *args, **kwargs):
                pass

            def discover(self, timeout=3.0):
                return [{'mac': 'AA:BB:CC', 'ip': '10.0.0.51',
                         'label': 'RM4 Pro'}]

        import broadlink_lan
        original = broadlink_lan.BroadlinkTransport
        broadlink_lan.BroadlinkTransport = Moved
        try:
            text, report = diagnostics.run_broadlink(app)
        finally:
            broadlink_lan.BroadlinkTransport = original

        self.assertIn('HAS MOVED', text)
        self.assertEqual(len(report['moved']), 1)
        self.assertEqual(app.devices[0].ip, '10.0.0.233',
                         'the diagnostic changed what it was reporting on')
        # The list in memory is only half of it: what must not move is the
        # file, because that is what every other process reads.
        self.assertEqual(utils.read_json('devices.json', default=None), before,
                         'the diagnostic wrote to devices.json')


class TestTheMenusNoticeAnotherProcess(unittest.TestCase):
    """The menus are their own interpreter, and were the only one not looking.

    Kodi gives a script its own process, so the service -- which runs the
    schedule and serves the web remote -- and the menus each hold their own
    copy of devices.json. The service re-reads whatever moved on every pass.
    The menus did not, so a device search started from the phone moved a
    blaster's address in the file while an open menu went on dialling the one
    it read at startup.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'gui'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def app_holding(self, ip):
        """An app that has read a blaster at `ip` and stamped the file."""
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('AA:BB:CC', name='Office Broadlink',
                               driver='broadlink', ip=ip, lan=True)]
        app.save_devices()
        app._devices = None
        self.assertEqual(app.devices[0].ip, ip)
        # The first look never counts as a change, which is what the first
        # pass round the menu loop is for. Without it nothing below moves.
        app.reload_changed()
        return app

    def other_process_finds_it_at(self, ip):
        """Another interpreter runs a search and writes down a new address.

        The two addresses are deliberately different lengths: a file is judged
        moved on its modification time and its size, and a test that rewrote
        it within the same clock tick at the same length would be leaning on
        the timestamp alone.
        """
        from paragon_home import ParagonHome

        other = ParagonHome()
        other._devices = [Device('AA:BB:CC', name='Office Broadlink',
                                 driver='broadlink', ip=ip, lan=True)]
        other.save_devices()

    def panel(self, app):
        import gui

        return gui.ControlPanel(app)

    def test_a_device_is_looked_up_again_rather_than_remembered(self):
        app = self.app_holding('10.0.0.233')
        opened_with = app.devices[0]

        self.other_process_finds_it_at('10.0.0.51')

        self.assertEqual(self.panel(app)._current(opened_with).ip,
                         '10.0.0.51')
        self.assertEqual(opened_with.ip, '10.0.0.233',
                         'the object the screen opened with is untouched')

    def test_a_device_that_has_since_been_forgotten_falls_back(self):
        """Rather than raising in a menu that is already open."""
        from paragon_home import ParagonHome

        app = self.app_holding('10.0.0.233')
        opened_with = app.devices[0]

        other = ParagonHome()
        other._devices = []
        other.save_devices()

        self.assertIs(self.panel(app)._current(opened_with), opened_with)

    def test_every_pass_round_the_main_menu_checks_the_files(self):
        """Backing out to the top is where a stale list gets dropped."""
        app = self.app_holding('10.0.0.233')
        panel = self.panel(app)

        looks = []
        real = app.reload_changed
        app.reload_changed = lambda: (looks.append(1), real())[1]
        passes = [0]

        import gui

        def main_menu():
            passes[0] += 1
            return gui.BACK if passes[0] >= 3 else None

        panel.main_menu = main_menu
        panel.run()

        self.assertEqual(len(looks), 3, 'the files were not checked each pass')

    def test_the_device_list_shows_the_address_another_process_found(self):
        app = self.app_holding('10.0.0.233')
        panel = self.panel(app)

        self.other_process_finds_it_at('10.0.0.51')

        xbmcgui.SELECT_QUEUE.append(-1)
        panel.manage_devices()

        self.assertEqual(app.devices[0].ip, '10.0.0.51')

    def test_test_connection_reaches_the_address_the_blaster_is_on_now(self):
        """The whole point of the two above, at the one screen that matters.

        Test connection is the row somebody presses to find out whether a
        blaster answers. Dialling the address it has left and reporting a
        timeout is worse than not offering the row: it is evidence, and it is
        wrong.
        """
        app = self.app_holding('10.0.0.233')
        app.controller = RecordingController()
        app.controller.commands = lambda device: []
        tried = []
        app.test_device = lambda device: (tried.append(device.ip), (True, 'ok'))[1]
        panel = self.panel(app)
        device = app.devices[0]

        self.other_process_finds_it_at('10.0.0.51')

        row, _labels = menu_row(lambda: panel.command_menu(device),
                                'Test connection')
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([row, -1])
        panel.command_menu(device)

        self.assertEqual(tried, ['10.0.0.51'])

    def test_one_device_s_own_menu_is_built_from_the_file_not_the_list(self):
        """It is reached from a list, and the list may be a moment old.

        This is the screen with Test connection on it for everything that is
        not a blaster, and with Switch on and off for a plug -- all of which
        go to an address. Rebuilding it from the file costs four stat calls.
        """
        from paragon_home import ParagonHome

        app = self.app_holding('10.0.0.233')
        app.controller = RecordingController()
        app.controller.capabilities = lambda device: set()
        app.controller.driver_for = lambda device: None
        panel = self.panel(app)
        opened_with = app.devices[0]

        other = ParagonHome()
        other._devices = [Device('AA:BB:CC', name='Hall Blaster',
                                 driver='broadlink', ip='10.0.0.51',
                                 lan=True)]
        other.save_devices()

        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.append(-1)
        panel._edit_device(opened_with)

        self.assertEqual(xbmcgui.SELECT_CALLS[-1][0], 'Hall Blaster',
                         'the screen was built from the list, not the file')

    def test_the_diagnose_menu_offers_the_blasters(self):
        """The one search that could not be looked into from here."""
        app = self.app_holding('10.0.0.233')
        panel = self.panel(app)

        row, labels = menu_row(panel.diagnose_menu, 'Broadlink')

        self.assertIn('Broadlink blasters', labels[row])


class TestKasaDriver(unittest.TestCase):
    """Switching a Kasa plug, against a device speaking the real protocol."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'kasa_driver', 'kasa_lan',
                     'hub'):
            if name in sys.modules:
                del sys.modules[name]
        import kasa_lan

        self.kasa_lan = kasa_lan
        self.real_port = kasa_lan.PORT
        self.plug = None

    def tearDown(self):
        self.kasa_lan.PORT = self.real_port
        if self.plug is not None:
            crashed = self.plug.crashed
            self.plug.close()
            self.assertIsNone(crashed, 'the fake plug crashed: %r' % crashed)
        clean_profile()

    def start(self, **kwargs):
        self.plug = FakeKasaPlug(**kwargs)
        self.kasa_lan.PORT = self.plug.port
        return self.plug

    def driver(self):
        from kasa_driver import KasaDriver

        return KasaDriver(timeout=3.0)

    def device(self, child=None):
        return Device('8006ABCD1234%s' % ('#%s' % child if child else ''),
                      name='Office Lamp', driver='kasa', ip='127.0.0.1',
                      lan=True, native_id='8006ABCD1234',
                      driver_data={'child': child} if child else {})

    # -- switching ---------------------------------------------------------

    def test_a_plug_switches_on_and_off(self):
        plug = self.start(relay_state=0)
        driver = self.driver()

        driver.turn(self.device(), True)
        self.assertEqual(plug.info['relay_state'], 1)

        driver.turn(self.device(), False)
        self.assertEqual(plug.info['relay_state'], 0)

    def test_a_plug_reports_its_state(self):
        self.start(relay_state=1)

        self.assertEqual(self.driver().get_state(self.device()),
                         {'power': 'on'})

    def test_switching_needs_no_key_and_no_setup(self):
        """The whole difference from Tuya: found is the same as usable.

        A Tuya plug is discovered long before it can be switched, and the
        driver has to carry that half-state. A Kasa plug that answers a
        search can be switched with what the search already returned.
        """
        plug = self.start(relay_state=0)
        driver = self.driver()

        found = driver._devices_for({
            'device_id': plug.device_id, 'ip': '127.0.0.1',
            'alias': 'Office Lamp', 'model': 'HS103', 'children': []})

        driver.turn(found[0], True)

        self.assertEqual(plug.info['relay_state'], 1)

    def test_a_device_error_reaches_the_user_as_words(self):
        plug = self.start()
        plug.err_code = -3
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(), True)
        message = str(caught.exception)
        self.assertIn('Office Lamp', message)
        self.assertIn('device busy', message)

    def test_silence_is_explained_as_closed_firmware(self):
        """A device that answers discovery but not a command has moved on."""
        self.kasa_lan.PORT = _free_port()
        driver = self.driver()

        with self.assertRaises(ControlError) as caught:
            driver.turn(self.device(), True)
        self.assertIn('Could not reach', str(caught.exception))

    def test_a_long_sysinfo_split_across_reads_is_reassembled(self):
        """Real sysinfo runs to a couple of kilobytes; one recv may not cover it."""
        self.start(alias='x' * 3000)

        state = self.driver().get_state(self.device())

        self.assertEqual(state, {'power': 'off'})

    # -- naming ------------------------------------------------------------

    def test_a_plug_arrives_with_the_name_it_already_has(self):
        """Kasa devices are named at pairing, so there is nothing to identify."""
        found = self.driver()._devices_for({
            'device_id': '8006ABCD1234', 'ip': '10.0.0.9',
            'alias': 'Christmas Tree', 'model': 'HS103', 'children': []})

        self.assertEqual(found[0].name, 'Christmas Tree')
        self.assertEqual(found[0].model, 'HS103')

    def test_a_single_outlet_plug_stays_one_device(self):
        found = self.driver()._devices_for({
            'device_id': '8006ABCD1234', 'ip': '10.0.0.9',
            'alias': 'Office Lamp', 'model': 'HS103', 'children': []})

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].device_id, '8006ABCD1234')
        self.assertIsNone(self.driver().child_id(found[0]))

    # -- power strips ------------------------------------------------------

    def test_a_strip_is_listed_once_per_outlet_under_its_own_names(self):
        found = self.driver()._devices_for({
            'device_id': '8006AAAA', 'ip': '10.0.0.9', 'model': 'KP303',
            'alias': 'Desk Strip',
            'children': [{'id': '8006AAAA00', 'alias': 'Monitor'},
                         {'id': '8006AAAA01', 'alias': 'Speakers'}],
        })

        self.assertEqual([d.name for d in found], ['Monitor', 'Speakers'])
        self.assertEqual(set(d.native_id for d in found), set(['8006AAAA']))

    def test_each_outlet_of_a_strip_switches_only_itself(self):
        plug = self.start(children=[{'id': '00', 'alias': 'Monitor',
                                     'state': 0},
                                    {'id': '01', 'alias': 'Speakers',
                                     'state': 0}])

        self.driver().turn(self.device(child='8006ABCD123401'), True)

        states = dict((c['id'], c['state']) for c in plug.info['children'])
        self.assertEqual(states, {'00': 0, '01': 1})

    def test_outlets_of_one_strip_share_a_single_round_trip(self):
        plug = self.start(children=[{'id': '00', 'alias': 'Monitor',
                                     'state': 1},
                                    {'id': '01', 'alias': 'Speakers',
                                     'state': 0}])
        outlets = [self.device(child='8006ABCD1234%s' % n)
                   for n in ('00', '01')]

        states = self.driver().get_states(outlets)

        self.assertEqual(plug.connections, 1)
        self.assertEqual(states[outlets[0].device_id], {'power': 'on'})
        self.assertEqual(states[outlets[1].device_id], {'power': 'off'})

    # -- capabilities ------------------------------------------------------

    def test_a_plug_claims_power_and_state_only(self):
        from devices import CAP_COLOR, CAP_COMMANDS, CAP_POWER, CAP_STATE

        caps = self.driver().capabilities(self.device())
        self.assertEqual(caps, set([CAP_POWER, CAP_STATE]))
        self.assertNotIn(CAP_COLOR, caps)
        self.assertNotIn(CAP_COMMANDS, caps)

    def test_test_connection_reports_the_model_and_state(self):
        self.start(relay_state=1)

        ok, message = self.driver().test_connection(self.device())

        self.assertTrue(ok)
        self.assertIn('HS103', message)
        self.assertIn('on', message)


class FakeBlaster(object):
    """A stand-in for a second vendor: emits commands, has no colour.

    Deliberately shaped like an IR blaster rather than a light. If the driver
    seam is real, this needs no changes anywhere else to work -- the registry,
    the Hub and the scene engine should route to it without knowing what it is.
    """

    DRIVER_ID = 'blaster'
    DRIVER_LABEL = 'Test Blaster'

    def __init__(self, devices=None, codes=None):
        self._devices = devices or []
        self._codes = codes or ['AVR Power', 'TV Input']
        self.sent = []

    def discover(self, timeout=3.0):
        return list(self._devices), []

    def capabilities(self, device):
        from devices import CAP_COMMANDS
        return set([CAP_COMMANDS])

    def commands(self, device):
        return list(self._codes)

    def send_command(self, device, name):
        from devices import ControlError
        if name not in self._codes:
            raise ControlError('%s has no code called "%s"'
                               % (device.name, name))
        self.sent.append((device.device_id, name))
        return True

    # State verbs exist but do nothing: this device has no state to set.
    def turn(self, device, on):
        from devices import ControlError
        raise ControlError('%s cannot be switched' % device.name)

    set_brightness = set_color = set_color_temp = turn

    def get_state(self, device):
        return None

    def get_states(self, devices, timeout=3.0):
        return dict((d.device_id, None) for d in devices)


class TestDriverSeam(unittest.TestCase):
    """A second vendor should need no changes outside its own driver."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'hub', 'scenes'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def build(self):
        import hub as hub_mod

        blaster_device = Device('RM:01', name='Lounge Blaster',
                                driver='blaster')
        blaster = FakeBlaster(devices=[blaster_device])
        lights = RecordingController()
        lights.DRIVER_ID = 'govee'
        lights.DRIVER_LABEL = 'Govee'
        lights.discover = lambda timeout=3.0: (
            [Device('AA:BB', name='Lamp', lan=True, ip='10.0.0.1')], [])
        lights.capabilities = lambda device: set(['power', 'brightness',
                                                  'color'])
        lights.commands = lambda device: []
        lights.get_states = lambda devices, timeout=3.0: {}
        return hub_mod.Hub(drivers=[lights, blaster]), lights, blaster

    def test_discovery_merges_both_drivers_and_tags_ownership(self):
        hub, _lights, _blaster = self.build()
        found, warnings = hub.discover()

        self.assertEqual(warnings, [])
        self.assertEqual(sorted(d.driver for d in found),
                         ['blaster', 'govee'])

    def test_one_driver_failing_does_not_hide_the_other(self):
        hub, lights, _blaster = self.build()

        def broken(timeout=3.0):
            raise RuntimeError('port busy')

        lights.discover = broken
        found, warnings = hub.discover()

        self.assertEqual([d.driver for d in found], ['blaster'])
        self.assertTrue(any('port busy' in w for w in warnings))

    def test_commands_route_to_the_owning_driver(self):
        hub, _lights, blaster = self.build()
        device = Device('RM:01', name='Lounge Blaster', driver='blaster')

        hub.send_command(device, 'AVR Power')
        self.assertEqual(blaster.sent, [('RM:01', 'AVR Power')])

    def test_a_light_refuses_commands_it_cannot_emit(self):
        hub, _lights, _blaster = self.build()
        lamp = Device('AA:BB', name='Lamp', lan=True)

        with self.assertRaises(ControlError):
            hub.send_command(lamp, 'AVR Power')

    def test_devices_cached_before_drivers_existed_still_work(self):
        """An old devices.json records no driver; every entry is Govee."""
        restored = Device.from_dict({'device_id': 'AA:BB', 'name': 'Old',
                                     'lan': True})
        self.assertEqual(restored.driver, 'govee')

        hub, lights, _blaster = self.build()
        hub.turn(restored, True)
        self.assertEqual(lights.calls, [('turn', 'AA:BB', True)])

    def test_a_scene_dims_the_lights_and_fires_a_command(self):
        """The whole point: one scene spanning two vendors."""
        import scenes as fresh_scenes

        hub, lights, blaster = self.build()
        lamp = Device('AA:BB', name='Lamp', lan=True, ip='10.0.0.1')
        blaster_device = Device('RM:01', name='Lounge Blaster',
                                driver='blaster')

        scene = fresh_scenes.make_scene(
            'Movie Night', brightness=8, mode=fresh_scenes.MODE_TEMP,
            kelvin=2000, targets=['AA:BB'],
            actions=[{'device': 'RM:01', 'command': 'AVR Power'}])

        applied, errors = fresh_scenes.apply_scene(
            hub, scene, [lamp, blaster_device])

        self.assertEqual(errors, [])
        self.assertEqual(applied, 2)          # one light, one command
        self.assertIn(('brightness', 'AA:BB', 8), lights.calls)
        self.assertEqual(blaster.sent, [('RM:01', 'AVR Power')])

    def test_a_scene_can_be_commands_only(self):
        """Switch the amp on; no lights involved."""
        import scenes as fresh_scenes

        hub, lights, blaster = self.build()
        blaster_device = Device('RM:01', name='Lounge Blaster',
                                driver='blaster')

        scene = fresh_scenes.make_scene(
            'Amp On', targets=['RM:01'],
            actions=[{'device': 'RM:01', 'command': 'AVR Power'}])
        applied, errors = fresh_scenes.apply_scene(hub, scene,
                                                   [blaster_device])

        # The blaster has no state, so the state pass reports it and the
        # command still goes out.
        self.assertEqual(blaster.sent, [('RM:01', 'AVR Power')])
        self.assertEqual(lights.calls, [])

    def test_a_missing_command_is_reported_not_silent(self):
        import scenes as fresh_scenes

        hub, _lights, blaster = self.build()
        blaster_device = Device('RM:01', name='Lounge Blaster',
                                driver='blaster')

        scene = fresh_scenes.make_scene(
            'Bad', targets=['NOBODY'],
            actions=[{'device': 'RM:01', 'command': 'Nonexistent'}])
        _applied, errors = fresh_scenes.apply_scene(hub, scene,
                                                    [blaster_device])

        self.assertEqual(blaster.sent, [])
        self.assertTrue(any('Nonexistent' in e for e in errors))

    def test_an_action_for_an_unknown_device_is_reported(self):
        import scenes as fresh_scenes

        hub, _lights, _blaster = self.build()
        scene = fresh_scenes.make_scene(
            'Bad', actions=[{'device': 'GONE', 'command': 'AVR Power'}])
        _applied, errors = fresh_scenes.apply_scene(hub, scene, [])
        self.assertTrue(any('AVR Power' in e for e in errors))

    def test_actions_survive_a_json_round_trip(self):
        import scenes as fresh_scenes

        scene = fresh_scenes.make_scene(
            'Movie Night',
            actions=[{'device': 'rm:01', 'command': ' AVR Power '}])
        restored = fresh_scenes.normalise(json.loads(json.dumps(scene)))
        self.assertEqual(restored['actions'],
                         [{'device': 'RM:01', 'command': 'AVR Power'}])

    def test_malformed_actions_are_dropped(self):
        import scenes as fresh_scenes

        scene = fresh_scenes.normalise({
            'name': 'Hand edited',
            'actions': ['junk', {'device': 'X'}, {'command': 'Y'},
                        {'device': 'Z', 'command': '   '},
                        {'device': 'OK', 'command': 'Fine'}]})
        self.assertEqual(scene['actions'],
                         [{'device': 'OK', 'command': 'Fine'}])

    def test_state_reads_are_grouped_per_driver(self):
        """Each driver keeps its own batching -- Govee's one-socket sweep."""
        hub, lights, _blaster = self.build()
        seen = []
        lights.get_states = lambda devices, timeout=3.0: (
            seen.append(len(devices)) or
            dict((d.device_id, {'power': 'on'}) for d in devices))

        states = hub.get_states([
            Device('AA:BB', name='One', lan=True),
            Device('CC:DD', name='Two', lan=True),
            Device('RM:01', name='Blaster', driver='blaster'),
        ])

        self.assertEqual(seen, [2])          # one call for both lights
        self.assertEqual(states['AA:BB']['power'], 'on')
        self.assertIsNone(states['RM:01'])

    def test_describe_mentions_commands(self):
        import scenes as fresh_scenes

        scene = fresh_scenes.make_scene(
            'Movie Night', brightness=8,
            actions=[{'device': 'RM:01', 'command': 'AVR Power'}])
        self.assertIn('1 command(s)', fresh_scenes.describe(scene))


# ---------------------------------------------------------------------------
# Device model and transport selection
# ---------------------------------------------------------------------------

def touch_later(app, filename):
    """Make sure the stamp really differs, whatever the clock did.

    Writing a file twice inside one filesystem tick can leave mtime
    identical, which would make a passing test prove nothing.
    """
    import addon_utils

    path = addon_utils.profile_file(filename)
    stamp = os.stat(path)
    os.utime(path, (stamp.st_mtime + 5, stamp.st_mtime + 5))


class WanderingDriver(object):
    """A driver whose devices can be somewhere other than where they were.

    `at` is where each device really is. A status request reaches a device
    only at its real address; a search says where every device is.
    """

    DRIVER_ID = 'wander'
    DRIVER_LABEL = 'Wander'

    def __init__(self, at=None, caps=(CAP_POWER, CAP_STATE)):
        self.at = dict(at or {})
        self.caps = set(caps)
        self.searches = []
        self.reads = []
        self.search_fails = False

    def capabilities(self, device):
        return set(self.caps)

    @staticmethod
    def commands(device):
        return []

    def turn(self, device, on):
        pass

    def get_state(self, device):
        return self.get_states([device]).get(device.device_id)

    def get_states(self, devices, timeout=3.0):
        states = {}
        for device in devices:
            self.reads.append((device.device_id, device.ip))
            if self.at.get(device.device_id) == device.ip:
                states[device.device_id] = {'power': 'on',
                                            'read_at': device.ip}
            else:
                states[device.device_id] = None
        return states

    def locate(self, devices, timeout=3.0):
        self.searches.append([d.device_id for d in devices])
        if self.search_fails:
            raise RuntimeError('port busy')
        return dict((d.device_id, self.at[d.device_id]) for d in devices
                    if d.device_id in self.at)


class TestLightsThatMoved(unittest.TestCase):
    """A light that came back from a router reboot on a new address.

    A Govee command is a datagram with no reply, so the send is reported as
    done and nothing happens. Ten lights did exactly that one morning. The
    status sweep is the one place the silence can be heard, so a device that
    gave no reading is looked for, and if it turns up somewhere else its
    address is mended and written down.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'hub', 'service'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def build(self, at, **kwargs):
        import hub as hub_mod

        driver = WanderingDriver(at=at, **kwargs)
        self.moved = []
        hub = hub_mod.Hub(drivers=[driver],
                          on_moved=lambda devices: self.moved.append(
                              [d.device_id for d in devices]))
        return hub, driver

    @staticmethod
    def lamp(ip='10.0.0.5'):
        return Device('L1', name='Lamp', driver='wander', lan=True, ip=ip)

    # -- the hub -----------------------------------------------------------

    def test_a_light_that_moved_is_found_and_read_from_there(self):
        hub, driver = self.build({'L1': '10.0.0.9'})
        lamp = self.lamp('10.0.0.5')

        states = hub.get_states([lamp])

        self.assertEqual(lamp.ip, '10.0.0.9', 'the address was not mended')
        self.assertEqual(states['L1'], {'power': 'on', 'read_at': '10.0.0.9'},
                         'not read again from where it was found')
        self.assertEqual(driver.searches, [['L1']])
        self.assertEqual(self.moved, [['L1']],
                         'nobody was told to write it down')

    def test_a_light_that_answered_is_not_looked_for(self):
        hub, driver = self.build({'L1': '10.0.0.5'})
        lamp = self.lamp('10.0.0.5')

        states = hub.get_states([lamp])

        self.assertEqual(states['L1']['read_at'], '10.0.0.5')
        self.assertEqual(driver.searches, [])
        self.assertEqual(self.moved, [])

    def test_only_the_silent_ones_are_looked_for(self):
        hub, driver = self.build({'L1': '10.0.0.5', 'L2': '10.0.0.9'})
        lamp = self.lamp('10.0.0.5')
        other = Device('L2', name='Other', driver='wander', lan=True,
                       ip='10.0.0.6')

        hub.get_states([lamp, other])

        self.assertEqual(driver.searches, [['L2']])
        self.assertEqual(self.moved, [['L2']])
        self.assertEqual((lamp.ip, other.ip), ('10.0.0.5', '10.0.0.9'))

    def test_a_light_found_where_it_was_is_left_alone(self):
        """It heard the search and not the status request: a WiFi bulb being
        a WiFi bulb. Not a move, and nothing to write down."""
        hub, driver = self.build({'L1': '10.0.0.5'})
        lamp = self.lamp('10.0.0.5')
        # Silent on the status read, present in the search.
        driver.get_states = lambda devices, timeout=3.0: dict(
            (d.device_id, None) for d in devices)

        states = hub.get_states([lamp])

        self.assertEqual(driver.searches, [['L1']])
        self.assertEqual(lamp.ip, '10.0.0.5')
        self.assertIsNone(states['L1'])
        self.assertEqual(self.moved, [], 'told about a device that stayed put')

    def test_a_light_that_is_not_found_keeps_its_address(self):
        """Switched off at the wall, or gone. A refresh will say which."""
        hub, driver = self.build({})
        lamp = self.lamp('10.0.0.5')

        states = hub.get_states([lamp])

        self.assertEqual(driver.searches, [['L1']])
        self.assertEqual(lamp.ip, '10.0.0.5')
        self.assertIsNone(states['L1'])
        self.assertEqual(self.moved, [])

    def test_silence_from_something_that_never_answers_is_not_a_symptom(self):
        """A blaster reports no state. Looking for one on every sweep would
        be a broadcast every ten minutes for nothing."""
        hub, driver = self.build({'L1': '10.0.0.9'}, caps=(CAP_COMMANDS,))
        lamp = self.lamp('10.0.0.5')

        hub.get_states([lamp])

        self.assertEqual(driver.searches, [])
        self.assertEqual(lamp.ip, '10.0.0.5')
        self.assertFalse(hub.can_locate(lamp))

    def test_a_device_with_no_address_has_nothing_to_be_wrong_about(self):
        hub, driver = self.build({'L1': '10.0.0.9'})
        lamp = self.lamp(ip='')

        hub.get_states([lamp])

        self.assertEqual(driver.searches, [])
        self.assertFalse(hub.can_locate(lamp))

    def test_a_driver_that_cannot_look_is_not_asked(self):
        import hub as hub_mod

        driver = RecordingDriver()
        hub = hub_mod.Hub(drivers=[driver])
        device = Device('B1', name='Blind', driver='recorder', ip='10.0.0.5')

        states = hub.get_states([device])

        self.assertIsNone(states['B1'])
        self.assertFalse(hub.can_locate(device))

    def test_a_silent_light_is_looked_for_once_in_a_while(self):
        """A light off at the wall is silent on every sweep. Each look is a
        discovery -- seconds -- so one every five minutes, not every pull."""
        import hub as hub_mod

        hub, driver = self.build({})
        lamp = self.lamp('10.0.0.5')

        hub.get_states([lamp], now=1000.0)
        hub.get_states([lamp], now=1100.0)
        self.assertEqual(driver.searches, [['L1']],
                         'looked for again inside the hold-off')

        hub.get_states([lamp], now=1000.0 + hub_mod.LOCATE_HOLDOFF)
        self.assertEqual(driver.searches, [['L1'], ['L1']])

    def test_the_hold_off_does_not_hide_a_light_that_since_moved(self):
        """Looked for and not found at 1000; moved at 1200; at 1300 it is
        still inside the hold-off. At 1300 + hold-off it is found."""
        import hub as hub_mod

        hub, driver = self.build({})
        lamp = self.lamp('10.0.0.5')

        hub.get_states([lamp], now=1000.0)
        driver.at['L1'] = '10.0.0.9'
        hub.get_states([lamp], now=1000.0 + hub_mod.LOCATE_HOLDOFF)

        self.assertEqual(lamp.ip, '10.0.0.9')
        self.assertEqual(self.moved, [['L1']])

    def test_a_search_that_fails_leaves_the_reading_empty(self):
        hub, driver = self.build({'L1': '10.0.0.9'})
        driver.search_fails = True
        lamp = self.lamp('10.0.0.5')

        states = hub.get_states([lamp])

        self.assertIsNone(states['L1'])
        self.assertEqual(lamp.ip, '10.0.0.5')
        self.assertEqual(self.moved, [])

    # -- the drivers -------------------------------------------------------

    def test_govee_looks_on_the_lan_and_never_asks_the_cloud(self):
        """A light off at the wall would be a cloud request every sweep."""
        from devices import GoveeController, TRANSPORT_CLOUD

        class Lan(object):
            def __init__(self):
                self.scans = 0

            def discover(self, timeout=3.0):
                self.scans += 1
                return [{'device': 'aa:bb', 'ip': '10.0.0.9', 'sku': 'H6159'},
                        {'device': 'cc:dd', 'ip': '10.0.0.3', 'sku': 'H6159'}]

        class Cloud(object):
            configured = True

            def list_devices(self):
                raise AssertionError('the cloud was asked')

        lan = Lan()
        driver = GoveeController(lan=lan, cloud=Cloud())
        lamp = Device('AA:BB', name='Lamp', model='H6159', lan=True,
                      ip='10.0.0.5')

        where = driver.locate([lamp])

        self.assertEqual(where, {'AA:BB': '10.0.0.9'},
                         'not matched by id, or the unasked-for kept')
        self.assertEqual(lan.scans, 1)

        driver = GoveeController(lan=lan, cloud=Cloud(), mode=TRANSPORT_CLOUD)
        self.assertEqual(driver.locate([lamp]), {})
        self.assertEqual(lan.scans, 1, 'cloud mode searched the LAN')

    def test_govee_end_to_end_a_real_light_that_moved(self):
        """The real transport, a fake light on loopback that is now at
        127.0.0.2 while the list says 127.0.0.1."""
        import hub as hub_mod
        from devices import GoveeController

        saved = (govee_lan.MULTICAST_GROUP, govee_lan.SCAN_PORT,
                 govee_lan.LISTEN_PORT, govee_lan.COMMAND_PORT)
        govee_lan.MULTICAST_GROUP = '127.0.0.2'
        govee_lan.SCAN_PORT = TEST_SCAN_PORT
        govee_lan.LISTEN_PORT = TEST_LISTEN_PORT
        govee_lan.COMMAND_PORT = TEST_COMMAND_PORT
        scan = FakeGoveeDevice('AA:BB:CC:DD', 'H6159', TEST_SCAN_PORT,
                               host='127.0.0.2')
        status = FakeGoveeDevice('AA:BB:CC:DD', 'H6159', TEST_COMMAND_PORT,
                                 host='127.0.0.2')
        try:
            transport = govee_lan.LANTransport(bind_address='127.0.0.2',
                                               retries=1)
            driver = GoveeController(lan=transport)
            hub = hub_mod.Hub(drivers=[driver],
                              on_moved=lambda ds: self.moved.append(
                                  [d.ip for d in ds]))
            self.moved = []
            lamp = Device('AA:BB:CC:DD', name='Lamp', model='H6159',
                          driver='govee', lan=True, ip='127.0.0.1')

            states = hub.get_states([lamp], timeout=1.0)

            self.assertEqual(lamp.ip, '127.0.0.2')
            self.assertEqual(self.moved, [['127.0.0.2']])
            self.assertIsNotNone(states['AA:BB:CC:DD'], 'not read from there')
            self.assertEqual(states['AA:BB:CC:DD']['brightness'], 42)
        finally:
            scan.close()
            status.close()
            (govee_lan.MULTICAST_GROUP, govee_lan.SCAN_PORT,
             govee_lan.LISTEN_PORT, govee_lan.COMMAND_PORT) = saved

    def test_kasa_and_tuya_answer_from_their_own_search(self):
        from kasa_driver import KasaDriver
        from tuya_driver import TuyaDriver

        for driver in (KasaDriver(), TuyaDriver(keys={})):
            driver.discover = lambda timeout=3.0: (
                [Device('P1', name='Amp', ip='10.0.0.9'),
                 Device('P2', name='Fan', ip=''),
                 Device('P3', name='Lamp', ip='10.0.0.4')], [])
            wanted = [Device('P1', name='Amp', ip='10.0.0.5'),
                      Device('P2', name='Fan', ip='10.0.0.6')]

            self.assertEqual(driver.locate(wanted), {'P1': '10.0.0.9'},
                             driver.DRIVER_ID)

    # -- the app and the service -------------------------------------------

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.driver = WanderingDriver(at={'L1': '10.0.0.9'})
        # Into the hub the app built, so the wiring from the hub back to the
        # app -- the save -- is the real one.
        app.controller.drivers['wander'] = self.driver
        blind = Device('B1', name='Blind', driver='switchbot', ip='')
        app._devices = [self.lamp('10.0.0.5'), blind]
        app.save_devices()
        return app

    def test_the_new_address_is_written_down(self):
        app = self.app()

        moved = app.check_addresses()

        self.assertEqual([d.device_id for d in moved], ['L1'])
        on_disk = dict((d['device_id'], d['ip'])
                       for d in utils_read_json(app))
        self.assertEqual(on_disk['L1'], '10.0.0.9',
                         'mended in memory and not on disk')

    def test_what_the_sweep_heard_is_handed_on(self):
        """The sweep is a real reading, so it is given to whoever wants it
        -- the web remote -- rather than thrown away. The moved lamp's is
        the reading from where it was found, not the silence from where it
        was."""
        app = self.app()
        heard = []

        app.check_addresses(heard=heard.append)

        self.assertEqual(len(heard), 1, 'the sweep was not handed on')
        self.assertEqual(heard[0]['L1'],
                         {'power': 'on', 'read_at': '10.0.0.9'})
        self.assertNotIn('B1', heard[0], 'the blind was swept')

    def test_the_sweep_asks_only_what_could_be_looked_for(self):
        """A blind is a cloud request each; there is no address to check."""
        app = self.app()
        self.driver.at['L1'] = '10.0.0.5'
        asked = []
        recorder = app.controller.drivers['switchbot'] = RecordingDriver()
        recorder.get_states = lambda devices, timeout=3.0: (
            asked.extend(d.device_id for d in devices) or {})

        moved = app.check_addresses()

        self.assertEqual(moved, [])
        self.assertEqual(asked, [], 'the blind was swept')
        self.assertEqual(self.driver.reads, [('L1', '10.0.0.5')])

    def test_the_service_checks_on_startup_and_then_every_ten_minutes(self):
        import service

        svc = service.GoveeService()
        calls = []

        class StubApp(object):
            @staticmethod
            def check_addresses(timeout=3.0, heard=None):
                calls.append(heard)
                return []

        svc._app = StubApp()
        svc._check_addresses(now=1000.0)
        svc._check_addresses(now=1000.0 + service.ADDRESS_CHECK_SECONDS - 1)
        self.assertEqual(len(calls), 1, 'checked again before it was due')
        svc._check_addresses(now=1000.0 + service.ADDRESS_CHECK_SECONDS)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[-1], 'no remote, and something was handed')

    def test_the_service_hands_the_sweep_to_the_web_remote(self):
        """The phone shows what the sweep heard: a lamp switched at the wall
        is off on the remote within ten minutes."""
        import service

        svc = service.GoveeService()
        handed = []

        class StubApp(object):
            @staticmethod
            def check_addresses(timeout=3.0, heard=None):
                heard({'L1': {'power': 'off'}})
                return []

        class StubRemote(object):
            @staticmethod
            def take_reading(states):
                handed.append(states)

        svc._app = StubApp()
        svc._remote = StubRemote()
        svc._check_addresses(now=1000.0)
        self.assertEqual(handed, [{'L1': {'power': 'off'}}])


def utils_read_json(app):
    """The device cache as this app's session would write it, read back."""
    import addon_utils
    from devices import DEVICE_CACHE
    return addon_utils.read_json(DEVICE_CACHE, default=[])


class TestTheTelevisionHalf(unittest.TestCase):
    """Paragon TV, driven from the remote that lives here.

    The whole of it used to live inside Paragon TV. It reads that add-on from
    the outside now -- its properties on Kodi's home window, its settings2.xml
    and the file its Overlay writes -- so the two can be worked on apart.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        xbmc.reset_rpc()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui',
                     'tv', 'remote'):
            if name in sys.modules:
                del sys.modules[name]
        self.tvprofile = os.path.join(tempfile.gettempdir(), 'ptv-under-test')
        if os.path.isdir(self.tvprofile):
            shutil.rmtree(self.tvprofile)

    def tearDown(self):
        clean_profile()
        if os.path.isdir(self.tvprofile):
            shutil.rmtree(self.tvprofile)

    def install_tv(self, channels=((1, 3, 'Action'),)):
        os.makedirs(self.tvprofile)
        lines = ['<settings>']
        for number, kind, name in channels:
            lines.append('<setting id="Channel_%d_type" value="%d" />'
                         % (number, kind))
            lines.append('<setting id="Channel_%d_1" value="%s" />'
                         % (number, name))
        lines.append('</settings>')
        handle = open(os.path.join(self.tvprofile, 'settings2.xml'), 'w')
        try:
            handle.write('\n'.join(lines))
        finally:
            handle.close()
        xbmcaddon.install('script.paragontv', {},
                          profile=self.tvprofile,
                          path='/home/user/script.paragontv')
        import tv

        return tv

    # -- a box with no television ------------------------------------------

    def test_a_box_without_paragon_tv_simply_has_no_television_half(self):
        """A house with lights and no television is a perfectly good house.

        Kodi raises for an add-on that is not installed, and that is the
        answer rather than an error.
        """
        import tv

        self.assertFalse(tv.installed())
        self.assertEqual(tv.snapshot(), {'ready': False, 'installed': False})
        self.assertEqual(tv.profile_dir(), '')
        self.assertEqual(tv.channels(), [])

    def test_a_television_action_on_a_box_without_one_says_so(self):
        import remote as remote_lib

        answer = remote_lib._perform_tv('press', {'button': 'up'})

        self.assertFalse(answer['ok'])
        self.assertIn('not installed', answer['message'])
        self.assertEqual(xbmc.rpc_calls, [])

    # -- a box with one ----------------------------------------------------

    def test_it_reads_the_channels_out_of_paragon_tvs_own_settings(self):
        """Read exactly as Paragon TV reads them, and never written."""
        tv = self.install_tv(((1, 3, 'Action'), (2, 4, 'Horror')))

        self.assertEqual([c['name'] for c in tv.channels()],
                         ['Action TV', 'Horror Movies'])

    def test_it_reads_the_channel_from_the_window_property(self):
        """Which is the one thing Paragon TV publishes for this."""
        tv = self.install_tv()
        xbmcgui.Window(tv.HOME_WINDOW).setProperty(tv.PROP_CHANNEL, '4')

        self.assertEqual(tv.current_channel(), 4)

    def test_a_key_press_reaches_kodi(self):
        tv = self.install_tv()

        ok, _message = tv.press('up')

        self.assertTrue(ok)
        self.assertEqual([c['method'] for c in xbmc.rpc_calls], ['Input.Up'])

    def test_the_logos_come_from_paragon_tvs_folder_not_ours(self):
        """This used to walk up from __file__, which found the logos because
        the code was inside that add-on. From here that would find Paragon
        Home's resources folder, which has no channel logos in it.
        """
        tv = self.install_tv()

        folder = tv.logo_dir().replace(os.sep, '/')

        self.assertIn('script.paragontv', folder)
        self.assertNotIn('script.paragon.home', folder)

    def test_with_the_tv_on_only_skin_and_reboot_may_run(self):
        """Aryez: Maintenance vanished whenever the television was on. The
        file and library jobs still wait for it to be off -- refused here as
        well as dimmed on the page -- but a skin reload and a reboot touch
        neither, and run."""
        tv = self.install_tv()
        xbmcgui.Window(tv.HOME_WINDOW).setProperty(tv.PROP_CHANNEL, '4')

        for name, _label, _kind, _what, _origin in tv.TASKS:
            if name in ('skin', 'reboot'):
                continue
            ok, message = tv.run_task(name)
            self.assertFalse(ok, name)
            self.assertEqual(message, 'Stop Paragon TV first', name)
        self.assertEqual(xbmc.BUILTINS, [], 'a file job ran under the TV')

        self.assertEqual(tv.run_task('skin'), (True, 'Reloading the skin'))
        self.assertEqual(tv.run_task('reboot'), (True, 'Rebooting'))
        self.assertEqual(xbmc.BUILTINS, ['ReloadSkin()', 'Reboot'])

    def test_the_page_is_told_which_jobs_may_run_any_time(self):
        tv = self.install_tv()

        self.assertEqual([t['name'] for t in tv.task_list() if t['any_time']],
                         ['skin', 'reboot'])

    def test_the_utility_scripts_come_from_paragon_tvs_folder_too(self):
        tv = self.install_tv()
        xbmcgui.Window(tv.HOME_WINDOW).setProperty(tv.PROP_CHANNEL, '')

        ok, _message = tv.run_task('bumpers')

        self.assertTrue(ok)
        self.assertEqual(len(xbmc.BUILTINS), 1)
        self.assertIn('script.paragontv', xbmc.BUILTINS[0])
        self.assertIn('nfo_renamer_bumpers.py', xbmc.BUILTINS[0])

    def test_what_is_on_every_channel_comes_from_the_file_the_overlay_writes(self):
        """The one piece that cannot move.

        Only Paragon TV's Overlay can work out what is playing on a channel
        nobody is watching -- it holds the playlists and the reference points.
        So it writes that down and this reads it.
        """
        tv = self.install_tv()
        handle = open(os.path.join(self.tvprofile, tv.SNAPSHOT_FILE), 'w')
        try:
            handle.write(json.dumps({
                'at': int(time.time()),
                'channels': [{'number': 1, 'title': 'Mad Max',
                              'episode': '', 'elapsed': 60,
                              'duration': 1800, 'paused': False}]}))
        finally:
            handle.close()

        on_now = tv.read_now_on()

        self.assertEqual(on_now[1]['title'], 'Mad Max')

    def test_the_snapshot_carries_the_television_under_its_own_key(self):
        """Its own key, because it is its own add-on and a box may not have
        it."""
        import remote as remote_lib
        from paragon_home import ParagonHome

        self.install_tv()
        app = ParagonHome()
        app.controller = RecordingController()

        state = remote_lib.snapshot(app)

        self.assertIn('tv', state)
        self.assertTrue(state['tv']['installed'])
        # And the lights are still where they were.
        self.assertIn('scenes', state)
        self.assertIn('devices', state)

    def test_the_tab_panels_carry_the_height_down_to_the_panes(self):
        """The bug the tabs introduced, and the reason it is not obvious.

        On a wall panel the page itself does not scroll -- body is
        `overflow: hidden` and each pane scrolls inside its own box. That only
        works while every element between .wrap and .pane passes the height
        down: .wrap is a flex column, .deck takes the rest of it, and the pane
        gets a box smaller than its contents to scroll inside.

        Putting a tab panel between .wrap and .deck broke that chain. `flex:
        1` on the deck means nothing when its parent is a plain block, so the
        deck grew to the height of its contents, the pane never had a smaller
        box, and body's overflow: hidden simply cut the rest off. Eighty-five
        channels with ten of them reachable and no way to scroll.

        There is no unit test for a browser's layout, so this checks the rule
        is there and says what it is for.
        """
        page = WebRemote_PAGE = self.page()

        panel = page.index('#homePanel, #tvPanel, #dialPanel, #beaconsPanel {')
        rule = page[panel:page.index('}', panel)]

        self.assertIn('flex: 1', rule)
        self.assertIn('min-height: 0', rule)
        self.assertIn('display: flex', rule)
        self.assertIn('flex-direction: column', rule)

    def test_the_dial_panel_has_something_that_scrolls_inside_it(self):
        """The same chain, and the dial is the one panel that nearly missed it.

        Home and TV each hold a .deck, and the deck is what takes the rest of
        the height. The dial holds one column of full-width keys and no deck --
        a two-column deck would make each key a quarter of a wall panel wide --
        so nothing between .wrap and the keys was bounded, and on a short
        window body's `overflow: hidden` cut off whatever was past the fold
        with no way to scroll to it. Eight rows made that rare; ten does not.
        """
        page = self.page()

        self.assertIn('<div id="dialPanel" hidden>\n    <div class="pane">',
                      page,
                      'the keys need a pane to scroll inside')
        self.assertIn('#dialPanel > .pane, #beaconsPanel > .pane '
                      '{ flex: 1; min-height: 0; }', page,
                      'a pane that is not bounded never scrolls')

    def test_hiding_a_panel_still_beats_showing_it(self):
        """The panels are display: flex, and hidden ones must stay hidden.

        That works only because the [hidden] rule is !important. It was made
        !important for the badge, long before there were panels; this is the
        second thing depending on it, so it is worth a test of its own.
        """
        page = self.page()

        self.assertIn('[hidden] { display: none !important; }', page)

    def page(self):
        import remote as remote_lib

        return remote_lib.PAGE

    def test_the_television_actions_are_named_apart_from_the_lights(self):
        """So neither half can be reached by the other's name, and the server
        can tell at a glance which thread an action belongs on."""
        import remote as remote_lib

        for action in remote_lib.TV_ACTIONS:
            self.assertTrue(action.startswith('tv.'), action)
        for action in remote_lib.IMMEDIATE + remote_lib.BACKGROUND:
            self.assertFalse(action.startswith('tv.'), action)

    def test_the_keys_that_are_pressed_in_runs_skip_the_queue(self):
        """Measured at 950ms on the loop's queue against 2ms straight
        through. A direction key that answers a second later is a key that
        gets pressed twice."""
        import remote as remote_lib

        for action in ('tv.press', 'tv.seek', 'tv.text', 'tv.channelup'):
            self.assertIn(action, remote_lib.TV_DIRECT)
        # Building a window is the loop's job.
        self.assertIn('tv.launch', remote_lib.TV_QUEUED)


class TestNoticingOutsideChanges(unittest.TestCase):
    """Kodi gives a script its own interpreter.

    The service that runs the schedule and serves the web remote is one
    process; the menus opened from the add-on are another. Both hold a
    session, and a list read at startup stays read until something says
    otherwise -- so a sequence edited in the menus left the web remote
    showing the old one until Kodi was restarted.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app.controller = RecordingController()
        return app

    def write_sequences(self, steps):
        import addon_utils
        import sequences as sequence_lib

        addon_utils.write_json(sequence_lib.SEQUENCE_FILE, [{
            'name': 'Evening',
            # A scene step needs a target to count as filled -- a half-filled
            # slot is normalised back to an empty one.
            'steps': [{'kind': sequence_lib.KIND_SCENE,
                       'target': 'Scene %d' % n}
                      for n in range(steps)],
        }])

    def filled(self, app):
        """How many steps a sequence actually has something in.

        Every sequence is padded to fifteen slots when it is read, so the raw
        length says nothing -- and it is the filled count the web remote puts
        on the card.
        """
        import sequences as sequence_lib

        return len(sequence_lib.filled_steps(app.sequences[0]))

    def test_a_sequence_edited_elsewhere_is_picked_up(self):
        """The reported bug, in one test: seven steps become eight."""
        self.write_sequences(7)
        app = self.app()
        # The service's first pump, which takes the baseline. A first look
        # never reloads anything -- a session that has only just started has
        # not gone stale.
        app.reload_changed()
        self.assertEqual(self.filled(app), 7)

        # Something else -- the menus, in another interpreter -- rewrites it.
        self.write_sequences(8)
        touch_later(app, 'sequences.json')
        app.reload_changed()

        self.assertEqual(self.filled(app), 8)

    def test_an_untouched_file_is_not_re_read(self):
        """Four stat calls a pass is fine; rebuilding every list is not."""
        self.write_sequences(7)
        app = self.app()
        first = app.sequences

        app.reload_changed()

        self.assertIs(app.sequences, first, 're-read a file nothing changed')

    def test_the_first_look_changes_nothing(self):
        """A session that has only just started has not gone stale."""
        self.write_sequences(7)
        app = self.app()

        self.assertEqual(app.reload_changed(), [])

    def test_it_notices_scenes_too(self):
        """The menus can change any of them, not only sequences."""
        import addon_utils
        import scenes as scene_lib

        app = self.app()
        app.reload_changed()

        addon_utils.write_json(scene_lib.SCENE_FILE,
                               [{'name': 'Made elsewhere'}])
        touch_later(app, 'scenes.json')

        self.assertIn('scenes.json', app.reload_changed())
        self.assertIn('Made elsewhere', [s['name'] for s in app.scenes])

    def test_a_rewrite_in_the_same_second_is_still_noticed(self):
        """Which is what happens when two sequences are edited in a row.

        The size is stamped as well as the time for exactly this reason.
        """
        self.write_sequences(7)
        app = self.app()
        app.reload_changed()

        self.write_sequences(9)
        import addon_utils
        import sequences as sequence_lib
        path = addon_utils.profile_file(sequence_lib.SEQUENCE_FILE)
        os.utime(path, (1600000000, 1600000000))
        app._stamps['sequences.json'] = (1600000000, -1)

        self.assertIn('sequences.json', app.reload_changed())

    def test_a_missing_file_is_not_a_crash(self):
        app = self.app()

        self.assertEqual(app.reload_changed(), [])
        self.assertEqual(app.sequences, [])


class TestPowerOnlyDevices(unittest.TestCase):
    """A light this add-on switches but never styles.

    The case: a strip whose colour is set by something else, or set once by
    hand and meant to stay. It should answer to every on and off the house
    does, and no scene should ever repaint it.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def hub(self):
        import hub as hub_mod

        return hub_mod.Hub(drivers=[GoveeController()])

    def app(self, satellite=False):
        from paragon_home import ParagonHome

        xbmcaddon.SETTINGS['satellite_mode'] = 'true' if satellite else 'false'
        xbmcaddon.SETTINGS['master_ip'] = '10.0.0.99' if satellite else ''
        app = ParagonHome()
        app.controller = RecordingController()
        return app

    def strip(self, power_only=True):
        return Device('AA:BB', name='Kitchen Lightstrip', lan=True,
                      power_only=power_only)

    def test_it_is_narrowed_to_switching_and_reporting(self):
        hub = self.hub()

        self.assertEqual(sorted(hub.capabilities(self.strip())),
                         [CAP_POWER, CAP_STATE])
        self.assertEqual(
            sorted(hub.capabilities(self.strip(power_only=False))),
            [CAP_BRIGHTNESS, CAP_COLOR, CAP_COLOR_TEMP, CAP_POWER, CAP_STATE])

    def test_a_scene_does_not_count_it_as_a_light(self):
        """Which is what keeps scenes off it: scene_targets only ever
        collects lights, so this falls out of every scene at once rather than
        needing to be excluded from each."""
        hub = self.hub()

        self.assertFalse(scene_lib.is_a_light(self.strip(), hub))
        self.assertTrue(scene_lib.is_a_light(self.strip(power_only=False),
                                             hub))

    def test_a_colour_scene_passes_over_it(self):
        hub = self.hub()
        strip = self.strip()
        bulb = Device('CC:DD', name='Lamp', lan=True)
        scene = scene_lib.make_scene('Sunset', power=scene_lib.POWER_ON,
                                     color=[255, 100, 0], brightness=40)

        targets = scene_lib.scene_targets(scene, [strip, bulb], hub)

        self.assertEqual([d.name for d in targets], ['Lamp'])

    def test_an_all_off_scene_passes_over_it_too(self):
        """A scene is a statement about how the room looks. Switching this one
        is the job of the all-lights control, a sequence or the remote -- the
        same division a plug already lives under."""
        hub = self.hub()
        strip = self.strip()
        scene = scene_lib.make_scene('All Off', power=scene_lib.POWER_OFF)

        self.assertEqual(scene_lib.scene_targets(scene, [strip], hub), [])

    def test_switching_it_still_works(self):
        """The whole point. It comes out of scenes, not out of the house."""
        sent = []
        lights = RecordingController()
        lights.DRIVER_ID = 'govee'
        lights.turn = lambda device, on: sent.append((device.name, on))
        import hub as hub_mod
        hub = hub_mod.Hub(drivers=[lights])

        hub.turn(self.strip(), True)

        self.assertEqual(sent, [('Kitchen Lightstrip', True)])

    def test_a_bulk_colour_command_skips_it_rather_than_failing(self):
        """"Make all the lights red" does not consult capabilities -- it sends
        the same instruction to everything enabled. Skipping quietly is right:
        a colour command that passes over this strip has done what was asked,
        not gone wrong."""
        sent = []
        lights = RecordingController()
        lights.DRIVER_ID = 'govee'
        lights.set_color = lambda device, r, g, b: sent.append(device.name)
        lights.set_brightness = lambda device, percent: sent.append(device.name)
        lights.set_color_temp = lambda device, kelvin: sent.append(device.name)
        import hub as hub_mod
        hub = hub_mod.Hub(drivers=[lights])
        strip = self.strip()

        hub.set_color(strip, 255, 0, 0)
        hub.set_brightness(strip, 50)
        hub.set_color_temp(strip, 4000)

        self.assertEqual(sent, [])

        hub.set_color(self.strip(power_only=False), 255, 0, 0)
        self.assertEqual(sent, ['Kitchen Lightstrip'])

    def test_the_choice_survives_a_refresh(self):
        """Discovery rebuilds the device from what came back off the wire, so
        anything chosen on this side has to be carried across or a refresh
        silently undoes it -- as it would have for the name and the enabled
        flag."""
        app = self.app()
        strip = Device('AA:BB', name='Kitchen Lightstrip', lan=True,
                       ip='10.0.0.9')
        app._devices = [strip]
        app.set_device_power_only(strip, True)
        app.controller.discover = lambda timeout=3.0: (
            [Device('AA:BB', name='H6159 (AABB)', model='H6159', lan=True,
                    ip='10.0.0.9')], [])

        found, _warnings = app.refresh_devices()

        self.assertTrue(found[0].power_only)
        self.assertEqual(found[0].name, 'Kitchen Lightstrip')

    def test_it_is_written_down(self):
        app = self.app()
        strip = Device('AA:BB', name='Kitchen Lightstrip', lan=True)
        app._devices = [strip]

        self.assertTrue(app.set_device_power_only(strip, True))

        import addon_utils

        saved = addon_utils.read_json(devices_mod.DEVICE_CACHE, default=[])
        self.assertTrue(saved[0]['power_only'])

    def test_a_satellite_cannot_change_it(self):
        """It is a choice about the setup, and the master owns those."""
        app = self.app(satellite=True)
        app._devices = [Device('AA:BB', name='Kitchen Lightstrip', lan=True)]

        self.assertFalse(app.set_device_power_only(app.devices[0], True))
        self.assertFalse(app.devices[0].power_only)

    def test_it_round_trips_through_json(self):
        strip = self.strip()
        restored = Device.from_dict(json.loads(json.dumps(strip.to_dict())))
        self.assertTrue(restored.power_only)

    def test_an_older_cache_reads_as_an_ordinary_light(self):
        """Every device written before this existed has no such key."""
        self.assertFalse(Device.from_dict({'device_id': 'AA:BB'}).power_only)


class TestDeviceModel(unittest.TestCase):

    def test_lan_device_gets_a_placeholder_name(self):
        device = Device('1F:80:C5:32:32:36:72:4E', model='H6159', lan=True)
        self.assertEqual(device.name, 'H6159 (724E)')

    def test_merge_prefers_the_cloud_name(self):
        lan = Device('AA:BB', model='H6159', ip='192.168.1.5', lan=True)
        cloud = Device('AA:BB', name='Living Room Strip', model='H6159',
                       cloud=True, supports=['turn', 'brightness'])
        lan.merge(cloud)

        self.assertEqual(lan.name, 'Living Room Strip')
        self.assertTrue(lan.lan and lan.cloud)
        self.assertEqual(lan.ip, '192.168.1.5')
        self.assertEqual(lan.supports, ['turn', 'brightness'])

    def test_merge_keeps_lan_placeholder_when_cloud_has_none(self):
        lan = Device('AA:BB', model='H6159', lan=True)
        other = Device('AA:BB', model='H6159', cloud=True)
        lan.merge(other)
        self.assertEqual(lan.name, 'H6159 (AABB)'.replace('AABB', 'AABB'))

    def test_supports_cmd_defaults_open_for_lan_devices(self):
        self.assertTrue(Device('AA:BB', lan=True).supports_cmd('colorTem'))
        limited = Device('AA:BB', cloud=True, supports=['turn'])
        self.assertTrue(limited.supports_cmd('turn'))
        self.assertFalse(limited.supports_cmd('colorTem'))

    def test_round_trips_through_json(self):
        device = Device('AA:BB', name='Lamp', model='H6159', ip='10.0.0.2',
                        lan=True, cloud=True, supports=['turn'],
                        temp_range=[2200, 6500], enabled=False)
        restored = Device.from_dict(json.loads(json.dumps(device.to_dict())))
        self.assertEqual(restored.to_dict(), device.to_dict())

    def test_auto_mode_prefers_lan(self):
        controller = GoveeController(lan=object(), cloud=None,
                                     mode=devices_mod.TRANSPORT_AUTO)
        both = Device('AA:BB', ip='10.0.0.2', lan=True, cloud=True)
        self.assertEqual(controller.pick_transport(both),
                         devices_mod.TRANSPORT_LAN)

    def test_lan_only_mode_ignores_cloud_devices(self):
        controller = GoveeController(lan=object(), cloud=object(),
                                     mode=devices_mod.TRANSPORT_LAN)
        cloud_only = Device('AA:BB', cloud=True)
        self.assertIsNone(controller.pick_transport(cloud_only))

    def test_cloud_only_mode_ignores_lan_devices(self):
        controller = GoveeController(lan=object(), cloud=object(),
                                     mode=devices_mod.TRANSPORT_CLOUD)
        lan_only = Device('AA:BB', ip='10.0.0.2', lan=True)
        self.assertIsNone(controller.pick_transport(lan_only))

    def test_unreachable_device_raises_a_readable_error(self):
        controller = GoveeController(lan=None, cloud=None)
        with self.assertRaises(ControlError) as caught:
            controller.turn(Device('AA:BB', name='Ghost'), True)
        self.assertIn('Ghost', str(caught.exception))


# ---------------------------------------------------------------------------
# LAN protocol
# ---------------------------------------------------------------------------

class TestDriverData(unittest.TestCase):
    """What a driver must remember about a device has to survive a restart."""

    def test_driver_data_survives_a_round_trip(self):
        device = Device('wp9abc#2', driver='tuya', native_id='wp9abc',
                        driver_data={'version': '3.3', 'dp': '2'})

        restored = Device.from_dict(json.loads(json.dumps(device.to_dict())))

        self.assertEqual(restored.driver_data, {'version': '3.3', 'dp': '2'})
        self.assertEqual(restored.native_id, 'wp9abc')

    def test_a_device_cached_before_driver_data_existed_still_loads(self):
        restored = Device.from_dict({'device_id': 'AA:BB', 'name': 'Lamp'})

        self.assertEqual(restored.driver_data, {})

    def test_a_fresh_discovery_replaces_stale_driver_data(self):
        """A plug that has been re-flashed announces a new version."""
        cached = Device('wp9abc', driver='tuya', driver_data={'version': '3.1'})
        found = Device('wp9abc', driver='tuya', driver_data={'version': '3.3'})

        cached.merge(found)

        self.assertEqual(cached.driver_data['version'], '3.3')


class TestLANMessages(unittest.TestCase):

    def test_turn_message(self):
        self.assertEqual(govee_lan.turn_message(True),
                         {'msg': {'cmd': 'turn', 'data': {'value': 1}}})
        self.assertEqual(govee_lan.turn_message(False)['msg']['data']['value'],
                         0)

    def test_colour_message_zeroes_the_temperature(self):
        data = govee_lan.color_message(1, 2, 3)['msg']['data']
        self.assertEqual(data['color'], {'r': 1, 'g': 2, 'b': 3})
        self.assertEqual(data['colorTemInKelvin'], 0)

    def test_temperature_message_zeroes_the_colour(self):
        data = govee_lan.color_temp_message(2700)['msg']['data']
        self.assertEqual(data['color'], {'r': 0, 'g': 0, 'b': 0})
        self.assertEqual(data['colorTemInKelvin'], 2700)

    def test_scan_message_shape(self):
        self.assertEqual(
            govee_lan.scan_message(),
            {'msg': {'cmd': 'scan', 'data': {'account_topic': 'reserve'}}})


class TestLANTransport(unittest.TestCase):
    """Drives the real transport against a fake light on loopback."""

    def setUp(self):
        self._saved = (govee_lan.MULTICAST_GROUP, govee_lan.SCAN_PORT,
                       govee_lan.LISTEN_PORT, govee_lan.COMMAND_PORT)
        govee_lan.MULTICAST_GROUP = '127.0.0.1'
        govee_lan.SCAN_PORT = TEST_SCAN_PORT
        govee_lan.LISTEN_PORT = TEST_LISTEN_PORT
        govee_lan.COMMAND_PORT = TEST_COMMAND_PORT

        self.scan_device = FakeGoveeDevice('AA:BB:CC:DD', 'H6159',
                                           TEST_SCAN_PORT)
        self.cmd_device = FakeGoveeDevice('AA:BB:CC:DD', 'H6159',
                                          TEST_COMMAND_PORT)
        self.transport = govee_lan.LANTransport(bind_address='127.0.0.1',
                                                retries=1)

    def tearDown(self):
        self.scan_device.close()
        self.cmd_device.close()
        (govee_lan.MULTICAST_GROUP, govee_lan.SCAN_PORT,
         govee_lan.LISTEN_PORT, govee_lan.COMMAND_PORT) = self._saved

    def test_discovery_parses_a_device_reply(self):
        found = self.transport.discover(timeout=1.5)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['device'], 'AA:BB:CC:DD')
        self.assertEqual(found[0]['sku'], 'H6159')
        self.assertEqual(found[0]['ip'], '127.0.0.1')

    def test_control_message_reaches_the_device(self):
        self.assertTrue(self.transport.send('127.0.0.1',
                                            govee_lan.brightness_message(77)))
        deadline = time.time() + 2
        while time.time() < deadline:
            if self.cmd_device.commands('brightness'):
                break
            time.sleep(0.05)
        sent = self.cmd_device.commands('brightness')
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['data']['value'], 77)

    def test_status_round_trip(self):
        state = self.transport.status('127.0.0.1', timeout=1.5)
        self.assertIsNotNone(state)
        self.assertEqual(state['onOff'], 1)
        self.assertEqual(state['brightness'], 42)

    def test_retries_send_the_datagram_more_than_once(self):
        transport = govee_lan.LANTransport(bind_address='127.0.0.1', retries=3,
                                           retry_gap=0.01)
        transport.send('127.0.0.1', govee_lan.turn_message(True))
        deadline = time.time() + 2
        while time.time() < deadline:
            if len(self.cmd_device.commands('turn')) >= 3:
                break
            time.sleep(0.05)
        self.assertEqual(len(self.cmd_device.commands('turn')), 3)

    def test_probe_reports_a_successful_sweep(self):
        report = self.transport.probe(timeout=1.5)
        self.assertTrue(report['bound'])
        self.assertIsNone(report['bind_error'])
        self.assertTrue(any(err is None for _l, err in report['attempts']))
        self.assertTrue(report['raw_replies'])
        self.assertEqual(len(report['devices']), 1)
        self.assertEqual(report['devices'][0]['sku'], 'H6159')

    def test_probe_records_raw_replies_it_cannot_parse(self):
        """A non-Govee answer must show up, not be silently dropped."""
        noise = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(noise.close)

        original = self.scan_device._reply

        def reply_with_noise(address, message):
            original(address, message)
            noise.sendto(b'not json at all', address)

        self.scan_device._reply = reply_with_noise
        report = self.transport.probe(timeout=1.5)

        raw = ' '.join(text for _ip, text in report['raw_replies'])
        self.assertIn('not json at all', raw)
        self.assertEqual(len(report['devices']), 1)

    def test_scan_goes_out_on_more_than_one_path(self):
        """Multicast per interface plus a broadcast fallback."""
        sock = self.transport._make_socket(want_replies=True)
        try:
            attempts = self.transport._send_scan(sock)
        finally:
            sock.close()

        labels = [label for label, _error in attempts]
        self.assertIn('broadcast', labels)
        self.assertTrue(any(label.startswith('multicast') for label in labels))
        self.assertTrue(any(error is None for _label, error in attempts))

    def test_bind_failure_names_the_likely_culprit(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(blocker.close)
        message = self.transport._bind_error(socket.error('in use'))
        self.assertIn('4002'.replace('4002', str(govee_lan.LISTEN_PORT)),
                      message)
        self.assertIn('Govee Desktop', message)

    def test_local_addresses_excludes_loopback_and_link_local(self):
        for address in govee_lan.local_addresses():
            self.assertFalse(address.startswith('127.'), address)
            self.assertFalse(address.startswith('169.254.'), address)

    def test_bulk_status_queries_several_devices_in_one_pass(self):
        """25 bulbs must cost about one timeout, not 25 of them."""
        second = FakeGoveeDevice('EE:FF:00:11', 'H6008', TEST_COMMAND_PORT,
                                 host='127.0.0.2')
        self.addCleanup(second.close)
        second.state = {'onOff': 0, 'brightness': 10,
                        'color': {'r': 1, 'g': 2, 'b': 3},
                        'colorTemInKelvin': 2700}

        started = time.time()
        states = self.transport.status_many(['127.0.0.1', '127.0.0.2'],
                                            timeout=2.0)
        elapsed = time.time() - started

        self.assertEqual(sorted(states.keys()), ['127.0.0.1', '127.0.0.2'])
        self.assertEqual(states['127.0.0.1']['brightness'], 42)
        self.assertEqual(states['127.0.0.2']['colorTemInKelvin'], 2700)
        # Both answered, so it returns as soon as the set is complete rather
        # than sitting out the full window twice.
        self.assertLess(elapsed, 2.0)

    def test_bulk_status_returns_what_it_got_when_one_is_silent(self):
        states = self.transport.status_many(['127.0.0.1', '127.0.0.9'],
                                            timeout=1.0)
        self.assertIn('127.0.0.1', states)
        self.assertNotIn('127.0.0.9', states)

    def test_controller_get_states_maps_replies_onto_devices(self):
        controller = GoveeController(lan=self.transport, cloud=None,
                                     mode=devices_mod.TRANSPORT_LAN)
        device = Device('AA:BB:CC:DD', name='Lamp', lan=True, ip='127.0.0.1')
        ghost = Device('99:99', name='Ghost', lan=True, ip='127.0.0.9')

        states = controller.get_states([device, ghost], timeout=1.0)
        self.assertEqual(states['AA:BB:CC:DD']['power'], 'on')
        self.assertEqual(states['AA:BB:CC:DD']['brightness'], 42)
        self.assertIsNone(states['99:99'])

    def test_silent_lan_devices_do_not_trigger_a_serial_retry_storm(self):
        """Each fallback read re-binds port 4002 and sits out a timeout.

        With 25 bulbs, retrying every miss individually is half a minute of
        the UI apparently hung. status_many already retries internally.
        """
        calls = []
        real_status = self.transport.status

        def counting_status(ip, timeout=2.0):
            calls.append(ip)
            return real_status(ip, timeout=timeout)

        self.transport.status = counting_status
        controller = GoveeController(lan=self.transport, cloud=None,
                                     mode=devices_mod.TRANSPORT_LAN)
        ghosts = [Device('%02d' % i, name='Ghost %d' % i, lan=True,
                         ip='127.0.0.%d' % (20 + i)) for i in range(5)]

        started = time.time()
        states = controller.get_states(ghosts, timeout=0.6)
        elapsed = time.time() - started

        self.assertTrue(all(state is None for state in states.values()))
        self.assertEqual(calls, [], 'silent LAN devices were re-read serially')
        # Two bulk rounds at 0.6s, not five sequential 2s reads.
        self.assertLess(elapsed, 4.0)

    def test_controller_discovery_builds_devices(self):
        controller = GoveeController(lan=self.transport, cloud=None,
                                     mode=devices_mod.TRANSPORT_LAN)
        found, warnings = controller.discover(timeout=1.5)
        self.assertEqual(warnings, [])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].device_id, 'AA:BB:CC:DD')
        self.assertTrue(found[0].lan)
        self.assertEqual(found[0].name, 'H6159 (CCDD)')


# ---------------------------------------------------------------------------
# Cloud transport
# ---------------------------------------------------------------------------

class TestCloudTransport(unittest.TestCase):

    def setUp(self):
        self.cloud = FakeCloud()
        self._saved = (govee_cloud.DEVICES_ENDPOINT,
                       govee_cloud.CONTROL_ENDPOINT,
                       govee_cloud.STATE_ENDPOINT)
        govee_cloud.DEVICES_ENDPOINT = self.cloud.base + '/v1/devices'
        govee_cloud.CONTROL_ENDPOINT = self.cloud.base + '/v1/devices/control'
        govee_cloud.STATE_ENDPOINT = self.cloud.base + '/v1/devices/state'
        self.client = govee_cloud.CloudTransport('test-key', min_interval=0)

    def tearDown(self):
        (govee_cloud.DEVICES_ENDPOINT, govee_cloud.CONTROL_ENDPOINT,
         govee_cloud.STATE_ENDPOINT) = self._saved
        self.cloud.close()

    def test_list_devices_and_api_key_header(self):
        self.cloud.route('GET', '/v1/devices', 200, {
            'code': 200, 'message': 'Success',
            'data': {'devices': [{
                'device': 'AA:BB', 'model': 'H6159',
                'deviceName': 'Strip', 'controllable': True,
                'supportCmds': ['turn', 'brightness', 'color'],
                'properties': {'colorTem': {'range': {'min': 2000,
                                                      'max': 9000}}}}]}})
        found = self.client.list_devices()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['deviceName'], 'Strip')
        self.assertEqual(self.cloud.calls[0]['api_key'], 'test-key')

    def test_control_uses_put_with_the_documented_body(self):
        self.cloud.route('PUT', '/v1/devices/control', 200,
                         {'code': 200, 'message': 'Success'})
        self.client.control('AA:BB', 'H6159', 'brightness', 55)

        call = self.cloud.calls[0]
        self.assertEqual(call['method'], 'PUT')
        self.assertEqual(call['body'], {
            'device': 'AA:BB', 'model': 'H6159',
            'cmd': {'name': 'brightness', 'value': 55}})

    def test_state_is_flattened(self):
        self.cloud.route('GET', '/v1/devices/state', 200, {
            'code': 200, 'data': {'properties': [
                {'online': True}, {'powerState': 'on'}, {'brightness': 60}]}})
        state = self.client.state('AA:BB', 'H6159')
        self.assertEqual(state, {'online': True, 'powerState': 'on',
                                 'brightness': 60})

    def test_rate_limit_is_its_own_error(self):
        self.cloud.route('GET', '/v1/devices', 429, {'code': 429,
                                                     'message': 'slow down'})
        with self.assertRaises(govee_cloud.RateLimited):
            self.client.list_devices()

    def test_bad_key_is_reported_clearly(self):
        self.cloud.route('GET', '/v1/devices', 401, {'code': 401,
                                                     'message': 'bad key'})
        with self.assertRaises(govee_cloud.CloudError) as caught:
            self.client.list_devices()
        self.assertIn('API key', str(caught.exception))

    def test_missing_key_never_hits_the_network(self):
        client = govee_cloud.CloudTransport('', min_interval=0)
        self.assertFalse(client.configured)
        with self.assertRaises(govee_cloud.CloudError):
            client.list_devices()
        self.assertEqual(self.cloud.calls, [])

    def test_error_code_in_a_200_body_is_still_an_error(self):
        self.cloud.route('GET', '/v1/devices', 200, {'code': 400,
                                                     'message': 'nope'})
        with self.assertRaises(govee_cloud.CloudError):
            self.client.list_devices()

    def test_controller_merges_cloud_into_lan_results(self):
        self.cloud.route('GET', '/v1/devices', 200, {
            'code': 200, 'data': {'devices': [{
                'device': 'AA:BB:CC:DD', 'model': 'H6159',
                'deviceName': 'Living Room', 'controllable': True,
                'supportCmds': ['turn']}]}})

        class StubLAN(object):
            def discover(self, timeout=3.0):
                return [{'device': 'AA:BB:CC:DD', 'sku': 'H6159',
                         'ip': '10.0.0.9'}]

        controller = GoveeController(lan=StubLAN(), cloud=self.client,
                                     mode=devices_mod.TRANSPORT_AUTO)
        found, warnings = controller.discover()

        self.assertEqual(warnings, [])
        self.assertEqual(len(found), 1)
        device = found[0]
        self.assertEqual(device.name, 'Living Room')
        self.assertEqual(device.ip, '10.0.0.9')
        self.assertTrue(device.lan and device.cloud)

    def test_cloud_failure_does_not_hide_lan_devices(self):
        self.cloud.route('GET', '/v1/devices', 500, {'code': 500,
                                                     'message': 'boom'})

        class StubLAN(object):
            def discover(self, timeout=3.0):
                return [{'device': 'AA:BB', 'sku': 'H6159', 'ip': '10.0.0.9'}]

        controller = GoveeController(lan=StubLAN(), cloud=self.client)
        found, warnings = controller.discover()
        self.assertEqual(len(found), 1)
        self.assertEqual(len(warnings), 1)

    def test_lan_failure_does_not_hide_cloud_devices(self):
        self.cloud.route('GET', '/v1/devices', 200, {
            'code': 200, 'data': {'devices': [{'device': 'CC:DD',
                                               'model': 'H6104',
                                               'deviceName': 'Bar',
                                               'controllable': True}]}})

        class BrokenLAN(object):
            def discover(self, timeout=3.0):
                raise govee_lan.LANError('port 4002 is busy')

        controller = GoveeController(lan=BrokenLAN(), cloud=self.client)
        found, warnings = controller.discover()
        self.assertEqual(len(found), 1)
        self.assertIn('4002', warnings[0])


# ---------------------------------------------------------------------------
# Session: settings, caching, scene seeding
# ---------------------------------------------------------------------------

class TestSession(unittest.TestCase):

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        # addon_utils caches module-level state, so reload it per test.
        for name in ('addon_utils', 'paragon_home'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome

        return ParagonHome()

    def test_a_plug_split_into_outlets_drops_its_old_single_entry(self):
        """The pre-split entry is the same hardware; it would switch nothing."""
        app = self.app()
        app._devices = [Device('wp9abc', name='Office Plug', driver='tuya',
                               native_id='wp9abc')]

        outlets = [Device('wp9abc#%s' % dp, name='Outlet %s' % dp,
                          driver='tuya', native_id='wp9abc')
                   for dp in ('1', '2', '3')]
        app.controller.discover = lambda timeout=3.0: (outlets, [])

        listed, _warnings = app.refresh_devices()

        self.assertEqual(sorted(d.device_id for d in listed),
                         ['WP9ABC#1', 'WP9ABC#2', 'WP9ABC#3'])

    def test_a_device_that_merely_missed_a_search_is_still_kept(self):
        """Superseding is narrow: it is not a licence to forget quiet lights."""
        app = self.app()
        app._devices = [Device('AA:BB', name='Hall Lamp')]
        app.controller.discover = lambda timeout=3.0: ([], [])

        listed, _warnings = app.refresh_devices()

        self.assertEqual([d.name for d in listed], ['Hall Lamp'])

    def test_transport_mode_setting_maps_to_constants(self):
        from paragon_home import ParagonHome

        xbmcaddon.SETTINGS['transport_mode'] = '1'
        self.assertEqual(ParagonHome.read_settings()['mode'],
                         devices_mod.TRANSPORT_LAN)

        xbmcaddon.SETTINGS['transport_mode'] = '2'
        self.assertEqual(ParagonHome.read_settings()['mode'],
                         devices_mod.TRANSPORT_CLOUD)

        # Out-of-range values fall back rather than raising.
        xbmcaddon.SETTINGS['transport_mode'] = '99'
        self.assertEqual(ParagonHome.read_settings()['mode'],
                         devices_mod.TRANSPORT_AUTO)

    def test_scenes_are_seeded_and_persisted_on_first_read(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        names = [s['name'] for s in app.scenes]
        self.assertIn('Movie Night', names)
        self.assertTrue(os.path.isfile(os.path.join(PROFILE, 'scenes.json')))

        # A second session reads them back off disk unchanged.
        app2 = ParagonHome()
        self.assertEqual([s['name'] for s in app2.scenes], names)

    def test_corrupt_scene_file_falls_back_to_defaults(self):
        from paragon_home import ParagonHome

        os.makedirs(PROFILE)
        handle = open(os.path.join(PROFILE, 'scenes.json'), 'w')
        handle.write('{ this is not json')
        handle.close()

        app = ParagonHome()
        self.assertIn('Movie Night', [s['name'] for s in app.scenes])

    def test_device_cache_round_trips(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('AA:BB', name='Lamp', model='H6159',
                               ip='10.0.0.2', lan=True)]
        app.save_devices()

        reloaded = ParagonHome()
        self.assertEqual(len(reloaded.devices), 1)
        self.assertEqual(reloaded.devices[0].name, 'Lamp')
        self.assertEqual(reloaded.device_by_id('aa:bb').ip, '10.0.0.2')

    def test_refresh_preserves_custom_name_and_disabled_flag(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('AA:BB', name='Behind the TV', model='H6159',
                               ip='10.0.0.2', lan=True, enabled=False)]
        app.save_devices()

        class StubController(object):
            def discover(self, timeout=3.0):
                return [Device('AA:BB', model='H6159', ip='10.0.0.7',
                               lan=True)], []

        app.controller = StubController()
        found, _warnings = app.refresh_devices()

        self.assertEqual(found[0].name, 'Behind the TV')
        self.assertFalse(found[0].enabled)
        self.assertEqual(found[0].ip, '10.0.0.7')

    def test_cloud_names_survive_switching_to_lan_only(self):
        """The exact round trip: name via cloud, then go LAN-only."""
        from paragon_home import ParagonHome

        app = ParagonHome()

        # First refresh with the API key set: the cloud supplies real names.
        class CloudAndLan(object):
            def discover(self, timeout=3.0):
                device = Device('AA:BB', model='H6008', ip='10.0.0.11',
                                lan=True)
                device.merge(Device('AA:BB', name='KITCHEN RIGHT LOW',
                                    model='H6008', cloud=True))
                return [device], []

        app.controller = CloudAndLan()
        app.refresh_devices()
        self.assertEqual(app.devices[0].name, 'KITCHEN RIGHT LOW')

        # Now LAN only: discovery has no names and offers the placeholder.
        class LanOnly(object):
            def discover(self, timeout=3.0):
                return [Device('AA:BB', model='H6008', ip='10.0.0.11',
                               lan=True)], []

        reopened = ParagonHome()          # reloads devices.json from disk
        reopened.controller = LanOnly()
        reopened.refresh_devices()

        self.assertEqual(reopened.devices[0].name, 'KITCHEN RIGHT LOW')
        self.assertFalse(reopened.devices[0].cloud)
        self.assertTrue(reopened.devices[0].lan)

        saved = json.load(open(os.path.join(PROFILE, 'devices.json')))
        self.assertEqual(saved[0]['name'], 'KITCHEN RIGHT LOW')

    def test_a_light_that_misses_one_search_keeps_its_name(self):
        """A sleeping bulb used to be erased along with its name."""
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [
            Device('AA:BB', name='KITCHEN RIGHT LOW', model='H6008',
                   ip='10.0.0.11', lan=True),
            Device('CC:DD', name='BEDROOM FRONT TOP', model='H6008',
                   ip='10.0.0.12', lan=True, enabled=False),
        ]
        app.save_devices()

        class OnlyOneAnswers(object):
            def discover(self, timeout=3.0):
                return [Device('AA:BB', model='H6008', ip='10.0.0.11',
                               lan=True)], []

        app.controller = OnlyOneAnswers()
        devices, _warnings = app.refresh_devices()

        self.assertEqual(len(devices), 2)
        names = sorted(d.name for d in devices)
        self.assertEqual(names, ['BEDROOM FRONT TOP', 'KITCHEN RIGHT LOW'])
        self.assertEqual(app.last_refresh_missing, 1)

        # The absent one keeps everything, including being disabled.
        absent = app.device_by_id('CC:DD')
        self.assertFalse(absent.enabled)
        self.assertEqual(absent.ip, '10.0.0.12')

    def test_a_forgotten_light_is_gone_from_disk(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        keep = Device('AA:BB', name='Keep', lan=True)
        drop = Device('CC:DD', name='Drop', lan=True)
        app._devices = [keep, drop]
        app.save_devices()

        self.assertTrue(app.forget_device(drop))
        self.assertEqual([d.name for d in app.devices], ['Keep'])
        saved = json.load(open(os.path.join(PROFILE, 'devices.json')))
        self.assertEqual([d['name'] for d in saved], ['Keep'])

        # Forgetting something already gone is a no-op, not an error.
        self.assertFalse(app.forget_device(drop))

    def test_placeholder_names_are_still_replaced_by_discovery(self):
        """Preserving names must not freeze a light on its placeholder."""
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('AA:BB', model='H6008', lan=True)]
        self.assertEqual(app.devices[0].name, 'H6008 (AABB)')
        app.save_devices()

        class CloudNames(object):
            def discover(self, timeout=3.0):
                return [Device('AA:BB', name='GREATROOM BACK TOP',
                               model='H6008', cloud=True)], []

        app.controller = CloudNames()
        app.refresh_devices()
        self.assertEqual(app.devices[0].name, 'GREATROOM BACK TOP')

    def test_apply_scene_by_name_reports_a_missing_scene(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.assertFalse(app.apply_scene_by_name('Does Not Exist'))
        self.assertTrue(any('Does Not Exist' in message
                            for _heading, message in xbmcgui.NOTIFICATIONS))

    def test_toggle_turns_the_group_off_when_any_light_is_on(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        one = Device('ONE', name='One', lan=True, ip='10.0.0.1')
        two = Device('TWO', name='Two', lan=True, ip='10.0.0.2')
        app._devices = [one, two]

        recorder = RecordingController()
        recorder.get_state = lambda d: {'power': 'on'} if d is one else \
            {'power': 'off'}
        app.controller = recorder

        done, errors = app.toggle_all()
        self.assertEqual(done, 2)
        self.assertEqual(errors, [])
        self.assertTrue(all(call[2] is False for call in recorder.calls))

    def test_toggle_turns_on_when_no_state_can_be_read(self):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('ONE', name='One', lan=True, ip='10.0.0.1')]
        recorder = RecordingController()
        recorder.get_state = lambda d: None
        app.controller = recorder

        app.toggle_all()
        self.assertTrue(all(call[2] is True for call in recorder.calls))

    def test_notifications_can_be_switched_off(self):
        import addon_utils

        xbmcaddon.SETTINGS['show_notifications'] = 'false'
        addon_utils.notify('quiet please')
        self.assertEqual(xbmcgui.NOTIFICATIONS, [])

        # Errors still get through, because they need acting on.
        addon_utils.force_notify('this one matters')
        self.assertEqual(len(xbmcgui.NOTIFICATIONS), 1)

    def test_settings_helpers_coerce_types(self):
        import addon_utils

        xbmcaddon.SETTINGS.update({'a': 'true', 'b': 'False', 'c': '12',
                                   'd': 'not a number'})
        self.assertTrue(addon_utils.get_bool('a'))
        self.assertFalse(addon_utils.get_bool('b'))
        self.assertTrue(addon_utils.get_bool('missing', True))
        self.assertEqual(addon_utils.get_int('c'), 12)
        self.assertEqual(addon_utils.get_int('d', 7), 7)
        self.assertEqual(addon_utils.get_int('missing', 5), 5)


# ---------------------------------------------------------------------------
# RunScript argument handling
# ---------------------------------------------------------------------------

class TestCollapsingTargets(unittest.TestCase):
    """Folding several targets into one command, where that is safe."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        for name in ('addon_utils', 'paragon_home', 'tuya_driver',
                     'tuya_lan', 'hub'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def plug(self):
        master = Device('wp9abc#all', name='Office Plug', driver='tuya',
                        native_id='wp9abc',
                        driver_data={'dp': 'all', 'members': ['1', '2']})
        outlets = [Device('wp9abc#%s' % dp, name='Outlet %s' % dp,
                          driver='tuya', native_id='wp9abc',
                          driver_data={'dp': dp}) for dp in ('1', '2')]
        return master, outlets

    def app(self, devices):
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = devices
        return app

    def test_a_bulk_switch_sends_one_command_per_plug(self):
        master, outlets = self.plug()
        app = self.app([master] + outlets)
        switched = []
        app.controller.turn = lambda device, on: switched.append(device.name)

        done, errors = app.power_all(False)

        self.assertEqual(switched, ['Office Plug'])
        self.assertEqual((done, errors), (1, []))

    def test_a_hub_with_no_collapsing_driver_passes_the_list_through(self):
        from hub import Hub

        class Plain(object):
            DRIVER_ID = 'plain'
            DRIVER_LABEL = 'Plain'

        devices = [Device('AA:BB'), Device('CC:DD')]
        self.assertEqual(Hub([Plain()]).collapse(devices), devices)

    def test_a_scene_does_not_reach_a_plug_at_all(self):
        """Collapsing outlets was the worry while scenes could switch plugs.

        They no longer can, named or not, which settles the question rather
        more firmly than not folding them would have. Bulk switching -- the
        collapsing path above -- is where a multi-outlet plug is handled.
        """
        import scenes as scenes_mod

        master, outlets = self.plug()
        app = self.app([master] + outlets)
        switched = []
        app.controller.turn = lambda device, on: switched.append(device.name)
        app.controller.capabilities = lambda device: set(['power', 'state'])

        # Named explicitly: "all" now means the lights, and these are plugs.
        scene = scenes_mod.make_scene(
            'Bedtime', power=scenes_mod.POWER_OFF,
            targets=[d.device_id for d in [master] + outlets])
        app.apply_scene(scene, announce=False)

        self.assertEqual(switched, [])


class TestScriptArguments(unittest.TestCase):

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'default'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def test_parses_comma_and_ampersand_separators(self):
        import default

        self.assertEqual(default.parse_args(['action=toggle']),
                         {'action': 'toggle'})
        self.assertEqual(
            default.parse_args(['action=scene', 'name=Movie Night']),
            {'action': 'scene', 'name': 'Movie Night'})
        self.assertEqual(
            default.parse_args(['action=pick_scene&setting=scene_playing']),
            {'action': 'pick_scene', 'setting': 'scene_playing'})
        self.assertEqual(default.parse_args([]), {})
        self.assertEqual(default.parse_args(['garbage']), {})

    def test_hex_parsing_accepts_short_and_long_forms(self):
        """The colour a keymap names is read the same way everywhere.

        Reads the session's resolver rather than a private helper in
        default.py: the web remote calls the same one, and a test pinned to
        one caller's copy would not notice the two diverging.
        """
        from paragon_home import ParagonHome

        app = ParagonHome()

        self.assertEqual(app.resolve_color('#FF8800'), (255, 136, 0))
        self.assertEqual(app.resolve_color('f80'), (255, 136, 0))
        self.assertIsNone(app.resolve_color('nope'))
        self.assertIsNone(app.resolve_color(''))

    def test_command_action_fires_a_learned_code(self):
        """The same verb the web remote uses, so the two cannot drift."""
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('EE:FF', name='Hall RM', driver='broadlink',
                               lan=True)]
        recorder = RecordingController()
        recorder.command_map = {'EE:FF': ['TV Power']}
        app.controller = recorder

        default.run_action(app, {'action': 'command', 'target': 'Hall RM',
                                 'name': 'TV Power'}, addon_utils)

        self.assertEqual(recorder.calls, [('command', 'EE:FF', 'TV Power')])

    def test_command_action_will_not_fire_at_everything(self):
        """A learned code belongs to the blaster that learned it."""
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('EE:FF', name='Hall RM', driver='broadlink',
                               lan=True)]
        recorder = RecordingController()
        recorder.command_map = {'EE:FF': ['TV Power']}
        app.controller = recorder

        default.run_action(app, {'action': 'command', 'name': 'TV Power'},
                           addon_utils)

        self.assertEqual(recorder.calls, [])

    def test_target_resolves_by_name_and_by_id(self):
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        app._devices = [Device('AA:BB', name='Living Room', lan=True)]

        self.assertIsNone(default.resolve_targets(app, 'all'))
        self.assertIsNone(default.resolve_targets(app, ''))
        self.assertEqual(len(default.resolve_targets(app, 'living room')), 1)
        self.assertEqual(len(default.resolve_targets(app, 'aa:bb')), 1)
        self.assertEqual(default.resolve_targets(app, 'nowhere'), [])

    def test_unknown_target_is_reported_and_nothing_is_sent(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Living Room', lan=True)]
        app.controller = recorder

        handled = default.run_action(app, {'action': 'on', 'target': 'nope'},
                                     addon_utils)
        self.assertTrue(handled)
        self.assertEqual(recorder.calls, [])
        self.assertTrue(any('nope' in message
                            for _h, message in xbmcgui.NOTIFICATIONS))

    def test_actions_drive_the_controller(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app.controller = recorder

        default.run_action(app, {'action': 'on'}, addon_utils)
        default.run_action(app, {'action': 'brightness', 'value': '25'},
                           addon_utils)
        default.run_action(app, {'action': 'color', 'value': 'FF8800'},
                           addon_utils)
        default.run_action(app, {'action': 'temp', 'value': '2700'},
                           addon_utils)

        self.assertEqual([c[0] for c in recorder.calls],
                         ['turn', 'brightness', 'color', 'temp'])
        self.assertEqual(recorder.calls[1][2], 25)
        self.assertEqual(recorder.calls[2][2:], (255, 136, 0))
        self.assertEqual(recorder.calls[3][2], 2700)

    def test_color_action_accepts_a_saved_colour_name(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app.controller = recorder
        app.save_color('Govee Pink', (255, 40, 150))

        default.run_action(app, {'action': 'color', 'value': 'Govee Pink'},
                           addon_utils)
        self.assertEqual(recorder.calls, [('color', 'AA:BB', 255, 40, 150)])

    def test_color_action_rejects_a_name_that_is_not_saved(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app.controller = recorder

        default.run_action(app, {'action': 'color', 'value': 'Nonexistent'},
                           addon_utils)
        self.assertEqual(recorder.calls, [])
        self.assertTrue(xbmcgui.NOTIFICATIONS)

    def test_out_of_range_values_are_clamped(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app.controller = recorder

        default.run_action(app, {'action': 'brightness', 'value': '900'},
                           addon_utils)
        self.assertEqual(recorder.calls[0][2], 100)

    def test_bad_value_is_reported_not_sent(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        recorder = RecordingController()
        app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        app.controller = recorder

        default.run_action(app, {'action': 'brightness', 'value': 'loads'},
                           addon_utils)
        self.assertEqual(recorder.calls, [])
        self.assertTrue(xbmcgui.NOTIFICATIONS)

    def test_no_action_falls_through_to_the_panel(self):
        import addon_utils
        import default
        from paragon_home import ParagonHome

        app = ParagonHome()
        self.assertFalse(default.run_action(app, {}, addon_utils))
        self.assertFalse(default.run_action(app, {'action': 'panel'},
                                            addon_utils))


# ---------------------------------------------------------------------------
# Playback service decisions
# ---------------------------------------------------------------------------

class TestSatelliteMode(unittest.TestCase):
    """One box owns the setup; the others copy it and run no schedule."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'satellite', 'scenes',
                     'sequences', 'reracks', 'palette'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def master(self, **files):
        """An ssh runner standing in for a master box."""
        served = {
            'devices.json': json.dumps([{'device_id': 'AA:BB',
                                         'name': 'Master Lamp',
                                         'driver': 'govee'}]),
            'scenes.json': json.dumps([{'name': 'Warshade'}]),
            'sequences.json': json.dumps([{'name': 'Ignition'}]),
        }
        served.update(files)
        self.asked = []

        def run(command):
            self.asked.append(command)
            remote = command[-1]
            for name, body in served.items():
                if remote.endswith(name):
                    if body is None:
                        raise RuntimeError('cat: no such file')
                    return body
            raise RuntimeError('cat: no such file')

        return run

    def app(self, satellite=True, master_ip='10.0.0.99'):
        from paragon_home import ParagonHome

        xbmcaddon.SETTINGS['satellite_mode'] = 'true' if satellite else 'false'
        xbmcaddon.SETTINGS['master_ip'] = master_ip
        app = ParagonHome()
        app.controller = RecordingController()
        return app

    # -- copying -----------------------------------------------------------

    def test_it_copies_the_masters_devices_scenes_and_sequences(self):
        app = self.app()

        copied, problems = app.sync_from_master(run=self.master())

        self.assertEqual(problems, [])
        self.assertEqual(sorted(copied),
                         ['devices.json', 'scenes.json', 'sequences.json'])
        self.assertEqual([d.name for d in app.devices], ['Master Lamp'])
        self.assertEqual([s['name'] for s in app.scenes], ['Warshade'])
        self.assertEqual([s['name'] for s in app.sequences], ['Ignition'])

    def test_it_reads_over_ssh_without_a_password_prompt(self):
        """BatchMode, or a missing key hangs the service instead of failing."""
        app = self.app()

        app.sync_from_master(run=self.master())

        command = self.asked[0]
        self.assertEqual(command[0], 'ssh')
        self.assertIn('BatchMode=yes', command)
        self.assertIn('root@10.0.0.99', command)
        self.assertIn('script.paragon.home', command[-1])

    def test_it_never_writes_to_the_master(self):
        app = self.app()

        app.sync_from_master(run=self.master())

        for command in self.asked:
            self.assertTrue(command[-1].startswith('cat '),
                            'not a read: %s' % command[-1])

    def test_a_master_that_cannot_be_reached_leaves_what_is_here(self):
        """The lights still work; they are just a little out of date."""
        app = self.app()
        app.sync_from_master(run=self.master())

        def unreachable(command):
            raise RuntimeError('ssh: connect to host 10.0.0.99: timed out')

        copied, problems = app.sync_from_master(run=unreachable)

        self.assertEqual(copied, [])
        self.assertTrue(problems)
        self.assertEqual([d.name for d in app.devices], ['Master Lamp'])

    def test_a_truncated_file_does_not_overwrite_a_good_one(self):
        """Half a scene list is worse than yesterday's whole one."""
        app = self.app()
        app.sync_from_master(run=self.master())

        copied, problems = app.sync_from_master(
            run=self.master(**{'scenes.json': '[{"name": "Warsh'}))

        self.assertNotIn('scenes.json', copied)
        self.assertTrue([p for p in problems if 'scenes.json' in p])
        self.assertEqual([s['name'] for s in app.scenes], ['Warshade'])

    def test_a_house_with_no_tuya_keys_is_not_a_problem(self):
        """Absent is the normal case, not a failure worth showing."""
        app = self.app()

        copied, problems = app.sync_from_master(
            run=self.master(**{'tuya_keys.json': None}))

        self.assertEqual(problems, [])
        self.assertNotIn('tuya_keys.json', copied)

    def test_with_no_master_address_it_says_so(self):
        app = self.app(master_ip='')

        copied, problems = app.sync_from_master(run=self.master())

        self.assertEqual(copied, [])
        self.assertIn('master', problems[0].lower())

    def test_a_master_box_does_not_copy_from_anything(self):
        app = self.app(satellite=False)

        copied, problems = app.sync_from_master(run=self.master())

        self.assertEqual(copied, [])
        self.assertEqual(self.asked, [])

    # -- what a satellite does not do --------------------------------------

    def test_a_satellite_runs_no_scheduled_sequence(self):
        """Three boxes on one schedule would send every step three times."""
        import sequences as sequence_lib

        app = self.app()
        app._sequences = [sequence_lib.make_sequence(
            'Ignition', time='18:00', days=[5])]
        saturday = datetime.datetime(2026, 8, 22, 18, 0)

        self.assertEqual(app.run_due_sequences(now=saturday), [])

    def test_the_same_sequence_does_run_on_the_master(self):
        """The other half: this is a satellite rule, not a broken schedule."""
        import sequences as sequence_lib

        app = self.app(satellite=False)
        app._sequences = [sequence_lib.make_sequence(
            'Ignition', time='18:00', days=[5])]
        saturday = datetime.datetime(2026, 8, 22, 18, 0)

        self.assertEqual(app.run_due_sequences(now=saturday), ['Ignition'])

    def _with_a_phase_due(self, satellite=True):
        """A rerack whose phase 2 is due at 07:00 on the Saturday below."""
        import reracks as rerack_lib
        import sequences as sequence_lib

        app = self.app(satellite=satellite)
        app._reracks = rerack_lib.normalise_all([rerack_lib.make_rerack(
            'Alpha', [{}, {'sequence': 'Curtain Up', 'time': '07:00'}])])
        app._week = ['Alpha'] * 7
        app._phase_state = set()
        app._sequences = [sequence_lib.make_sequence('Curtain Up')]
        return app

    def test_a_satellite_runs_no_rerack_phase(self):
        app = self._with_a_phase_due()

        self.assertEqual(
            app.run_due_phases(now=datetime.datetime(2026, 8, 22, 7, 0)), [])

    def test_the_same_phase_does_run_on_the_master(self):
        """Proves the phase really was due, so the test above is not vacuous."""
        app = self._with_a_phase_due(satellite=False)

        self.assertEqual(
            app.run_due_phases(now=datetime.datetime(2026, 8, 22, 7, 0)),
            ['Alpha phase 2'])

    def test_asked_by_hand_a_satellite_still_runs_it(self):
        """It follows the master's schedule, not the master's remote control."""
        import sequences as sequence_lib

        app = self.app()
        scene = scene_lib.make_scene('Warshade', power=scene_lib.POWER_OFF)
        app._scenes = [scene]
        app._devices = [Device('AA:BB', name='Lamp', driver='govee', lan=True)]
        app.controller.capabilities = lambda d: set(
            ['power', 'brightness', 'color', 'color_temp', 'state'])

        ran = app.run_sequence(sequence_lib.make_sequence(
            'By Hand', [{'kind': 'scene', 'target': 'Warshade'}]),
            announce=False)

        self.assertTrue(ran)
        self.assertTrue(app.controller.calls)

    # -- the menu ----------------------------------------------------------

    # -- what a satellite does not own -------------------------------------
    #
    # Everything in SHARED_FILES is overwritten by the master's copy at
    # start-up and every few minutes, and that copy has no idea anything was
    # edited here. So a satellite must refuse to write them at all: accepting
    # the change and deleting it a quarter of an hour later, silently, is the
    # worst of the available answers.

    def test_a_satellite_cannot_save_a_sequence(self):
        import sequences as sequence_lib

        app = self.app()

        self.assertIsNone(
            app.save_sequence(sequence_lib.make_sequence('Ignition')))
        self.assertEqual(app.sequences, [])

    def test_a_refused_sequence_is_not_left_in_memory(self):
        """Half-saving would show it in the menu and lose it at the restart."""
        import sequences as sequence_lib

        app = self.app()
        app._sequences = []

        app.save_sequence(sequence_lib.make_sequence('Ignition'))

        self.assertEqual([s['name'] for s in app.sequences], [])
        self.assertIsNone(utils_read('sequences.json'))

    def test_a_satellite_cannot_delete_a_sequence_it_was_given(self):
        app = self.app()
        app._sequences = [{'name': 'Ignition', 'steps': []}]

        self.assertFalse(app.delete_sequence({'name': 'Ignition'}))
        self.assertEqual([s['name'] for s in app.sequences], ['Ignition'])

    def test_a_satellite_cannot_save_a_scene(self):
        app = self.app()
        before = len(app.scenes)

        self.assertIsNone(app.save_scene({'name': 'Warshade'}))
        self.assertEqual(len(app.scenes), before)

    def test_a_satellite_cannot_rename_or_forget_a_device(self):
        app = self.app()
        app._devices = [Device('AA:BB', name='Master Lamp', lan=True)]

        self.assertFalse(app.rename_device(app.devices[0], 'My Lamp'))
        self.assertFalse(app.set_device_enabled(app.devices[0], False))
        self.assertFalse(app.forget_device(app.devices[0]))

        self.assertEqual(app.devices[0].name, 'Master Lamp')
        self.assertTrue(app.devices[0].enabled)
        self.assertEqual(len(app.devices), 1)

    def test_a_satellite_cannot_edit_the_palette(self):
        app = self.app()
        before = [entry['name'] for entry in app.palette]

        self.assertIsNone(app.save_color('Ember', (255, 90, 26)))
        self.assertFalse(app.remove_color(app.palette[0]))
        self.assertFalse(app.reset_palette())

        self.assertEqual([entry['name'] for entry in app.palette], before)

    def test_a_satellite_says_where_to_type_a_tuya_key(self):
        """Typed here it would be overwritten by the master's copy."""
        app = self.app()
        device = Device('wp9abc', name='Office Plug', driver='tuya')
        app._devices = [device]

        try:
            app.set_local_key(device, '0123456789abcdef')
        except ControlError as exc:
            self.assertIn('master', str(exc))
        else:
            self.fail('a satellite accepted a Tuya key')

    def test_a_satellite_still_refreshes_its_device_cache(self):
        """The one shared file it may write: that one is a cache, not a choice.

        Blocking it would leave a satellite unable to learn the addresses of
        the very lights the master told it about.
        """
        app = self.app()
        app._devices = [Device('AA:BB', name='Master Lamp', lan=True)]

        self.assertTrue(app.save_devices())

    def test_a_satellite_cannot_learn_or_delete_a_command(self):
        """The codes come down with everything else, so it only fires them."""
        app = self.app()
        device = Device('EE:FF', name='Hall RM', driver='broadlink')
        app._devices = [device]

        self.assertFalse(app.save_command(device, 'TV Power', 'abcd'))
        self.assertFalse(app.forget_command(device, 'TV Power'))
        self.assertFalse(app.save_codes())

        try:
            app.start_learning(device)
        except ControlError as exc:
            self.assertIn('master', str(exc))
        else:
            self.fail('a satellite went into learning mode')

        # Radio the same way. The guard sits on the sweep, which is the
        # first thing a radio learn does, so it never reaches the blaster.
        try:
            app.start_rf_sweep(device)
        except ControlError as exc:
            self.assertIn('master', str(exc))
        else:
            self.fail('a satellite started an RF sweep')

    def test_learned_commands_travel_down_with_everything_else(self):
        """A sequence step firing a code fails on a box that has not got it."""
        app = self.app()

        copied, _problems = app.sync_from_master(run=self.master(**{
            'broadlink_codes.json': json.dumps(
                {'EE:FF': {'TV Power': 'abcd'}})}))

        self.assertIn('broadlink_codes.json', copied)
        self.assertEqual(app._codes, {'EE:FF': {'TV Power': 'abcd'}})

    def test_a_house_with_no_blaster_is_not_a_problem_to_report(self):
        app = self.app()

        copied, problems = app.sync_from_master(
            run=self.master(**{'broadlink_codes.json': None}))

        self.assertNotIn('broadlink_codes.json', copied)
        self.assertEqual(problems, [])

    def test_a_sync_reaches_the_drivers_and_not_just_the_session(self):
        """The hub was handed these very dicts; rebinding orphans them."""
        app = self.app()
        codes, keys = app._codes, app._tuya_keys

        app.sync_from_master(run=self.master(**{
            'broadlink_codes.json': json.dumps({'EE:FF': {'TV': 'abcd'}}),
            'tuya_keys.json': json.dumps({'wp9abc': '0123456789abcdef'})}))

        # Still the same objects the drivers are holding, with the new
        # contents in them.
        self.assertIs(app._codes, codes)
        self.assertIs(app._tuya_keys, keys)
        self.assertEqual(codes, {'EE:FF': {'TV': 'abcd'}})
        self.assertEqual(keys, {'wp9abc': '0123456789abcdef'})

    def test_a_satellite_does_not_search_for_devices_of_its_own(self):
        """Discovery invents entries; the master decides what the house has."""
        app = self.app()
        app._devices = [Device('AA:BB', name='Master Lamp', lan=True)]
        app.controller = RecordingController()

        found, warnings = app.refresh_devices()

        self.assertEqual(found, [])
        self.assertIn('master', warnings[0])
        self.assertEqual(app.controller.calls, [])

    # -- and the master still can ------------------------------------------

    def test_the_master_can_do_all_of_it(self):
        """Or the guard would be a way of breaking the box that works."""
        import sequences as sequence_lib

        app = self.app(satellite=False)
        app._devices = [Device('AA:BB', name='Master Lamp', lan=True)]

        self.assertIsNotNone(
            app.save_sequence(sequence_lib.make_sequence('Ignition')))
        self.assertIsNotNone(app.save_scene({'name': 'Warshade'}))
        self.assertIsNotNone(app.save_color('Ember', (255, 90, 26)))
        self.assertTrue(app.rename_device(app.devices[0], 'My Lamp'))
        self.assertTrue(app.delete_sequence({'name': 'Ignition'}))
        self.assertTrue(app.save_codes())

    # -- and the menus do not offer what cannot be done --------------------

    def test_the_menu_offers_no_sequence_editing_on_a_satellite(self):
        import gui

        app = self.app()
        app._sequences = [{'name': 'Ignition', 'steps': []}]
        labels = menu_row(lambda: gui.ControlPanel(app).sequence_menu(),
                          'Ignition')[1]

        self.assertFalse([row for row in labels
                          if row.startswith(('New sequence', 'Manage'))],
                         'editing offered on a satellite: %s' % labels)

    def test_the_menu_offers_sequence_editing_on_the_master(self):
        import gui

        app = self.app(satellite=False)
        labels = menu_row(lambda: gui.ControlPanel(app).sequence_menu(),
                          'New sequence')[1]

        self.assertTrue(labels)

    def test_the_menu_offers_no_scene_editing_on_a_satellite(self):
        import gui

        app = self.app()
        labels = menu_row(lambda: gui.ControlPanel(app).scene_menu(),
                          'All Off')[1]

        self.assertFalse([row for row in labels
                          if row.startswith(('Capture', 'Manage'))],
                         'editing offered on a satellite: %s' % labels)

    def test_the_device_menu_offers_no_edits_on_a_satellite(self):
        import gui

        app = self.app()
        device = Device('AA:BB', name='Master Lamp', lan=True)
        app._devices = [device]
        app.controller = RecordingController()
        labels = menu_row(lambda: gui.ControlPanel(app).device_menu(device),
                          'Show status')[1]

        self.assertFalse([row for row in labels
                          if row.startswith(('Rename', 'Forget', 'Disable',
                                             'Enable', 'Set local key'))],
                         'editing offered on a satellite: %s' % labels)

    def test_the_menu_offers_a_copy_rather_than_a_search_on_a_satellite(self):
        import gui

        app = self.app()
        app._devices = []
        labels = menu_row(lambda: gui.ControlPanel(app).main_menu(),
                          'Copy from the master')[1]

        self.assertFalse([row for row in labels
                          if row.startswith('Refresh devices')],
                         'a satellite offered a device search: %s' % labels)

    def test_the_command_menu_offers_no_learning_on_a_satellite(self):
        import gui

        app = self.app()
        device = Device('EE:FF', name='Hall RM', driver='broadlink')
        app._devices = [device]
        recorder = RecordingController()
        recorder.command_map = {'EE:FF': ['TV Power']}
        app.controller = recorder
        labels = menu_row(lambda: gui.ControlPanel(app).command_menu(device),
                          'TV Power')[1]

        self.assertIn('Test connection', labels)
        self.assertFalse([row for row in labels if row.startswith('Learn')],
                         'learning offered on a satellite: %s' % labels)

    def test_the_menu_offers_no_reracks_on_a_satellite(self):
        import gui

        app = self.app()
        app._devices = []
        labels = menu_row(lambda: gui.ControlPanel(app).main_menu(),
                          'Satellite')[1]

        self.assertFalse([row for row in labels if row.startswith('Rerack')],
                         'reracks offered on a satellite: %s' % labels)

    def test_the_menu_offers_reracks_on_the_master(self):
        import gui

        app = self.app(satellite=False)
        app._devices = []
        labels = menu_row(lambda: gui.ControlPanel(app).main_menu(),
                          'Reracks...')[1]

        self.assertFalse([row for row in labels if row.startswith('Satellite')])


class TestPlaybackService(unittest.TestCase):

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        import xbmc
        xbmc.Player.playing_video = False
        xbmc.Player.playing_audio = False
        xbmc.COND_VISIBILITY.clear()
        for name in ('addon_utils', 'paragon_home', 'service'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def test_the_remote_stays_off_unless_it_is_switched_on(self):
        import service

        svc = service.GoveeService()

        self.assertFalse(svc._apply_remote_settings())
        self.assertIsNone(svc._remote)

    def test_the_remote_starts_and_stops_with_its_setting(self):
        import service

        xbmcaddon.SETTINGS['remote_enabled'] = 'true'
        xbmcaddon.SETTINGS['remote_port'] = str(_free_port())
        xbmcaddon.SETTINGS['remote_pin'] = '424242'
        svc = service.GoveeService()

        try:
            self.assertTrue(svc._apply_remote_settings())
            self.assertTrue(svc._remote.running())

            xbmcaddon.SETTINGS['remote_enabled'] = 'false'
            self.assertFalse(svc._apply_remote_settings())
            self.assertIsNone(svc._remote)
        finally:
            if svc._remote is not None:
                svc._remote.stop()

    def test_an_unrelated_settings_change_does_not_restart_the_remote(self):
        """Restarting it would sign every phone in the house out for nothing."""
        import service

        xbmcaddon.SETTINGS['remote_enabled'] = 'true'
        xbmcaddon.SETTINGS['remote_port'] = str(_free_port())
        xbmcaddon.SETTINGS['remote_pin'] = '424242'
        svc = service.GoveeService()

        try:
            svc._apply_remote_settings()
            first = svc._remote

            xbmcaddon.SETTINGS['debug_logging'] = 'true'
            svc._apply_remote_settings()

            self.assertIs(svc._remote, first)
            self.assertTrue(svc._remote.running())

            # A new PIN is a different matter: it must sign everyone out.
            xbmcaddon.SETTINGS['remote_pin'] = '999999'
            svc._apply_remote_settings()

            self.assertIsNot(svc._remote, first)
            self.assertFalse(first.running())
        finally:
            if svc._remote is not None:
                svc._remote.stop()

    def test_a_settings_change_is_noted_rather_than_acted_on(self):
        """onSettingsChanged runs on Kodi's thread, not the loop's."""
        import service

        svc = service.GoveeService()
        svc._remote_stale = False

        svc.onSettingsChanged()

        self.assertTrue(svc._remote_stale)
        self.assertIsNone(svc._remote)

    def test_every_tick_drains_the_remote_queue(self):
        """Including the ticks inside a sequence pause -- that is the point."""
        import service

        svc = service.GoveeService()

        class StubRemote(object):
            def __init__(self):
                self.pumps = 0

            def pump(self, app, sleep_func=None, on_step=None):
                self.pumps += 1
                return 0

        stub = StubRemote()
        svc._remote = stub

        class StubApp(object):
            def __init__(self):
                self.reloads = 0

            @staticmethod
            def cycle_due():
                return False

            def reload_changed(self):
                # The pump asks the session what has changed underneath it
                # before draining the queue. A stub that does not answer is a
                # stub pretending to be a session it is not.
                self.reloads += 1
                return []

        app = StubApp()
        svc._app = app
        svc._tick()
        svc._tick()

        self.assertEqual(stub.pumps, 2)
        self.assertEqual(app.reloads, 2, 'never asked what had changed')

    def test_a_scheduled_sequence_stops_the_remote_starting_another(self):
        """Two sequences interleaving is the thing v2.22 went to lengths over."""
        import remote as remote_lib
        import service

        svc = service.GoveeService()
        server = remote_lib.RemoteServer(gate=remote_lib.Gate('424242', 'tok'))
        svc._remote = server
        seen = []

        class StubApp(object):
            @staticmethod
            def run_due_resumes(**kwargs):
                seen.append(server.sequence_running)
                return []

            @staticmethod
            def run_due_sequences(**kwargs):
                seen.append(server.sequence_running)
                return []

            @staticmethod
            def run_due_phases(**kwargs):
                seen.append(server.sequence_running)
                return []

        svc._app = StubApp()

        svc._check_sequences(now=10000.0)

        self.assertEqual(seen, [True, True, True])
        # And released afterwards, or the remote would refuse sequences for
        # the rest of the Kodi session.
        self.assertFalse(server.sequence_running)

    def test_a_pause_keeps_stepping_a_cycle(self):
        """An hour-long pause must not freeze everything else for an hour."""
        import service

        svc = service.GoveeService()
        ticks = []
        svc._tick = lambda: ticks.append(1)
        waits = []
        svc.waitForAbort = lambda seconds: waits.append(seconds) or False

        aborted = svc._pause(2.0)

        self.assertFalse(aborted)
        # Sliced, not one long block, with the loop's work done between.
        self.assertEqual(waits, [0.5, 0.5, 0.5, 0.5])
        self.assertEqual(len(ticks), 4)

    def test_a_pause_gives_up_promptly_when_kodi_is_closing(self):
        import service

        svc = service.GoveeService()
        svc._tick = lambda: None
        calls = []

        def closing(seconds):
            calls.append(seconds)
            return len(calls) >= 2

        svc.waitForAbort = closing

        self.assertTrue(svc._pause(3600))
        # Two slices, not two hours of them.
        self.assertEqual(len(calls), 2)

    def test_a_pause_is_counted_as_time_the_service_could_not_look(self):
        import service

        svc = service.GoveeService()
        svc._tick = lambda: None
        svc.waitForAbort = lambda seconds: False

        self.assertEqual(svc._blocked_for, 0.0)
        svc._pause(1.0)
        self.assertGreater(svc._blocked_for, 0.0)

    def test_time_spent_aborting_a_pause_still_counts(self):
        """The finally clause matters: an interrupted pause was still time."""
        import service

        svc = service.GoveeService()
        svc._tick = lambda: None
        svc.waitForAbort = lambda seconds: True

        svc._pause(3600)
        self.assertGreaterEqual(svc._blocked_for, 0.0)

    def test_content_filter_video_only(self):
        import xbmc
        import service

        xbmcaddon.SETTINGS['sync_content'] = '0'
        xbmc.Player.playing_audio = True
        self.assertFalse(service.GoveeService._content_allowed())

        xbmc.Player.playing_video = True
        self.assertTrue(service.GoveeService._content_allowed())

    def test_content_filter_video_and_music(self):
        import xbmc
        import service

        xbmcaddon.SETTINGS['sync_content'] = '1'
        xbmc.Player.playing_audio = True
        self.assertTrue(service.GoveeService._content_allowed())

    def test_content_filter_everything_needs_no_player(self):
        import service

        xbmcaddon.SETTINGS['sync_content'] = '2'
        self.assertTrue(service.GoveeService._content_allowed())

    def test_fullscreen_filter(self):
        import xbmc
        import service

        xbmcaddon.SETTINGS['sync_fullscreen_only'] = 'false'
        self.assertTrue(service.GoveeService._fullscreen_ok())

        xbmcaddon.SETTINGS['sync_fullscreen_only'] = 'true'
        self.assertFalse(service.GoveeService._fullscreen_ok())

        xbmc.COND_VISIBILITY['VideoPlayer.IsFullscreen'] = True
        self.assertTrue(service.GoveeService._fullscreen_ok())

    def test_stop_does_not_restore_when_we_never_dimmed(self):
        import service

        xbmcaddon.SETTINGS.update({'playback_sync': 'true',
                                   'scene_stopped': 'Lights Up'})
        svc = service.GoveeService()
        applied = []
        svc._app = type('App', (), {
            'apply_scene_by_name': lambda self, name, announce=True:
                applied.append(name) or True})()

        svc._we_dimmed = False
        svc.handle(service.EVENT_STOP)
        self.assertEqual(applied, [])

    def test_stop_restores_after_we_dimmed(self):
        import service

        xbmcaddon.SETTINGS.update({'playback_sync': 'true',
                                   'scene_stopped': 'Lights Up'})
        svc = service.GoveeService()
        applied = []
        svc._app = type('App', (), {
            'apply_scene_by_name': lambda self, name, announce=True:
                applied.append(name) or True})()

        svc._we_dimmed = True
        svc.handle(service.EVENT_STOP)
        self.assertEqual(applied, ['Lights Up'])
        self.assertFalse(svc._we_dimmed)

    def test_nothing_happens_while_sync_is_off(self):
        import service

        xbmcaddon.SETTINGS['playback_sync'] = 'false'
        svc = service.GoveeService()
        applied = []
        svc._app = type('App', (), {
            'apply_scene_by_name': lambda self, name, announce=True:
                applied.append(name) or True})()

        svc._we_dimmed = True
        svc.handle(service.EVENT_STOP)
        self.assertEqual(applied, [])

    def test_player_callbacks_only_queue(self):
        import service

        svc = service.GoveeService()
        svc.player.onPlayBackPaused()
        self.assertEqual(svc._pending, service.EVENT_PAUSE)
        svc.player.onPlayBackStopped()
        self.assertEqual(svc._pending, service.EVENT_STOP)

    def test_player_subclass_takes_no_constructor_arguments(self):
        """Kodi parses Player() arguments in the base type.

        Passing anything to the subclass constructor fails with
        "an integer is required" before the subclass __init__ runs, which is
        what crashed the service on Krypton. The service must construct the
        player bare and attach itself afterwards.
        """
        import service

        with self.assertRaises(TypeError):
            service.GoveePlayer(object())

        player = service.GoveePlayer()
        self.assertIsNone(player.service)

        svc = service.GoveeService()
        self.assertIs(svc.player.service, svc)

    def test_callbacks_are_inert_before_attach_and_after_detach(self):
        import service

        player = service.GoveePlayer()
        player.onPlayBackStarted()  # must not raise on a bare player

        svc = service.GoveeService()
        svc.player.onPlayBackStarted()
        self.assertEqual(svc._pending, service.EVENT_PLAY)

        svc._pending = None
        svc.player.service = None
        svc.player.onPlayBackStopped()
        self.assertIsNone(svc._pending)


class TestPalette(unittest.TestCase):
    """The colour speed dial: user-editable, persisted, order-sensitive."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'palette'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    def app(self):
        from paragon_home import ParagonHome
        return ParagonHome()

    def test_seeded_and_persisted_on_first_read(self):
        import palette as palette_lib

        app = self.app()
        self.assertIn('Paragon Purple', [e['name'] for e in app.palette])
        self.assertTrue(os.path.isfile(os.path.join(PROFILE, 'palette.json')))

        # A second session reads the same list back off disk.
        self.assertEqual([e['name'] for e in self.app().palette],
                         [e['name'] for e in palette_lib.default_palette()])

    def test_add_and_remove_round_trip_to_disk(self):
        app = self.app()
        before = len(app.palette)

        self.assertIsNotNone(app.save_color('Sunset', (255, 94, 20)))
        self.assertEqual(len(app.palette), before + 1)

        saved = json.load(open(os.path.join(PROFILE, 'palette.json')))
        self.assertIn({'name': 'Sunset', 'color': [255, 94, 20]}, saved)

        self.assertTrue(app.remove_color(app.color_by_name('Sunset')))
        self.assertIsNone(app.color_by_name('Sunset'))
        saved = json.load(open(os.path.join(PROFILE, 'palette.json')))
        self.assertNotIn('Sunset', [e['name'] for e in saved])

    def test_saving_an_existing_name_replaces_it_in_place(self):
        """Editing a colour must not shuffle the menu order."""
        app = self.app()
        index = [e['name'] for e in app.palette].index('Amber')

        app.save_color('Amber', (200, 100, 0))
        self.assertEqual([e['name'] for e in app.palette].index('Amber'),
                         index)
        self.assertEqual(app.color_by_name('Amber')['color'], [200, 100, 0])
        self.assertEqual(len([e for e in app.palette
                              if e['name'] == 'Amber']), 1)

    def test_name_lookup_is_case_insensitive(self):
        app = self.app()
        self.assertIsNotNone(app.color_by_name('  deep RED '))
        self.assertIsNone(app.color_by_name('nope'))

    def test_moving_reorders_and_persists(self):
        app = self.app()
        names = [e['name'] for e in app.palette]
        moved = app.move_color(2, -2)

        self.assertEqual(moved, 0)
        self.assertEqual(app.palette[0]['name'], names[2])
        saved = json.load(open(os.path.join(PROFILE, 'palette.json')))
        self.assertEqual(saved[0]['name'], names[2])

    def test_moving_past_the_ends_is_a_no_op(self):
        app = self.app()
        names = [e['name'] for e in app.palette]
        self.assertEqual(app.move_color(0, -1), 0)
        self.assertEqual(app.move_color(len(names) - 1, 1), len(names) - 1)
        self.assertEqual([e['name'] for e in app.palette], names)

    def test_a_hand_edited_file_degrades_rather_than_throwing(self):
        os.makedirs(PROFILE)
        handle = open(os.path.join(PROFILE, 'palette.json'), 'w')
        handle.write(json.dumps([
            {'name': 'Good', 'color': [10, 20, 30]},
            {'name': 'Bad colour', 'color': ['x', 2, 3]},
            {'name': '   '},
            'not a dict',
            {'name': 'good', 'color': [1, 2, 3]},      # duplicate name
        ]))
        handle.close()

        app = self.app()
        self.assertEqual([e['name'] for e in app.palette], ['Good'])

    def test_reset_restores_the_built_in_set(self):
        import palette as palette_lib

        app = self.app()
        app.save_color('Sunset', (255, 94, 20))
        app.reset_palette()

        self.assertEqual([e['name'] for e in app.palette],
                         [e['name'] for e in palette_lib.default_palette()])
        saved = json.load(open(os.path.join(PROFILE, 'palette.json')))
        self.assertNotIn('Sunset', [e['name'] for e in saved])

    def test_to_hex_formatting(self):
        import palette as palette_lib

        self.assertEqual(palette_lib.to_hex([255, 40, 150]), '#FF2896')
        self.assertEqual(palette_lib.to_hex([0, 0, 0]), '#000000')
        self.assertEqual(palette_lib.to_hex('nonsense'), '#FFFFFF')


# ---------------------------------------------------------------------------
# Diagnostics
#
# The whole point of this module is telling apart failures that look identical
# from the control panel, so each verdict gets its own case.
# ---------------------------------------------------------------------------

class TestDiagnostics(unittest.TestCase):

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'diagnostics'):
            if name in sys.modules:
                del sys.modules[name]

    def tearDown(self):
        clean_profile()

    @staticmethod
    def report(**overrides):
        base = {
            'addresses': ['192.168.1.50'], 'bind_address': '',
            'listen_port': 4002, 'bound': True, 'bind_error': None,
            'attempts': [('multicast via 192.168.1.50', None),
                         ('broadcast', None)],
            'raw_replies': [], 'devices': [],
        }
        base.update(overrides)
        return base

    def test_port_busy_is_named_as_such(self):
        import diagnostics

        report = self.report(bound=False, bind_error='port in use')
        self.assertEqual(diagnostics.classify(report),
                         diagnostics.CAUSE_PORT_BUSY)
        report['cause'] = diagnostics.CAUSE_PORT_BUSY
        text = diagnostics.summary(report)
        self.assertIn('Govee Desktop', text)

    def test_send_failure_is_distinguished_from_silence(self):
        import diagnostics

        report = self.report(attempts=[('multicast via eth0', 'no route'),
                                       ('broadcast', 'not permitted')])
        self.assertEqual(diagnostics.classify(report),
                         diagnostics.CAUSE_NO_SEND)
        report['cause'] = diagnostics.CAUSE_NO_SEND
        self.assertIn('no route', diagnostics.summary(report))

    def test_silence_suggests_model_support_firewall_and_lan_toggle(self):
        import diagnostics

        report = self.report()
        self.assertEqual(diagnostics.classify(report),
                         diagnostics.CAUSE_NO_REPLIES)
        report['cause'] = diagnostics.CAUSE_NO_REPLIES
        text = diagnostics.summary(report)
        self.assertIn('do not support the Govee LAN API', text)
        self.assertIn('firewall', text)
        self.assertIn('LAN Control', text)
        self.assertIn('192.168.1.50', text)

    def test_unparsed_replies_are_their_own_verdict(self):
        import diagnostics

        report = self.report(raw_replies=[('192.168.1.9', 'HTTP/1.1 200 OK')])
        self.assertEqual(diagnostics.classify(report),
                         diagnostics.CAUSE_UNPARSED)
        report['cause'] = diagnostics.CAUSE_UNPARSED
        self.assertIn('none was a Govee scan response',
                      diagnostics.summary(report))

    def test_success_lists_the_models_found(self):
        import diagnostics

        report = self.report(
            raw_replies=[('192.168.1.9', '{}')],
            devices=[{'device': 'AA:BB', 'sku': 'H6159', 'ip': '192.168.1.9'},
                     {'device': 'CC:DD', 'sku': 'H6104', 'ip': '192.168.1.10'}])
        self.assertEqual(diagnostics.classify(report), diagnostics.CAUSE_OK)
        report['cause'] = diagnostics.CAUSE_OK
        text = diagnostics.summary(report)
        self.assertIn('H6104', text)
        self.assertIn('H6159', text)

    def test_log_lines_carry_the_detail_needed_to_debug(self):
        import diagnostics

        report = self.report(
            raw_replies=[('192.168.1.9', 'garbage')],
            devices=[{'device': 'AA:BB', 'sku': 'H6159', 'ip': '192.168.1.9'}])
        report['mode'] = 'auto'
        report['api_key_set'] = False
        report['cause'] = diagnostics.CAUSE_OK

        text = '\n'.join(diagnostics.format_lines(report))
        self.assertIn('192.168.1.50', text)      # interfaces enumerated
        self.assertIn('Listening on UDP 4002', text)
        self.assertIn('garbage', text)           # raw reply preserved
        self.assertIn('H6159', text)
        self.assertIn('Verdict', text)

    def test_run_writes_to_the_log_and_returns_a_summary(self):
        import diagnostics
        import xbmc
        from paragon_home import ParagonHome

        app = ParagonHome()

        class StubLAN(object):
            def probe(self, timeout=4.0):
                return TestDiagnostics.report()

        # Reach through the Hub to the Govee driver: the LAN probe belongs to
        # that driver, not to the device layer as a whole.
        app.controller.driver('govee').lan = StubLAN()
        del xbmc.LOG_LINES[:]

        text, report = diagnostics.run(app)
        self.assertEqual(report['cause'], diagnostics.CAUSE_NO_REPLIES)
        self.assertIn('nothing answered', text)
        logged = '\n'.join(message for _level, message in xbmc.LOG_LINES)
        self.assertIn('Paragon Home LAN diagnostics', logged)


class TestStatusRoundTrip(unittest.TestCase):
    """Does this model report back what it was set to?

    Capture, Toggle and Show status all trust devStatus. When a model reports
    a fixed or long-stale payload, all three are quietly wrong, and no single
    capture can tell that apart from a light something else had set.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'diagnostics'):
            if name in sys.modules:
                del sys.modules[name]

        from paragon_home import ParagonHome
        self.app = ParagonHome()
        self.device = Device('AA:BB', name='Lamp', model='H6008', lan=True,
                             ip='10.0.0.11')
        self.app._devices = [self.device]

    def tearDown(self):
        clean_profile()

    def _controller(self, readback):
        recorder = RecordingController()
        states = [{'power': 'on', 'brightness': 1, 'colorTem': 3800,
                   'color': {'r': 0, 'g': 0, 'b': 0}}, readback]

        def get_state(device):
            return states.pop(0) if states else readback

        recorder.get_state = get_state
        self.app.controller = recorder
        return recorder

    def test_a_bulb_that_reports_the_probe_back_is_trustworthy(self):
        import diagnostics

        self._controller({'power': 'on', 'brightness': 40, 'colorTem': 0,
                          'color': {'r': 255, 'g': 0, 'b': 255}})
        report = diagnostics.verify_status(self.app, self.device,
                                           sleep_func=lambda _s: None)

        self.assertEqual(report['verdict'], diagnostics.VERDICT_TRACKS)
        self.assertIn('reports back what it was set to',
                      diagnostics.verify_summary(report))

    def test_a_bulb_stuck_on_a_stale_payload_is_called_out(self):
        import diagnostics

        # The real H6008 behaviour under investigation: set to magenta, still
        # reporting 0,0,0 at 3800K.
        self._controller({'power': 'on', 'brightness': 1, 'colorTem': 3800,
                          'color': {'r': 0, 'g': 0, 'b': 0}})
        report = diagnostics.verify_status(self.app, self.device,
                                           sleep_func=lambda _s: None)

        self.assertEqual(report['verdict'], diagnostics.VERDICT_STALE)
        text = diagnostics.verify_summary(report)
        self.assertIn('did NOT report back', text)
        self.assertIn('Capture cannot work', text)

    def test_no_readback_is_its_own_verdict(self):
        import diagnostics

        self._controller(None)
        report = diagnostics.verify_status(self.app, self.device,
                                           sleep_func=lambda _s: None)
        self.assertEqual(report['verdict'], diagnostics.VERDICT_NO_READBACK)
        self.assertIn('4002', diagnostics.verify_summary(report))

    def test_a_bulb_that_cannot_be_driven_is_distinguished(self):
        import diagnostics

        recorder = RecordingController(fail_on={'AA:BB'})
        recorder.get_state = lambda device: None
        self.app.controller = recorder

        report = diagnostics.verify_status(self.app, self.device,
                                           sleep_func=lambda _s: None)
        self.assertEqual(report['verdict'],
                         diagnostics.VERDICT_CONTROL_FAILED)
        self.assertIn('Could not drive', diagnostics.verify_summary(report))

    def test_probe_avoids_the_colour_the_bulb_already_shows(self):
        """Probing with the current colour could not tell stale from correct."""
        import diagnostics

        already = {'power': 'on', 'brightness': 40, 'colorTem': 0,
                   'color': {'r': 255, 'g': 0, 'b': 255}}
        recorder = RecordingController()
        recorder.get_state = lambda device: already
        self.app.controller = recorder

        report = diagnostics.verify_status(self.app, self.device,
                                           sleep_func=lambda _s: None)
        self.assertEqual(report['probe'], diagnostics.PROBE_ALT)

    def test_the_bulb_is_put_back_after_the_probe(self):
        import diagnostics

        recorder = self._controller(
            {'power': 'on', 'brightness': 40, 'colorTem': 0,
             'color': {'r': 255, 'g': 0, 'b': 255}})
        diagnostics.verify_status(self.app, self.device,
                                  sleep_func=lambda _s: None)

        # Last colour-ish command should restore the original 3800K white,
        # not leave the bulb sitting on the probe colour.
        temps = [c for c in recorder.calls if c[0] == 'temp']
        self.assertTrue(temps, 'bulb was not restored')
        self.assertEqual(temps[-1][2], 3800)


# ---------------------------------------------------------------------------
# Control panel menu walks
#
# The menus are built by appending to a list and then indexing back into it,
# which is exactly the kind of arithmetic that silently drifts when an entry is
# added. These walk the real menus with scripted dialog answers.
# ---------------------------------------------------------------------------

class TestControlPanel(unittest.TestCase):

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'gui'):
            if name in sys.modules:
                del sys.modules[name]

        from paragon_home import ParagonHome
        self.app = ParagonHome()
        self.recorder = RecordingController()
        self.app._devices = [Device('AA:BB', name='Lamp', lan=True,
                                    ip='10.0.0.2')]
        self.app.controller = self.recorder

    def tearDown(self):
        clean_profile()

    def panel(self):
        import gui
        return gui.ControlPanel(self.app)

    def driver_row(self, prefix='Govee'):
        return menu_row(self.panel().main_menu, prefix)[0]

    def test_the_main_menu_lists_a_row_per_kind_of_device(self):
        """One row per driver, not one row per device."""
        self.app._devices = [
            Device('AA:BB', name='Lamp', driver='govee', lan=True),
            Device('CC:DD', name='Plug', driver='tuya', lan=True),
            Device('EE:FF', name='Blaster', driver='broadlink', lan=True),
        ]

        _row, labels = menu_row(self.panel().main_menu, 'Govee')

        self.assertEqual(labels[:3],
                         ['Govee (1)', 'Broadlink (1)', 'Tuya (1)'])
        self.assertNotIn('Lamp', labels)

    def test_a_driver_with_nothing_found_is_not_offered(self):
        """A dead row is worse than no row; the search lives above this."""
        _row, labels = menu_row(self.panel().main_menu, 'Govee')

        self.assertNotIn('Tuya (0)', labels)
        self.assertIn('Diagnose device search...', labels)

    def test_main_menu_group_then_on(self):
        # Govee, then "All Govee", then "On".
        xbmcgui.SELECT_QUEUE.extend([self.driver_row(), 0, 1])
        self.panel().run()
        self.assertEqual(self.recorder.calls, [('turn', 'AA:BB', True)])

    def test_main_menu_device_row_selects_that_device(self):
        self.app._devices.append(Device('CC:DD', name='Strip', lan=True,
                                        ip='10.0.0.3'))
        # Govee, then 0 = All Govee, 1 = first device, 2 = second device.
        xbmcgui.SELECT_QUEUE.extend([self.driver_row(), 2, 2])
        self.panel().run()
        self.assertEqual(self.recorder.calls, [('turn', 'CC:DD', False)])

    def test_every_control_row_does_what_its_label_says(self):
        """Walk each row by label and assert the command that came out."""
        expected = {
            'On': [('turn', 'AA:BB', True)],
            'Off': [('turn', 'AA:BB', False)],
            'Toggle': [('turn', 'AA:BB', True)],  # no state readable -> on
        }
        self.recorder.get_state = lambda d: None

        # Discover the row order the same way the user sees it.
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().control_menu(None, 'All Lights')
        labels = xbmcgui.SELECT_CALLS[-1][1]

        for label, want in expected.items():
            del self.recorder.calls[:]
            xbmcgui.reset()
            xbmcgui.SELECT_QUEUE.extend([labels.index(label)])
            self.panel().control_menu(None, 'All Lights')
            self.assertEqual(self.recorder.calls, want,
                             'row "%s" did not do what it says' % label)

    def test_status_row_is_only_offered_for_a_single_device(self):
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().control_menu(None, 'All Lights')
        self.assertNotIn('Show status', xbmcgui.SELECT_CALLS[-1][1])

        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().control_menu([self.app.devices[0]], 'Lamp')
        self.assertIn('Show status', xbmcgui.SELECT_CALLS[-1][1])

    def test_a_plug_is_not_offered_brightness_or_colour(self):
        """The point of sorting by driver: only what the device can do."""
        plug = Device('wp9abc#1', name='Office Plug', driver='tuya', lan=True)
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']

        _row, labels = menu_row(
            lambda: self.panel().control_menu([plug], 'Office Plug'), 'Toggle')

        self.assertEqual(labels, ['Toggle', 'On', 'Off', 'Show status'])

    def test_a_blaster_opens_its_codes_rather_than_a_light_menu(self):
        """A blaster has no brightness to offer and no colour to apologise for."""
        blaster = Device('EE:FF', name='Bedroom RM', driver='broadlink',
                         lan=True)
        self.app._devices = [blaster]
        self.recorder.caps = ['commands']
        self.recorder.commands = lambda device: ['TV power']

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().device_menu(blaster)

        heading, labels = xbmcgui.SELECT_CALLS[-1]
        self.assertIn('TV power', labels)
        self.assertNotIn('Brightness...', labels)

    def test_a_driver_of_blasters_offers_no_all_row(self):
        """There is nothing to switch as a group, so the row is absent."""
        self.app._devices = [
            Device('EE:FF', name='Bedroom RM', driver='broadlink', lan=True)]
        self.recorder.caps = ['commands']

        _row, labels = menu_row(
            lambda: self.panel().driver_menu('broadlink'), 'Bedroom RM')

        # No [LAN] tag: a blaster has no other way to be reached.
        self.assertEqual(labels[0], 'Bedroom RM')
        self.assertTrue(labels[-1].startswith('Manage Broadlink devices'))

    def test_a_bulb_keeps_every_row_it_had(self):
        """The filtering must not quietly cost the Govee menu anything."""
        _row, labels = menu_row(
            lambda: self.panel().control_menu(
                [self.app.devices[0]], 'Lamp'), 'Toggle')

        self.assertEqual(labels,
                         ['Toggle', 'On', 'Off', 'Brightness...', 'Colour...',
                          'Colour temperature...', 'Show status',
                          'Check status reporting...'])

    def test_managing_from_a_driver_menu_shows_only_that_driver(self):
        self.app._devices = [
            Device('AA:BB', name='Lamp', driver='govee', lan=True),
            Device('CC:DD', name='Plug', driver='tuya', lan=True),
        ]
        # A plug has no colour, so the light-by-light naming walkthrough has
        # nothing to light up and should not be offered.
        self.recorder.caps = ['power', 'state']

        _row, labels = menu_row(
            lambda: self.panel().manage_devices('tuya'), '[x] Plug')

        self.assertEqual(len(labels), 1)
        self.assertNotIn('Name lights one by one...', labels)

    def test_managing_govee_still_offers_the_naming_walkthrough(self):
        _row, labels = menu_row(
            lambda: self.panel().manage_devices('govee'), 'Name lights')

        self.assertEqual(labels[0], 'Name lights one by one...')

    def test_a_plug_row_is_not_tagged_with_a_transport_it_cannot_choose(self):
        plug = Device('wp9abc#1', name='Office Plug', driver='tuya', lan=True)
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']

        _row, labels = menu_row(
            lambda: self.panel().driver_menu('tuya'), 'Office Plug')

        self.assertIn('Office Plug', labels)
        self.assertNotIn('Office Plug  [LAN]', labels)

    def test_a_govee_row_still_says_how_it_is_reached(self):
        """Where there is a genuine choice, the tag earns its place."""
        self.app._devices = [Device('AA:BB', name='Lamp', driver='govee',
                                    lan=True, cloud=True)]

        _row, labels = menu_row(
            lambda: self.panel().driver_menu('govee'), 'Lamp')

        self.assertIn('Lamp  [LAN+CLOUD]', labels)

    def test_an_unreadable_plug_is_explained_in_its_own_terms(self):
        """Not Govee's. A Kasa plug has never heard of UDP 4002."""
        plug = Device('8006KLAP', name='Christmas Tree', driver='kasa',
                      lan=True, ip='10.0.0.31')
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']
        self.recorder.get_state = lambda d: None
        self.app.test_device = lambda d: (False, 'It needs your TP-Link '
                                                 'account. Settings -> Kasa.')

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().show_status(plug)

        text = xbmcgui.OK_DIALOGS[-1][1]
        self.assertIn('TP-Link account', text)
        self.assertNotIn('4002', text)

    def test_a_govee_bulb_keeps_the_explanation_that_fits_it(self):
        """Govee is the one driver with no connection test and a busy port."""
        from devices import ControlError as _Error

        bulb = self.app.devices[0]
        self.recorder.get_state = lambda d: None

        def no_test(device):
            raise _Error('%s cannot be tested' % device.name)
        self.app.test_device = no_test

        self.panel().show_status(bulb)

        self.assertIn('4002', xbmcgui.OK_DIALOGS[-1][1])

    def test_a_plug_is_offered_a_connection_test_not_a_flash(self):
        plug = Device('8006KLAP', name='Christmas Tree', driver='kasa',
                      lan=True, ip='10.0.0.31')
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']

        class _Kasa(object):
            def test_connection(self, device):
                return True, 'ok'
        self.recorder.driver_for = lambda device: _Kasa()

        _row, labels = menu_row(lambda: self.panel()._edit_device(plug),
                                'Rename')

        self.assertIn('Test connection', labels)
        self.assertNotIn('Identify (flash this light)', labels)

    def _sequence_app(self):
        by_driver = {'govee': ['power', 'brightness', 'color', 'color_temp',
                               'state'],
                     'tuya': ['power', 'state'],
                     'broadlink': ['commands']}
        self.recorder.capabilities = lambda d: set(by_driver[d.driver])
        self.recorder.commands = lambda device: ['TV power', 'Volume up']
        self.app._devices = [
            Device('AA:BB', name='Back Office Left Low', driver='govee',
                   lan=True),
            Device('WP9ABC#ALL', name='Office Plug All outlets',
                   driver='tuya', lan=True, native_id='wp9abc'),
            Device('EE:FF', name='Bedroom Broadlink', driver='broadlink',
                   lan=True),
        ]
        self.app._scenes = [scene_lib.make_scene('Warshade',
                                                 targets=['AA:BB'])]

    def test_the_main_menu_offers_sequences(self):
        _row, labels = menu_row(self.panel().main_menu, 'Sequences')

        self.assertIn('Sequences...', labels)

    def test_a_sequence_is_built_through_three_choices_per_step(self):
        """Driver, then which one, then what it does -- as spoken aloud."""
        import sequences as sequence_lib

        self._sequence_app()
        self.app._sequences = [sequence_lib.make_sequence('Wind Down')]
        panel = self.panel()

        # Step 1 -- Scene, Warshade.
        kinds = menu_row(lambda: panel.edit_step(self.app.sequences[0], 0),
                         'Scene')[1]
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Scene'), 0])
        panel.edit_step(self.app.sequences[0], 0)

        # Step 2 -- Tuya, the plug, On.
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Tuya'), 1, 0])
        panel.edit_step(self.app.sequences[0], 1)

        # Step 3 -- Broadlink, the blaster, TV power.
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Broadlink'), 1, 0])
        panel.edit_step(self.app.sequences[0], 2)

        steps = self.app.sequences[0]['steps']
        self.assertEqual(
            [sequence_lib.describe_step(s) for s in steps[:3]],
            ['Scene: Warshade', 'WP9ABC#ALL: On', 'EE:FF: TV power'])
        self.assertEqual(steps[2]['kind'], 'command')

    def test_the_editor_shows_all_fifteen_slots_including_the_empty_ones(self):
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade'}])
        self.app._sequences = [sequence]

        _row, labels = menu_row(lambda: self.panel().edit_sequence(sequence),
                                ' 1.')

        slots = [l for l in labels if l[:3].strip().rstrip('.').isdigit()]
        self.assertEqual(len(slots), 15)
        self.assertIn('Scene: Warshade', slots[0])
        self.assertIn('Empty', slots[1])

    def test_the_editor_offers_reordering_once_there_are_two_steps(self):
        import sequences as sequence_lib

        self._sequence_app()
        one = sequence_lib.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade'}])
        two = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#ALL',
             'action': 'off'}])
        self.app._sequences = [one, two]
        panel = self.panel()

        alone = menu_row(lambda: panel.edit_sequence(one), 'Runs:')[1]
        xbmcgui.reset()
        pair = menu_row(lambda: panel.edit_sequence(two), 'Runs:')[1]

        self.assertNotIn('Reorder steps...', alone)
        self.assertIn('Reorder steps...', pair)

    def test_a_step_can_be_sent_to_another_slot_from_the_editor(self):
        """Three steps, and the third one wanted first."""
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#ALL',
             'action': 'off'},
            {'kind': 'command', 'driver': 'broadlink', 'target': 'EE:FF',
             'action': 'TV power'}])
        self.app._sequences = [sequence]
        panel = self.panel()

        # Reorder steps -> pick slot 3 -> move it to slot 1 -> back out.
        rows = menu_row(lambda: panel.edit_sequence(sequence),
                        'Reorder steps...')
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([2, 0, -1])
        panel.reorder_steps(sequence)

        self.assertEqual(
            [sequence_lib.describe_step(step)
             for step in sequence_lib.filled_steps(sequence)],
            ['EE:FF: TV power', 'Scene: Warshade', 'WP9ABC#ALL: Off'])
        self.assertEqual(rows[1].count('Reorder steps...'), 1)

    def test_a_reordered_sequence_is_saved_not_just_shown(self):
        """It has to survive the menu closing, or it did not happen."""
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'}])
        self.app._sequences = [sequence]

        xbmcgui.SELECT_QUEUE.extend([1, 0, -1])
        self.panel().reorder_steps(sequence)

        saved = self.app.sequence_by_name('Bedtime')['steps']
        self.assertEqual([step['target'] for step in saved[:2]],
                         ['Second', 'Warshade'])

    def test_the_move_screen_marks_the_step_being_moved(self):
        """Picking a destination among fifteen identical-looking rows needs
        the one you are holding to be obvious."""
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'}])
        self.app._sequences = [sequence]

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel()._move_step(sequence, 1)
        labels = xbmcgui.SELECT_CALLS[-1][1]

        self.assertIn('moving this', labels[1])
        self.assertNotIn('moving this', labels[0])
        self.assertEqual(len(labels), 15)

    def test_backing_out_of_the_move_screen_changes_nothing(self):
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'}])
        self.app._sequences = [sequence]

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel()._move_step(sequence, 0)

        self.assertEqual([step['target'] for step in sequence['steps'][:2]],
                         ['Warshade', 'Second'])

    def test_an_empty_slot_cannot_be_moved(self):
        """Moving a blank somewhere else only renumbers the blanks."""
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'}])
        self.app._sequences = [sequence]

        # Slot 5 is empty. Offered the reorder screen, it is refused and the
        # screen comes back rather than the sequence being rearranged.
        xbmcgui.SELECT_QUEUE.extend([4, -1])
        self.panel().reorder_steps(sequence)

        self.assertEqual([step['target'] for step in sequence['steps'][:2]],
                         ['Warshade', 'Second'])

    def test_the_step_menu_offers_a_move_only_on_a_filled_slot(self):
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'}])
        self.app._sequences = [sequence]
        panel = self.panel()

        filled = menu_row(lambda: panel.edit_step(sequence, 0), 'Scene')[1]
        xbmcgui.reset()
        blank = menu_row(lambda: panel.edit_step(sequence, 6), 'Scene')[1]

        self.assertIn('Move this step...', filled)
        self.assertNotIn('Move this step...', blank)

    def test_moving_a_step_from_its_own_menu_reorders_the_sequence(self):
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Bedtime', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'scene', 'target': 'Second'},
            {'kind': 'scene', 'target': 'Third'}])
        self.app._sequences = [sequence]
        panel = self.panel()

        kinds = menu_row(lambda: panel.edit_step(sequence, 0), 'Scene')[1]
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Move this step...'), 2])
        panel.edit_step(sequence, 0)

        self.assertEqual([step['target'] for step in sequence['steps'][:3]],
                         ['Second', 'Third', 'Warshade'])

    def test_clearing_a_step_empties_that_slot_and_no_other(self):
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade'},
            {'kind': 'power', 'driver': 'tuya', 'target': 'WP9ABC#ALL',
             'action': 'on'}])
        self.app._sequences = [sequence]
        panel = self.panel()

        kinds = menu_row(lambda: panel.edit_step(sequence, 0), 'Scene')[1]
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Clear this step')])
        panel.edit_step(sequence, 0)

        self.assertEqual(sequence['steps'][0]['kind'], 'none')
        self.assertEqual(sequence['steps'][1]['action'], 'on')

    def _rm(self):
        """A blaster whose driver records the radio calls made to it."""
        calls = []

        class Emitter(object):
            found_after = 0
            code = '2600abcd'
            sweep_raises = None

            def start_rf_sweep(self, device):
                calls.append('sweep')
                if self.sweep_raises:
                    raise ControlError(self.sweep_raises)
                return True

            def rf_frequency_found(self, device):
                calls.append('check')
                if self.found_after > 0:
                    self.found_after -= 1
                    return False
                return True

            takes_frequency = True

            def start_rf_capture(self, device, frequency=None):
                if frequency is None:
                    calls.append('capture')
                    return True
                calls.append('capture@%g' % frequency)
                return self.takes_frequency

            def cancel_rf_sweep(self, device):
                calls.append('cancel')
                return True

            def collect_learned(self, device):
                calls.append('collect')
                return self.code

            def save_command(self, device, name, code):
                calls.append('save:%s' % name)
                return True

        emitter = Emitter()
        self.app._emitter = lambda device: emitter
        device = Device('EE:FF', name='Hall RM', driver='broadlink')
        self.app._devices = [device]
        return device, emitter, calls

    def rf_index(self, prefix):
        """Index of a row on the "how should the frequency be found?" question.

        Clears the queues as it probes, so call it before queuing anything
        the test itself needs.
        """
        xbmcgui.SELECT_QUEUE.append(-1)
        self.panel()._ask_rf_frequency()
        labels = xbmcgui.SELECT_CALLS[-1][1]
        xbmcgui.reset()
        matches = [i for i, label in enumerate(labels)
                   if label.startswith(prefix)]
        assert matches, 'no row starting "%s" among %r' % (prefix, labels)
        return matches[0]

    def rf_row(self, prefix):
        """Answer that question with the row called `prefix`."""
        xbmcgui.SELECT_QUEUE.append(self.rf_index(prefix))

    def test_learning_an_rf_command_sweeps_then_captures(self):
        """Two passes: find the frequency, then listen on it."""
        device, _emitter, calls = self._rm()

        self.rf_row('Sweep')
        xbmcgui.INPUT_QUEUE.append('Blinds Open')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls,
                         ['sweep', 'check', 'capture', 'collect',
                          'save:Blinds Open'])

    def test_the_sweep_is_polled_until_it_locks_on(self):
        device, emitter, calls = self._rm()
        self.rf_row('Sweep')
        emitter.found_after = 3

        xbmcgui.INPUT_QUEUE.append('Blinds Shut')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls.count('check'), 4)
        self.assertIn('save:Blinds Shut', calls)

    def test_a_sweep_that_never_locks_on_is_cancelled(self):
        """A blaster left sweeping stays deaf, so the next ordinary command
        would look broken rather than the learn looking failed."""
        device, emitter, calls = self._rm()
        self.rf_row('Sweep')
        emitter.found_after = 10 ** 6      # never

        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertIn('cancel', calls)
        self.assertNotIn('capture', calls)
        self.assertFalse([c for c in calls if c.startswith('save:')])

    def test_a_frequency_found_but_no_code_is_cancelled_too(self):
        device, emitter, calls = self._rm()
        self.rf_row('Sweep')
        emitter.code = None

        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertIn('capture', calls)
        self.assertIn('cancel', calls)
        self.assertFalse([c for c in calls if c.startswith('save:')])

    def test_naming_nothing_cancels_rather_than_saving(self):
        device, _emitter, calls = self._rm()

        self.rf_row('Sweep')
        xbmcgui.INPUT_QUEUE.append('')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertIn('cancel', calls)
        self.assertFalse([c for c in calls if c.startswith('save:')])

    def test_a_blaster_with_no_radio_says_so_and_stops(self):
        device, emitter, calls = self._rm()
        self.rf_row('Sweep')
        emitter.sweep_raises = ('Hall RM would not start an RF sweep. Only '
                                'the Pro blasters have a radio')

        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls, ['sweep'])

    def test_the_command_menu_offers_both_kinds_of_learning(self):
        device, _emitter, _calls = self._rm()
        self.app.controller.commands = lambda d: ['TV Power', 'Volume Up']

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().command_menu(device)
        labels = xbmcgui.SELECT_CALLS[-1][1]

        self.assertEqual(labels[:2], ['TV Power', 'Volume Up'])
        self.assertIn('Learn a new command...', labels)
        self.assertIn('Learn an RF command...', labels)
        self.assertIn('Test connection', labels)


    # -- giving it the frequency instead of sweeping -----------------------

    def test_a_known_frequency_skips_the_sweep(self):
        """The sweep is the pass that needs the button held down.

        A shade remote has its frequency printed on the back, so being able
        to say 433.92 turns a hold-then-press into one press.
        """
        device, _emitter, calls = self._rm()

        self.rf_row('433.92')
        xbmcgui.INPUT_QUEUE.append('Shade Open')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls, ['capture@433.92', 'collect',
                                 'save:Shade Open'])
        self.assertNotIn('sweep', calls)

    def test_315_is_offered_too(self):
        device, _emitter, calls = self._rm()

        self.rf_row('315')
        xbmcgui.INPUT_QUEUE.append('Garage')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertIn('capture@315', calls)

    def test_a_frequency_can_be_typed(self):
        device, _emitter, calls = self._rm()

        self.rf_row('Type the frequency')
        xbmcgui.INPUT_QUEUE.extend(['868.35', 'Awning'])
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertIn('capture@868.35', calls)

    def test_nonsense_and_out_of_range_frequencies_are_refused(self):
        """The guard is for a slip of the keyboard, not for unusual remotes.

        433920 is the same frequency in kilohertz, which is the mistake worth
        catching -- it would otherwise be sent as 433 gigahertz.
        """
        for typed in ('433920', '0.43392', 'four thirty three', ''):
            device, _emitter, calls = self._rm()
            self.rf_row('Type the frequency')
            xbmcgui.INPUT_QUEUE.append(typed)

            self.panel().learn_rf_command(device, sleep_func=lambda s: None)

            self.assertEqual(calls, [], '%r should have been refused' % typed)

    def test_backing_out_of_the_question_sends_nothing(self):
        device, _emitter, calls = self._rm()

        xbmcgui.SELECT_QUEUE.append(-1)
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls, [])

    def test_a_blaster_that_will_not_take_one_falls_back_to_sweeping(self):
        """An older Pro answers the bare form only, and sweeping still works.

        Reported once and carried on with, rather than making the user start
        again from the menu.
        """
        device, emitter, calls = self._rm()
        emitter.takes_frequency = False

        self.rf_row('433.92')
        xbmcgui.INPUT_QUEUE.append('Shade Open')
        self.panel().learn_rf_command(device, sleep_func=lambda s: None)

        self.assertEqual(calls, ['capture@433.92', 'sweep', 'check',
                                 'capture', 'collect', 'save:Shade Open'])
        self.assertTrue(any('Sweeping for it' in message
                            for _heading, message in xbmcgui.NOTIFICATIONS))

    def test_the_menu_rows_after_the_codes_do_what_they_say(self):
        """They used to be found by subtracting from the code count, and
        every version of that broke the first time a row was added."""
        device, _emitter, calls = self._rm()
        self.app.controller.commands = lambda d: ['TV Power', 'Volume Up']

        sweep = self.rf_index('Sweep')

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().command_menu(device)
        labels = list(xbmcgui.SELECT_CALLS[-1][1])
        xbmcgui.reset()

        row = labels.index('Learn an RF command...')
        xbmcgui.INPUT_QUEUE.append('Blinds Open')
        xbmcgui.SELECT_QUEUE.extend([row, sweep, -1])
        self.panel().command_menu(device)

        self.assertIn('save:Blinds Open', calls)

    def test_the_scene_editor_offers_a_separate_backlight_brightness(self):
        """Its own row, beside the lightbar one, since the backlight has the
        same problem from the other end."""
        panel = self.panel()
        self.app._scenes = [scene_lib.make_scene('Warshade')]

        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.edit_scene(0)
        labels = xbmcgui.SELECT_CALLS[-1][1]

        self.assertTrue(
            any(l.startswith('Backlight brightness:') for l in labels),
            'no backlight row among %r' % labels)
        self.assertTrue(
            any(l.startswith('Lightbar brightness:') for l in labels))

    def test_setting_a_backlight_brightness_sticks_and_can_be_cleared(self):
        import gui

        panel = self.panel()
        self.app._scenes = [scene_lib.make_scene('Warshade')]
        scene = self.app.scenes[0]
        self.assertIsNone(scene['backlight_brightness'])

        # Row 1 is the first preset, so it sets BRIGHTNESS_STEPS[0].
        xbmcgui.SELECT_QUEUE.extend([1])
        panel._edit_backlight_brightness(scene)
        self.assertEqual(scene['backlight_brightness'],
                         gui.BRIGHTNESS_STEPS[0])

        # Row 0 is "Same as the scene brightness", which clears it again.
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([0])
        panel._edit_backlight_brightness(scene)
        self.assertIsNone(scene['backlight_brightness'])

    def test_a_pause_survives_the_step_being_changed(self):
        """The gap belongs to the slot, not to what happens to be in it."""
        import sequences as sequence_lib

        self._sequence_app()
        sequence = sequence_lib.make_sequence('Wind Down', [
            {'kind': 'scene', 'target': 'Warshade', 'pause': 12}])
        self.app._sequences = [sequence]
        panel = self.panel()

        kinds = menu_row(lambda: panel.edit_step(sequence, 0), 'Scene')[1]
        xbmcgui.SELECT_QUEUE.extend([kinds.index('Tuya'), 1, 1])
        panel.edit_step(sequence, 0)

        self.assertEqual(sequence['steps'][0]['action'], 'off')
        self.assertEqual(sequence['steps'][0]['pause'], 12)

    def test_a_new_sequence_will_not_take_a_name_already_used(self):
        import sequences as sequence_lib

        self._sequence_app()
        self.app._sequences = [sequence_lib.make_sequence('Wind Down')]

        xbmcgui.INPUT_QUEUE.append('wind down')
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().new_sequence()

        self.assertEqual(len(self.app.sequences), 1)
        self.assertIn('already a sequence', xbmcgui.OK_DIALOGS[-1][1])

    def test_the_scene_editor_says_which_all_it_means(self):
        """"All lights" was the old wording and stopped being true."""
        self.app._scenes = [
            scene_lib.make_scene('Warshade', mode=scene_lib.MODE_COLOR,
                                 color=[80, 0, 120]),
            scene_lib.make_scene('All Off', power=scene_lib.POWER_OFF),
        ]

        colour = menu_row(lambda: self.panel().edit_scene(0), 'Lights:')[1]
        xbmcgui.reset()
        plain = menu_row(lambda: self.panel().edit_scene(1), 'Lights:')[1]

        self.assertIn('Lights: all colour lights', colour)
        self.assertIn('Lights: all lights', plain)

    def _blaster_app(self):
        blaster = Device('EE:FF', name='Bedroom Broadlink', driver='broadlink',
                         lan=True)
        self.app._devices = [self.app.devices[0], blaster]
        self.recorder.capabilities = lambda d: set(
            ['commands'] if d.driver == 'broadlink'
            else ['power', 'brightness', 'color', 'color_temp', 'state'])
        self.recorder.commands = lambda d: ['AVR Power', 'TV power']
        return blaster

    def test_the_target_picker_leaves_out_a_blaster(self):
        """A scene can set nothing on it, so offering it does nothing."""
        blaster = self._blaster_app()
        scene = scene_lib.make_scene('All Off',
                                     power=scene_lib.POWER_OFF)
        self.app._scenes = [scene]

        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel()._edit_targets(scene)
        offered = xbmcgui.SELECT_CALLS[-1][1]

        self.assertFalse([row for row in offered if blaster.name in row],
                         'the blaster was offered: %s' % offered)
        self.assertTrue([row for row in offered
                         if self.app.devices[0].name in row])

    def test_the_scene_editor_offers_the_commands_a_scene_sends(self):
        """They worked in the engine all along; there was no way to add one."""
        self._blaster_app()
        self.app._scenes = [scene_lib.make_scene('Movie Night')]

        _row, labels = menu_row(lambda: self.panel().edit_scene(0),
                                'Commands to send')

        self.assertIn('Commands to send: none', labels)

    def test_a_command_is_added_by_picking_a_device_then_a_code(self):
        self._blaster_app()
        scene = scene_lib.make_scene('Movie Night')
        self.app._scenes = [scene]
        panel = self.panel()

        rows = menu_row(lambda: panel.edit_scene(0), 'Commands to send')[1]
        commands = [i for i, l in enumerate(rows)
                    if l.startswith('Commands to send')][0]
        # Commands, "Add a command...", the blaster, "AVR Power", back out,
        # then Save -- the editor works on a copy until then, on purpose.
        xbmcgui.SELECT_QUEUE.extend([commands, 0, 0, 0, -1,
                                     rows.index('Save')])
        panel.edit_scene(0)

        self.assertEqual(self.app.scenes[0]['actions'],
                         [{'device': 'EE:FF', 'command': 'AVR Power'}])

    def test_a_scene_command_fires_when_the_scene_is_applied(self):
        """The whole point of the row: it reaches the engine that existed."""
        blaster = self._blaster_app()
        scene = scene_lib.make_scene(
            'Movie Night', actions=[{'device': 'EE:FF',
                                     'command': 'AVR Power'}])

        fired, errors = scene_lib.fire_actions(
            self.recorder, scene_lib.normalise(scene),
            [self.app.devices[0], blaster])

        self.assertEqual((fired, errors), (1, []))
        self.assertEqual(self.recorder.calls,
                         [('command', 'EE:FF', 'AVR Power')])

    def test_leaving_the_editor_without_saving_changes_nothing(self):
        """The copy is deliberate: cancelling has to discard."""
        self._blaster_app()
        scene = scene_lib.normalise(scene_lib.make_scene('Movie Night'))
        self.app._scenes = [scene]
        panel = self.panel()

        rows = menu_row(lambda: panel.edit_scene(0), 'Commands to send')[1]
        commands = [i for i, l in enumerate(rows)
                    if l.startswith('Commands to send')][0]
        xbmcgui.SELECT_QUEUE.extend([commands, 0, 0, 0, -1, -1])
        panel.edit_scene(0)

        self.assertEqual(self.app.scenes[0]['actions'], [])

    def test_a_command_can_be_taken_off_a_scene_again(self):
        self._blaster_app()
        scene = scene_lib.normalise(scene_lib.make_scene(
            'Movie Night', actions=[{'device': 'EE:FF',
                                     'command': 'AVR Power'}]))
        self.app._scenes = [scene]
        panel = self.panel()

        rows = menu_row(lambda: panel.edit_scene(0), 'Commands to send')[1]
        commands = [i for i, l in enumerate(rows)
                    if l.startswith('Commands to send')][0]
        xbmcgui.YESNO_QUEUE.append(True)
        xbmcgui.SELECT_QUEUE.extend([commands, 0, -1, rows.index('Save')])
        panel.edit_scene(0)

        self.assertEqual(self.app.scenes[0]['actions'], [])

    def test_the_editor_says_when_nothing_can_send_a_command(self):
        self.app._scenes = [scene_lib.make_scene('Movie Night')]
        self.recorder.caps = ['power', 'color', 'state']
        panel = self.panel()

        row = menu_row(lambda: panel.edit_scene(0), 'Commands to send')[0]
        xbmcgui.SELECT_QUEUE.extend([row, -1])
        panel.edit_scene(0)

        self.assertTrue(any('sends commands' in message
                            for _heading, message in xbmcgui.NOTIFICATIONS))

    def test_every_scene_editor_row_survives_a_new_row_being_added(self):
        """Rows are looked up by label now, not counted.

        This editor grew a row four times and the numbering under it had to be
        re-counted by hand each time. It no longer can be.
        """
        self._blaster_app()
        self.app._scenes = [scene_lib.make_scene('Movie Night')]

        _row, labels = menu_row(lambda: self.panel().edit_scene(0), 'Name:')

        for expected in ('Name:', 'Power:', 'Brightness:', 'Appearance:',
                         'Lights:', 'Commands to send:', 'Cycle colours:',
                         'Test this scene', 'Save', 'Delete'):
            self.assertTrue(any(l.startswith(expected) for l in labels),
                            'lost the "%s" row' % expected)

    def test_any_switchable_device_gets_its_own_switch_rows(self):
        """Not only the drivers that need a key, which was Tuya alone."""
        plug = Device('8006ABCD', name='Christmas Tree', driver='kasa',
                      lan=True, ip='10.0.0.31')
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']

        class _Kasa(object):
            def test_connection(self, device):
                return True, 'ok'
        self.recorder.driver_for = lambda device: _Kasa()

        _row, labels = menu_row(lambda: self.panel()._edit_device(plug),
                                'Rename')

        self.assertIn('Switch on', labels)
        self.assertIn('Switch off', labels)

    def test_a_blaster_gets_no_switch_rows(self):
        blaster = Device('EE:FF', name='Bedroom RM', driver='broadlink',
                         lan=True)
        self.app._devices = [blaster]
        self.recorder.caps = ['commands']

        _row, labels = menu_row(lambda: self.panel()._edit_device(blaster),
                                'Rename')

        self.assertNotIn('Switch on', labels)

    def test_a_tuya_plug_is_offered_its_power_cut_setting(self):
        plug = Device('WP9ABC#ALL', name='Office Plug', driver='tuya',
                      lan=True, ip='10.0.0.99', native_id='wp9abc')
        self.app._devices = [plug]
        self.recorder.caps = ['power', 'state']

        class _Tuya(object):
            def set_local_key(self, device, key):
                return True

            def local_key(self, device):
                return '0123456789abcdef'

            def test_connection(self, device):
                return True, 'ok'

            def set_power_memory(self, device, value):
                return True
        self.recorder.driver_for = lambda device: _Tuya()

        _row, labels = menu_row(lambda: self.panel()._edit_device(plug),
                                'Rename')

        self.assertIn('After a power cut...', labels)

    def test_a_govee_bulb_is_not_offered_a_power_cut_setting(self):
        bulb = self.app.devices[0]

        _row, labels = menu_row(lambda: self.panel()._edit_device(bulb),
                                'Rename')

        self.assertNotIn('After a power cut...', labels)

    def _dawn(self):
        """A scene with something in every kind of field it can hold."""
        return scene_lib.normalise(scene_lib.make_scene(
            'Dawn', brightness=50, mode=scene_lib.MODE_COLOR,
            color=[255, 180, 90], targets=['AA:BB'],
            actions=[{'device': 'EE:FF', 'command': 'AVR Power'}]))

    def _duplicate(self, name):
        panel = self.panel()
        rows = menu_row(lambda: panel.edit_scene(0), 'Duplicate')[1]
        xbmcgui.INPUT_QUEUE.append(name)
        # Duplicate, then leave the editor the copy opens in.
        xbmcgui.SELECT_QUEUE.extend([rows.index('Duplicate...'), -1])
        panel.edit_scene(0)
        return self.app.scene_by_name(name)

    def test_a_scene_can_be_copied_under_a_new_name(self):
        """Dawn at 50%, copied to Dusk, ready to be turned down to 5%."""
        self.app._scenes = [self._dawn()]

        dusk = self._duplicate('Dusk')

        self.assertIsNotNone(dusk)
        self.assertEqual(dusk['brightness'], 50)
        self.assertEqual(dusk['color'], [255, 180, 90])
        self.assertEqual(dusk['targets'], ['AA:BB'])
        self.assertEqual(dusk['actions'],
                         [{'device': 'EE:FF', 'command': 'AVR Power'}])

    def test_the_original_is_left_exactly_as_it_was(self):
        self.app._scenes = [self._dawn()]
        before = json.dumps(self.app.scenes[0], sort_keys=True)

        self._duplicate('Dusk')

        self.assertEqual(json.dumps(self.app.scene_by_name('Dawn'),
                                    sort_keys=True), before)

    def test_changing_the_copy_does_not_change_the_original(self):
        """The shallow-copy trap: a scene holds lists and a per-device map."""
        self.app._scenes = [self._dawn()]

        dusk = self._duplicate('Dusk')
        dusk['brightness'] = 5
        dusk['targets'].append('CC:DD')
        dusk['color'][0] = 0
        dusk['actions'].append({'device': 'EE:FF', 'command': 'TV power'})

        dawn = self.app.scene_by_name('Dawn')
        self.assertEqual(dawn['brightness'], 50)
        self.assertEqual(dawn['targets'], ['AA:BB'])
        self.assertEqual(dawn['color'], [255, 180, 90])
        self.assertEqual(len(dawn['actions']), 1)

    def test_the_copy_carries_unsaved_changes_from_the_screen(self):
        """What is on screen is what "duplicate" means."""
        self.app._scenes = [self._dawn()]
        panel = self.panel()
        rows = menu_row(lambda: panel.edit_scene(0), 'Duplicate')[1]

        xbmcgui.INPUT_QUEUE.append('Dusk')
        # Power -> "Turn off", then Duplicate, then leave.
        xbmcgui.SELECT_QUEUE.extend([rows.index('Power: on'), 1,
                                     rows.index('Duplicate...'), -1])
        panel.edit_scene(0)

        self.assertEqual(self.app.scene_by_name('Dusk')['power'], 'off')
        # And Dawn keeps its own, because that edit was never saved.
        self.assertEqual(self.app.scene_by_name('Dawn')['power'], 'on')

    def test_the_suggested_name_is_the_next_free_number(self):
        self.app._scenes = [self._dawn()]
        taken = lambda n: scene_lib.find(self.app.scenes, n) is not None

        self.assertEqual(self.panel()._copy_name('Dawn', taken), 'Dawn 2')

        self.app._scenes.append(scene_lib.normalise(
            scene_lib.make_scene('Dawn 2')))
        self.assertEqual(self.panel()._copy_name('Dawn', taken), 'Dawn 3')

    def test_a_name_already_in_use_is_refused(self):
        self.app._scenes = [self._dawn(),
                            scene_lib.normalise(scene_lib.make_scene('Dusk'))]

        self._duplicate('dusk')

        self.assertEqual(len(self.app.scenes), 2)
        self.assertIn('already a scene', xbmcgui.OK_DIALOGS[-1][1])

    def test_backing_out_of_the_name_copies_nothing(self):
        self.app._scenes = [self._dawn()]
        panel = self.panel()
        rows = menu_row(lambda: panel.edit_scene(0), 'Duplicate')[1]

        xbmcgui.INPUT_QUEUE.append('')
        xbmcgui.SELECT_QUEUE.extend([rows.index('Duplicate...'), -1])
        panel.edit_scene(0)

        self.assertEqual(len(self.app.scenes), 1)

    def test_main_menu_shows_the_version(self):
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().run()

        heading, _labels = xbmcgui.SELECT_CALLS[-1]
        self.assertIn(xbmcaddon._INFO['version'], heading)

    def test_capture_is_reachable_through_the_scenes_menu(self):
        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200}}

        scenes_row = menu_row(self.panel().main_menu, 'Scenes')[0]
        capture_row = menu_row(self.panel().scene_menu, 'Capture')[0]

        xbmcgui.SELECT_QUEUE.extend([scenes_row, capture_row, -1])
        xbmcgui.INPUT_QUEUE.append('From The Menu')
        self.panel().main_menu()

        self.assertIsNotNone(self.app.scene_by_name('From The Menu'))

    def test_every_device_row_targets_its_own_light(self):
        """Guards against a loop-variable closure pointing all rows at one light."""
        self.app._devices = [
            Device('AA:BB', name='One', lan=True, ip='10.0.0.1'),
            Device('CC:DD', name='Two', lan=True, ip='10.0.0.2'),
            Device('EE:FF', name='Three', lan=True, ip='10.0.0.3'),
        ]

        driver = self.driver_row()
        _row, labels = menu_row(
            lambda: self.panel().driver_menu('govee'), 'All Govee')

        for device in self.app.devices:
            row = [i for i, label in enumerate(labels)
                   if label.startswith(device.name)][0]
            del self.recorder.calls[:]
            xbmcgui.reset()
            # Govee, the device row, then "Off" inside the control menu.
            xbmcgui.SELECT_QUEUE.extend([driver, row, 2])
            self.panel().main_menu()
            self.assertEqual(self.recorder.calls,
                             [('turn', device.device_id, False)],
                             'row for %s drove the wrong light' % device.name)

    def test_brightness_preset_index_maps_to_the_shown_percentage(self):
        import gui

        # BRIGHTNESS_STEPS[3] is 30%, and the label at that index says "30%".
        self.assertEqual(gui.BRIGHTNESS_STEPS[3], 30)
        xbmcgui.SELECT_QUEUE.extend([3])
        self.panel().brightness_menu(None, 'All Lights')
        self.assertEqual(self.recorder.calls, [('brightness', 'AA:BB', 30)])

    def test_brightness_custom_entry_is_clamped(self):
        import gui

        xbmcgui.SELECT_QUEUE.extend([len(gui.BRIGHTNESS_STEPS)])
        xbmcgui.INPUT_QUEUE.append('250')
        self.panel().brightness_menu(None, 'All Lights')
        self.assertEqual(self.recorder.calls, [('brightness', 'AA:BB', 100)])

    def test_colour_row_matches_its_label(self):
        panel = self.panel()
        index = palette_row(panel, 'Paragon Purple')
        expected = tuple(panel.app.palette[index]['color'])

        xbmcgui.SELECT_QUEUE.extend([index])
        panel.color_menu(None, 'All Lights')
        self.assertEqual(self.recorder.calls,
                         [('color', 'AA:BB') + expected])

    def test_colour_rows_show_their_hex(self):
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().color_menu(None, 'All Lights')
        labels = xbmcgui.SELECT_CALLS[-1][1]
        self.assertIn('Paragon Purple  #963CDC', labels)

    def test_colour_custom_hex(self):
        panel = self.panel()
        xbmcgui.SELECT_QUEUE.extend([len(panel.app.palette)])
        xbmcgui.INPUT_QUEUE.append('#00FF00')
        panel.color_menu(None, 'All Lights')
        self.assertEqual(self.recorder.calls, [('color', 'AA:BB', 0, 255, 0)])

    def test_eight_digit_govee_code_reaches_the_lights(self):
        xbmcgui.SELECT_QUEUE.extend([len(self.app.palette)])
        xbmcgui.INPUT_QUEUE.append('FFFF2896')
        self.panel().color_menu(None, 'All Lights')

        self.assertEqual(self.recorder.calls,
                         [('color', 'AA:BB', 255, 40, 150)])
        shown = ' '.join(message for _h, message in xbmcgui.NOTIFICATIONS)
        self.assertIn('AARRGGBB', shown)

    def test_an_eight_digit_code_can_be_saved_into_a_scene(self):
        panel = self.panel()
        # Appearance -> Colour -> Custom hex, then Name, then Save.
        xbmcgui.SELECT_QUEUE.extend([scene_row(panel, 'Appearance:'), 1,
                                     len(panel.app.palette),
                                     scene_row(panel, 'Name:'),
                                     scene_row(panel, 'Save')])
        xbmcgui.INPUT_QUEUE.extend(['FFFF2896', 'Pink'])
        panel.edit_scene(None)

        scene = self.app.scene_by_name('Pink')
        self.assertIsNotNone(scene)
        self.assertEqual(scene['color'], [255, 40, 150])

    def test_temperature_preset_index_matches_its_label(self):
        import gui

        xbmcgui.SELECT_QUEUE.extend([1])
        self.panel().temp_menu(None, 'All Lights')
        self.assertEqual(gui.TEMP_PRESETS[1][0], 'Warm - 2700K')
        self.assertEqual(self.recorder.calls, [('temp', 'AA:BB', 2700)])

    def test_temperature_custom_entry(self):
        import gui

        xbmcgui.SELECT_QUEUE.extend([len(gui.TEMP_PRESETS)])
        xbmcgui.INPUT_QUEUE.append('3300')
        self.panel().temp_menu(None, 'All Lights')
        self.assertEqual(self.recorder.calls, [('temp', 'AA:BB', 3300)])

    def test_adding_a_colour_from_the_menu_puts_it_in_the_list(self):
        panel = self.panel()
        before = len(panel.app.palette)

        # Manage colours -> "Add a colour...", hex, then name.
        xbmcgui.SELECT_QUEUE.extend([before])
        xbmcgui.INPUT_QUEUE.extend(['FFFF2896', 'Govee Pink'])
        panel.manage_colors()

        entry = panel.app.color_by_name('Govee Pink')
        self.assertIsNotNone(entry)
        self.assertEqual(entry['color'], [255, 40, 150])

        # And it now shows up as a row in the colour menu.
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.color_menu(None, 'All Lights')
        self.assertIn('Govee Pink  #FF2896', xbmcgui.SELECT_CALLS[-1][1])

    def test_deleting_a_colour_removes_it_from_the_menu(self):
        panel = self.panel()
        index = palette_row(panel, 'Lime')

        # The colour, then "Delete", then confirm.
        xbmcgui.SELECT_QUEUE.extend([index, 4])
        xbmcgui.YESNO_QUEUE.append(True)
        panel.manage_colors()

        self.assertIsNone(panel.app.color_by_name('Lime'))
        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.color_menu(None, 'All Lights')
        labels = ' '.join(xbmcgui.SELECT_CALLS[-1][1])
        self.assertNotIn('Lime', labels)

    def test_declining_the_delete_keeps_the_colour(self):
        panel = self.panel()
        index = palette_row(panel, 'Lime')

        xbmcgui.SELECT_QUEUE.extend([index, 4])
        xbmcgui.YESNO_QUEUE.append(False)
        panel.manage_colors()

        self.assertIsNotNone(panel.app.color_by_name('Lime'))

    def test_changing_a_colours_hex_keeps_its_place(self):
        panel = self.panel()
        index = palette_row(panel, 'Teal')

        xbmcgui.SELECT_QUEUE.extend([index, 1])   # the colour, "Change colour"
        xbmcgui.INPUT_QUEUE.append('112233')
        panel.manage_colors()

        self.assertEqual(panel.app.color_by_name('Teal')['color'],
                         [17, 34, 51])
        self.assertEqual(palette_row(panel, 'Teal'), index)

    def test_renaming_a_colour_keeps_its_place_and_colour(self):
        panel = self.panel()
        index = palette_row(panel, 'Amber')
        original = list(panel.app.color_by_name('Amber')['color'])

        xbmcgui.SELECT_QUEUE.extend([index, 0])   # the colour, "Rename"
        xbmcgui.INPUT_QUEUE.append('Sunset')
        panel.manage_colors()

        self.assertIsNone(panel.app.color_by_name('Amber'))
        entry = panel.app.color_by_name('Sunset')
        self.assertIsNotNone(entry)
        self.assertEqual(entry['color'], original)
        self.assertEqual(palette_row(panel, 'Sunset'), index)

    def test_building_a_mix_scene_from_the_editor(self):
        panel = self.panel()
        red = palette_row(panel, 'Deep Red')
        blue = palette_row(panel, 'Ocean Blue')
        done = len(panel.app.palette)

        # Appearance -> "Mix of colours..." -> tick two -> Done -> Name -> Save
        xbmcgui.SELECT_QUEUE.extend([scene_row(panel, 'Appearance:'), 2,
                                     red, blue, done,
                                     scene_row(panel, 'Name:'),
                                     scene_row(panel, 'Save')])
        xbmcgui.INPUT_QUEUE.append('Party')
        panel.edit_scene(None)

        scene = panel.app.scene_by_name('Party')
        self.assertIsNotNone(scene)
        self.assertEqual(scene['mode'], scene_lib.MODE_MIX)
        self.assertEqual(sorted(e['name'] for e in scene['colors']),
                         ['Deep Red', 'Ocean Blue'])

    def test_ticking_a_mix_colour_twice_removes_it(self):
        panel = self.panel()
        red = palette_row(panel, 'Deep Red')
        done = len(panel.app.palette)
        scene = scene_lib.make_scene('Test')

        xbmcgui.SELECT_QUEUE.extend([red, red, done])
        panel._edit_mix(scene)
        # Nothing ticked at Done, so it refuses and stays in the picker.
        self.assertEqual(scene.get('colors'), [])

    def test_a_mix_scene_spreads_colours_over_the_real_lights(self):
        panel = self.panel()
        panel.app._devices = [
            Device('AA:BB', name='One', lan=True, ip='10.0.0.1'),
            Device('CC:DD', name='Two', lan=True, ip='10.0.0.2'),
            Device('EE:FF', name='Three', lan=True, ip='10.0.0.3'),
            Device('11:22', name='Four', lan=True, ip='10.0.0.4'),
        ]
        panel.app.save_scene(scene_lib.make_scene(
            'Party', mode=scene_lib.MODE_MIX,
            colors=[{'name': 'Red', 'color': [255, 0, 0]},
                    {'name': 'Blue', 'color': [0, 0, 255]}]))

        panel.app.apply_scene(panel.app.scene_by_name('Party'))

        colors = [c[2:] for c in self.recorder.calls if c[0] == 'color']
        self.assertEqual(len(colors), 4)
        self.assertEqual(sorted([colors.count((255, 0, 0)),
                                 colors.count((0, 0, 255))]), [2, 2])

    def test_deleting_a_palette_colour_does_not_change_a_saved_mix(self):
        """Mix colours are copied into the scene, not referenced by name."""
        panel = self.panel()
        entry = panel.app.color_by_name('Deep Red')
        panel.app.save_scene(scene_lib.make_scene(
            'Party', mode=scene_lib.MODE_MIX, colors=[dict(entry)]))

        panel.app.remove_color(panel.app.color_by_name('Deep Red'))

        scene = panel.app.scene_by_name('Party')
        self.assertEqual(scene['colors'][0]['color'], entry['color'])

    def test_a_custom_colour_is_usable_from_the_scene_editor(self):
        panel = self.panel()
        panel.app.save_color('Govee Pink', (255, 40, 150))
        index = palette_row(panel, 'Govee Pink')

        # Appearance -> Colour -> the new entry, then Name, then Save.
        xbmcgui.SELECT_QUEUE.extend([scene_row(panel, 'Appearance:'), 1, index,
                                     scene_row(panel, 'Name:'),
                                     scene_row(panel, 'Save')])
        xbmcgui.INPUT_QUEUE.append('Pink Scene')
        panel.edit_scene(None)

        scene = panel.app.scene_by_name('Pink Scene')
        self.assertEqual(scene['color'], [255, 40, 150])

    def test_manage_colours_is_reachable_from_the_colour_menu(self):
        panel = self.panel()
        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.color_menu(None, 'All Lights')
        self.assertIn('Manage colours...', xbmcgui.SELECT_CALLS[-1][1])

    def test_scene_menu_applies_the_selected_scene(self):
        xbmcgui.SELECT_QUEUE.extend([0])  # "Movie Night" is first
        self.panel().scene_menu()
        self.assertEqual(self.app.scenes[0]['name'], 'Movie Night')
        self.assertEqual([c[0] for c in self.recorder.calls],
                         ['turn', 'brightness', 'temp'])

    def test_scene_menu_trailing_rows_are_capture_then_manage(self):
        """Pick the rows by label so adding another cannot silently rewire them."""
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().scene_menu()
        labels = xbmcgui.SELECT_CALLS[-1][1]

        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([labels.index('Manage scenes...')])
        self.panel().scene_menu()
        headings = [heading for heading, _options in xbmcgui.SELECT_CALLS]
        self.assertIn('Manage scenes', headings)

        xbmcgui.reset()
        # Capture prompts for a name; declining leaves everything alone.
        xbmcgui.SELECT_QUEUE.extend(
            [labels.index('Capture lights as a new scene...')])
        before = len(self.app.scenes)
        self.panel().scene_menu()
        self.assertEqual(len(self.app.scenes), before)

    def test_capture_saves_what_the_lights_are_doing(self):
        one = self.app.devices[0]
        two = Device('CC:DD', name='Strip', lan=True, ip='10.0.0.3')
        self.app._devices = [one, two]

        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200,
                      'color': {'r': 0, 'g': 0, 'b': 0}},
            'CC:DD': {'power': 'on', 'brightness': 80, 'colorTem': 0,
                      'color': {'r': 255, 'g': 40, 'b': 10}},
        }

        xbmcgui.INPUT_QUEUE.append('Twilight')
        self.panel().capture_scene()

        scene = self.app.scene_by_name('Twilight')
        self.assertIsNotNone(scene)
        self.assertEqual(sorted(scene['devices'].keys()), ['AA:BB', 'CC:DD'])
        self.assertEqual(scene['devices']['AA:BB']['mode'],
                         scene_lib.MODE_TEMP)
        self.assertEqual(scene['devices']['AA:BB']['kelvin'], 2200)
        self.assertEqual(scene['devices']['CC:DD']['mode'],
                         scene_lib.MODE_COLOR)
        self.assertEqual(scene['devices']['CC:DD']['color'], [255, 40, 10])

        # And it survived to disk in a form that reloads.
        saved = json.load(open(os.path.join(PROFILE, 'scenes.json')))
        stored = [s for s in saved if s['name'] == 'Twilight'][0]
        self.assertEqual(stored['devices']['CC:DD']['brightness'], 80)

    def test_capture_reports_lights_that_did_not_answer(self):
        two = Device('CC:DD', name='Strip', lan=True, ip='10.0.0.3')
        self.app._devices = [self.app.devices[0], two]
        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200},
            'CC:DD': None,
        }

        xbmcgui.INPUT_QUEUE.append('Partial')
        self.panel().capture_scene()

        scene = self.app.scene_by_name('Partial')
        self.assertEqual(list(scene['devices'].keys()), ['AA:BB'])
        shown = ' '.join(line for _h, line in xbmcgui.OK_DIALOGS)
        self.assertIn('Strip', shown)

    def test_capture_with_no_answers_saves_nothing(self):
        self.recorder.get_states = lambda devices, timeout=3.0: {'AA:BB': None}
        before = len(self.app.scenes)

        xbmcgui.INPUT_QUEUE.append('Nothing')
        self.panel().capture_scene()

        self.assertEqual(len(self.app.scenes), before)
        self.assertIsNone(self.app.scene_by_name('Nothing'))

    def test_capture_asks_before_replacing_an_existing_scene(self):
        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 30, 'colorTem': 2200}}

        xbmcgui.INPUT_QUEUE.append('Movie Night')
        xbmcgui.YESNO_QUEUE.append(False)   # decline the replace
        self.panel().capture_scene()

        scene = self.app.scene_by_name('Movie Night')
        self.assertFalse(scene.get('devices'))  # original, uncaptured

        xbmcgui.INPUT_QUEUE.append('Movie Night')
        xbmcgui.YESNO_QUEUE.append(True)    # accept it this time
        self.panel().capture_scene()

        scene = self.app.scene_by_name('Movie Night')
        self.assertTrue(scene.get('devices'))
        # Replaced in place rather than duplicated.
        self.assertEqual(len([s for s in self.app.scenes
                              if s['name'] == 'Movie Night']), 1)

    def test_new_scene_can_be_named_and_saved(self):
        panel = self.panel()
        before = len(self.app.scenes)
        save = scene_row(panel, 'Save')

        xbmcgui.SELECT_QUEUE.extend([scene_row(panel, 'Name:'), save])
        xbmcgui.INPUT_QUEUE.append('Reading')
        panel.edit_scene(None)

        self.assertEqual(len(self.app.scenes), before + 1)
        self.assertIsNotNone(self.app.scene_by_name('Reading'))
        # And it survived to disk.
        saved = json.load(open(os.path.join(PROFILE, 'scenes.json')))
        self.assertIn('Reading', [s['name'] for s in saved])

    def test_editing_an_existing_scene_keeps_its_slot(self):
        panel = self.panel()
        index = 0
        original = self.app.scenes[index]['name']

        xbmcgui.SELECT_QUEUE.extend([scene_row(panel, 'Name:', index),
                                     scene_row(panel, 'Save', index)])
        xbmcgui.INPUT_QUEUE.append('Cinema')
        panel.edit_scene(index)

        self.assertEqual(self.app.scenes[index]['name'], 'Cinema')
        self.assertIsNone(self.app.scene_by_name(original))

    def test_scene_delete_row_only_exists_when_editing(self):
        panel = self.panel()
        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.edit_scene(None)
        new_options = xbmcgui.SELECT_CALLS[-1][1]
        self.assertNotIn('Delete', new_options)

        xbmcgui.reset()
        xbmcgui.SELECT_QUEUE.extend([-1])
        panel.edit_scene(0)
        edit_options = xbmcgui.SELECT_CALLS[-1][1]
        self.assertIn('Delete', edit_options)

    def test_scene_target_picker_toggles_devices(self):
        panel = self.panel()
        scene = scene_lib.make_scene('Test')

        # Row 0 is "all lights", rows 1..n are devices, last row is Done.
        xbmcgui.SELECT_QUEUE.extend([1, 2])  # toggle device, then Done
        panel._edit_targets(scene)
        self.assertEqual(scene['targets'], ['AA:BB'])

        xbmcgui.SELECT_QUEUE.extend([1, 2])  # toggle it back off, then Done
        panel._edit_targets(scene)
        self.assertEqual(scene['targets'], [])

    def _manage_row(self, matcher):
        """Index of the Manage devices row whose label matches."""
        xbmcgui.SELECT_QUEUE.extend([-1])
        self.panel().manage_devices()
        labels = xbmcgui.SELECT_CALLS[-1][1]
        xbmcgui.reset()
        return [i for i, label in enumerate(labels) if matcher in label][0]

    def test_device_rename_persists(self):
        row = self._manage_row('Lamp')
        xbmcgui.SELECT_QUEUE.extend([row, 0])  # the device, then "Rename"
        xbmcgui.INPUT_QUEUE.append('Behind the TV')
        self.panel().manage_devices()

        self.assertEqual(self.app.devices[0].name, 'Behind the TV')
        saved = json.load(open(os.path.join(PROFILE, 'devices.json')))
        self.assertEqual(saved[0]['name'], 'Behind the TV')

    def test_device_can_be_disabled_and_drops_out_of_the_group(self):
        row = self._manage_row('Lamp')
        xbmcgui.SELECT_QUEUE.extend([row, 1])  # the device, then "Disable"
        self.panel().manage_devices()

        self.assertFalse(self.app.devices[0].enabled)
        self.assertEqual(self.app.enabled_devices, [])

    def test_naming_walkthrough_lights_each_bulb_and_saves_names(self):
        # Both still on placeholder names, so the walk covers all of them
        # without the "which lights?" prompt.
        self.app._devices = [
            Device('AA:BB', name='H6008 (AABB)', model='H6008', lan=True,
                   ip='10.0.0.2'),
            Device('CC:DD', name='H6008 (CCDD)', model='H6008', lan=True,
                   ip='10.0.0.3'),
        ]
        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 40, 'colorTem': 2700},
            'CC:DD': {'power': 'on', 'brightness': 40, 'colorTem': 2700},
        }

        xbmcgui.YESNO_QUEUE.append(True)
        xbmcgui.INPUT_QUEUE.extend(['Kitchen Left', 'Kitchen Right'])
        self.panel().name_lights()

        self.assertEqual([d.name for d in self.app.devices],
                         ['Kitchen Left', 'Kitchen Right'])
        saved = json.load(open(os.path.join(PROFILE, 'devices.json')))
        self.assertEqual(sorted(d['name'] for d in saved),
                         ['Kitchen Left', 'Kitchen Right'])

        # Each bulb was driven to the highlight colour while being asked about.
        highlights = [c for c in self.recorder.calls
                      if c[0] == 'color' and c[2:] == gui_highlight()]
        self.assertEqual(len(highlights), 2)

    def test_naming_puts_each_light_back_before_moving_on(self):
        self.recorder.get_states = lambda devices, timeout=3.0: {
            'AA:BB': {'power': 'on', 'brightness': 40, 'colorTem': 2700}}

        xbmcgui.YESNO_QUEUE.append(True)
        xbmcgui.INPUT_QUEUE.append('Kitchen Left')
        self.panel().name_lights()

        # The last thing done to the bulb is the restore, not the highlight.
        self.assertEqual(self.recorder.calls[-1], ('temp', 'AA:BB', 2700))

    def test_cancelling_the_keyboard_stops_and_keeps_earlier_names(self):
        self.app._devices = [
            Device('AA:BB', name='H6008 (AABB)', model='H6008', lan=True,
                   ip='10.0.0.2'),
            Device('CC:DD', name='H6008 (CCDD)', model='H6008', lan=True,
                   ip='10.0.0.3'),
        ]
        self.recorder.get_states = lambda devices, timeout=3.0: {}

        xbmcgui.YESNO_QUEUE.append(True)
        xbmcgui.INPUT_QUEUE.append('Kitchen Left')  # then the queue runs dry
        self.panel().name_lights()

        self.assertEqual(self.app.devices[0].name, 'Kitchen Left')
        self.assertEqual(self.app.devices[1].name, 'H6008 (CCDD)')
        saved = json.load(open(os.path.join(PROFILE, 'devices.json')))
        self.assertIn('Kitchen Left', [d['name'] for d in saved])

    def test_naming_offers_to_do_only_the_unnamed_ones(self):
        named = self.app.devices[0]          # 'Lamp' -- already named
        unnamed = Device('CC:DD', name='H6008 (CCDD)', model='H6008', lan=True,
                         ip='10.0.0.3')
        self.app._devices = [named, unnamed]
        self.recorder.get_states = lambda devices, timeout=3.0: {}

        xbmcgui.SELECT_QUEUE.extend([0])     # "Only the 1 still unnamed"
        xbmcgui.YESNO_QUEUE.append(True)
        xbmcgui.INPUT_QUEUE.append('Kitchen Right')
        self.panel().name_lights()

        self.assertEqual(named.name, 'Lamp')
        self.assertEqual(unnamed.name, 'Kitchen Right')

    def test_declining_the_walkthrough_changes_nothing(self):
        xbmcgui.YESNO_QUEUE.append(False)
        self.panel().name_lights()
        self.assertEqual(self.recorder.calls, [])
        self.assertEqual(self.app.devices[0].name, 'Lamp')

    def test_identify_flashes_the_configured_number_of_times(self):
        import gui

        device = self.app.devices[0]
        self.recorder.get_state = lambda d: None
        self.panel()._identify(device, sleep_func=lambda _s: None)

        # One off and one on per flash.
        turns = [c for c in self.recorder.calls if c[0] == 'turn']
        self.assertEqual(len(turns), gui.IDENTIFY_FLASHES * 2)
        self.assertEqual(gui.IDENTIFY_FLASHES, 10)
        self.assertEqual(turns[0], ('turn', 'AA:BB', False))
        self.assertEqual(turns[1], ('turn', 'AA:BB', True))

    def test_identify_can_be_cancelled_early(self):
        device = self.app.devices[0]
        self.recorder.get_state = lambda d: None
        xbmcgui.CANCEL_AFTER.append(3)   # cancel on the third update

        self.panel()._identify(device, sleep_func=lambda _s: None)

        turns = [c for c in self.recorder.calls if c[0] == 'turn']
        self.assertEqual(len(turns), 4)  # two full flashes, then stopped

    def test_identify_puts_a_light_that_was_off_back_off(self):
        """Otherwise identifying a light silently switches it on for good."""
        device = self.app.devices[0]
        self.recorder.get_state = lambda d: {'power': 'off'}

        self.panel()._identify(device, sleep_func=lambda _s: None)

        self.assertEqual(self.recorder.calls[-1], ('turn', 'AA:BB', False))

    def test_identify_restores_the_previous_colour(self):
        device = self.app.devices[0]
        self.recorder.get_state = lambda d: {
            'power': 'on', 'brightness': 25, 'colorTem': 0,
            'color': {'r': 255, 'g': 40, 'b': 150}}

        self.panel()._identify(device, sleep_func=lambda _s: None)

        self.assertIn(('brightness', 'AA:BB', 25), self.recorder.calls)
        self.assertEqual(self.recorder.calls[-1],
                         ('color', 'AA:BB', 255, 40, 150))

    def test_identify_reports_a_light_it_cannot_reach(self):
        device = self.app.devices[0]
        recorder = RecordingController(fail_on={'AA:BB'})
        recorder.get_state = lambda d: None
        self.app.controller = recorder

        self.panel()._identify(device, sleep_func=lambda _s: None)
        self.assertTrue(xbmcgui.NOTIFICATIONS)

    def test_pick_scene_writes_the_setting(self):
        import gui

        xbmcgui.SELECT_QUEUE.extend([1])  # row 0 is "(none)"
        gui.pick_scene_for_setting(self.app, 'scene_playing')
        self.assertEqual(xbmcaddon.SETTINGS['scene_playing'], 'Movie Night')

    def test_pick_scene_can_clear_the_setting(self):
        import gui

        xbmcaddon.SETTINGS['scene_playing'] = 'Movie Night'
        xbmcgui.SELECT_QUEUE.extend([0])  # "(none)"
        gui.pick_scene_for_setting(self.app, 'scene_playing')
        self.assertEqual(xbmcaddon.SETTINGS['scene_playing'], '')

    def test_empty_cache_offers_discovery_and_backs_out_cleanly(self):
        self.app._devices = []
        xbmcgui.YESNO_QUEUE.append(False)  # decline the search
        self.panel().run()
        self.assertEqual(self.recorder.calls, [])


# ---------------------------------------------------------------------------
# The web remote
# ---------------------------------------------------------------------------

try:
    from http.client import HTTPConnection
except ImportError:  # pragma: no cover - Python 2 runner
    from httplib import HTTPConnection


class RemoteClient(object):
    """A phone, near enough.

    Keeps its cookie the way a browser would, and sets the guard header the
    page's own JavaScript sets -- so a test that leaves it off is testing what
    happens when the request did not come from the page.
    """

    def __init__(self, port, token=None):
        self.port = port
        self.token = token
        self.cookie = None

    def call(self, method, path, body=None, headers=None, guard=True):
        sent = {}
        if guard:
            sent['X-Paragon-Remote'] = '1'
        if self.token:
            sent['X-Paragon-Token'] = self.token
        if self.cookie:
            sent['Cookie'] = self.cookie
        sent.update(headers or {})

        payload = None
        if body is not None:
            payload = body if isinstance(body, str) else json.dumps(body)
            sent['Content-Type'] = 'application/json'

        connection = HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            connection.request(method, path, payload, sent)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
            content_type = response.getheader('Content-Type') or ''
            policy = response.getheader('Content-Security-Policy') or ''
            cookie = response.getheader('Set-Cookie')
        finally:
            connection.close()

        if cookie:
            self.cookie = cookie.split(';')[0]
        try:
            data = json.loads(raw.decode('utf-8'))
        except ValueError:
            data = {}
        return {'status': status, 'data': data, 'body': raw,
                'type': content_type, 'csp': policy}

    def login(self, pin):
        return self.call('POST', '/api/login', {'pin': pin})

    def state(self):
        return self.call('GET', '/api/state')

    def act(self, action, **params):
        params['action'] = action
        return self.call('POST', '/api/action', params)


def _no_sleep(seconds):
    """Handed to the remote where a real pause must never be reached."""
    raise AssertionError('slept %ss instead of handing the wait back'
                         % seconds)


class ServiceLoop(object):
    """Stands in for service.py's loop: the one thread allowed in the session.

    The remote's whole design is that a request never touches ParagonHome --
    it queues work and something else runs it. That something else is this, so
    a test without one running sees actions queue and time out, which is the
    correct behaviour rather than a broken fixture.
    """

    def __init__(self, server, app, interval=0.02):
        self.server = server
        self.app = app
        self.interval = interval
        self.pumped = 0
        self.thread_id = None
        self.error = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run)
        self._thread.daemon = True
        self._thread.start()
        # Wait for it to actually be on its own thread, so a test can compare
        # thread ids without racing the start-up.
        for _ in range(200):
            if self.thread_id is not None:
                break
            time.sleep(0.01)
        return self

    def _run(self):
        self.thread_id = threading.current_thread().ident
        while not self._stop.is_set():
            try:
                self.pumped += self.server.pump(self.app)
            except Exception as exc:  # recorded, not swallowed
                self.error = exc
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None


class ThreadWatchingController(RecordingController):
    """A recorder that also remembers which thread the command came from."""

    def __init__(self, *args, **kwargs):
        RecordingController.__init__(self, *args, **kwargs)
        self.threads = set()

    def _record(self, name, device, *args):
        self.threads.add(threading.current_thread().ident)
        RecordingController._record(self, name, device, *args)


class TestWebRemote(unittest.TestCase):
    """The web remote, over a real socket on loopback."""

    PIN = '135790'
    TOKEN = 'e6a1f0c3d2b4a5968778695a4b3c2d1e0f9a8b7c6d5e4f30'

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'remote'):
            if name in sys.modules:
                del sys.modules[name]

        import remote as remote_lib
        from paragon_home import ParagonHome

        self.lib = remote_lib
        self.app = ParagonHome()
        self.recorder = ThreadWatchingController()
        self.app.controller = self.recorder
        self.app._devices = [
            Device('AA:BB', name='Living Room', lan=True),
            # supports= narrows what the controller reports, which is how a
            # plug and a blaster tell themselves apart from a bulb here.
            Device('CC:DD', name='Desk Plug', driver='tuya', lan=True,
                   supports=['turn']),
            Device('EE:FF', name='Hall Blaster', driver='broadlink', lan=True,
                   supports=['learn']),
        ]
        self.recorder.command_map = {'EE:FF': ['TV Power', 'Volume Up']}
        self.server = None
        self.loop = None

    def tearDown(self):
        if self.loop is not None:
            self.loop.stop()
        if self.server is not None:
            self.server.stop()
        clean_profile()
        xbmcaddon.reset()

    # -- fixtures ----------------------------------------------------------

    def serve(self, pin=None, allow_sequences=True, run_loop=True):
        """Start a real server on loopback and return a client for it."""
        gate = self.lib.Gate(self.PIN if pin is None else pin, self.TOKEN)
        server = self.lib.RemoteServer(port=_free_port(), gate=gate,
                                       address='127.0.0.1',
                                       allow_sequences=allow_sequences)
        self.assertTrue(server.start())
        self.server = server
        server.refresh(self.app)
        if run_loop:
            self.loop = ServiceLoop(server, self.app).start()
        return RemoteClient(server.port)

    def signed_in(self, **kwargs):
        client = self.serve(**kwargs)
        self.assertEqual(client.login(self.PIN)['status'], 200)
        return client

    # -- who asked ---------------------------------------------------------

    def test_what_a_phone_asked_for_is_logged_with_its_address(self):
        """A sequence that ran at a quarter to three is a question, and the
        log used to have no answer: the remote never said what it ran."""
        import xbmc

        client = self.signed_in()
        del xbmc.LOG_LINES[:]

        self.assertTrue(client.act('on', target='Desk Plug')['data']['ok'])

        # Every line carries the add-on id in front; the sentence is what
        # matters.
        logged = [message.split(': ', 1)[1]
                  for _level, message in xbmc.LOG_LINES if 'asked for' in message]
        self.assertEqual(logged,
                         ['Web remote: 127.0.0.1 asked for on "Desk Plug"'])

    def test_the_line_is_written_before_the_action_runs(self):
        """So a run that hangs is on record, not only one that came back."""
        import xbmc

        self.serve(run_loop=False)
        order = []
        real = self.lib.perform

        def noting(app, action, params, **kwargs):
            order.append('ran')
            return real(app, action, params, **kwargs)

        self.lib.perform = noting
        original_log = xbmc.log

        def watching(message, level=xbmc.LOGDEBUG):
            if 'asked for' in message:
                order.append('logged')
            original_log(message, level)

        xbmc.log = watching
        try:
            self.server.commands.submit('off', {'target': 'Desk Plug'},
                                        '10.0.0.37')
            self.server.pump(self.app)
        finally:
            self.lib.perform = real
            xbmc.log = original_log

        self.assertEqual(order, ['logged', 'ran'])

    def test_the_description_names_the_thing_and_nothing_else(self):
        describe = self.lib.describe_job

        self.assertEqual(describe('sequence', {'name': 'shutdown'}),
                         'sequence "shutdown"')
        self.assertEqual(describe('scene', {'value': 'warshade'}),
                         'scene "warshade"')
        self.assertEqual(describe('cancel_sequence', {'name': 'Coffee'}),
                         'cancel sequence "Coffee"')
        self.assertEqual(describe('dial', {'slot': 3}), 'speed dial 3')
        self.assertEqual(describe('command', {'name': 'TV Power',
                                              'target': 'Hall Blaster'}),
                         'command "TV Power" on "Hall Blaster"')
        self.assertEqual(describe('brightness', {'value': 40,
                                                 'target': 'Living Room'}),
                         'brightness 40 on "Living Room"')
        self.assertEqual(describe('off', {}), 'off everything')
        self.assertEqual(describe('unlock', {'target': 'Front Door'}),
                         'unlock "Front Door"')
        self.assertEqual(describe('refresh', {}), 'refresh')
        self.assertEqual(describe('pause', {'target': 'Kitchen'}),
                         'pause "Kitchen"')
        self.assertEqual(describe('volume', {'target': 'Kitchen',
                                             'value': 40}),
                         'volume 40 on "Kitchen"')
        # The two reads are polled, and are not for the log.
        self.assertIsNone(describe('states', None))
        self.assertIsNone(describe('beacons', {}))

        # Only the fields the action reads. Whatever else the page sent is
        # not for the log.
        text = describe('sequence', {'name': 'shutdown', 'pin': '424242',
                                     'extra': 'SECRET'})
        self.assertNotIn('424242', text)
        self.assertNotIn('SECRET', text)

    # -- the page ----------------------------------------------------------

    def test_the_page_is_served_before_anyone_signs_in(self):
        """The PIN box is on the page, so the page cannot need the PIN."""
        client = self.serve()
        answer = client.call('GET', '/', guard=False)

        self.assertEqual(answer['status'], 200)
        self.assertIn('text/html', answer['type'])
        self.assertIn(b'Paragon Home', answer['body'])

    # The remembered tab is the state that broke it: a page that loaded
    # perfectly on a fresh browser was a black rectangle on the one it was
    # actually for, because showTab only touched the snapshot when the stored
    # tab was 'dial' or 'tv'.
    REMEMBERED_TABS = (None, 'home', 'dial', 'beacons', 'tv')

    def test_the_page_script_actually_runs_in_a_browser(self):
        """The question reading the served HTML cannot answer.

        The remote has gone blank twice, both times shipped by tests that
        checked some text was present in the page. It was: the page was broken
        around it. This one starts the script in a stub browser and fails if it
        throws, once for each tab a browser might remember.
        """
        import shutil
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')

        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]

        for tab in self.REMEMBERED_TABS:
            seed = ("global.localStorage.setItem('paragon.tab', %r);\n"
                    % tab if tab else '')
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path],
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)

            self.assertEqual(
                proc.returncode, 0,
                'the page does not run with %r remembered:\n%s'
                % (tab or 'nothing', said[:900]))

    def test_no_javascript_string_runs_off_the_end_of_its_line(self):
        """The page is a plain Python string, so a backslash-n in it is a real
        newline by the time a browser sees it -- and a real newline inside a
        JavaScript string literal is a syntax error that takes the whole script
        down with it. The page then serves perfectly, styles perfectly, and
        renders nothing at all.

        That shipped. Every other test here asks whether some text is present
        in the page, and the text was present: the page was broken around it.
        This asks the only question those could not.
        """
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        js = page[page.index('<script>'):]

        offenders, index, length, line, quote = [], 0, len(js), 1, None
        while index < length:
            char = js[index]
            if quote:
                if char == '\\':
                    index += 2
                    continue
                if char == quote:
                    quote = None
                elif char == '\n':
                    offenders.append(line)
                    quote = None
                    line += 1
            elif char in '"\'':
                quote = char
            elif char == '/' and index + 1 < length and js[index + 1] == '/':
                while index < length and js[index] != '\n':
                    index += 1
                continue
            elif char == '/' and index + 1 < length and js[index + 1] == '*':
                end = js.find('*/', index + 2)
                line += js.count('\n', index, end)
                index = end + 2
                continue
            elif char == '\n':
                line += 1
            index += 1

        self.assertEqual(offenders, [],
                         'a string literal is cut off at these script lines')

    def test_the_page_asks_for_nothing_from_anywhere_else(self):
        """No CDN and no font host: the typeface is served from this box.

        A page that reaches out to a font service looks wrong on a LAN with
        no way out, and tells that service the address of this house.
        """
        page = self.lib.PAGE.encode('utf-8')

        for marker in (b'http://', b'https://', b'//cdn', b'gstatic'):
            self.assertNotIn(marker, page)
        self.assertIn(b"url('/font/paragon-bold.woff2')", page)

    def test_an_unknown_route_says_so_rather_than_serving_the_page(self):
        client = self.serve()
        self.assertEqual(client.call('GET', '/wp-admin')['status'], 404)
        self.assertEqual(client.call('POST', '/api/nope', {})['status'], 404)

    # -- the typeface ------------------------------------------------------

    def test_the_font_is_served_from_this_box(self):
        """Shipped with the add-on, so the page looks right with no internet."""
        client = self.serve()

        answer = client.call('GET', '/font/paragon-bold.woff2', guard=False)

        self.assertEqual(answer['status'], 200)
        self.assertEqual(answer['type'], 'font/woff2')
        # wOF2, the magic number every WOFF2 file opens with.
        self.assertEqual(answer['body'][:4], b'wOF2')

    def test_only_the_shipped_fonts_are_served(self):
        client = self.serve()

        self.assertEqual(
            client.call('GET', '/font/anything.woff2')['status'], 404)

    def test_a_font_name_cannot_walk_out_of_its_directory(self):
        """Above resources/fonts sit the Tuya keys and the Kasa password."""
        client = self.serve()

        for escape in ('/font/../../../settings.xml',
                       '/font/..%2f..%2ftuya_keys.json',
                       '/font/....//paragon-bold.woff2',
                       '/font//etc/passwd',
                       '/icon.png/../addon.xml',
                       '/icon.png/../resources/lib/remote.py'):
            answer = client.call('GET', escape)
            self.assertEqual(answer['status'], 404, escape)
            self.assertNotIn(b'root:', answer['body'])

    def test_the_page_policy_allows_what_the_page_loads_and_no_more(self):
        client = self.serve()

        policy = client.call('GET', '/', guard=False).get('csp') or ''

        self.assertIn("default-src 'none'", policy)
        # Everything the page loads, it loads from this box.
        self.assertIn("font-src 'self'", policy)
        self.assertIn("img-src 'self' data:", policy)
        self.assertIn("manifest-src 'self'", policy)
        self.assertIn("connect-src 'self'", policy)

    # -- launching as an app -----------------------------------------------

    def test_a_tablet_can_launch_it_without_a_browser_around_it(self):
        """A page cannot go full screen by itself, so the manifest carries it."""
        client = self.serve()

        answer = client.call('GET', '/manifest.webmanifest', guard=False)

        self.assertEqual(answer['status'], 200)
        self.assertIn('manifest+json', answer['type'])
        self.assertEqual(answer['data']['display'], 'fullscreen')
        self.assertIn('standalone', answer['data']['display_override'])
        self.assertEqual(answer['data']['start_url'], '/')

    def test_the_manifest_is_readable_before_signing_in(self):
        """A browser fetches it before anyone has typed a PIN."""
        client = self.serve()

        self.assertEqual(
            client.call('GET', '/manifest.webmanifest')['status'], 200)
        self.assertEqual(client.state()['status'], 401)

    def test_the_icon_is_served_for_a_home_screen(self):
        client = self.serve()

        answer = client.call('GET', '/icon.png', guard=False)

        self.assertEqual(answer['status'], 200)
        self.assertEqual(answer['type'], 'image/png')
        self.assertEqual(answer['body'][:4], b'\x89PNG')

    def test_the_page_asks_the_browser_to_drop_its_own_chrome(self):
        page = self.lib.PAGE.encode('utf-8')

        self.assertIn(b'rel="manifest" href="/manifest.webmanifest"', page)
        # iOS reads these rather than the manifest, and honours them over
        # plain HTTP where Android will not.
        self.assertIn(b'apple-mobile-web-app-capable', page)
        self.assertIn(b'apple-touch-icon', page)

    # -- getting in --------------------------------------------------------

    def test_the_api_is_shut_without_a_credential(self):
        client = self.serve()
        self.assertEqual(client.state()['status'], 401)
        self.assertEqual(client.act('off')['status'], 401)
        self.assertEqual(self.recorder.calls, [])

    def test_a_request_without_the_page_header_is_refused(self):
        """The CSRF defence: a form on another site cannot set this header."""
        client = self.signed_in()

        answer = client.call('POST', '/api/action', {'action': 'off'},
                             guard=False)

        self.assertEqual(answer['status'], 403)
        self.assertEqual(self.recorder.calls, [])

    def test_a_request_claiming_another_origin_is_refused(self):
        client = self.signed_in()

        answer = client.call('POST', '/api/action', {'action': 'off'},
                             headers={'Origin': 'http://example.invalid'})

        self.assertEqual(answer['status'], 403)
        self.assertEqual(self.recorder.calls, [])

    def test_the_wrong_pin_gets_nowhere_and_the_right_one_signs_in(self):
        client = self.serve()

        refused = client.login('000000')
        self.assertEqual(refused['status'], 401)
        self.assertFalse(refused['data'].get('ok'))
        self.assertEqual(client.state()['status'], 401)

        self.assertEqual(client.login(self.PIN)['status'], 200)
        self.assertEqual(client.state()['status'], 200)

    def test_the_api_token_needs_no_login_at_all(self):
        """curl and a keymap have no browser to keep a cookie in."""
        client = self.serve()
        machine = RemoteClient(client.port, token=self.TOKEN)

        self.assertEqual(machine.state()['status'], 200)
        self.assertTrue(machine.act('off')['data'].get('ok'))

    def test_signing_out_ends_the_session(self):
        client = self.signed_in()
        self.assertEqual(client.state()['status'], 200)

        self.assertEqual(client.call('POST', '/api/logout', {})['status'], 200)
        client.cookie = client.cookie  # the browser keeps sending the old one
        self.assertEqual(client.state()['status'], 401)

    def test_enough_wrong_pins_stop_the_right_one_working(self):
        """A six-digit PIN is only worth what the lockout behind it is."""
        client = self.serve()

        for _ in range(self.lib.MAX_ATTEMPTS):
            self.assertEqual(client.login('999999')['status'], 401)

        locked = client.login(self.PIN)
        self.assertEqual(locked['status'], 429)
        self.assertGreater(locked['data'].get('locked'), 0)
        self.assertEqual(client.state()['status'], 401)

    def test_the_lockout_lifts_and_gets_longer_each_time(self):
        gate = self.lib.Gate(self.PIN, self.TOKEN)

        for _ in range(self.lib.MAX_ATTEMPTS):
            self.assertIsNone(gate.login('000000', '10.0.0.9', now=1000.0))
        self.assertTrue(gate.locked_for('10.0.0.9', now=1000.0))

        # Waiting it out works, and the round after costs twice as long.
        later = 1000.0 + self.lib.LOCKOUT_SECONDS + 1
        self.assertFalse(gate.locked_for('10.0.0.9', now=later))
        self.assertTrue(gate.login(self.PIN, '10.0.0.9', now=later))

        for _ in range(self.lib.MAX_ATTEMPTS):
            self.assertIsNone(gate.login('000000', '10.0.0.9', now=later))
        self.assertGreater(gate.locked_for('10.0.0.9', now=later),
                           self.lib.LOCKOUT_SECONDS)

    def test_one_address_locked_out_does_not_lock_out_the_house(self):
        gate = self.lib.Gate(self.PIN, self.TOKEN)

        for _ in range(self.lib.MAX_ATTEMPTS):
            gate.login('000000', '10.0.0.9', now=1000.0)

        self.assertTrue(gate.locked_for('10.0.0.9', now=1000.0))
        self.assertFalse(gate.locked_for('10.0.0.4', now=1000.0))
        self.assertTrue(gate.login(self.PIN, '10.0.0.4', now=1000.0))

    def test_a_session_stops_working_once_it_has_expired(self):
        gate = self.lib.Gate(self.PIN, self.TOKEN, session_seconds=60)
        token = gate.login(self.PIN, '10.0.0.4', now=1000.0)

        self.assertTrue(gate.accepts(token, now=1050.0))
        self.assertFalse(gate.accepts(token, now=1100.0))
        # The API token has no expiry; it is not a session.
        self.assertTrue(gate.accepts(self.TOKEN, now=99999.0))

    def test_a_server_with_no_pin_refuses_to_listen(self):
        """Switching the remote on must never quietly mean opening the LAN."""
        server = self.lib.RemoteServer(port=_free_port(),
                                       gate=self.lib.Gate('', self.TOKEN),
                                       address='127.0.0.1')

        self.assertFalse(server.start())
        self.assertFalse(server.running())

    # -- doing things ------------------------------------------------------

    def test_an_action_runs_on_the_service_loop_and_not_the_handler(self):
        """The single-threaded session is the point of the queue."""
        client = self.signed_in()

        self.assertTrue(client.act('off')['data'].get('ok'))

        self.assertEqual(self.recorder.threads, set([self.loop.thread_id]))
        self.assertNotIn(threading.current_thread().ident,
                         self.recorder.threads)

    def test_off_reaches_every_light_and_plug(self):
        client = self.signed_in()

        answer = client.act('off')

        self.assertEqual(answer['status'], 200)
        self.assertTrue(answer['data'].get('ok'))
        self.assertIn(('turn', 'AA:BB', False), self.recorder.calls)
        self.assertIn(('turn', 'CC:DD', False), self.recorder.calls)

    def test_a_named_target_reaches_only_that_one(self):
        client = self.signed_in()

        self.assertTrue(client.act('on', target='Desk Plug')['data']['ok'])

        self.assertEqual(self.recorder.calls, [('turn', 'CC:DD', True)])

    def test_a_target_that_is_not_here_is_said_so_rather_than_ignored(self):
        client = self.signed_in()

        answer = client.act('off', target='Greenhouse')

        self.assertEqual(answer['status'], 200)
        self.assertFalse(answer['data']['ok'])
        self.assertIn('Greenhouse', answer['data']['message'])
        self.assertEqual(self.recorder.calls, [])

    def test_brightness_and_colour_and_temperature_arrive_as_asked(self):
        client = self.signed_in()

        client.act('brightness', value=20, target='Living Room')
        client.act('color', value='FF8800', target='Living Room')
        client.act('temp', value=2700, target='Living Room')

        self.assertIn(('brightness', 'AA:BB', 20), self.recorder.calls)
        self.assertIn(('color', 'AA:BB', 255, 136, 0), self.recorder.calls)
        self.assertIn(('temp', 'AA:BB', 2700), self.recorder.calls)

    def test_a_colour_can_be_named_from_the_speed_dial(self):
        """The same names a keymap can use, without copying hex about."""
        client = self.signed_in()
        saved = self.app.palette[0]

        self.assertTrue(client.act('color', value=saved['name'],
                                   target='Living Room')['data']['ok'])

        self.assertIn(('color', 'AA:BB') + tuple(saved['color']),
                      self.recorder.calls)

    def test_an_out_of_range_brightness_is_clamped_not_refused(self):
        client = self.signed_in()

        client.act('brightness', value=900, target='Living Room')

        self.assertIn(('brightness', 'AA:BB', 100), self.recorder.calls)

    def test_a_brightness_that_is_not_a_number_is_refused(self):
        client = self.signed_in()

        answer = client.act('brightness', value='bright', target='Living Room')

        self.assertFalse(answer['data']['ok'])
        self.assertEqual(self.recorder.calls, [])

    def test_a_learned_code_can_be_fired(self):
        client = self.signed_in()

        answer = client.act('command', target='Hall Blaster', name='TV Power')

        self.assertTrue(answer['data']['ok'])
        self.assertIn(('command', 'EE:FF', 'TV Power'), self.recorder.calls)

    def test_a_code_needs_the_blaster_to_send_it_from(self):
        """There is no "all": a code belongs to the blaster that learned it."""
        client = self.signed_in()

        answer = client.act('command', name='TV Power')

        self.assertFalse(answer['data']['ok'])
        self.assertIn('blaster', answer['data']['message'])
        self.assertEqual(self.recorder.calls, [])

    def test_a_code_needs_a_name(self):
        client = self.signed_in()

        answer = client.act('command', target='Hall Blaster')

        self.assertFalse(answer['data']['ok'])
        self.assertEqual(self.recorder.calls, [])

    def test_a_code_aimed_at_something_that_does_not_send_them(self):
        client = self.signed_in()

        answer = client.act('command', target='Living Room', name='TV Power')

        self.assertFalse(answer['data']['ok'])
        self.assertIn('sends commands', answer['data']['message'])
        self.assertEqual(self.recorder.calls, [])

    def test_a_scene_runs_by_name(self):
        client = self.signed_in()

        answer = client.act('scene', name='All Off')

        self.assertTrue(answer['data']['ok'])
        self.assertTrue(self.recorder.calls)

    def test_a_scene_that_does_not_exist_is_named_in_the_answer(self):
        client = self.signed_in()

        answer = client.act('scene', name='Disco Inferno')

        self.assertFalse(answer['data']['ok'])
        self.assertIn('Disco Inferno', answer['data']['message'])

    def test_an_unknown_action_is_refused_before_it_is_queued(self):
        client = self.signed_in()

        answer = client.act('detonate')

        self.assertEqual(answer['status'], 400)
        self.assertEqual(self.server.commands.pending(), 0)

    def test_a_malformed_body_is_refused(self):
        client = self.signed_in()

        answer = client.call('POST', '/api/action', '{not json')

        self.assertEqual(answer['status'], 400)
        self.assertEqual(self.recorder.calls, [])

    def test_a_sequence_says_it_started_rather_than_waiting_for_it_to_end(self):
        """A sequence can hold an hour of pauses; a phone cannot wait for it."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.signed_in()

        answer = client.act('sequence', name='Bedtime')

        self.assertEqual(answer['status'], 202)
        self.assertTrue(answer['data']['queued'])

    def test_a_sequence_started_from_the_phone_hands_its_long_pause_back(self):
        """Otherwise the phone starting the brew is the phone holding the box."""
        import sequences as sequence_lib

        brew = sequence_lib.make_sequence('Coffee', [
            {'kind': 'power', 'target': 'AA:BB', 'action': 'on',
             'pause': 720},
            {'kind': 'power', 'target': 'AA:BB', 'action': 'off'},
        ])
        self.app._sequences = [brew]
        self.serve(run_loop=False)

        job = self.server.commands.submit('sequence', {'name': 'Coffee'})
        # sleep_func left out on purpose: a pause that is not handed back is a
        # real twelve-minute sleep here, and this call would not come back.
        self.server.pump(self.app, sleep_func=_no_sleep)

        self.assertTrue(job.wait(1.0))
        self.assertTrue(job.result['ok'])
        self.assertIn('waiting', job.result['message'])
        self.assertIsNotNone(self.app.pending_for('Coffee'),
                             'the phone slept through the brew')

    def test_nothing_on_the_page_is_teal(self):
        """Aryez: "Everything that is still teal needs to be orange." The
        beacon's Playing line and its lit clip were the last of it; the
        lights' on state, a lit card's edge and wash, and the deadbolt's
        edge went with them. Checked by colour rather than by name, so a
        teal that comes back under another name is caught too."""
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        style = page[page.index('<style>'):page.index('</style>')]

        self.assertNotIn('--teal', style)
        green = []
        for hexa in re.findall(r'#([0-9a-fA-F]{6})\b', style):
            r, g, b = (int(hexa[i:i + 2], 16) for i in (0, 2, 4))
            if g > r + 15:
                green.append('#' + hexa)
        self.assertEqual(green, [], 'a green or teal is back on the page')
        for rule in ('.beacon .now.on', '.beacon .clips button.playing',
                     '.dev .state.on'):
            body = re.search(re.escape(rule) + r' \{([^}]*)\}', style)
            self.assertIsNotNone(body, rule)
            self.assertIn('var(--orange)', body.group(1), rule)

    def test_a_device_that_is_on_is_filled_like_the_start_button(self):
        """Aryez: the lights, switches and blasters that are on should look
        like the Start Paragon TV button. Compared against that button rather
        than a colour written here: the point is that the two agree. And what
        was orange on the card is re-inked, or the readout and the slider
        vanish into the fill."""
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        def rule(selector, prop):
            found = re.search(re.escape(selector) + r'\s*\{[^}]*?'
                              + re.escape(prop) + r':\s*([^;]+);', page)
            self.assertIsNotNone(found, 'no %s for %s' % (prop, selector))
            return found.group(1).strip()

        self.assertEqual(rule('.card.dev.lit', 'background-image'),
                         rule('button.hot', 'background'),
                         'a lit card and the Start button have drifted')
        self.assertIn('.card.dev.lit::before { display: none; }', page)
        ink = re.search(r'((?:\.card\.dev\.lit[^,{]*,\s*)*'
                        r'\.card\.dev\.lit[^,{]*)\{ color: #1c0a04; \}', page)
        self.assertIsNotNone(ink, 'nothing on a lit card is re-inked')
        inked = [part.strip() for part in ink.group(1).split(',')]
        for part in ('.card.dev.lit .state.on', '.card.dev.lit .stat',
                     '.card.dev.lit .stat .unit', '.card.dev.lit .label'):
            self.assertIn(part, inked, '%s stays orange on orange' % part)
        self.assertEqual(rule('.card.dev.lit input[type=range]',
                              'accent-color'), '#1c0a04')

    def test_the_status_line_answers_in_the_page_orange(self):
        """"Working" and what came of it are one action, so they are one colour."""
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        rule = re.search(r'\.status\.good,\s*\n\.status\.busy \{([^}]*)\}',
                         page)
        self.assertIsNotNone(rule, 'good and busy are no longer one rule')
        self.assertIn('var(--orange)', rule.group(1))
        self.assertNotIn('--teal', rule.group(1))
        # Failure is still its own answer, not the same colour as success.
        failure = re.search(r'\.status\.bad \{([^}]*)\}', page)
        self.assertIsNotNone(failure)
        self.assertNotIn('var(--orange)', failure.group(1))

    def test_a_device_nothing_is_known_about_carries_no_numbers(self):
        """It used to say 60% on every bulb and 50% on every blind."""
        client = self.signed_in()

        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'AA:BB'][0]

        self.assertIsNone(entry['brightness'])
        self.assertIsNone(entry['position'])
        self.assertIsNone(entry['from'])

    def test_the_page_shows_a_dash_rather_than_a_number_it_made_up(self):
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        # The number the slider stands at when nothing is known is still 60,
        # because the control has to be somewhere -- but the readout says so.
        self.assertIn("known ? String(start) : '--'", page)
        self.assertIn("placed ? String(where) : '--'", page)
        # And the old unconditional invention is gone.
        self.assertNotIn('device.brightness || 60', page)

    def test_what_we_last_set_is_shown_and_labelled_as_that(self):
        """Move a blind from the phone and the tile stops lying until refresh."""
        self.app._devices = [Device('BLIND#1', name='Blind One',
                                    driver='switchbot')]
        self.recorder.capabilities = lambda d: {'position', 'state'}
        self.recorder.last_told = {'BLIND#1': {'position': 0, 'at': 1000.0}}
        client = self.signed_in()

        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BLIND#1'][0]

        self.assertEqual(entry['position'], 0)
        self.assertEqual(entry['from'], 'told')
        self.assertEqual(entry['told_at'], 1000.0)

    def test_a_card_never_mixes_what_was_read_with_what_was_told(self):
        """One card carries one label, so it must carry one kind of number.

        A bulb that answers about its power but says nothing about brightness
        would otherwise show a read power beside a remembered brightness under
        a single "read", which is a lie about half the card.
        """
        self.app._devices = [Device('BULB#1', name='Lamp', lan=True)]
        self.recorder.capabilities = lambda d: {'power', 'brightness', 'state'}
        self.recorder.last_told = {'BULB#1': {'brightness': 15, 'at': 1000.0}}
        self.recorder.states = {'BULB#1': {'power': 'on'}}
        client = self.signed_in()
        client.act('states')

        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BULB#1'][0]

        self.assertEqual(entry['power'], 'on')
        self.assertEqual(entry['from'], 'read')
        self.assertIsNone(entry['brightness'],
                          'a remembered number was passed off as a reading')

    def test_what_the_device_said_wins_over_what_we_told_it(self):
        """A reading is the device's own answer; our memory is only a memory."""
        self.app._devices = [Device('BLIND#1', name='Blind One',
                                    driver='switchbot')]
        self.recorder.capabilities = lambda d: {'position', 'state'}
        self.recorder.last_told = {'BLIND#1': {'position': 0, 'at': 1000.0}}
        self.recorder.states = {'BLIND#1': {'position': 70}}
        client = self.signed_in()
        client.act('states')

        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BLIND#1'][0]

        self.assertEqual(entry['position'], 70)
        self.assertEqual(entry['from'], 'read')
        self.assertNotIn('told_at', entry)

    def test_a_waiting_sequence_is_lit_like_the_channel_that_is_on(self):
        """Both mean "this is the one that is going", so both are drawn alike.

        Compared against each other rather than against a colour written down
        here: the point is that the two agree, not that either is orange today.
        """
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        def fill(selector):
            found = re.search(
                re.escape(selector) + r'\s*\{[^}]*background-image:\s*([^;]+);',
                page)
            self.assertIsNotNone(found, 'no fill for %s' % selector)
            return found.group(1).strip()

        self.assertEqual(fill('button.tile.waiting'),
                         fill('#tvPanel .card.lit'),
                         'the waiting tile and the live channel have drifted')
        # And the lit edge is dropped on both, because the whole tile is the
        # signal once it is filled.
        self.assertIn('button.tile.waiting::before { display: none; }', page)

    def test_a_box_that_may_not_unlock_shows_no_unlock_button(self):
        """Absent, not present and refusing. A button that always says no is a
        button people learn to press twice."""
        self.app._devices = [Device('LK1', name='Front Door',
                                    driver='switchbot', model='Lock Vision')]
        self.recorder.capabilities = lambda d: {'lock', 'unlock', 'state'}
        self.recorder.allow_unlock = False
        client = self.signed_in()

        self.assertFalse(client.state()['data']['allow_unlock'])

    def test_a_box_that_may_unlock_says_so_to_the_page(self):
        self.app._devices = [Device('LK1', name='Front Door',
                                    driver='switchbot', model='Lock Vision')]
        self.recorder.capabilities = lambda d: {'lock', 'unlock', 'state'}
        self.recorder.allow_unlock = True
        client = self.signed_in()

        self.assertTrue(client.state()['data']['allow_unlock'])

    def test_the_page_hides_the_unlock_button_unless_the_box_allows_it(self):
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        self.assertIn("caps.indexOf('unlock') >= 0 && state.allow_unlock",
                      page)
        # And asks first only where the box has been told to, rather than
        # unconditionally.
        self.assertIn('state.confirm_unlock', page)
        self.assertIn('window.confirm', page)

    def test_a_box_that_does_not_ask_first_says_so_to_the_page(self):
        """Off by default: the permission above it is already deliberate."""
        self.app._devices = [Device('LK1', name='Front Door',
                                    driver='switchbot', model='Lock Vision')]
        self.recorder.capabilities = lambda d: {'lock', 'unlock', 'state'}
        self.recorder.allow_unlock = True
        client = self.signed_in()

        self.assertFalse(client.state()['data']['confirm_unlock'])

    def test_a_box_told_to_ask_first_says_that_too(self):
        self.app._devices = [Device('LK1', name='Front Door',
                                    driver='switchbot', model='Lock Vision')]
        self.recorder.capabilities = lambda d: {'lock', 'unlock', 'state'}
        self.recorder.allow_unlock = True
        self.recorder.confirm_unlock = True
        client = self.signed_in()

        self.assertTrue(client.state()['data']['confirm_unlock'])

    def test_unlocking_through_the_remote_reaches_the_gate(self):
        """The remote does not decide; it routes and reports what came back."""
        refused = []
        self.app._devices = [Device('LK1', name='Front Door',
                                    driver='switchbot', model='Lock Vision')]
        self.recorder.capabilities = lambda d: {'lock', 'unlock', 'state'}
        self.recorder.allow_unlock = False

        def _unlock(device):
            refused.append(device.device_id)
            raise ControlError('Unlocking is switched off on this box.')
        self.recorder.unlock = _unlock
        client = self.signed_in()

        answer = client.act('unlock', target='LK1')

        self.assertFalse(answer['data']['ok'])
        self.assertIn('switched off', answer['data']['message'])
        self.assertEqual(refused, ['LK1'], 'the remote answered for the gate')

    def test_unlocking_something_that_is_not_a_lock_is_refused(self):
        self.app._devices = [Device('AA:BB', name='Lamp', lan=True)]
        client = self.signed_in()

        answer = client.act('unlock', target='AA:BB')

        self.assertFalse(answer['data']['ok'])
        self.assertIn('cannot be unlocked', answer['data']['message'])

    # -- beacons -----------------------------------------------------------

    def beacon(self):
        """A beacon beside the lights, with a clip list and a state."""
        self.app._devices.append(Device('BE:01', name='Kitchen',
                                        driver='speaker', lan=True,
                                        ip='10.0.0.60'))
        self.recorder.command_map['BE:01'] = ['Stop', 'goodnight',
                                              'hardboiled complete']
        self.recorder.states['BE:01'] = {
            'playing': 'goodnight', 'paused': False, 'elapsed': 62.0,
            'duration': 180.0, 'volume': 40, 'controls': True,
            'free': 24 * 1024 ** 3 + 1024 ** 3 // 2}
        return 'BE:01'

    def test_a_beacon_is_on_the_snapshot_with_what_it_is_playing(self):
        self.beacon()
        # A plug with an address of its own, to show only a beacon's is sent.
        self.app._devices.append(Device('KA:01', name='Porch Plug',
                                        driver='kasa', lan=True,
                                        ip='10.0.0.70'))
        client = self.signed_in()
        client.act('beacons')

        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BE:01'][0]

        self.assertIn('playback', entry['caps'])
        self.assertEqual(entry['playing'], 'goodnight')
        self.assertEqual(entry['elapsed'], 62.0)
        self.assertEqual(entry['duration'], 180.0)
        self.assertEqual(entry['volume'], 40)
        self.assertTrue(entry['controls'])
        self.assertEqual(entry['free'], '24 GB')
        self.assertEqual(entry['ip'], '10.0.0.60')
        self.assertEqual(entry['songs'], [],
                         'a beacon with no songs has some')
        self.assertEqual(entry['queued'], [], 'nothing was waiting')
        self.recorder.states['BE:01'] = dict(self.recorder.states['BE:01'],
                                             queued=['two'])
        client.act('beacons')
        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BE:01'][0]
        self.assertEqual(entry['queued'], ['two'])
        self.assertEqual(entry['from'], 'read')
        # Only a beacon's card shows where it is: the others are asked about
        # every device that has an address to show.
        others = [d for d in client.state()['data']['devices']
                  if d['id'] != 'BE:01'
                  and self.app.device_by_id(d['id']).ip]
        self.assertTrue(others, 'no other device with an address to test')
        for other in others:
            self.assertIsNone(other['ip'], other['name'])
        self.assertEqual(entry['commands'],
                         ['Stop', 'goodnight', 'hardboiled complete'])
        labels = [d['label'] for d in client.state()['data']['drivers']
                  if d['id'] == 'speaker']
        self.assertEqual(labels, ['Beacon'])

    def test_the_snapshot_says_which_clips_are_songs(self):
        self.beacon()
        self.recorder.song_map['BE:01'] = ['hardboiled complete']
        self.recorder.song_map['EE:FF'] = ['not a beacon']
        client = self.signed_in()

        devices = dict((d['id'], d) for d in client.state()['data']['devices'])

        self.assertEqual(devices['BE:01']['songs'], ['hardboiled complete'])
        self.assertEqual(devices['EE:FF']['songs'], [],
                         'a blaster was asked for songs')

    def test_the_beacon_poll_reads_the_beacons_and_keeps_the_lights(self):
        """The tab polls every few seconds. Asking every bulb in the house
        for a progress bar would be the wrong price; blanking every bulb on
        the Home tab because only the beacons were asked would be worse."""
        self.beacon()
        self.recorder.states['AA:BB'] = {'power': 'on', 'brightness': 70}
        client = self.signed_in()
        client.act('states')
        asked = []
        real = self.recorder.get_states
        self.recorder.get_states = lambda devices, timeout=3.0: (
            asked.extend(d.device_id for d in devices) or real(devices))

        answer = client.act('beacons')

        self.assertTrue(answer['data']['ok'])
        self.assertEqual(asked, ['BE:01'], 'the poll asked the lights too')
        devices = dict((d['id'], d) for d in
                       client.state()['data']['devices'])
        self.assertEqual(devices['AA:BB']['power'], 'on',
                         'the beacon poll blanked the lights')
        self.assertEqual(devices['BE:01']['playing'], 'goodnight')

    def test_pause_resume_and_volume_reach_the_beacon(self):
        self.beacon()
        client = self.signed_in()

        self.assertEqual(client.act('pause', target='BE:01')['data'],
                         {'ok': True, 'message': 'Kitchen paused'})
        self.assertEqual(client.act('resume', target='Kitchen')['data'],
                         {'ok': True, 'message': 'Kitchen playing'})
        self.assertEqual(client.act('volume', target='BE:01',
                                    value='40')['data'],
                         {'ok': True, 'message': 'Kitchen at 40%'})
        self.assertEqual(self.recorder.calls, [
            ('pause', 'BE:01'), ('resume', 'BE:01'), ('volume', 'BE:01', 40)])

        self.assertFalse(client.act('volume', target='BE:01',
                                    value='loud')['data']['ok'])
        self.assertEqual(client.act('pause')['data']['message'],
                         'That needs the beacon it is for')
        self.assertEqual(client.act('pause', target='EE:FF')['data'],
                         {'ok': False,
                          'message': 'Hall Blaster does not play anything'})
        self.assertEqual(len(self.recorder.calls), 3)

    def test_the_snapshot_holds_what_the_beacon_was_just_set_to(self):
        """Aryez, on beacon1: the volume changed, and the slider went back
        to the number before. The page redraws from the snapshot 600 ms
        after an action, and the snapshot still held the last poll's reading,
        which outranks anything told. So the beacon is read back after each
        of these, and the snapshot takes what it says."""
        self.beacon()
        client = self.signed_in()
        client.act('beacons')

        def beacon():
            return [d for d in client.state()['data']['devices']
                    if d['id'] == 'BE:01'][0]

        self.assertEqual(beacon()['volume'], 40)

        # The stand-in beacon now says what a real one would after each.
        self.recorder.states['BE:01'] = dict(
            self.recorder.states['BE:01'], volume=56)
        client.act('volume', target='BE:01', value='56')
        self.assertEqual(beacon()['volume'], 56,
                         'the slider would snap back to the old volume')

        self.recorder.states['BE:01'] = dict(
            self.recorder.states['BE:01'], paused=True)
        client.act('pause', target='BE:01')
        self.assertTrue(beacon()['paused'], 'Pause would still say Pause')

        self.recorder.states['BE:01'] = dict(
            self.recorder.states['BE:01'], paused=False)
        client.act('resume', target='BE:01')
        self.assertFalse(beacon()['paused'], 'Resume would still say Resume')

    def test_a_beacon_that_does_not_answer_back_keeps_its_card(self):
        """The read-back is a second request at the Pi. If that one gets
        nothing, the card stays as the last poll left it rather than going
        blank -- and the volume just set still shows, from what was told."""
        self.beacon()
        client = self.signed_in()
        client.act('beacons')

        self.recorder.states['BE:01'] = None
        answer = client.act('volume', target='BE:01', value='56')

        self.assertTrue(answer['data']['ok'])
        entry = [d for d in client.state()['data']['devices']
                 if d['id'] == 'BE:01'][0]
        self.assertEqual(entry['playing'], 'goodnight',
                         'a silent read-back blanked the card')

    # -- folding the Home tab's own sections -------------------------------

    def test_maintenance_stays_and_dims_what_must_wait(self):
        """Run in the stub browser: with the television on, all nine jobs
        are there, the seven that need it off disabled and said to; with it
        off, none are; with no Paragon TV at all, no section."""
        import subprocess
        import tempfile
        import tv

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.signed_in()
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]

        def draw(television, then=None):
            # With `then`, the page is drawn once, the television changes
            # under it, and it redraws -- a tablet left open all evening.
            seed = (
                "var THEN = %s;\n" % json.dumps(
                    dict(snapshot, tv=then) if then else None) +
                "var SNAPSHOT = %s;\n"
                "global.fetch = function (path) {\n"
                "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
                "  return Promise.resolve({status: 200, ok: true,\n"
                "    json: function () { return Promise.resolve(body); }});\n"
                "};\n" % json.dumps(dict(snapshot, tv=television)))
            tail = (
                "\nfunction settle(n) { return n ? new Promise(function (r) {\n"
                "  setImmediate(r); }).then(function () { return settle(n - 1); })\n"
                "  : Promise.resolve(); }\n"
                "settle(4).then(function () {\n"
                "  if (!THEN) { return; }\n"
                "  SNAPSHOT = THEN;\n"
                "  return load().then(function () { return settle(4); });\n"
                "}).then(function () {\n"
                "  var jobs = document.getElementById('tv_jobList').children;\n"
                "  console.log(JSON.stringify({\n"
                "    hidden: document.getElementById('tv_jobs').hidden,\n"
                "    tag: document.getElementById('tv_jobsTag').textContent,\n"
                "    wait: !document.getElementById('tv_jobsWait').hidden,\n"
                "    jobs: jobs.map(function (b) { return [b.textContent, !!b.disabled]; })\n"
                "  }));\n"
                "});\n")
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script + tail)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self.assertEqual(proc.returncode, 0, said[:900])
            return json.loads(said.strip().splitlines()[-1])

        television = {'ready': True, 'installed': True, 'running': True,
                      'channel': 5, 'channel_name': 'IKON', 'art': False,
                      'player': {}, 'input': {}, 'channels': [], 'now': {},
                      'tasks': tv.task_list()}

        on = draw(television)
        self.assertFalse(on['hidden'], 'Maintenance vanished with the TV on')
        self.assertEqual(len(on['jobs']), len(tv.TASKS))
        live = [label for label, disabled in on['jobs'] if not disabled]
        self.assertEqual(live, ['Reload skin', 'Reboot the box'])
        self.assertTrue(on['wait'])
        self.assertEqual(on['tag'], 'SOME NEED THE TV OFF')

        off = draw(dict(television, running=False, channel=None))
        self.assertFalse(off['hidden'])
        self.assertEqual([label for label, disabled in off['jobs']
                          if disabled], [], 'a job dimmed with the TV off')
        self.assertFalse(off['wait'])
        self.assertEqual(off['tag'], '')

        switched = draw(dict(television, running=False, channel=None),
                        then=television)
        # A real browser empties the list on textContent = ''; the stub keeps
        # the old buttons ahead of the new, so the last set is the page now.
        self.assertEqual([label for label, disabled
                          in switched['jobs'][-len(tv.TASKS):]
                          if not disabled],
                         ['Reload skin', 'Reboot the box'],
                         'switched on under an open page, and not dimmed')

        # With no Paragon TV the whole tab is absent, and the section starts
        # hidden in the markup -- which this stub browser cannot see, so it
        # is read from the page itself.
        self.assertIn('<section id="tv_jobs" hidden>', page)

    def test_keys_held_down_behave_like_a_physical_remote(self):
        """Aryez: long press, like the physical remote. Run in the stub
        browser with a clock the test turns, and every press the page sends
        written down: arrows and volume repeat while held and stop the
        moment they are let go of; OK held sends the long-press action; a
        tap is still one press."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]

        seed = (
            "var NOW = 0, TIMERS = [], NEXT = 1, SENT = [], HEARD = {};\n"
            "global.setTimeout = function (fn, ms) {\n"
            "  var t = {id: NEXT++, at: NOW + (ms || 0), fn: fn};\n"
            "  TIMERS.push(t); return t.id; };\n"
            "global.setInterval = function (fn, ms) {\n"
            "  var t = {id: NEXT++, at: NOW + ms, every: ms, fn: fn};\n"
            "  TIMERS.push(t); return t.id; };\n"
            "global.clearTimeout = global.clearInterval = function (id) {\n"
            "  TIMERS = TIMERS.filter(function (t) { return t.id !== id; }); };\n"
            "function advance(ms) {\n"
            "  var end = NOW + ms;\n"
            "  while (true) {\n"
            "    var due = TIMERS.filter(function (t) { return t.at <= end; })\n"
            "      .sort(function (a, b) { return a.at - b.at; })[0];\n"
            "    if (!due) { break; }\n"
            "    NOW = due.at;\n"
            "    if (due.every) { due.at += due.every; }\n"
            "    else { TIMERS = TIMERS.filter(function (t) { return t !== due; }); }\n"
            "    due.fn();\n"
            "  }\n"
            "  NOW = end;\n"
            "}\n"
            "global.fetch = function (path, init) {\n"
            "  var body = init && init.body ? JSON.parse(init.body) : {};\n"
            "  if (body.action === 'tv.press') { SENT.push(body.button); }\n"
            "  return new Promise(function () {});\n"
            "};\n"
            "El.prototype.addEventListener = function (name, fn) {\n"
            "  (this.on = this.on || {})[name] = fn; };\n"
            "document.addEventListener = function (name, fn) {\n"
            "  (HEARD[name] = HEARD[name] || []).push(fn); };\n"
            "var KEYS = {};\n"
            "['up', 'down', 'select', 'volumeup', 'volumedown', 'back']\n"
            "  .forEach(function (name) {\n"
            "    var key = new El('button');\n"
            "    key.getAttribute = function () { return name; };\n"
            "    KEYS[name] = key; });\n"
            "var plainAll = document.querySelectorAll;\n"
            "document.querySelectorAll = function (q) {\n"
            "  if (q === '[data-press]') {\n"
            "    return Object.keys(KEYS).map(function (k) { return KEYS[k]; });\n"
            "  }\n"
            "  return plainAll.call(document, q); };\n")
        tail = (
            "\nfunction fire(key, name, extra) {\n"
            "  var handler = KEYS[key].on && KEYS[key].on[name];\n"
            "  if (handler) { handler(extra || {button: 0, preventDefault: function () {}}); }\n"
            "}\n"
            "function take() { var s = SENT.slice(); SENT.length = 0; return s; }\n"
            "var out = {};\n"
            "fire('up', 'pointerdown'); advance(100); fire('up', 'pointerup');\n"
            "fire('up', 'click'); out.tap = take();\n"
            "fire('down', 'pointerdown'); advance(1000); fire('down', 'pointerup');\n"
            "advance(1000); fire('down', 'click'); out.hold = take();\n"
            "fire('volumeup', 'pointerdown'); advance(700);\n"
            "fire('volumeup', 'pointerleave'); advance(2000); out.slid = take();\n"
            "fire('volumedown', 'pointerdown'); advance(25000); out.runaway = take();\n"
            "fire('volumedown', 'pointerup'); fire('volumedown', 'click');\n"
            "fire('up', 'pointerdown'); advance(600);\n"
            "document.hidden = true; HEARD.visibilitychange.forEach(function (f) { f(); });\n"
            "document.hidden = false; advance(2000); out.hidden = take();\n"
            "fire('up', 'pointercancel');\n"
            "fire('select', 'pointerdown'); advance(200); fire('select', 'pointerup');\n"
            "fire('select', 'click'); out.ok_tap = take();\n"
            "fire('select', 'pointerdown'); advance(600); fire('select', 'pointerup');\n"
            "fire('select', 'click'); out.ok_held = take();\n"
            "fire('select', 'pointerdown'); advance(200); fire('select', 'pointerleave');\n"
            "advance(1000); fire('select', 'pointerup'); out.ok_slid = take();\n"
            "fire('select', 'pointercancel');\n"
            "fire('select', 'click'); fire('up', 'click'); out.keyboard = take();\n"
            "fire('up', 'pointerdown', {button: 2}); advance(1000); out.right = take();\n"
            "fire('back', 'click'); out.other = take();\n"
            "var menu = {prevented: false};\n"
            "fire('select', 'contextmenu', {preventDefault: function () { menu.prevented = true; }});\n"
            "out.callout = menu.prevented;\n"
            "var arrow = {prevented: false};\n"
            "fire('up', 'contextmenu', {preventDefault: function () { arrow.prevented = true; }});\n"
            "out.arrow_callout = arrow.prevented;\n"
            "console.log(JSON.stringify(out));\n")
        folder = tempfile.mkdtemp()
        try:
            path = os.path.join(folder, 'run.js')
            out = io.open(path, 'w', encoding='utf-8')
            try:
                out.write(browser + '\n' + seed + '\n' + script + tail)
            finally:
                out.close()
            proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            said = proc.communicate()[0].decode('utf-8', 'replace')
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual(proc.returncode, 0, said[:900])
        facts = json.loads(said.strip().splitlines()[-1])

        self.assertEqual(facts['tap'], ['up'], 'a tap was not one press')
        # One as the finger lands, then from 400 ms every 125 ms to 1000 ms.
        self.assertEqual(facts['hold'], ['down'] * 5)
        self.assertEqual(facts['slid'], ['volumeup'] * 3,
                         'it kept pressing after the finger slid off')
        # However long it is held, 20 s is the end of it.
        self.assertEqual(len(facts['runaway']), 1 + (20000 - 400) // 125)
        # 0 and 525 ms before the page went out of sight at 600, and
        # nothing in the two seconds after.
        self.assertEqual(facts['hidden'], ['up'] * 2,
                         'it kept pressing with the page out of sight')
        self.assertEqual(facts['ok_tap'], ['select'])
        self.assertEqual(facts['ok_held'], ['context'],
                         'OK held did not send the long press, or sent OK too')
        self.assertEqual(facts['ok_slid'], [], 'a slid-off OK still pressed')
        self.assertEqual(facts['keyboard'], ['select', 'up'],
                         'Enter on a focused key stopped working')
        self.assertEqual(facts['right'], [], 'a right-click pressed')
        self.assertEqual(facts['other'], ['back'])
        self.assertTrue(facts['callout'], "the phone's long-press menu opens")
        self.assertTrue(facts['arrow_callout'],
                        "the phone's long-press menu opens on an arrow")

    def test_quiet_and_louder_light_like_the_channel_you_are_watching(self):
        """Aryez: the active one should look like the playing channel, the
        bright red and orange fill. Compared against that card rather than a
        colour written here -- the point is that the two agree."""
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        def rule(selector, prop):
            # The whole property name: `color` is not `border-color`.
            found = re.search(re.escape(selector) + r'\s*\{[^}]*?(?<![-\w])'
                              + re.escape(prop) + r':\s*([^;]+);', page)
            self.assertIsNotNone(found, 'no %s for %s' % (prop, selector))
            return found.group(1).strip()

        self.assertEqual(rule('#tv_tuneRow button.on', 'background'),
                         rule('#tvPanel .card.lit', 'background-image'))
        ink = re.search(r'((?:#tvPanel \.card\.lit[^,{]*,\s*)*'
                        r'#tvPanel \.card\.lit[^,{]*)\{ color: ([^;]+); \}',
                        page).group(2)
        self.assertEqual(rule('#tv_tuneRow button.on', 'color'), ink)

    def test_the_lit_one_follows_the_volume(self):
        """Run in the stub browser, with a class list that remembers: at the
        quiet level Quiet is lit, at the normal one Louder, between them
        neither -- and a press's flash does not put the light out."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.signed_in()
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]

        def lit(quiet, normal):
            television = {'ready': True, 'installed': True, 'running': True,
                          'channel': 5, 'channel_name': 'IKON', 'art': False,
                          'player': {'quiet': quiet, 'normal': normal,
                                     'volume': 50},
                          'input': {}, 'channels': [], 'now': {}, 'tasks': []}
            seed = (
                "var SNAPSHOT = %s;\n"
                "global.fetch = function (path) {\n"
                "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
                "  return Promise.resolve({status: 200, ok: true,\n"
                "    json: function () { return Promise.resolve(body); }});\n"
                "};\n"
                "var plain = document.getElementById;\n"
                "document.getElementById = function (id) {\n"
                "  var node = plain.call(document, id);\n"
                "  if (!node.names) {\n"
                "    node.names = {};\n"
                "    node.classList = {\n"
                "      add: function (c) { node.names[c] = true; },\n"
                "      remove: function (c) { delete node.names[c]; },\n"
                "      contains: function (c) { return !!node.names[c]; },\n"
                "      toggle: function (c, on) {\n"
                "        if (on === undefined) { on = !node.names[c]; }\n"
                "        if (on) { node.names[c] = true; } else { delete node.names[c]; }\n"
                "        return on; } };\n"
                "  }\n"
                "  return node;\n"
                "};\n" % json.dumps(dict(snapshot, tv=television)))
            tail = (
                "\nsetImmediate(function () { setImmediate(function () {\n"
                "  var q = document.getElementById('tv_quietKey');\n"
                "  var l = document.getElementById('tv_louderKey');\n"
                "  press('quiet', q); press('louder', l);\n"
                "  console.log(JSON.stringify([!!q.names.on, !!l.names.on]));\n"
                "}); });\n")
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script + tail)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self.assertEqual(proc.returncode, 0, said[:900])
            return json.loads(said.strip().splitlines()[-1])

        self.assertEqual(lit(True, False), [True, False])
        self.assertEqual(lit(False, True), [False, True])
        self.assertEqual(lit(False, False), [False, False])

    def test_quiet_and_louder_sit_under_on_now_and_are_wired(self):
        """Aryez: in place of Channel down and Channel up -- which had no
        click handler, and did nothing. data-press is what wires a key, so
        a button without it is a button that does nothing again."""
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        row = re.search(r'<div class="row" id="tv_tuneRow"[^>]*>(.*?)</div>',
                        page, re.S).group(1)

        self.assertIn('data-press="quiet"', row)
        self.assertIn('data-press="louder"', row)
        self.assertEqual(re.findall(r'>([^<]+)</button>', row),
                         ['Quiet', 'Louder'])
        self.assertNotIn('Channel down', page)
        self.assertNotIn('tv_chanUp', page)
        # Only buttons the television half knows: a name it does not have
        # comes back "Unknown button".
        import tv
        markup = page[:page.index('<script>')]
        for name in re.findall(r'data-press="([^"]+)"', markup):
            self.assertIn(name, tv.BUTTONS, name)

    def test_sequences_scenes_and_all_lights_fold_and_are_remembered(self):
        """Aryez: the driver sections could be folded away, and Sequences,
        Scenes and All lights could not. Run in the stub browser, with the
        headings actually tapped: open on a first visit, a tap folds and is
        written down, a second tap opens, and a phone that folded one finds
        it folded next time."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]
        folds = [('sequencesHead', 'sequences'), ('scenesHead', 'scenes'),
                 ('allHead', 'allBody'),
                 ('tv_onairHead', 'tv_onairBody'),
                 ('tv_remoteHead', 'tv_remoteBody'),
                 ('tv_jobsHead', 'tv_jobsBody'),
                 ('tv_channelsHead', 'tv_channelsBody')]
        for head, body in folds:
            self.assertIn('<button class="head" id="%s"' % head, page)
            self.assertIn('id="%s"' % body, page)

        def run(saved):
            seed = (
                "El.prototype.addEventListener = function (name, fn) {\n"
                "  (this.on = this.on || {})[name] = fn; };\n"
                "El.prototype.setAttribute = function (name, value) {\n"
                "  (this.attrs = this.attrs || {})[name] = value; };\n"
                "var SAVED = %s;\n"
                "for (var k in SAVED) { localStorage.setItem(k, SAVED[k]); }\n"
                % json.dumps(saved))
            tail = (
                "\nvar FOLDED = %s, out = {};\n"
                "function look(pair) {\n"
                "  var h = document.getElementById(pair[0]);\n"
                "  var b = document.getElementById(pair[1]);\n"
                "  return {hidden: b.hidden, expanded: (h.attrs || {})['aria-expanded'],\n"
                "          saved: localStorage.getItem('paragon.section.home.' + pair[1])};\n"
                "}\n"
                "FOLDED.forEach(function (pair) {\n"
                "  var h = document.getElementById(pair[0]);\n"
                "  var at = [look(pair)];\n"
                "  if (h.on && h.on.click) { h.on.click(); at.push(look(pair));\n"
                "                            h.on.click(); at.push(look(pair)); }\n"
                "  out[pair[1]] = at;\n"
                "});\n"
                "console.log(JSON.stringify(out));\n" % json.dumps(folds))
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script + tail)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self.assertEqual(proc.returncode, 0, said[:900])
            return json.loads(said.strip().splitlines()[-1])

        facts = run({})
        for _head, body in folds:
            first, folded, opened = facts[body]
            self.assertEqual(first, {'hidden': False, 'expanded': 'true',
                                     'saved': None},
                             '%s is not open on a first visit' % body)
            self.assertEqual(folded, {'hidden': True, 'expanded': 'false',
                                      'saved': '0'},
                             'tapping %s did not fold it' % body)
            self.assertEqual(opened, {'hidden': False, 'expanded': 'true',
                                      'saved': '1'},
                             'tapping %s again did not open it' % body)

        facts = run({'paragon.section.home.scenes': '0'})
        self.assertEqual(facts['scenes'][0]['hidden'], True,
                         'a folded section came back open')
        self.assertEqual(facts['scenes'][0]['expanded'], 'false')
        self.assertEqual(facts['sequences'][0]['hidden'], False,
                         'folding one folded another')

    # -- reading the house when the remote is opened -----------------------

    def test_the_remote_keeps_what_the_sweep_heard(self):
        """Laid over what is known, like the beacons' poll: a lamp the sweep
        heard is shown as read, a device it did not ask keeps its reading,
        and a bulb that missed one reply keeps its last one rather than
        going blank. Not a read of the house -- cloud lights were not in it
        -- so opening the remote still reads."""
        self.recorder.states['AA:BB'] = {'power': 'on', 'brightness': 70}
        self.recorder.states['CC:DD'] = {'power': 'on', 'brightness': 30}
        client = self.signed_in()
        client.act('states')
        read_at = self.server._states_at

        kept = self.server.take_reading({'AA:BB': {'power': 'off'},
                                         'CC:DD': None})
        self.server.refresh(self.app)

        self.assertEqual(kept, 1)
        devices = dict((d['id'], d) for d in client.state()['data']['devices'])
        self.assertEqual(devices['AA:BB']['power'], 'off',
                         'what the sweep heard is not on the phone')
        self.assertEqual(devices['AA:BB']['from'], 'read')
        self.assertEqual(devices['CC:DD']['power'], 'on',
                         'a missed reply blanked the card')
        self.assertEqual(self.server._states_at, read_at,
                         'a LAN sweep counted as reading the whole house')
        self.assertEqual(self.server.take_reading({'AA:BB': None}), 0)
        self.assertEqual(self.server.take_reading(None), 0)

    def test_opening_the_remote_reads_the_devices_once_a_minute(self):
        """Aryez: a lamp that was already on showed as off until it was
        switched off and on again, because nothing read it. The page now
        reads the house when it is opened -- but a phone picked up twice in a
        minute reuses the first read, since a cloud light is a rationed
        request each time. "Read the lights" is never held back."""
        self.recorder.states['AA:BB'] = {'power': 'on', 'brightness': 70}
        asked = []
        real = self.recorder.get_states
        self.recorder.get_states = lambda devices, timeout=3.0: (
            asked.append(len(devices)) or real(devices))
        client = self.signed_in()

        first = client.act('states', opened=True)['data']
        self.assertTrue(first['ok'])
        self.assertNotIn('fresh', first)
        self.assertEqual(len(asked), 1, 'opening the remote read nothing')
        lamp = [d for d in client.state()['data']['devices']
                if d['id'] == 'AA:BB'][0]
        self.assertEqual(lamp['power'], 'on')
        self.assertEqual(lamp['from'], 'read')

        again = client.act('states', opened=True)['data']
        self.assertTrue(again['ok'])
        self.assertTrue(again['fresh'])
        self.assertEqual(len(asked), 1, 'reopened within a minute, read again')

        client.act('states')
        self.assertEqual(len(asked), 2, 'Read the lights was held back')

        # A minute on, opening reads again.
        self.server._states_at -= self.lib.OPENED_FRESH + 1
        self.assertNotIn('fresh', client.act('states', opened=True)['data'])
        self.assertEqual(len(asked), 3, 'a stale read was reused')

    def test_the_page_reads_the_house_when_opened_and_when_brought_back(self):
        """Run, not read: the page in the stub browser, with every request
        it makes written down. Opening it asks for a read and then redraws;
        coming back to the front asks again; a read the box says is fresh
        does not cost another redraw."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.signed_in()
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]

        def run(fresh):
            seed = (
                "var SNAPSHOT = %s, FRESH = %s, SENT = [], HEARD = {};\n"
                "document.addEventListener = function (name, fn) {\n"
                "  (HEARD[name] = HEARD[name] || []).push(fn); };\n"
                "global.fetch = function (path, init) {\n"
                "  var body = init && init.body ? JSON.parse(init.body) : null;\n"
                "  SENT.push(body ? body : path);\n"
                "  var answer = path.indexOf('/api/state') >= 0 ? SNAPSHOT\n"
                "    : {ok: true, fresh: FRESH || undefined};\n"
                "  return Promise.resolve({status: 200, ok: true,\n"
                "    json: function () { return Promise.resolve(answer); }});\n"
                "};\n" % (json.dumps(snapshot), 'true' if fresh else 'false'))
            tail = (
                "\nfunction settle(n) { return n ? new Promise(function (r) {\n"
                "  setImmediate(r); }).then(function () { return settle(n - 1); })\n"
                "  : Promise.resolve(); }\n"
                "settle(20).then(function () {\n"
                "  var opened = SENT.slice();\n"
                "  SENT.length = 0;\n"
                "  (HEARD.visibilitychange || []).forEach(function (fn) { fn(); });\n"
                "  return settle(20).then(function () {\n"
                "    console.log(JSON.stringify({opened: opened, back: SENT}));\n"
                "  });\n"
                "});\n")
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script + tail)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self.assertEqual(proc.returncode, 0, said[:900])
            return json.loads(said.strip().splitlines()[-1])

        read = {'action': 'states', 'opened': True}
        facts = run(fresh=False)
        self.assertEqual(facts['opened'],
                         ['/api/state', read, '/api/state'],
                         'opening did not read the house and redraw')
        self.assertEqual(facts['back'], [read, '/api/state'],
                         'coming back to the front did not read again')

        facts = run(fresh=True)
        self.assertEqual(facts['opened'], ['/api/state', read],
                         'a fresh read still cost a redraw')

    def test_a_beacon_poll_is_not_written_to_the_log(self):
        """Every three seconds while the tab is open. The line that says
        who ran a sequence must not be buried under it."""
        import xbmc

        self.beacon()
        client = self.signed_in()
        del xbmc.LOG_LINES[:]

        client.act('beacons')
        client.act('states')
        client.act('pause', target='BE:01')

        asked = [message.split(': ', 1)[1] for _level, message
                 in xbmc.LOG_LINES if 'asked for' in message]
        self.assertEqual(asked, ['Web remote: 127.0.0.1 asked for pause "Kitchen"'])

    def test_the_page_draws_a_snapshot_with_a_beacon_in_it(self):
        """The load test runs the script; this runs the render, with the
        snapshot the box really sends, and each tab remembered -- once with
        a beacon in the house and once without. A card built on a field the
        snapshot does not have is a TypeError, and a TypeError in render is
        a blank page. So is a remembered tab whose panel is gone."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')

        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        self.beacon()
        client = self.signed_in()
        client.act('beacons')
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]
        without = dict(snapshot, devices=[d for d in snapshot['devices']
                                          if d['id'] != 'BE:01'])

        for has_beacon in (True, False):
            for tab in self.REMEMBERED_TABS:
                said = self._draw(node, browser, script,
                                  snapshot if has_beacon else without, tab)
                facts = json.loads(said.strip().splitlines()[-1])
                where = 'with %r remembered%s' % (
                    tab or 'nothing', '' if has_beacon else ', no beacon')
                self.assertTrue(facts['visible'],
                                'every panel hidden %s' % where)
                if not has_beacon:
                    self.assertEqual(facts['cards'], [], where)
                    continue
                self.assertEqual(facts['cards'], ['BE:01'], where)
                card = facts['card']
                self.assertEqual(card['now'], 'Playing - goodnight', where)
                self.assertEqual(card['pause'], 'Pause', where)
                self.assertFalse(card['pause_hidden'], where)
                self.assertFalse(card['dim_hidden'], where)
                self.assertEqual(card['volume'], '40', where)
                self.assertEqual(card['where'], '10.0.0.60 - 24 GB free',
                                 where)
                self.assertFalse(card['where_hidden'], where)
                self.assertEqual(card['at'], '1:02', where)
                self.assertEqual(card['length'], '3:00', where)
                # 62 of 180 seconds.
                self.assertTrue(card['width'].startswith('34.4'), where)
                self.assertEqual(card['clips'],
                                 ['goodnight', 'hardboiled complete'], where)
                self.assertEqual(card['lit'], ['goodnight'], where)

        # A beacon with songs: the phrases, then a heading, then Random song
        # and the songs -- and the song that is playing is the lit one.
        tuned = dict(snapshot, devices=[
            dict(d, commands=['Stop', 'Random song', 'goodnight',
                              'hardboiled complete', 'Stargazer'],
                 songs=['Stargazer'], playing='Stargazer')
            if d['id'] == 'BE:01' else d for d in snapshot['devices']])
        said = self._draw(node, browser, script, tuned, 'beacons')
        card = json.loads(said.strip().splitlines()[-1])['card']
        self.assertEqual(card['kids'], [
            ['BUTTON', '', 'goodnight'],
            ['BUTTON', '', 'hardboiled complete'],
            ['BUTTON', 'label songs', ''],
            ['BUTTON', 'shuffle', 'Random song'],
            ['DIV', 'shelf', '']])
        self.assertEqual(card['shelf'], ['Stargazer'])
        self.assertFalse(card['shelf_hidden'], 'one song, folded away')
        self.assertEqual(card['lit'], ['Stargazer'])

        # A library -- beacon1 has hundreds -- starts folded, with Random
        # song still out beside the heading.
        many = ['Song %03d' % n for n in range(40)]
        library = dict(snapshot, devices=[
            dict(d, commands=['Stop', 'Random song', 'goodnight'] + many,
                 songs=many, playing=None)
            if d['id'] == 'BE:01' else d for d in snapshot['devices']])
        said = self._draw(node, browser, script, library, 'beacons')
        card = json.loads(said.strip().splitlines()[-1])['card']
        self.assertEqual(len(card['shelf']), 40)
        self.assertTrue(card['shelf_hidden'], 'forty songs laid out open')
        self.assertIn(['BUTTON', 'shuffle', 'Random song'], card['kids'])

        waiting = dict(snapshot, devices=[
            dict(d, queued=['two', 'Stargazer']) if d['id'] == 'BE:01' else d
            for d in snapshot['devices']])
        said = self._draw(node, browser, script, waiting, 'beacons')
        card = json.loads(said.strip().splitlines()[-1])['card']
        self.assertEqual(card['now'], 'Playing - goodnight, 2 to come')

        # A Pi still on the older script says nothing about its free space:
        # the card says where it is and no more, rather than "None free".
        older = dict(snapshot, devices=[
            dict(d, free=None) if d['id'] == 'BE:01' else d
            for d in snapshot['devices']])
        said = self._draw(node, browser, script, older, 'beacons')
        card = json.loads(said.strip().splitlines()[-1])['card']
        self.assertEqual(card['where'], '10.0.0.60')
        no_ip = dict(snapshot, devices=[
            dict(d, free=None, ip=None) if d['id'] == 'BE:01' else d
            for d in snapshot['devices']])
        said = self._draw(node, browser, script, no_ip, 'beacons')
        card = json.loads(said.strip().splitlines()[-1])['card']
        self.assertTrue(card['where_hidden'], 'an empty line was left showing')

    def test_the_songs_fold_on_a_tap_and_stay_as_left(self):
        """A long list starts folded; a tap opens it and is written down
        for that beacon; a reload with it written down comes back open."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        self.beacon()
        client = self.signed_in()
        client.act('beacons')
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]
        many = ['Song %03d' % n for n in range(40)]
        library = dict(snapshot, devices=[
            dict(d, commands=['Stop', 'Random song'] + many, songs=many)
            if d['id'] == 'BE:01' else d for d in snapshot['devices']])

        def run(saved):
            seed = (
                "El.prototype.addEventListener = function (name, fn) {\n"
                "  (this.on = this.on || {})[name] = fn; };\n"
                "global.localStorage.setItem('paragon.tab', 'beacons');\n"
                "%s"
                "var SNAPSHOT = %s;\n"
                "global.fetch = function (path) {\n"
                "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
                "  return Promise.resolve({status: 200, ok: true,\n"
                "    json: function () { return Promise.resolve(body); }});\n"
                "};\n" % (
                    "global.localStorage.setItem("
                    "'paragon.section.songs.BE:01', %r);\n" % saved
                    if saved is not None else '',
                    json.dumps(library)))
            tail = (
                "\nsetImmediate(function () { setImmediate(function () {\n"
                "  var kids = beaconCards['BE:01'].clips.children;\n"
                "  var head = kids.filter(function (c) {\n"
                "    return c.className === 'label songs'; })[0];\n"
                "  var shelf = kids.filter(function (c) {\n"
                "    return c.className === 'shelf'; })[0];\n"
                "  var before = shelf.hidden;\n"
                "  head.on.click();\n"
                "  console.log(JSON.stringify({before: before,\n"
                "    after: shelf.hidden, saved: localStorage.getItem(\n"
                "      'paragon.section.songs.BE:01')}));\n"
                "}); });\n")
            folder = tempfile.mkdtemp()
            try:
                path = os.path.join(folder, 'run.js')
                out = io.open(path, 'w', encoding='utf-8')
                try:
                    out.write(browser + '\n' + seed + '\n' + script + tail)
                finally:
                    out.close()
                proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
                said = proc.communicate()[0].decode('utf-8', 'replace')
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self.assertEqual(proc.returncode, 0, said[:900])
            return json.loads(said.strip().splitlines()[-1])

        first = run(None)
        self.assertEqual(first, {'before': True, 'after': False,
                                 'saved': '1'})
        again = run('1')
        self.assertFalse(again['before'], 'opened, and folded on reload')
        self.assertEqual(again['saved'], '0')

    def _draw(self, node, browser, script, snapshot, tab):
        """Run the page against a snapshot in the stub browser; return what
        it printed. The last line is the facts about what it drew."""
        import subprocess
        import tempfile

        seed = (
            "global.localStorage.setItem('paragon.tab', %r);\n" % tab
            if tab else '') + (
            "var SNAPSHOT = %s;\n"
            "global.fetch = function (path) {\n"
            "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
            "  return Promise.resolve({status: 200, ok: true,\n"
            "    json: function () { return Promise.resolve(body); }});\n"
            "};\n"
            "process.on('unhandledRejection', function (e) {\n"
            "  console.log('RENDER FAILED: ' + (e && e.stack || e));\n"
            "  process.exit(3);\n"
            "});\n" % json.dumps(snapshot))
        # After the script's own load() has fetched the snapshot and
        # rendered: its promise settles before setImmediate fires, and
        # setImmediate is the one timer the stub browser leaves real.
        tail = (
            "\nsetImmediate(function () {\n"
            "  if (!state) { console.log('never rendered'); process.exit(5); }\n"
            "  var ids = ['homePanel', 'dialPanel', 'beaconsPanel', 'tvPanel'];\n"
            "  var visible = ids.some(function (id) {\n"
            "    return !document.getElementById(id).hidden; });\n"
            "  var facts = {visible: visible, cards: Object.keys(beaconCards)};\n"
            "  var parts = beaconCards['BE:01'];\n"
            "  if (parts) {\n"
            "    facts.card = {now: parts.now.textContent,\n"
            "      pause: parts.pause.textContent, pause_hidden: parts.pause.hidden,\n"
            "      dim_hidden: parts.dim.hidden, volume: String(parts.slider.value),\n"
            "      at: parts.at.textContent, length: parts.length.textContent,\n"
            "      width: parts.fill.style.width,\n"
            "      where: parts.where.textContent, where_hidden: parts.where.hidden,\n"
            "      kids: parts.clips.children.map(function (c) {\n"
            "        return [c.tagName, c.className || '', c.textContent]; }),\n"
            "      shelf: (parts.clips.children.filter(function (c) {\n"
            "        return c.className === 'shelf'; })[0] || {children: []})\n"
            "        .children.map(function (c) { return c.textContent; }),\n"
            "      shelf_hidden: !!(parts.clips.children.filter(function (c) {\n"
            "        return c.className === 'shelf'; })[0] || {}).hidden,\n"
            "      clips: Object.keys(parts.buttons),\n"
            "      lit: Object.keys(parts.buttons).filter(function (n) {\n"
            "        return parts.buttons[n].className === 'playing'; })};\n"
            "  }\n"
            "  console.log(JSON.stringify(facts));\n"
            "});\n")
        folder = tempfile.mkdtemp()
        try:
            path = os.path.join(folder, 'run.js')
            out = io.open(path, 'w', encoding='utf-8')
            try:
                out.write(browser + '\n' + seed + '\n' + script + tail)
            finally:
                out.close()
            proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            said = proc.communicate()[0].decode('utf-8', 'replace')
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual(proc.returncode, 0,
                         'the page does not draw with %r remembered:\n%s'
                         % (tab or 'nothing', said[:900]))
        return said

    def test_the_snapshot_carries_the_dial_with_its_numbers(self):
        import speeddial as dial_lib

        self.app._dial = dial_lib.normalise([
            {'label': 'Lights out', 'step': {'kind': 'scene',
                                             'target': 'All Off'}},
            {'step': None},
            {'label': 'Lock up', 'step': {'kind': 'lock',
                                          'target': 'Front Door'}},
        ])
        client = self.signed_in()

        dial = client.state()['data']['dial']

        # Numbered, and the gap kept: slot three is still slot three.
        self.assertEqual([(d['slot'], d['label']) for d in dial],
                         [(1, 'Lights out'), (3, 'Lock up')])

    def test_a_box_with_no_dial_sends_an_empty_one(self):
        client = self.signed_in()

        self.assertEqual(client.state()['data']['dial'], [])

    def test_pressing_a_dial_slot_says_it_started(self):
        """It can hold a sequence with an hour of pauses; a phone cannot wait."""
        import speeddial as dial_lib

        self.app._dial = dial_lib.normalise([
            {'label': 'Lights out', 'step': {'kind': 'scene',
                                             'target': 'All Off'}}])
        client = self.signed_in()

        answer = client.act('dial', slot=1)

        self.assertEqual(answer['status'], 202)
        self.assertTrue(answer['data']['queued'])

    def test_an_empty_or_impossible_slot_is_refused_and_named(self):
        """Refused for the right reason, which is what the message is for."""
        import speeddial as dial_lib

        self.app._dial = dial_lib.normalise(
            [{'step': {'kind': 'scene', 'target': 'All Off'}}])
        client = self.serve(run_loop=False)

        for number, expected in ((2, 'empty'), (0, 'No such'),
                                 (99, 'No such'), ('x', 'No such'),
                                 (None, 'No such')):
            job = self.server.commands.submit('dial', {'slot': number})
            self.server.pump(self.app)
            self.assertTrue(job.wait(1.0))
            self.assertFalse(job.result['ok'], 'slot %r ran' % number)
            self.assertIn(expected, job.result['message'],
                          'slot %r was refused for the wrong reason' % number)

    def test_slot_zero_does_not_reach_the_last_slot_through_the_remote(self):
        """Python counts from the other end and a dial does not have a slot 0."""
        import speeddial as dial_lib

        self.app._dial = dial_lib.normalise(
            [{'step': None}] * (dial_lib.SLOT_COUNT - 1)
            + [{'step': {'kind': 'scene', 'target': 'All Off'}}])
        client = self.serve(run_loop=False)

        job = self.server.commands.submit('dial', {'slot': 0})
        self.server.pump(self.app)

        self.assertTrue(job.wait(1.0))
        self.assertFalse(job.result['ok'])
        self.assertEqual(self.recorder.calls, [],
                         'slot 0 reached the last slot')

    def test_a_dial_key_takes_the_whole_row(self):
        """One per row at every width, so a name reads in one line.

        Two columns fitted more on a screen and made every label wrap: "Sequence:
        All Blinds Open" came out over two lines in half the width available,
        which is the opposite of what a speed dial is for.
        """
        import re

        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        grid = re.search(r'\.dialgrid \{([^}]*)\}', page)
        self.assertIsNotNone(grid, 'the dial grid has gone')
        columns = re.search(r'grid-template-columns:\s*([^;]+);',
                            grid.group(1))
        self.assertIsNotNone(columns)
        self.assertEqual(columns.group(1).strip(), 'minmax(0, 1fr)')
        # And nothing puts it back to several columns further down.
        self.assertNotIn('.dialgrid { grid-template-columns: repeat', page)

    def test_the_dial_tab_is_absent_until_there_is_a_dial(self):
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        self.assertIn("document.getElementById('dialTab').hidden = "
                      "!slots.length", page)

    def test_a_remembered_tab_whose_panel_has_gone_falls_back_home(self):
        """Otherwise every panel is hidden and the page is blank.

        The dial can empty and the television can be uninstalled, and the tab
        the browser remembers outlives both.
        """
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        self.assertIn("if (which === 'dial' && !(state.dial || []).length)",
                      page)
        self.assertIn("if (which === 'tv' && !tvState().installed)", page)

    def test_a_sequence_tile_says_what_it_did_last_time(self):
        """A scheduled run is usually seen from the phone or from nowhere."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Blinds Down')]
        self.app.record_run('Blinds Down',
                            [{'n': 1, 'what': 'Blind One: 0% open',
                              'outcome': 'done', 'why': ''},
                             {'n': 2, 'what': 'Blind Two: 0% open',
                              'outcome': 'failed', 'why': 'unreachable'}])
        client = self.signed_in()

        tile = client.state()['data']['sequences'][0]

        self.assertIn('1 done', tile['last'])
        self.assertIn('1 FAILED', tile['last'])
        self.assertEqual(tile['failed'], 1)

    def test_a_sequence_that_has_never_run_falls_back_to_its_schedule(self):
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.signed_in()

        tile = client.state()['data']['sequences'][0]

        self.assertEqual(tile['last'], '')
        self.assertEqual(tile['failed'], 0)

    def test_the_page_prefers_what_it_did_over_what_it_will_do(self):
        client = self.serve()
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')

        self.assertIn("var said = sequence.last ||\n"
                      "      (sequence.steps + ' step(s) - '", page)
        self.assertIn("if (sequence.failed) { node.classList.add('lastfailed')",
                      page)

    def test_a_waiting_sequence_says_what_it_is_waiting_on(self):
        """So the phone can show a brew in progress rather than a resting tile."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Coffee')]
        self.app.defer_sequence('Coffee', 1, 720)
        client = self.signed_in()

        tile = client.state()['data']['sequences'][0]

        self.assertEqual(tile['name'], 'Coffee')
        self.assertGreater(tile['waiting'], 700)
        self.assertLessEqual(tile['waiting'], 720)

    def bedtimes(self, *names):
        import datetime
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence(name, [
            {'kind': 'power', 'target': 'AA:BB', 'action': 'on'}])
            for name in names]
        self.app._week = ['Alpha', 'Delta', '', '', '', '', '']
        self.app._week_follows_tv = False
        # Monday 21:30: Bedtime is Tuesday's Delta, other families Alpha.
        when = datetime.datetime(2026, 9, 28, 21, 30)
        real = sequence_lib.now
        sequence_lib.now = lambda: when
        self.addCleanup(setattr, sequence_lib, 'now', real)

    def test_a_family_is_one_tile_saying_which_is_tonights(self):
        self.bedtimes('Wake Up', 'Bedtime Alpha', 'Bedtime Omega',
                      'Project Delta', 'Bedtime Delta', 'Wind Down Alpha',
                      'Wind Down Delta')
        client = self.signed_in()

        tiles = client.state()['data']['sequences']

        self.assertEqual([t['name'] for t in tiles],
                         ['Wake Up', 'Bedtime', 'Project Delta', 'Wind Down'])
        bedtime = tiles[1]
        self.assertEqual(bedtime['runs'], 'Bedtime Delta')
        self.assertEqual(bedtime['note'], 'Next: Bedtime Delta')
        self.assertEqual(tiles[2]['runs'], 'Project Delta')
        self.assertEqual(tiles[3]['runs'], 'Wind Down Alpha')
        self.assertEqual(tiles[3]['note'], 'Tonight: Wind Down Alpha')

    def test_pressing_the_family_runs_tonights(self):
        self.bedtimes('Bedtime Alpha', 'Bedtime Delta')
        client = self.signed_in()

        # A sequence is started in the background and answered "Started";
        # which one ran is in the record once the loop has run it.
        self.assertTrue(client.act('sequence', name='Bedtime')['data']['ok'])
        deadline = time.time() + 5
        while time.time() < deadline and \
                self.app.last_run('Bedtime Delta') is None:
            time.sleep(0.05)

        self.assertIsNotNone(self.app.last_run('Bedtime Delta'))
        self.assertIsNone(self.app.last_run('Bedtime Alpha'))

    def test_a_family_with_nothing_for_tonight_says_so(self):
        self.bedtimes('Bedtime Omega', 'Bedtime Alpha')
        client = self.signed_in()

        tile = client.state()['data']['sequences'][0]
        self.assertEqual(tile['note'], 'Nothing for Delta')
        self.assertEqual(tile['runs'], '')
        # The page says the note rather than sending a press that would be
        # answered "Started"; and one sent anyway runs nothing.
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        self.assertIn("if (!waiting && !sequence.runs) "
                      "{ say(sequence.note, 'bad'); return; }", page)
        import remote as remote_lib
        self.assertEqual(remote_lib.perform(self.app, 'sequence',
                                            {'name': 'Bedtime'}),
                         {'ok': False, 'message': 'No Bedtime for Delta'})
        self.assertIsNone(self.app.last_run('Bedtime Omega'))
        self.assertIsNone(self.app.last_run('Bedtime Alpha'))

    def test_a_waiting_family_tile_stops_the_one_that_is_waiting(self):
        """The tile is "Bedtime"; what is waiting is "Bedtime Delta". Stop
        has to name that, or it stops nothing."""
        self.bedtimes('Bedtime Alpha', 'Bedtime Delta')
        self.app.defer_sequence('Bedtime Delta', 1, 600)
        client = self.signed_in()

        tile = client.state()['data']['sequences'][0]
        self.assertGreater(tile['waiting'], 500)
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        self.assertIn("{name: waiting ? (sequence.runs || sequence.name) "
                      ": sequence.name}", page)

    def test_the_family_tile_is_drawn_and_pressed_right(self):
        """Run, not read: the tile says tonight's version; a press sends the
        family's name; one with nothing for tonight says so and sends
        nothing; a waiting one stops the version that is waiting."""
        import subprocess
        import tempfile

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.signed_in()
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]
        tiles = [
            {'name': 'Bedtime', 'runs': 'Bedtime Delta',
             'note': 'Next: Bedtime Delta', 'schedule': 'Manual',
             'steps': 3, 'last': '', 'failed': 0, 'waiting': 0},
            {'name': 'Wake Up', 'runs': '', 'note': 'Nothing for Alpha',
             'schedule': '', 'steps': 0, 'last': '', 'failed': 0,
             'waiting': 0},
            {'name': 'Wind Down', 'runs': 'Wind Down Alpha',
             'note': 'Tonight: Wind Down Alpha', 'schedule': '', 'steps': 2,
             'last': '', 'failed': 0, 'waiting': 300}]
        seed = (
            "var SENT = [];\n"
            "El.prototype.addEventListener = function (name, fn) {\n"
            "  (this.on = this.on || {})[name] = fn; };\n"
            "var SNAPSHOT = %s;\n"
            "global.fetch = function (path, init) {\n"
            "  if (init && init.body) { SENT.push(JSON.parse(init.body)); }\n"
            "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
            "  return Promise.resolve({status: 200, ok: true,\n"
            "    json: function () { return Promise.resolve(body); }});\n"
            "};\n" % json.dumps(dict(snapshot, allow_sequences=True,
                                      sequences=tiles)))
        tail = (
            "\nsetImmediate(function () { setImmediate(function () {\n"
            "  var box = document.getElementById('sequences').children;\n"
            "  var out = {subs: box.map(function (b) {\n"
            "    return b.children[1] ? b.children[1].textContent : ''; })};\n"
            "  SENT.length = 0;\n"
            "  box[0].on.click(); out.first = SENT.slice(); SENT.length = 0;\n"
            "  busy = false;\n"
            "  box[1].on.click(); out.second = SENT.slice(); SENT.length = 0;\n"
            "  out.said = document.getElementById('status').textContent;\n"
            "  busy = false;\n"
            "  box[2].on.click(); out.third = SENT.slice();\n"
            "  console.log(JSON.stringify(out));\n"
            "}); });\n")
        folder = tempfile.mkdtemp()
        try:
            path = os.path.join(folder, 'run.js')
            out = io.open(path, 'w', encoding='utf-8')
            try:
                out.write(browser + '\n' + seed + '\n' + script + tail)
            finally:
                out.close()
            proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            said = proc.communicate()[0].decode('utf-8', 'replace')
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual(proc.returncode, 0, said[:900])
        facts = json.loads(said.strip().splitlines()[-1])

        self.assertEqual(facts['subs'][0],
                         'Next: Bedtime Delta - 3 step(s) - Manual')
        self.assertEqual(facts['subs'][1], 'Nothing for Alpha')
        self.assertEqual(facts['first'], [{'action': 'sequence',
                                           'name': 'Bedtime'}])
        self.assertEqual(facts['second'], [], 'nothing for tonight was sent')
        self.assertEqual(facts['said'], 'Nothing for Alpha')
        self.assertEqual(facts['third'], [{'action': 'cancel_sequence',
                                           'name': 'Wind Down Alpha'}])

    def test_a_sequence_that_is_not_waiting_says_so(self):
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.signed_in()

        self.assertEqual(client.state()['data']['sequences'][0]['waiting'], 0)

    def test_a_waiting_sequence_cannot_be_started_again_from_the_phone(self):
        """Pressed twice would switch the coffee maker on a second time."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Coffee')]
        self.app.defer_sequence('Coffee', 1, 720)
        client = self.serve(run_loop=False)

        job = self.server.commands.submit('sequence', {'name': 'Coffee'})
        self.server.pump(self.app)

        self.assertTrue(job.wait(1.0))
        self.assertFalse(job.result['ok'])
        self.assertIn('already running', job.result['message'])
        self.assertEqual(self.recorder.calls, [])

    def test_a_waiting_sequence_can_be_stopped_from_the_phone(self):
        """Whoever started the brew must be able to call the rest of it off."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Coffee')]
        self.app.defer_sequence('Coffee', 1, 720)
        client = self.signed_in()

        answer = client.act('cancel_sequence', name='Coffee')

        self.assertEqual(answer['status'], 200)
        self.assertTrue(answer['data']['ok'])
        self.assertIsNone(self.app.pending_for('Coffee'))

    def test_stopping_a_sequence_that_is_not_waiting_says_so(self):
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Coffee')]
        client = self.signed_in()

        answer = client.act('cancel_sequence', name='Coffee')

        self.assertFalse(answer['data']['ok'])

    def test_stopping_a_sequence_is_off_when_sequences_are(self):
        """Otherwise a pocket could call off the run the remote may not start."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Coffee')]
        self.app.defer_sequence('Coffee', 1, 720)
        client = self.signed_in(allow_sequences=False)

        answer = client.act('cancel_sequence', name='Coffee')

        self.assertEqual(answer['status'], 403)
        self.assertIsNotNone(self.app.pending_for('Coffee'))

    def test_sequences_can_be_switched_off_for_the_remote(self):
        """A phone in a pocket should not be able to start the bedtime run."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.signed_in(allow_sequences=False)

        answer = client.act('sequence', name='Bedtime')

        self.assertEqual(answer['status'], 403)
        self.assertFalse(client.state()['data']['allow_sequences'])

    def test_skipping_a_run_is_switched_off_with_sequences(self):
        """A pocket that cannot start the morning run cannot cancel it
        either."""
        client = self.signed_in(allow_sequences=False)
        for action in ('skip_run', 'unskip_run'):
            answer = client.act(action, name='Rising', key='phase|x')
            self.assertEqual(answer['status'], 403, action)
            self.assertIn('switched off', answer['data']['message'])

    def test_the_stop_button_is_never_switched_off(self):
        """Turning sequences off for the remote keeps a pocket from
        starting things. Stopping them must still work."""
        client = self.signed_in(allow_sequences=False)
        answer = client.act('stop_all')
        self.assertEqual(answer['status'], 200)
        self.assertTrue(answer['data']['ok'])
        self.assertTrue(self.app.held())
        self.assertTrue(client.state()['data']['held_until'])

    def test_the_stop_button_asks_then_stops_and_then_offers_to_let_go(self):
        """Run, not read."""
        def bar(held, answer):
            facts = self.run_sequence_page([], (
                "ANSWER = %s;\n"
                "var bar = document.getElementById('stopAll');\n"
                "out.text = bar.textContent; out.cls = bar.className;\n"
                "out.hidden = bar.hidden;\n"
                "bar.onclick(); out.sent = SENT.slice();\n"
                "out.asked = ASKED.slice();\n" % answer),
                extra={'held_until': held})
            return facts

        facts = bar('', 'true')
        self.assertFalse(facts['hidden'])
        self.assertEqual(facts['text'], 'Stop all sequences')
        self.assertIn('nothing runs by itself for 15 minutes',
                      facts['asked'][0])
        self.assertEqual(facts['sent'], [{'action': 'stop_all'}])

        self.assertEqual(bar('', 'false')['sent'], [], 'a No still stopped')

        facts = bar('7:14 am', 'true')
        self.assertEqual(facts['text'], 'Stopped until 7:14 am - tap to resume')
        self.assertEqual(facts['cls'], 'stopall held')
        self.assertEqual(facts['sent'], [{'action': 'let_go'}])

    def test_a_held_sequence_offers_to_skip_its_next_run(self):
        """Run, not read: a held tile opens the offer instead of running, the
        offer asks before it sends, a No sends nothing, and a tap is still a
        press."""
        facts = self.run_sequence_page(
            [{'name': 'Rising', 'runs': 'Rising', 'note': '', 'schedule': '',
              'steps': 1, 'last': '', 'failed': 0, 'waiting': 0,
              'next': {'key': 'phase|Delta#2 2026-10-05 07:00',
                       'sequence': 'Rising', 'skipped': False,
                       'text': 'Runs 7:00 am today (Delta)',
                       'offer': 'Skip next run - 7:00 am today',
                       'ask': 'Skip Rising at 7:00 am today?'}},
             {'name': 'Coffee', 'runs': 'Coffee', 'note': '', 'schedule': '',
              'steps': 1, 'last': '', 'failed': 0, 'waiting': 0,
              'next': {'key': 'own|Coffee|2026-10-05 06:50',
                       'sequence': 'Coffee', 'skipped': True,
                       'text': 'Skipping 6:50 am today',
                       'offer': "Don't skip - run at 6:50 am today",
                       'ask': 'Run Coffee at 6:50 am today after all?'}},
             {'name': 'Movie', 'runs': 'Movie', 'note': '', 'schedule': '',
              'steps': 1, 'last': '', 'failed': 0, 'waiting': 0,
              'next': None}],
            "function hold(i) {\n"
            "  var mark = TIMERS.length;\n"
            "  box[i].on.pointerdown({button: 0});\n"
            "  TIMERS.slice(mark).forEach(function (fn) { fn(); });\n"
            "  var veil = document.body.children[document.body.children.length - 1];\n"
            "  var card = veil.children[0];\n"
            "  card.veil = veil;\n"
            "  return card;\n"
            "}\n"
            "function choose(card) {\n"
            "  card.veil.on.pointerdown({button: 0});\n"
            "  card.children[2].on.click({detail: 1});\n"
            "}\n"
            "out.lines = box.map(function (b) {\n"
            "  return b.children[2] ? [b.children[2].className, b.children[2].textContent] : null; });\n"
            "var card = hold(0);\n"
            "out.offer = card.children[2].textContent;\n"
            "card.veil.on.click({target: card.veil, detail: 1});\n"
            "card.children[2].on.click({detail: 1});\n"
            "out.liftKeptOpen = sheet === card.veil;\n"
            "out.liftSent = SENT.slice(); out.liftAsked = ASKED.length;\n"
            "choose(card); out.skip = SENT.slice(); SENT.length = 0;\n"
            "out.asked = ASKED.slice();\n"
            "busy = false;\n"
            "box[0].on.click(); out.liftAfterHold = SENT.slice(); SENT.length = 0;\n"
            "busy = false;\n"
            "var mark = TIMERS.length;\n"
            "box[0].on.pointerdown({button: 0}); box[0].on.pointerup({});\n"
            "box[0].on.click(); out.tap = SENT.slice(); SENT.length = 0;\n"
            "TIMERS.slice(mark).forEach(function (fn) { fn(); });\n"
            "out.tapOpened = sheet !== null; SENT.length = 0;\n"
            "busy = false; mark = TIMERS.length;\n"
            "box[0].on.pointerdown({button: 0}); box[0].on.pointercancel({});\n"
            "TIMERS.slice(mark).forEach(function (fn) { fn(); });\n"
            "out.scrollOpened = sheet !== null; SENT.length = 0;\n"
            "busy = false;\n"
            "busy = false;\n"
            "ANSWER = false; card = hold(1);\n"
            "out.undoOffer = card.children[2].textContent;\n"
            "choose(card); out.saidNo = SENT.slice(); SENT.length = 0;\n"
            "busy = false; ANSWER = true; choose(hold(1));\n"
            "out.undo = SENT.slice(); SENT.length = 0;\n"
            "busy = false; card = hold(1); card.children[2].on.click({detail: 0});\n"
            "out.keyboard = SENT.slice(); SENT.length = 0;\n"
            "out.movieHolds = !!box[2].on.pointerdown;\n")

        self.assertEqual(facts['lines'][0], ['next', 'Runs 7:00 am today (Delta)'])
        self.assertEqual(facts['lines'][1], ['next skipping',
                                             'Skipping 6:50 am today'])
        self.assertIsNone(facts['lines'][2])
        self.assertEqual(facts['offer'], 'Skip next run - 7:00 am today')
        # The lift of the finger that held the tile lands on the menu.
        self.assertTrue(facts['liftKeptOpen'], 'the lift closed the menu')
        self.assertEqual((facts['liftSent'], facts['liftAsked']), ([], 0),
                         'the lift chose the offer')
        self.assertEqual(facts['asked'][0], 'Skip Rising at 7:00 am today?')
        self.assertEqual(facts['skip'], [{
            'action': 'skip_run', 'name': 'Rising',
            'key': 'phase|Delta#2 2026-10-05 07:00'}])
        self.assertEqual(facts['liftAfterHold'], [],
                         'letting go of a hold also ran the sequence')
        self.assertEqual(facts['tap'], [{'action': 'sequence',
                                         'name': 'Rising'}])
        self.assertFalse(facts['tapOpened'], 'a tap opened the menu late')
        self.assertFalse(facts['scrollOpened'],
                         'a finger that began a scroll opened the menu')
        self.assertEqual(facts['undoOffer'], "Don't skip - run at 6:50 am today")
        self.assertEqual(facts['saidNo'], [], 'a No still sent the skip')
        self.assertEqual(facts['undo'], [{
            'action': 'unskip_run', 'name': 'Coffee',
            'key': 'own|Coffee|2026-10-05 06:50'}])
        self.assertEqual(facts['keyboard'], facts['undo'],
                         'a keyboard could not choose the offer')
        self.assertFalse(facts['movieHolds'],
                         'a tile with nothing scheduled offered a menu')

    def run_sequence_page(self, tiles, body, extra=None):
        """The page's script, run in the stub browser on these tiles, then
        `body` with `box` (the tiles), `out`, SENT, TIMERS, ASKED and ANSWER
        to hand. Returns what `body` put in `out`."""
        import subprocess

        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed, so the page cannot be run')
        here = os.path.dirname(os.path.abspath(__file__))
        handle = io.open(os.path.join(here, 'js', 'browser.js'),
                         encoding='utf-8')
        try:
            browser = handle.read()
        finally:
            handle.close()

        client = self.signed_in()
        snapshot = client.state()['data']
        page = client.call('GET', '/', guard=False)['body'].decode('utf-8')
        script = page[page.index('<script>') + len('<script>'):
                      page.rindex('</script>')]
        seed = (
            "var SENT = [], TIMERS = [], ASKED = [], ANSWER = true;\n"
            "El.prototype.addEventListener = function (name, fn) {\n"
            "  (this.on = this.on || {})[name] = fn; };\n"
            "global.setTimeout = function (fn) { TIMERS.push(fn); "
            "return TIMERS.length; };\n"
            "global.clearTimeout = function (id) {\n"
            "  if (id) { TIMERS[id - 1] = function () {}; } };\n"
            "global.confirm = function (text) { ASKED.push(text); "
            "return ANSWER; };\n"
            "var SNAPSHOT = %s;\n"
            "global.fetch = function (path, init) {\n"
            "  if (init && init.body) { SENT.push(JSON.parse(init.body)); }\n"
            "  var body = path.indexOf('/api/state') >= 0 ? SNAPSHOT : {ok: true};\n"
            "  return Promise.resolve({status: 200, ok: true,\n"
            "    json: function () { return Promise.resolve(body); }});\n"
            "};\n" % json.dumps(dict(snapshot, allow_sequences=True,
                                      sequences=tiles, **(extra or {}))))
        tail = (
            "\nsetImmediate(function () { setImmediate(function () {\n"
            "  var box = document.getElementById('sequences').children;\n"
            "  var out = {};\n"
            "  SENT.length = 0;\n" + body +
            "  console.log(JSON.stringify(out));\n"
            "}); });\n")
        folder = tempfile.mkdtemp()
        try:
            path = os.path.join(folder, 'run.js')
            out = io.open(path, 'w', encoding='utf-8')
            try:
                out.write(browser + '\n' + seed + '\n' + script + tail)
            finally:
                out.close()
            proc = subprocess.Popen([node, path], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            said = proc.communicate()[0].decode('utf-8', 'replace')
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual(proc.returncode, 0, said[:900])
        return json.loads(said.strip().splitlines()[-1])

    def test_a_second_sequence_cannot_start_inside_the_first(self):
        """The rule the scheduler already follows, kept when a phone can ask."""
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.serve(run_loop=False)
        self.server.sequence_running = True

        job = self.server.commands.submit('sequence', {'name': 'Bedtime'})
        self.server.pump(self.app)

        self.assertTrue(job.done.is_set())
        self.assertFalse(job.result['ok'])
        self.assertIn('already running', job.result['message'])
        self.assertEqual(self.recorder.calls, [])
        client.cookie = None  # nothing signed in; the client is only the port

    def test_a_failing_light_answers_rather_than_leaving_the_phone_waiting(self):
        self.recorder.fail_on = set(['AA:BB'])
        client = self.signed_in()

        answer = client.act('off', target='Living Room')

        self.assertEqual(answer['status'], 200)
        self.assertFalse(answer['data']['ok'])
        self.assertIn('unreachable', answer['data']['message'])

    def test_sync_on_a_box_that_is_not_a_satellite_does_nothing(self):
        """It answers before it runs, so the refusal lands in the log."""
        client = self.signed_in()

        answer = client.act('sync')
        self.assertEqual(answer['status'], 202)

        job = self.server.commands.submit('sync', {})
        self.server.pump(self.app)

        self.assertFalse(job.result['ok'])
        self.assertIn('not a satellite', job.result['message'])

    # -- what the page is shown --------------------------------------------

    def test_the_snapshot_lists_everything_with_something_to_press(self):
        """Including the blasters, which have codes rather than a switch."""
        client = self.signed_in()

        state = client.state()['data']
        by_name = dict((d['name'], d) for d in state['devices'])

        self.assertIn('Living Room', by_name)
        self.assertIn('Desk Plug', by_name)
        self.assertIn('Hall Blaster', by_name)
        self.assertEqual(by_name['Hall Blaster']['commands'],
                         ['TV Power', 'Volume Up'])
        self.assertIn('broadlink', [d['id'] for d in state['drivers']])

    def test_a_blaster_with_nothing_learned_is_still_listed(self):
        """Knowing it is found and reachable is most of what you wanted."""
        self.recorder.command_map = {}
        client = self.signed_in()

        blasters = [d for d in client.state()['data']['devices']
                    if d['driver'] == 'broadlink']

        self.assertEqual(len(blasters), 1)
        self.assertEqual(blasters[0]['commands'], [])

    def test_the_snapshot_carries_the_scenes_sequences_and_palette(self):
        import sequences as sequence_lib

        self.app._sequences = [sequence_lib.make_sequence('Bedtime')]
        client = self.signed_in()

        state = client.state()['data']

        self.assertTrue(state['ready'])
        self.assertIn('All Off', [s['name'] for s in state['scenes']])
        self.assertEqual([s['name'] for s in state['sequences']], ['Bedtime'])
        self.assertTrue(state['palette'])
        self.assertEqual(len(state['palette'][0]['hex']), 6)

    def test_the_snapshot_says_when_this_box_is_only_a_satellite(self):
        """A satellite's copy can be a quarter of an hour old; say so."""
        xbmcaddon.SETTINGS['satellite_mode'] = 'true'
        xbmcaddon.SETTINGS['master_ip'] = '192.168.1.10'
        client = self.signed_in()

        satellite = client.state()['data']['satellite']

        self.assertTrue(satellite['mode'])
        self.assertEqual(satellite['master'], '192.168.1.10')

    def test_a_device_name_cannot_smuggle_markup_into_the_page(self):
        """Names come from the Govee app, so they are not to be trusted."""
        self.app._devices = [Device('AA:BB', name='<img onerror=alert(1)>',
                                    lan=True)]
        client = self.signed_in()

        state = client.state()['data']

        # It survives as text -- the page puts it in with textContent, and the
        # page itself never carries a device name.
        self.assertEqual(state['devices'][0]['name'], '<img onerror=alert(1)>')
        self.assertNotIn(b'onerror', self.lib.PAGE.encode('utf-8'))

    def test_a_state_read_is_only_done_when_it_is_asked_for(self):
        """One round trip per light is not something to do twice a second."""
        self.recorder.states = {'AA:BB': {'power': 'on', 'brightness': 40}}
        client = self.signed_in()

        self.assertIsNone(client.state()['data']['devices'][0]['power'])

        self.assertTrue(client.act('states')['data']['ok'])
        after = client.state()['data']['devices'][0]

        self.assertEqual(after['power'], 'on')
        self.assertEqual(after['brightness'], 40)

    # -- the queue ---------------------------------------------------------

    def test_a_full_queue_refuses_work_rather_than_piling_it_up(self):
        queue = self.lib.Commands(limit=2)

        self.assertIsNotNone(queue.submit('off', {}))
        self.assertIsNotNone(queue.submit('off', {}))
        self.assertIsNone(queue.submit('off', {}))
        self.assertEqual(queue.pending(), 2)

    def test_stopping_answers_whoever_is_still_waiting(self):
        """Otherwise a handler blocks to its timeout on a job nobody will run."""
        queue = self.lib.Commands()
        job = queue.submit('off', {})

        queue.close()
        queue.abandon()

        self.assertTrue(job.done.is_set())
        self.assertFalse(job.result['ok'])
        self.assertIsNone(queue.submit('off', {}))

    def test_the_server_stops_cleanly_and_stops_answering(self):
        client = self.signed_in()
        self.assertEqual(client.state()['status'], 200)

        self.loop.stop()
        self.loop = None
        self.server.stop()
        server, self.server = self.server, None

        self.assertFalse(server.running())
        self.assertRaises(Exception, client.state)

    # -- secrets and settings ----------------------------------------------

    def test_a_pin_is_made_the_first_time_and_then_kept(self):
        first = self.lib.ensure_pin()

        self.assertEqual(len(first), self.lib.PIN_LENGTH)
        self.assertTrue(first.isdigit())
        self.assertEqual(self.lib.ensure_pin(), first)
        self.assertEqual(xbmcaddon.SETTINGS['remote_pin'], first)

    def test_the_api_token_is_kept_across_a_restart(self):
        first = self.lib.ensure_token()

        self.assertEqual(len(first), self.lib.TOKEN_BYTES * 2)
        self.assertEqual(self.lib.ensure_token(), first)

    def test_two_pins_in_a_row_are_not_the_same(self):
        made = set(self.lib.generate_pin() for _ in range(50))

        self.assertGreater(len(made), 40)

    def test_the_address_dialog_says_where_to_go_and_what_to_type(self):
        xbmcaddon.SETTINGS['remote_enabled'] = 'true'
        xbmcaddon.SETTINGS['remote_port'] = '8778'

        text = self.lib.describe(pin='424242', address='192.168.1.50')

        self.assertIn('http://192.168.1.50:8778', text)
        self.assertIn('424242', text)

    def test_the_dialog_says_so_when_the_remote_is_switched_off(self):
        text = self.lib.describe(pin='424242', address='192.168.1.50')

        self.assertIn('switched off', text)

    def test_comparing_secrets_does_not_stop_at_the_first_difference(self):
        from compat import same_secret

        self.assertTrue(same_secret('123456', '123456'))
        self.assertFalse(same_secret('123456', '123457'))
        self.assertFalse(same_secret('123456', '12345'))
        self.assertFalse(same_secret('', 'x'))
        self.assertTrue(same_secret('', ''))


class FakeSwitchBotAPI(object):
    """A stand-in for SwitchBot's HTTPS endpoints.

    Records what was asked of it rather than answering cleverly: the point of
    most of these tests is which command went out, not what came back.
    """

    def __init__(self, entries=None, status=None, fail=None):
        self._entries = entries if entries is not None else [
            {'deviceId': 'BT01', 'deviceName': 'Lounge Blinds',
             'deviceType': 'Blind Tilt', 'hubDeviceId': 'HUB2'},
            {'deviceId': 'BOT1', 'deviceName': 'Kettle Bot',
             'deviceType': 'Bot', 'hubDeviceId': 'HUB2'},
            {'deviceId': 'HUB2', 'deviceName': 'Hub 2',
             'deviceType': 'Hub 2', 'hubDeviceId': ''},
        ]
        self._status = status or {'slidePosition': 40, 'battery': 88}
        self._fail = fail
        self.sent = []
        self.configured = True

    def devices(self):
        if self._fail:
            raise self._fail
        return list(self._entries)

    def status(self, device_id):
        if self._fail:
            raise self._fail
        return dict(self._status)

    def command(self, device_id, command, parameter='default',
                command_type='command'):
        if self._fail:
            raise self._fail
        self.sent.append((device_id, command, parameter))
        return {}


def a_blind(name='Lounge Blinds', device_id='BT01', model='Blind Tilt'):
    return Device(device_id, name=name, model=model, cloud=True,
                  driver='switchbot')


class TestSwitchBotSigning(unittest.TestCase):
    """Every request is signed; a wrong signature is a 401 and no blinds."""

    def transport(self, **kwargs):
        import switchbot_cloud
        return switchbot_cloud.SwitchBotTransport(
            token='TOKEN123', secret='SECRET456', **kwargs)

    def test_the_signature_is_hmac_sha256_of_token_stamp_and_nonce(self):
        import base64
        import hashlib
        import hmac

        headers = self.transport()._sign(now=1700000000.0)

        expected = base64.b64encode(hmac.new(
            b'SECRET456',
            msg=('TOKEN123' + headers['t'] + headers['nonce']).encode('utf-8'),
            digestmod=hashlib.sha256).digest()).decode('ascii')
        self.assertEqual(headers['sign'], expected)

    def test_the_timestamp_is_in_milliseconds(self):
        """Seconds would be rejected outright: the API wants epoch millis."""
        headers = self.transport()._sign(now=1700000000.0)

        self.assertEqual(headers['t'], '1700000000000')

    def test_the_token_is_sent_as_the_authorization(self):
        self.assertEqual(self.transport()._sign(now=1.0)['Authorization'],
                         'TOKEN123')

    def test_two_requests_do_not_reuse_a_nonce(self):
        """A replayed nonce is what a nonce exists to stop."""
        first = self.transport()._sign(now=1.0)['nonce']
        second = self.transport()._sign(now=1.0)['nonce']

        self.assertNotEqual(first, second)

    def test_half_a_credential_is_not_configured(self):
        import switchbot_cloud

        make = switchbot_cloud.SwitchBotTransport
        self.assertTrue(make('t', 's').configured)
        self.assertFalse(make('t', '').configured)
        self.assertFalse(make('', 's').configured)


class TestSwitchBotDriver(unittest.TestCase):

    def driver(self, api=None):
        import switchbot_driver
        api = api if api is not None else FakeSwitchBotAPI()
        return switchbot_driver.SwitchBotDriver(transport=api), api

    # -- discovery ---------------------------------------------------------

    def test_only_the_covers_are_adopted(self):
        """A bot and a hub are on the same account and are not blinds."""
        driver, _api = self.driver()

        found, warnings = driver.discover()

        self.assertEqual([d.device_id for d in found], ['BT01'])
        self.assertEqual(found[0].name, 'Lounge Blinds')
        self.assertEqual(found[0].model, 'Blind Tilt')
        self.assertEqual(warnings, [])

    def test_an_account_with_no_blinds_says_so(self):
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'BOT1', 'deviceName': 'Bot', 'deviceType': 'Bot'}])
        driver, _api = self.driver(api)

        found, warnings = driver.discover()

        self.assertEqual(found, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn('none of them a blind', warnings[0])

    def test_the_warning_names_what_it_passed_over(self):
        """"None of them a blind" leaves you unable to tell absent from unknown.

        A lock that is on the account under a type this driver does not know
        looks exactly like a lock that never paired, unless the name is said.
        """
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'M1', 'deviceName': 'Porch', 'deviceType': 'Motion '
             'Sensor'},
            {'deviceId': 'BOT1', 'deviceName': 'Bot', 'deviceType': 'Bot'},
            {'deviceId': 'BOT2', 'deviceName': 'Bot 2', 'deviceType': 'Bot'},
        ])
        driver, _api = self.driver(api)

        _found, warnings = driver.discover()

        self.assertIn('Motion Sensor', warnings[0])
        # Counted where there are several of a kind, rather than listed twice.
        self.assertIn('Bot x2', warnings[0])

    def test_a_type_with_no_name_is_still_accounted_for(self):
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'X1', 'deviceName': 'Mystery', 'deviceType': ''}])
        driver, _api = self.driver(api)

        _found, warnings = driver.discover()

        self.assertIn('unnamed type', warnings[0])

    def test_what_was_passed_over_is_logged_even_when_blinds_were_found(self):
        """Otherwise a house with one blind never learns why the lock is absent."""
        said = []
        api = FakeSwitchBotAPI(entries=[
            {'deviceId': 'BT01', 'deviceName': 'Lounge Blinds',
             'deviceType': 'Blind Tilt'},
            {'deviceId': 'M1', 'deviceName': 'Porch',
             'deviceType': 'Motion Sensor'},
        ])
        driver, _api = self.driver(api)
        driver._log = said.append

        found, warnings = driver.discover()

        self.assertEqual([d.device_id for d in found], ['BT01'])
        self.assertEqual(warnings, [], 'a house with a blind is not warned')
        self.assertIn('Motion Sensor', ' '.join(said))

    def test_a_search_with_no_credentials_is_quiet(self):
        """Not an error. Most installs will never have a SwitchBot account."""
        import switchbot_driver

        driver = switchbot_driver.SwitchBotDriver(transport=None)
        self.assertEqual(driver.discover(), ([], []))

    def test_a_failed_search_warns_rather_than_raising(self):
        import switchbot_cloud

        api = FakeSwitchBotAPI(fail=switchbot_cloud.CloudError('no route'))
        driver, _api = self.driver(api)

        found, warnings = driver.discover()

        self.assertEqual(found, [])
        self.assertIn('no route', warnings[0])

    # -- what it claims to be ----------------------------------------------

    def test_a_blind_is_not_a_light_and_not_a_plug(self):
        """The whole reason CAP_POSITION exists.

        Reported as a plug it would be shut by every "everything off" path in
        the add-on; reported as a light it would be dimmed by scenes.
        """
        from devices import (CAP_BRIGHTNESS, CAP_COLOR, CAP_COLOR_TEMP,
                             CAP_POSITION)

        driver, _api = self.driver()
        caps = driver.capabilities(a_blind())

        self.assertIn(CAP_POSITION, caps)
        for light_only in (CAP_BRIGHTNESS, CAP_COLOR, CAP_COLOR_TEMP):
            self.assertNotIn(light_only, caps)

    def test_a_scene_passes_over_a_blind(self):
        """A scene describes how a room looks. A blind is not in that set."""
        import hub as hub_mod
        import scenes as scene_lib
        import switchbot_driver

        hub = hub_mod.Hub(drivers=[switchbot_driver.SwitchBotDriver(
            transport=FakeSwitchBotAPI())])
        blind = a_blind()

        self.assertFalse(scene_lib.is_a_light(blind, hub))
        self.assertEqual(
            scene_lib.scene_targets(scene_lib.make_scene('All Off'),
                                    [blind], hub),
            [])

    # -- positions ---------------------------------------------------------

    def test_a_position_is_clamped_and_made_even(self):
        """A tilt rejects an odd position rather than rounding it."""
        import switchbot_driver

        clean = switchbot_driver.clean_position
        self.assertEqual(clean(51), 50)
        self.assertEqual(clean(-20), 0)
        self.assertEqual(clean(500), 100)
        self.assertEqual(clean('62'), 62)

    def test_nonsense_is_refused_rather_than_sent(self):
        import switchbot_driver
        from devices import ControlError

        self.assertRaises(ControlError,
                          switchbot_driver.clean_position, 'shut')

    def test_setting_a_position_sends_a_direction_with_it(self):
        driver, api = self.driver()

        driver.set_position(a_blind(), 61)

        self.assertEqual(api.sent, [('BT01', 'setPosition', 'up;60')])

    def test_open_and_close_use_the_tilt_commands(self):
        """turnOn on a tilt is not what "open" means; fullyOpen is."""
        driver, api = self.driver()
        blind = a_blind()

        driver.turn(blind, True)
        driver.turn(blind, False)

        self.assertEqual([c for _id, c, _p in api.sent],
                         ['fullyOpen', 'closeDown'])

    def test_a_curtain_is_switched_the_ordinary_way(self):
        driver, api = self.driver()
        curtain = a_blind(name='Bedroom Curtain', device_id='CT01',
                          model='Curtain3')

        driver.turn(curtain, True)

        self.assertEqual([c for _id, c, _p in api.sent], ['turnOn'])

    def test_the_named_commands_are_the_hardware_own_vocabulary(self):
        driver, api = self.driver()

        self.assertEqual(driver.commands(a_blind()),
                         ['Open', 'Close Up', 'Close Down', 'Pause'])
        driver.send_command(a_blind(), 'Close Up')
        self.assertEqual(api.sent, [('BT01', 'closeUp', 'default')])

    def test_an_unknown_command_is_refused(self):
        from devices import ControlError

        driver, _api = self.driver()
        self.assertRaises(ControlError,
                          driver.send_command, a_blind(), 'Fly Away')

    def test_it_is_not_a_light_and_says_so_plainly(self):
        from devices import ControlError

        driver, _api = self.driver()
        self.assertRaises(ControlError, driver.set_brightness, a_blind(), 50)
        self.assertRaises(ControlError, driver.set_color, a_blind(), 1, 2, 3)

    # -- reading -----------------------------------------------------------

    def test_it_reports_where_the_blind_is(self):
        driver, _api = self.driver()

        state = driver.get_state(a_blind())

        self.assertEqual(state['position'], 40)
        self.assertEqual(state['battery'], 88)

    def test_an_unreadable_blind_is_none_rather_than_an_error(self):
        import switchbot_cloud

        api = FakeSwitchBotAPI(fail=switchbot_cloud.CloudError('offline'))
        driver, _api = self.driver(api)

        self.assertIsNone(driver.get_state(a_blind()))


class TestPositionThroughTheHub(unittest.TestCase):

    def hub(self):
        import hub as hub_mod
        import switchbot_driver

        api = FakeSwitchBotAPI()
        return hub_mod.Hub(drivers=[
            switchbot_driver.SwitchBotDriver(transport=api),
            GoveeController()]), api

    def test_the_hub_routes_a_position_to_the_driver_that_owns_it(self):
        hub, api = self.hub()

        hub.set_position(a_blind(), 30)

        self.assertEqual(api.sent, [('BT01', 'setPosition', 'up;30')])

    def test_a_light_cannot_be_asked_for_a_position(self):
        """The verb exists on the Hub, so the refusal has to live there."""
        from devices import ControlError

        hub, _api = self.hub()
        lamp = Device('AA:BB', name='Lamp', lan=True, driver='govee')

        self.assertRaises(ControlError, hub.set_position, lamp, 30)


class TestBlindsInSequences(unittest.TestCase):
    """A blind belongs in a sequence, which already switches plugs and fires
    infrared. Scenes stay what they are: lights only."""

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'sequences', 'gui'):
            if name in sys.modules:
                del sys.modules[name]
        import sequences

        self.sequences = sequences

    def tearDown(self):
        clean_profile()

    def test_a_position_step_survives_being_saved(self):
        step = self.sequences.normalise_step(
            {'kind': 'position', 'driver': 'switchbot', 'target': 'BT01',
             'action': '40'})

        self.assertEqual(step['kind'], self.sequences.KIND_POSITION)
        self.assertEqual(step['action'], '40')

    def test_a_position_is_clamped_when_it_is_read_back(self):
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': 'BT01', 'action': '250'})

        self.assertEqual(step['action'], '100')

    def test_a_step_with_no_number_is_an_empty_slot(self):
        """Half a step that looks filled is worse than a blank one."""
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': 'BT01', 'action': 'shut'})

        self.assertEqual(step['kind'], self.sequences.KIND_NONE)

    def test_a_step_with_no_target_is_an_empty_slot(self):
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': '', 'action': '40'})

        self.assertEqual(step['kind'], self.sequences.KIND_NONE)

    def test_the_step_reads_as_what_it_does(self):
        step = self.sequences.normalise_step(
            {'kind': 'position', 'target': 'BT01', 'action': '40'})

        self.assertEqual(
            self.sequences.describe_step(step, device_name='Lounge Blinds'),
            'Lounge Blinds: 40% open')

class TestTuyaCovers(unittest.TestCase):
    """A roller shade on the LAN, against a device speaking the real protocol.

    Tuya sends a shade and a plug down the same datapoints, so the driver has
    to tell them apart from what comes back rather than from a table of
    product ids. Datapoint 1 is the whole tell: a bool on a plug, one of
    'open'/'stop'/'close' on a cover.

    This matters more than it looks. Adopted as a plug -- which is what the
    driver did before this -- a shade would claim CAP_POWER and nothing else,
    and every "switch everything off" path in the add-on would have shut the
    blinds as a side effect of turning off a lamp.
    """

    KEY = '0123456789abcdef'
    # What a battery roller shade answers with. Position 40, target 40,
    # battery 86 -- and datapoint 1 a string, which is the discriminator.
    SHADE_DPS = {'1': 'stop', '2': 40, '3': 40, '7': 'opening', '13': 86}

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        for name in ('addon_utils', 'paragon_home', 'tuya_driver',
                     'tuya_lan', 'hub', 'scenes'):
            if name in sys.modules:
                del sys.modules[name]
        import tuya_lan

        self.tuya_lan = tuya_lan
        self.real_port = tuya_lan.CONTROL_PORT
        self.plug = None

    def tearDown(self):
        self.tuya_lan.CONTROL_PORT = self.real_port
        if self.plug is not None:
            crashed = self.plug.crashed
            self.plug.close()
            self.assertIsNone(crashed, 'the fake shade crashed: %r' % crashed)
        clean_profile()

    def start(self, dps=None):
        self.plug = FakeTuyaPlug(key=self.KEY.encode('utf-8'),
                                 dps=dict(dps or self.SHADE_DPS))
        self.tuya_lan.CONTROL_PORT = self.plug.port
        return self.plug

    def driver(self):
        from tuya_driver import TuyaDriver

        return TuyaDriver(keys={'sh4de1': self.KEY}, timeout=3.0)

    def shade(self):
        return Device('sh4de1', name='Lounge Shade', driver='tuya',
                      ip='127.0.0.1', lan=True, native_id='sh4de1',
                      driver_data={'version': '3.3', 'cover': True})

    def plug_device(self):
        return Device('wp9abc', name='Lamp Plug', driver='tuya',
                      ip='127.0.0.1', lan=True, native_id='wp9abc',
                      driver_data={'version': '3.3'})

    # -- telling one from the other ----------------------------------------

    def test_a_string_on_datapoint_one_is_what_marks_a_cover(self):
        import tuya_driver

        self.assertTrue(tuya_driver.looks_like_a_cover({'1': 'open'}))
        self.assertTrue(tuya_driver.looks_like_a_cover({'1': 'stop'}))
        self.assertTrue(tuya_driver.looks_like_a_cover({'1': 'close'}))

    def test_a_plug_is_not_mistaken_for_a_cover(self):
        """Datapoint 1 on a plug is a bool, and False is not 'close'."""
        import tuya_driver

        self.assertFalse(tuya_driver.looks_like_a_cover({'1': False}))
        self.assertFalse(tuya_driver.looks_like_a_cover({'1': True}))
        self.assertFalse(tuya_driver.looks_like_a_cover({}))

    def test_discovery_marks_a_shade_and_does_not_split_it(self):
        """A shade answers on several datapoints and is still one device."""
        self.start()
        driver = self.driver()

        found = driver._devices_for({'device_id': 'sh4de1', 'ip': '127.0.0.1',
                                     'version': '3.3'})

        self.assertEqual(len(found), 1)
        self.assertTrue(driver.is_cover(found[0]))

    # -- what it claims to be ----------------------------------------------

    def test_a_shade_claims_a_position_and_not_a_brightness(self):
        from devices import CAP_BRIGHTNESS, CAP_COLOR, CAP_POSITION

        caps = self.driver().capabilities(self.shade())

        self.assertIn(CAP_POSITION, caps)
        self.assertNotIn(CAP_BRIGHTNESS, caps)
        self.assertNotIn(CAP_COLOR, caps)

    def test_a_plug_is_unchanged_by_any_of_this(self):
        from devices import CAP_POSITION, CAP_POWER, CAP_STATE

        caps = self.driver().capabilities(self.plug_device())

        self.assertEqual(caps, set([CAP_POWER, CAP_STATE]))
        self.assertNotIn(CAP_POSITION, caps)

    def test_a_scene_passes_over_a_shade(self):
        """The reason this could not just be adopted as a plug."""
        import hub as hub_mod
        import scenes as scene_lib

        hub = hub_mod.Hub(drivers=[self.driver()])

        self.assertFalse(scene_lib.is_a_light(self.shade(), hub))
        self.assertEqual(
            scene_lib.scene_targets(scene_lib.make_scene('All Off'),
                                    [self.shade()], hub),
            [])

    # -- driving it --------------------------------------------------------

    def test_a_position_goes_to_the_target_datapoint(self):
        plug = self.start()

        self.driver().set_position(self.shade(), 65)

        self.assertEqual(plug.dps['2'], 65)

    def test_a_position_is_clamped_to_what_a_shade_can_do(self):
        import tuya_driver

        clean = tuya_driver.clean_position
        self.assertEqual(clean(-40), 0)
        self.assertEqual(clean(140), 100)
        self.assertEqual(clean('65'), 65)

    def test_nonsense_is_refused_rather_than_sent(self):
        import tuya_driver
        from devices import ControlError

        self.assertRaises(ControlError, tuya_driver.clean_position, 'shut')

    def test_on_and_off_mean_open_and_closed(self):
        """A sequence step and the web remote only know how to switch."""
        plug = self.start()
        driver = self.driver()

        driver.turn(self.shade(), True)
        self.assertEqual(plug.dps['1'], 'open')
        driver.turn(self.shade(), False)
        self.assertEqual(plug.dps['1'], 'close')

    def test_stop_is_offered_because_it_has_no_percentage(self):
        plug = self.start()
        driver = self.driver()

        self.assertEqual(driver.commands(self.shade()),
                         ['Open', 'Stop', 'Close'])
        driver.send_command(self.shade(), 'Stop')
        self.assertEqual(plug.dps['1'], 'stop')

    def test_a_plug_is_still_offered_no_commands(self):
        self.assertEqual(self.driver().commands(self.plug_device()), [])

    # -- reading it --------------------------------------------------------

    def test_it_reports_where_the_shade_actually_is(self):
        self.start()

        state = self.driver().get_state(self.shade())

        self.assertEqual(state['position'], 40)
        self.assertEqual(state['battery'], 86)

    def test_the_target_stands_in_when_a_motor_reports_no_position(self):
        """Cheaper motors answer only with what they were last told."""
        self.start(dps={'1': 'stop', '2': 70})

        state = self.driver().get_state(self.shade())

        self.assertEqual(state['position'], 70)

    def test_a_shade_that_reports_neither_says_nothing(self):
        """Better than reporting 0, which reads as "shut" and is a guess."""
        self.start(dps={'1': 'stop'})

        self.assertIsNone(self.driver().get_state(self.shade()))

class TestTheQuietButton(unittest.TestCase):
    """The remote's mute button sets a level instead of silencing the room.

    Quiet enough to talk over, not so quiet the television feels switched
    off. Kodi cannot be told a decibel figure -- Application.SetVolume takes
    an integer percentage -- so the level is kept in dB, which is the unit
    the volume bar shows, and converted on the way out.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        xbmc.reset_rpc()
        for name in ('addon_utils', 'paragon_home', 'tv', 'remote'):
            if name in sys.modules:
                del sys.modules[name]
        import tv

        self.tv = tv

    def tearDown(self):
        clean_profile()

    def at(self, percent):
        """Tell the stub Kodi the volume is here."""
        xbmc.rpc_results['Application.GetProperties'] = {
            'volume': percent, 'muted': False}

    def volume_commands(self):
        """Every SetVolume builtin the code ran, as its argument list."""
        return [command[len('SetVolume('):-1].split(',')
                for command in xbmc.BUILTINS
                if command.startswith('SetVolume(')]

    def volumes_set(self):
        """Just the percentages, as floats."""
        return [float(args[0]) for args in self.volume_commands()]

    # -- the arithmetic ----------------------------------------------------

    def test_the_level_converts_to_the_percentage_kodi_takes(self):
        """-39.3 dB on a -60 dB floor is 34.5%."""
        self.assertAlmostEqual(self.tv.db_to_percent(-39.3), 34.5, places=3)

    def test_it_converts_back(self):
        self.assertAlmostEqual(self.tv.percent_to_db(34.5), -39.3, places=3)

    def test_the_ends_are_the_ends(self):
        self.assertAlmostEqual(self.tv.db_to_percent(0.0), 100.0)
        self.assertAlmostEqual(self.tv.db_to_percent(-60.0), 0.0)

    def test_a_level_past_the_floor_is_clamped(self):
        self.assertAlmostEqual(self.tv.db_to_percent(-200.0), 0.0)
        self.assertAlmostEqual(self.tv.db_to_percent(40.0), 100.0)

    def test_a_nonsense_floor_does_not_divide_by_zero(self):
        """A floor at or above zero leaves no range. Full volume, not a crash
        on a button press."""
        self.assertAlmostEqual(self.tv.db_to_percent(-39.3, floor=0.0), 100.0)

    # -- pressing it -------------------------------------------------------

    # -- Quiet and Louder, one way each ------------------------------------

    def unmutes(self):
        return [call for call in xbmc.rpc_calls
                if call.get('method') == 'Application.SetMute'
                and call.get('params', {}).get('mute') is False]

    def test_quiet_goes_down_to_the_quiet_level(self):
        self.at(80.0)

        ok, message = self.tv.press('quiet')

        self.assertTrue(ok)
        self.assertAlmostEqual(self.volumes_set()[-1], 34.5, places=1)
        self.assertIn('-39.3', message)

    def test_quiet_at_the_quiet_level_stays_there(self):
        """Not a toggle: pressed twice, it is still quiet."""
        self.at(34.5)

        ok, message = self.tv.press('quiet')

        self.assertTrue(ok)
        self.assertEqual(self.volumes_set(), [])
        self.assertIn('Already quiet', message)

    def test_louder_comes_back_up_to_the_normal_level(self):
        self.at(34.5)

        ok, message = self.tv.press('louder')

        self.assertTrue(ok)
        self.assertAlmostEqual(self.volumes_set()[-1], 66.67, places=1)
        self.assertIn('-20.0', message)

    def test_neither_turns_the_sound_the_other_way(self):
        """Louder on a television already louder than normal, and Quiet on
        one already quieter than quiet, leave it be."""
        self.at(80.0)
        self.assertIn('Already up', self.tv.press('louder')[1])
        self.at(10.0)
        self.assertIn('Already quiet', self.tv.press('quiet')[1])
        self.assertEqual(self.volumes_set(), [])

    def test_both_clear_kodis_mute(self):
        """Pressing either says the room wants to hear it -- whether or not
        the level moves."""
        for level, button in ((80.0, 'quiet'), (34.5, 'quiet'),
                              (34.5, 'louder'), (80.0, 'louder')):
            xbmc.reset_rpc()
            self.at(level)
            self.tv.press(button)
            self.assertEqual(len(self.unmutes()), 1, (level, button))

    def test_quiet_and_louder_take_their_levels_from_settings(self):
        xbmcaddon.SETTINGS['tv_quiet_db'] = '-45'
        xbmcaddon.SETTINGS['tv_normal_db'] = '-10'
        self.at(80.0)
        self.tv.press('quiet')
        self.at(0.0)
        self.tv.press('louder')

        self.assertAlmostEqual(self.volumes_set()[0],
                               self.tv.db_to_percent(-45), places=1)
        self.assertAlmostEqual(self.volumes_set()[1],
                               self.tv.db_to_percent(-10), places=1)

    def test_a_loud_television_goes_quiet(self):
        self.at(80.0)

        ok, message = self.tv.press('mute')

        self.assertTrue(ok)
        self.assertAlmostEqual(self.volumes_set()[-1], 34.5, places=1)
        self.assertIn('-39.3', message)

    def test_a_quiet_television_comes_back_up(self):
        """The second press is the way back, not another trip down."""
        self.at(34.5)

        ok, message = self.tv.press('mute')

        self.assertTrue(ok)
        # -20 dB on a -60 floor is 66.67%.
        self.assertAlmostEqual(self.volumes_set()[-1], 66.67, places=1)
        self.assertIn('-20.0', message)

    def test_the_midpoint_decides_not_a_remembered_flag(self):
        """A level neither button set still goes the sensible way.

        Nothing here remembers which way it went last: the volume can be
        moved by the volume keys, a Kodi remote or another script, and a
        button that has to be pressed twice because it believes it is
        somewhere it is not is worse than one that looks first.
        """
        # Just below the midpoint of -39.3 and -20.0, so: back up.
        self.at(self.tv.db_to_percent(-32.0))
        self.tv.press('mute')
        self.assertAlmostEqual(self.volumes_set()[-1], 66.67, places=1)

        # Just above it, so: down.
        xbmc.reset_rpc()
        self.at(self.tv.db_to_percent(-27.0))
        self.tv.press('mute')
        self.assertAlmostEqual(self.volumes_set()[-1], 34.5, places=1)

    def test_kodis_own_mute_is_cleared_on_the_way(self):
        """A television muted from the Kodi remote comes back, rather than
        silently sitting at a new level."""
        self.at(80.0)

        self.tv.press('mute')

        unmutes = [call for call in xbmc.rpc_calls
                   if call.get('method') == 'Application.SetMute'
                   and call.get('params', {}).get('mute') is False]
        self.assertEqual(len(unmutes), 1)

    def test_it_no_longer_toggles_kodis_mute(self):
        """The whole point. A toggle here would silence the room."""
        self.at(80.0)

        self.tv.press('mute')

        toggles = [call for call in xbmc.rpc_calls
                   if call.get('params', {}).get('mute') == 'toggle']
        self.assertEqual(toggles, [])

    def test_an_unreadable_volume_changes_nothing(self):
        """Better than guessing at a level from nothing."""
        xbmc.rpc_results['Application.GetProperties'] = {'muted': False}

        ok, message = self.tv.press('mute')

        self.assertFalse(ok)
        self.assertEqual(self.volumes_set(), [])
        self.assertIn('volume', message.lower())

    def test_the_volume_bar_comes_up_like_it_does_for_the_volume_keys(self):
        """Pressing Quiet from a phone should look like the remote on screen.

        The word matters: Kodi compares the second parameter against the
        literal "showvolumebar" and silently ignores anything else, so
        "true" leaves the bar off with nothing going wrong to notice.
        """
        self.at(80.0)

        self.tv.press('mute')

        args = self.volume_commands()[-1]
        self.assertEqual(len(args), 2,
                         'SetVolume needs its second parameter for the bar')
        self.assertEqual(args[1], 'showvolumebar')

    def test_the_bar_comes_up_going_back_up_too(self):
        self.at(34.5)

        self.tv.press('mute')

        self.assertEqual(self.volume_commands()[-1][1], 'showvolumebar')

    # -- the levels are settings -------------------------------------------

    def test_the_levels_come_from_settings(self):
        xbmcaddon.SETTINGS['tv_quiet_db'] = '-45.0'
        xbmcaddon.SETTINGS['tv_normal_db'] = '-12.0'
        self.at(90.0)

        self.tv.press('mute')

        # -45 on a -60 floor is 25%.
        self.assertAlmostEqual(self.volumes_set()[-1], 25.0, places=1)

    def test_a_setting_that_is_not_a_number_falls_back(self):
        """A half-typed level should not stop the button working."""
        xbmcaddon.SETTINGS['tv_quiet_db'] = 'minus a lot'
        self.at(90.0)

        self.tv.press('mute')

        self.assertAlmostEqual(self.volumes_set()[-1], 34.5, places=1)

    # -- what the page draws from ------------------------------------------

    def test_the_state_says_when_the_television_is_quiet(self):
        """What lights the button, read from the volume rather than a flag."""
        self.at(34.5)
        self.assertTrue(self.tv.player_state()['quiet'])

        xbmc.reset_rpc()
        self.at(80.0)
        self.assertFalse(self.tv.player_state()['quiet'])

    def test_a_nudge_of_the_volume_keys_does_not_strand_the_button(self):
        """Within the tolerance is still at the level."""
        self.at(self.tv.db_to_percent(-38.5))
        self.assertTrue(self.tv.player_state()['quiet'])

    def test_the_state_says_when_the_television_is_at_the_normal_level(self):
        """What lights Louder. At neither level, neither is lit."""
        for percent, quiet, normal in ((66.67, False, True),
                                       (34.5, True, False),
                                       (50.0, False, False)):
            xbmc.reset_rpc()
            self.at(percent)
            state = self.tv.player_state()
            self.assertEqual((state['quiet'], state['normal']),
                             (quiet, normal), percent)

    def test_the_normal_level_comes_from_settings(self):
        xbmcaddon.SETTINGS['tv_normal_db'] = '-10'
        self.at(self.tv.db_to_percent(-10))
        self.assertTrue(self.tv.player_state()['normal'])
        xbmc.reset_rpc()
        self.at(66.67)
        self.assertFalse(self.tv.player_state()['normal'])

class TestTuningByNumber(unittest.TestCase):
    """Tapping a channel in the list goes to that channel.

    It did not. Paragon TV reads the first digit of a fresh entry as a speed
    dial and jumps straight there -- handleNumberAction takes the speed dial
    branch and returns before the second digit arrives -- so channel 14 on a
    box with a speed dial on 1 went wherever speed dial 1 pointed. Every
    channel from 10 to 49 was affected, and so was every single-digit channel
    with a speed dial on it, which is the half nobody noticed.

    That behaviour is right for the remote in your hand, where pressing 1
    means speed dial 1, so the fix belongs here rather than in Paragon TV: a
    channel tapped in a list is the channel that was asked for.
    """

    def setUp(self):
        clean_profile()
        xbmcaddon.reset()
        xbmcgui.reset()
        xbmc.reset_rpc()
        for name in ('addon_utils', 'paragon_home', 'tv', 'remote'):
            if name in sys.modules:
                del sys.modules[name]
        import tv

        self.tv = tv
        # tune refuses when the television is not on; say that it is.
        window = xbmcgui.Window(tv.HOME_WINDOW)
        window.setProperty(tv.PROP_CHANNEL, '7')

    def tearDown(self):
        clean_profile()

    def actions(self):
        """Every Action() builtin the code ran, in order."""
        return [command[len('Action('):-1] for command in xbmc.BUILTINS
                if command.startswith('Action(')]

    def test_a_two_digit_channel_is_not_read_as_a_speed_dial(self):
        """The bug, in one line: 1 then 4 has to reach 14."""
        ok, _message = self.tv.tune(14)

        self.assertTrue(ok)
        self.assertEqual(self.actions(),
                         ['number0', 'number1', 'number4', 'select'])

    def test_a_single_digit_channel_is_opened_the_same_way(self):
        """The half nobody noticed. Channel 3 on a box with a speed dial on
        3 went to the speed dial, silently and plausibly."""
        self.tv.tune(3)

        self.assertEqual(self.actions(), ['number0', 'number3', 'select'])

    def test_a_three_digit_channel_still_works(self):
        self.tv.tune(142)

        self.assertEqual(
            self.actions(),
            ['number0', 'number1', 'number4', 'number2', 'select'])

    def test_the_entry_is_always_opened_before_any_real_digit(self):
        """Whatever the channel, nothing but the zero may come first."""
        for channel in (1, 9, 10, 19, 20, 29, 30, 39, 40, 49, 99, 100, 999):
            xbmc.reset_rpc()
            self.tv.tune(channel)
            sent = self.actions()
            self.assertEqual(sent[0], 'number0',
                             'channel %d opened with %s' % (channel, sent[0]))
            self.assertEqual(sent[-1], 'select')
            self.assertEqual(sent[1:-1],
                             ['number%s' % d for d in str(channel)])

    def test_a_channel_that_does_not_exist_sends_nothing(self):
        for bad in (0, -1, 1000, 'seven', None):
            xbmc.reset_rpc()
            ok, _message = self.tv.tune(bad)
            self.assertFalse(ok, '%r should be refused' % (bad,))
            self.assertEqual(self.actions(), [])

    def test_it_refuses_when_the_television_is_not_on(self):
        xbmcgui.Window(self.tv.HOME_WINDOW).setProperty(
            self.tv.PROP_CHANNEL, '')

        ok, message = self.tv.tune(14)

        self.assertFalse(ok)
        self.assertEqual(self.actions(), [])
        self.assertIn('not running', message)

if __name__ == '__main__':
    unittest.main(verbosity=2)
