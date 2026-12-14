# -*- coding: utf-8 -*-
"""
Paragon Home
Creator: Aryez
Year: 2026
Part of: Paragon TV Project

The add-on session: reads Kodi settings, builds a controller, and owns the
cached device list and the scene list.

Both entry points (the interactive script and the background service) create
one of these. Nothing here draws UI, so the same object serves a dialog-driven
menu and a silent playback callback.
"""

import contextlib
import datetime
import os
import threading
import time

import addon_utils as utils
import palette as palette_lib
import reracks as rerack_lib
import satellite as satellite_lib
import sequences as sequence_lib
import speeddial as dial_lib
import voice as voice_lib
import scenes as scene_lib
from devices import (CAP_LOCK, CAP_PLAYBACK, CAP_POWER, DEVICE_CACHE, Device,
                     TRANSPORT_AUTO,
                     TRANSPORT_CLOUD, TRANSPORT_LAN, build_hub)

# Order must match the `values` list on the transport_mode setting.
_TRANSPORT_MODES = [TRANSPORT_AUTO, TRANSPORT_LAN, TRANSPORT_CLOUD]


def phase_run_key(stamp):
    """A rerack phase's run, as a skip names it: its "already ran" mark."""
    return 'phase|' + stamp


def own_run_key(name, stamp):
    """A sequence's own scheduled run, as a skip names it. The sequence's
    "already ran" mark is only a date and time, so the name goes with it."""
    return 'own|%s|%s' % (name, stamp)


class ParagonHome(object):
    """Everything the add-on needs, assembled from the user's settings."""

    CODE_FILE = 'broadlink_codes.json'
    KEY_FILE = 'tuya_keys.json'
    # Which clips each speaker holds, read from the Pi at each search. Kept
    # here for the reason the codes are: the menus offer them without a
    # network call, and a satellite gets them with everything else.
    CLIP_FILE = 'speaker_clips.json'

    def __init__(self):
        # Before anything is read: the add-on id changed in v2.19,
        # and Kodi files saved data under the id.
        utils.adopt_legacy_profile()

        # Learned IR/RF codes are loaded before the hub is built: the
        # Broadlink driver holds the same dict, so a code learned through the
        # driver is saved by this session without a round trip.
        self._codes = utils.read_json(self.CODE_FILE, default={}) or {}
        settings = self.read_settings()
        settings['broadlink_codes'] = self._codes
        settings['save_broadlink_codes'] = self.save_codes
        self._tuya_keys = utils.read_json(self.KEY_FILE, default={}) or {}
        settings['tuya_keys'] = self._tuya_keys
        settings['save_tuya_keys'] = self.save_tuya_keys
        self._clips = utils.read_json(self.CLIP_FILE, default={}) or {}
        settings['speaker_clips'] = self._clips
        settings['save_speaker_clips'] = self.save_clips
        settings['known_ips'] = self.known_ips
        settings['kasa_username'] = utils.get_setting('kasa_username')
        settings['kasa_password'] = utils.get_setting('kasa_password')
        settings['switchbot_token'] = utils.get_setting('switchbot_token')
        settings['switchbot_secret'] = utils.get_setting('switchbot_secret')
        settings['allow_unlock'] = utils.get_bool('allow_unlock', False)
        settings['confirm_unlock'] = utils.get_bool('confirm_unlock', False)
        settings['on_moved'] = self.devices_moved
        settings['on_power'] = self.note_power
        self.controller = build_hub(settings)
        self._devices = None
        self._scenes = None
        self._sequences = None
        self._dial = None
        self._phrases = None
        self._unheard = None
        # What each shared file looked like when this session last read it.
        # See reload_changed.
        self._stamps = {}
        self._sequence_state = None
        self._reracks = None
        self._week = None
        self._week_follows_tv = None
        self._published_week = None  # last week written to MASTER_WEEK_FILE
        self._phase_state = None
        self._run_skips = None
        # Counted up by the emergency stop. A sequence running when it changes
        # stops before its next step -- see run_sequence.
        self.stops = 0
        self._palette = None
        # How many known lights failed to answer the last refresh, so the
        # control panel can say so rather than silently showing a short list.
        self.last_refresh_missing = 0
        # Who is sending commands right now -- see sent_by.
        self._senders = []
        # A satellite's power commands on their way to the master -- see
        # _forward_power.
        self._outbox = []
        self._outbox_lock = threading.Lock()
        self._forwarding = False

    # -- settings ----------------------------------------------------------

    @staticmethod
    def read_settings():
        mode_index = utils.get_int('transport_mode', 0)
        if mode_index < 0 or mode_index >= len(_TRANSPORT_MODES):
            mode_index = 0
        return {
            'mode': _TRANSPORT_MODES[mode_index],
            'api_key': utils.get_setting('api_key', ''),
            'bind_address': utils.get_setting('bind_address', ''),
            'verify_ssl': utils.get_bool('verify_ssl', True),
            'cloud_timeout': utils.get_int('cloud_timeout', 10) or 10,
            'command_retries': utils.get_int('command_retries', 2) or 2,
            'log_func': utils.debug,
        }

    def save_codes(self):
        if self._master_owns('learned commands'):
            return False
        return utils.write_json(self.CODE_FILE, self._codes or {})

    def save_clips(self):
        """The speakers' clip lists. A cache of what each Pi holds, like the
        addresses in devices.json, so a satellite may write it too."""
        return utils.write_json(self.CLIP_FILE, self._clips or {})

    def known_ips(self):
        """Addresses of every device already known, whatever its brand.

        Used to work out which subnet the house is actually on. A Govee bulb's
        address says that as well as anything, and better than this machine's
        own -- which on a box with a VPN or a container bridge can be a
        confident wrong answer.
        """
        return [d.ip for d in self.devices if d.ip]

    def save_tuya_keys(self):
        if self._master_owns('Tuya keys'):
            return False
        return utils.write_json(self.KEY_FILE, self._tuya_keys or {})

    def set_local_key(self, device, key):
        """Store a Tuya local key. Returns False if it is not 16 characters."""
        from devices import ControlError

        # Before asking which device it is: on a satellite the answer is the
        # same for all of them. The key travels down with everything else, so
        # one typed here is overwritten by the master's copy -- or by the
        # master not having one.
        if not self.owns_data:
            raise ControlError('Enter Tuya keys on the master, not here')
        driver = self.controller.driver_for(device)
        if driver is None or not hasattr(driver, 'set_local_key'):
            raise ControlError('%s does not use a local key' % device.name)
        return driver.set_local_key(device, key)

    def power_memory(self, device):
        """What a plug does when mains power returns, if it can say."""
        driver = self.controller.driver_for(device)
        if driver is None or not hasattr(driver, 'power_memory'):
            return None, []
        return driver.power_memory(device)

    def set_power_memory(self, device, value):
        from devices import ControlError

        driver = self.controller.driver_for(device)
        if driver is None or not hasattr(driver, 'set_power_memory'):
            raise ControlError('%s has no power-cut setting' % device.name)
        return driver.set_power_memory(device, value)

    def needs_local_key(self, device):
        driver = self.controller.driver_for(device)
        getter = getattr(driver, 'needs_key', None)
        return bool(getter and getter(device))

    # -- learned commands ---------------------------------------------------
    #
    # Routed through the owning driver rather than assuming Broadlink, so a
    # second kind of emitter needs no change here.

    def _emitter(self, device):
        from devices import ControlError

        driver = self.controller.driver_for(device)
        if driver is None or not hasattr(driver, 'start_learning'):
            raise ControlError('%s cannot learn commands' % device.name)
        return driver

    def test_device(self, device):
        """Prove a device answers, for drivers that can say so.

        Not routed through _emitter: an IR blaster is not the only thing worth
        testing, and a plug whose key has just been typed in by remote control
        is the clearest case of all.
        """
        from devices import ControlError

        driver = self.controller.driver_for(device)
        if driver is None or not hasattr(driver, 'test_connection'):
            raise ControlError('%s cannot be tested' % device.name)
        return driver.test_connection(device)

    def start_learning(self, device):
        if not self.owns_data:
            from devices import ControlError

            # The codes travel down from the master with everything else, so
            # one learned here is overwritten at the next sync.
            raise ControlError('Learn commands on the master, not here')
        return self._emitter(device).start_learning(device)

    def collect_learned(self, device):
        return self._emitter(device).collect_learned(device)

    # Radio, which takes two passes where infrared takes one. The satellite
    # guard is on the sweep alone: it is the first thing a learn does, so
    # refusing there stops the whole business before the blaster is touched.

    def start_rf_sweep(self, device):
        if not self.owns_data:
            from devices import ControlError

            raise ControlError('Learn commands on the master, not here')
        return self._emitter(device).start_rf_sweep(device)

    def rf_frequency_found(self, device):
        return self._emitter(device).rf_frequency_found(device)

    def start_rf_capture(self, device, frequency=None):
        """Listen for an RF code, on `frequency` in MHz if one is given.

        False when the blaster will not be told a frequency, so the caller
        can sweep for it instead.
        """
        return self._emitter(device).start_rf_capture(device, frequency)

    def cancel_rf_sweep(self, device):
        return self._emitter(device).cancel_rf_sweep(device)

    def save_command(self, device, name, hex_code):
        if self._master_owns('learned commands'):
            return False
        return self._emitter(device).save_command(device, name, hex_code)

    def forget_command(self, device, name):
        if self._master_owns('learned commands'):
            return False
        return self._emitter(device).forget_command(device, name)

    @property
    def discovery_timeout(self):
        return max(1, utils.get_int('discovery_timeout', 3))

    # -- devices -----------------------------------------------------------

    @property
    def devices(self):
        """Cached device list, loaded from disk on first access."""
        if self._devices is None:
            raw = utils.read_json(DEVICE_CACHE, default=[]) or []
            self._devices = [Device.from_dict(entry) for entry in raw
                             if isinstance(entry, dict)]
        return self._devices

    @property
    def enabled_devices(self):
        return [d for d in self.devices if d.enabled]

    # -- who owns the shared data ------------------------------------------

    @property
    def owns_data(self):
        """Whether this box owns the devices, scenes, sequences and palette.

        False on a satellite. Everything in satellite.SHARED_FILES is copied
        down from the master at start-up and every few minutes, and that copy
        is a plain overwrite -- it has no idea anything was edited here. So a
        scene built on a satellite is not merely unofficial, it is deleted
        within the sync interval, silently.

        Refusing the write is the kinder answer. Being told no is a small
        annoyance; watching an evening's work disappear a quarter of an hour
        later, with nothing anywhere saying why, is not.
        """
        return not self.satellite_mode

    def _master_owns(self, what):
        """True when this box may not save `what`, saying so in the log."""
        if self.owns_data:
            return False
        utils.log('Satellite: refused to save %s -- the master owns it'
                  % what)
        return True

    def save_devices(self):
        """Write the device cache. The one shared file a satellite may write.

        devices.json travels down from the master like the rest, but this is
        also where discovery records what it found and at which address --
        a cache rather than a choice. Refusing it would leave a satellite
        unable to reach the very lights the master told it about. The choices
        inside it -- the name, the enabled flag -- are guarded on their own,
        just above.
        """
        return utils.write_json(DEVICE_CACHE,
                                [d.to_dict() for d in self.devices])

    def rename_device(self, device, name):
        """Rename a device. Returns True if the new name was kept."""
        name = (name or '').strip()
        if not name or self._master_owns('a device name'):
            return False
        device.name = name
        self.save_devices()
        return True

    def set_device_enabled(self, device, enabled):
        """Include or exclude a device. Returns True if the change stuck."""
        if self._master_owns('which devices are enabled'):
            return False
        device.enabled = bool(enabled)
        self.save_devices()
        return True

    def set_device_power_only(self, device, power_only):
        """Switch this device only, never colour or dim it. Returns True if
        the change stuck.

        For a light this add-on should be able to turn on and off but has no
        business styling -- one driven by something else, or one set by hand
        and meant to stay as it was set. It stops being a light as far as
        scenes are concerned, exactly as a plug already is, while remaining
        part of every on and off the house does.
        """
        if self._master_owns('how a device is controlled'):
            return False
        device.power_only = bool(power_only)
        self.save_devices()
        return True

    def forget_device(self, device):
        """Remove a light from the cache for good."""
        if self._master_owns('the device list'):
            return False
        if device in self.devices:
            self._devices.remove(device)
            self.save_devices()
            utils.log('Forgot %s' % device.name)
            return True
        return False

    def device_by_id(self, device_id):
        wanted = (device_id or '').upper()
        for device in self.devices:
            if device.device_id == wanted:
                return device
        return None

    def resolve_targets(self, target):
        """Turn a target name into a device list, or None meaning "all".

        The one rule for what a named target means, so a keymap, the web
        remote and anything added later all agree about it. Matching is
        case-insensitive and accepts either the friendly name or the device
        id; an empty target, or "all", means every enabled device rather than
        none. A name that matches nothing gives an empty list, which is a
        different answer from None and is meant to be: one says "everything",
        the other says "you asked for something that is not here".
        """
        if not target or target.strip().lower() == 'all':
            return None
        wanted = target.strip().lower()
        return [device for device in self.enabled_devices
                if device.name.lower() == wanted
                or device.device_id.lower() == wanted]

    def resolve_color(self, value):
        """Read a colour as (r, g, b), from a hex code or a saved name.

        Hex first, then the speed dial, because a colour added to the palette
        is meant to be usable by name anywhere a code is -- on a remote
        button, in a sequence, or from the web remote -- without its digits
        being copied around.
        """
        import scenes as scene_lib

        rgb, _note = scene_lib.parse_hex_color(value)
        if rgb is not None:
            return rgb
        entry = self.color_by_name(value)
        if entry:
            return tuple(entry['color'])
        return None

    def refresh_devices(self):
        """Re-discover and merge into the cache. Returns (devices, warnings).

        User choices that live only on our side -- the friendly name, the
        enabled flag, whether this one is switched but never styled -- are
        carried across so a refresh never silently undoes them.

        A satellite does not do this. Discovery invents device entries, and
        the master decides which devices this house has: a satellite that
        found one for itself would be listing something the master had not
        approved, until the next sync deleted it again. It copies the list
        instead, addresses and all.
        """
        if not self.owns_data:
            utils.log('Satellite: discovery is the master\'s job')
            return [], ['This box takes its devices from the master. '
                        'Search on the master, or copy from it now.']

        found, warnings = self.controller.discover(
            timeout=self.discovery_timeout)

        previous = {}
        for device in self.devices:
            previous[device.device_id] = device

        for device in found:
            old = previous.get(device.device_id)
            if old is None:
                continue
            device.enabled = old.enabled
            device.power_only = old.power_only
            # Only keep a hand-set name; a placeholder should be replaced by
            # whatever this discovery turned up.
            if old.name and not old.name.startswith(old.model + ' ('):
                device.name = old.name

        # Keep lights that did not answer this time rather than dropping
        # them. A WiFi bulb asleep, powered off at the switch, or missed by a
        # single UDP sweep would otherwise be erased along with its name and
        # its enabled flag -- work that can represent 25 trips around the
        # house. Anything genuinely gone can be removed with "Forget this
        # light" in Manage devices.
        found_ids = set(d.device_id for d in found)
        missing = [d for d in self.devices if d.device_id not in found_ids]

        # A plug that has just been split into its outlets leaves its old
        # single entry behind. Keeping it would show a switch that no longer
        # controls anything, so an entry superseded by the outlets of the same
        # hardware is the one case where a device that did not answer is still
        # dropped.
        superseded = set()
        for device in found:
            native = (getattr(device, 'native_id', '') or '').upper()
            if native and native != device.device_id:
                superseded.add(native)
        missing = [d for d in missing if d.device_id not in superseded]
        for device in missing:
            utils.log('%s did not answer this search; keeping its entry'
                      % device.name)

        self._devices = sorted(found + missing, key=lambda d: d.name.lower())
        self.save_devices()
        utils.log('Device refresh: %d found, %d kept unseen, %d total'
                  % (len(found), len(missing), len(self._devices)))
        self.last_refresh_missing = len(missing)
        return self._devices, warnings

    def devices_moved(self, moved):
        """The hub found these at a new address; write the list down.

        The addresses were already changed on the device objects, which are
        the ones in this list, so this is the save and the log line. A
        satellite writes too: devices.json is a cache of where things are,
        and a satellite that could not update it would be the one box still
        dialling the old address -- see save_devices.
        """
        for device in moved:
            utils.log('%s is now at %s' % (device.name, device.ip))
        return self.save_devices()

    def check_addresses(self, timeout=3.0, heard=None):
        """Ask the LAN devices whether they are where we think they are.

        Returns the devices that turned out to have moved. The asking is a
        state sweep of the devices the hub could look for if one went quiet
        -- and only those: a cloud light or a blind is a cloud request each,
        and there is no address to be wrong about.

        The sweep is a real reading of every one of them, so `heard`, if
        given, is handed what they said -- the web remote keeps it, and a
        lamp switched at the wall shows as off on the phone within ten
        minutes rather than whenever somebody next reads the house.
        """
        watched = [device for device in self.enabled_devices
                   if self.controller.can_locate(device)]
        if not watched:
            return []
        before = dict((device.device_id, device.ip) for device in watched)
        states = self.controller.get_states(watched, timeout=timeout)
        if heard is not None:
            heard(states)
        return [device for device in watched
                if device.ip != before[device.device_id]]

    # -- who switched what, last -------------------------------------------
    #
    # The network watch says when a light Paragon Home last turned on is not
    # on (netwatch.py). For that it needs, per device, the last power command
    # this house sent it, when, and what sent it -- "Rising, Alpha" from the
    # schedule, a scene, the phone -- and it needs it after a restart, so it
    # is a file. Written by whichever interpreter sent the command: the
    # service (schedule, phone, playback) and the menus alike.

    POWER_FILE = 'power_log.json'

    # Devices to remember. A house has a few dozen; this only stops a year of
    # renamed and forgotten devices growing the file without end.
    MAX_POWER_RECORDS = 300

    # How long a satellite waits to gather its commands before handing them
    # to the master in one request ("everything off" is twenty-five).
    FORWARD_GATHER_SECONDS = 0.5

    @contextlib.contextmanager
    def sent_by(self, label, generic=False, fresh=False):
        """Say who is sending the commands made inside this block.

        Nested blocks name the same commands more and more closely, and the
        outermost *named* one wins: the phone running Rising, which applies
        the scene Glow, turned the lamp on as Rising -- that is the thing a
        person recognises. A `generic` label ("the phone", "the Kodi menu")
        only counts when nothing named is inside it.

        `fresh` starts again rather than nesting, for work that is started
        from inside another's pause: the phone pressed during Rising's hour
        of waiting is the phone, not Rising.
        """
        saved = self._senders
        if fresh:
            self._senders = []
        self._senders.append((label or '', bool(generic)))
        try:
            yield
        finally:
            if fresh:
                self._senders = saved
            else:
                self._senders.pop()

    def current_sender(self):
        """Who sent the command being made now. See sent_by."""
        for label, generic in self._senders:
            if label and not generic:
                return label
        for label, _generic in reversed(self._senders):
            if label:
                return label
        return utils.ADDON_NAME

    def scheduled_label(self, name, moment, rerack=None):
        """How a scheduled run is named on what it switches: the sequence,
        and today's rerack -- "Rising, Alpha". `rerack` is the one running
        it, for a phase; for a sequence's own time it is today's rerack, or
        failing that Paragon TV's preset for today. Not said twice for a
        family's version, which carries it in its name: "Rising Alpha"."""
        if rerack is None:
            try:
                found = self.todays_rerack(moment)
                rerack = found['name'] if found else ''
                if not rerack:
                    import paragon_tv

                    if paragon_tv.enabled():
                        rerack = paragon_tv.todays_preset(moment)
            except Exception as exc:
                utils.debug('No rerack for the label: %s' % exc)
                rerack = ''
        if rerack and not name.lower().endswith(rerack.lower()):
            return '%s, %s' % (name, rerack)
        return name

    @property
    def power_log(self):
        """{device id: {power, at, by, name}}, read fresh: the menus and the
        service both write it."""
        raw = utils.read_json(self.POWER_FILE, default={})
        return raw if isinstance(raw, dict) else {}

    def covered_by(self, device):
        """The other entries one power command reaches: a whole-plug entry
        switches every outlet of its plug."""
        driver = self.controller.driver_for(device)
        is_master = getattr(driver, 'is_master', None)
        native_id = getattr(driver, 'native_id', None)
        if is_master is None or native_id is None:
            return []
        try:
            if not is_master(device):
                return []
            plug = native_id(device)
            return [other.device_id for other in self.devices
                    if other.device_id != device.device_id
                    and getattr(other, 'driver', None) == device.driver
                    and native_id(other) == plug]
        except Exception:
            return []

    def note_power(self, device, on, now=None, by=None):
        """Write down that `device` accepted a power command. The Hub calls
        this after every turn() that went through -- see hub.py."""
        record = {'power': 'on' if on else 'off',
                  'at': time.time() if now is None else now,
                  'by': by or self.current_sender(),
                  'name': device.name}
        log = self.power_log
        for device_id in [device.device_id] + self.covered_by(device):
            log[device_id] = dict(record)
        if len(log) > self.MAX_POWER_RECORDS:
            log = dict(sorted(log.items(),
                              key=lambda pair: (pair[1] or {}).get('at') or 0,
                              reverse=True)[:self.MAX_POWER_RECORDS])
        utils.write_json(self.POWER_FILE, log)
        if self.satellite_mode and by is None:
            self._forward_power(device, on, record['by'])
        return record

    def take_power_note(self, device_id, power, by, now=None):
        """A satellite switched one of the house's devices: the master's
        record says so, or the master would take a lamp the bedroom box
        switched off for a lamp that should be on. Timed by this box's
        clock, not the satellite's. Returns the record, or None."""
        device = self.device_by_id(device_id)
        if device is None or power not in ('on', 'off'):
            return None
        return self.note_power(device, power == 'on', now=now,
                               by=(by or 'a satellite box'))

    def _forward_power(self, device, on, by):
        """Hand a satellite's power command to the master, on a thread of
        its own: the command is done, and a master that is off must not hold
        up the next one. Gathered for a moment, so "everything off" is one
        request rather than twenty-five."""
        with self._outbox_lock:
            self._outbox.append({'target': device.device_id,
                                 'power': 'on' if on else 'off',
                                 'by': by})
            if self._forwarding:
                return
            self._forwarding = True
        worker = threading.Thread(target=self._send_outbox,
                                  name='power notes')
        worker.daemon = True
        worker.start()

    def _send_outbox(self):
        time.sleep(self.FORWARD_GATHER_SECONDS)
        while True:
            with self._outbox_lock:
                notes, self._outbox = self._outbox, []
                if not notes:
                    self._forwarding = False
                    return
            try:
                import remote as remote_lib

                remote_lib.send_power_notes(self.master_ip, notes)
            except Exception as exc:
                utils.log('Could not tell the master what was switched: %s'
                          % exc)

    # -- colour palette ----------------------------------------------------

    @property
    def palette(self):
        """Named colours for the menus, seeded on first read."""
        if self._palette is None:
            raw = utils.read_json(palette_lib.PALETTE_FILE, default=None)
            if raw is None:
                self._palette = palette_lib.default_palette()
                # Not on a satellite: the master's palette is on its way, and
                # seeding through the guard would only log a refusal on every
                # start-up until it lands.
                if self.owns_data:
                    self.save_palette()
            else:
                self._palette = palette_lib.normalise_all(raw)
        return self._palette

    def save_palette(self):
        if self._master_owns('the colour palette'):
            return False
        return utils.write_json(palette_lib.PALETTE_FILE, self._palette or [])

    def color_by_name(self, name):
        return palette_lib.find(self.palette, name)

    def save_color(self, name, rgb, index=None):
        """Add or update a colour. Returns the stored entry, or None.

        A name that already exists is replaced wherever it sits, so the menu
        order is not shuffled by an edit.
        """
        entry = palette_lib.normalise({'name': name, 'color': list(rgb)})
        if entry is None or self._master_owns('the colour palette'):
            return None

        existing = palette_lib.find(self.palette, entry['name'])
        if existing is not None:
            self._palette[self._palette.index(existing)] = entry
        elif index is not None and 0 <= index < len(self._palette):
            self._palette[index] = entry
        else:
            self._palette.append(entry)
        self.save_palette()
        return entry

    def remove_color(self, entry):
        if self._master_owns('the colour palette'):
            return False
        if entry in self.palette:
            self._palette.remove(entry)
            self.save_palette()
            return True
        return False

    def move_color(self, index, offset):
        if self._master_owns('the colour palette'):
            return index
        new_index = palette_lib.move(self.palette, index, offset)
        if new_index != index:
            self.save_palette()
        return new_index

    def reset_palette(self):
        if self._master_owns('the colour palette'):
            return False
        self._palette = palette_lib.default_palette()
        return self.save_palette()

    # -- cycling -----------------------------------------------------------
    #
    # A cycling scene is stepped by the background service, but it is normally
    # started from the control panel -- a different Kodi process. The two share
    # a small state file rather than a window property: a file survives a Kodi
    # restart, so a cycle that was running is picked up again, and the service
    # can poll it for the price of a stat call.

    CYCLE_FILE = 'cycle.json'

    def read_cycle(self):
        """The running cycle, or None."""
        state = utils.read_json(self.CYCLE_FILE, default=None)
        if not isinstance(state, dict) or not state.get('scene'):
            return None
        return state

    def start_cycle(self, scene, assignment, now=None):
        """Record that `scene` is cycling, with the arrangement now showing."""
        interval = int(scene.get('cycle') or 0)
        if interval <= 0 or scene.get('mode') != scene_lib.MODE_MIX:
            return None

        now = time.time() if now is None else now
        state = {
            'scene': scene['name'],
            'interval': interval,
            'assignment': dict(assignment or {}),
            # Absolute rather than a delay, so a service restart does not
            # reset the clock and make the lights sit still for a full
            # interval again.
            'next_at': now + interval,
        }
        utils.write_json(self.CYCLE_FILE, state)
        utils.log('Cycling "%s" every %ds over %d light(s)'
                  % (scene['name'], interval, len(state['assignment'])))
        return state

    def stop_cycle(self):
        """Stop any running cycle. Returns the name that was running, or None."""
        state = self.read_cycle()
        if state is None:
            return None
        utils.write_json(self.CYCLE_FILE, {})
        utils.log('Stopped cycling "%s"' % state.get('scene'))
        return state.get('scene')

    def cycle_due(self, now=None):
        """The running cycle if it is time to step it, else None."""
        state = self.read_cycle()
        if state is None:
            return None
        now = time.time() if now is None else now
        try:
            next_at = float(state.get('next_at') or 0)
        except (TypeError, ValueError):
            return state
        # A next_at far in the future means the clock moved backwards, or the
        # file was written by a box with a different time. Step rather than
        # hang for hours.
        if now >= next_at or next_at - now > state.get('interval', 60) * 2:
            return state
        return None

    def cycle_step(self, now=None, shuffle_func=None):
        """Advance a cycling scene by one colour. Returns True if it stepped."""
        state = self.read_cycle()
        if state is None:
            return False

        scene = self.scene_by_name(state.get('scene'))
        if scene is None or scene.get('mode') != scene_lib.MODE_MIX \
                or not scene.get('colors'):
            utils.log('Cycling scene "%s" is gone or no longer a mix; stopping'
                      % state.get('scene'))
            self.stop_cycle()
            return False

        targets = scene_lib.scene_targets(scene, self.devices,
                                          self.controller)
        assignment = state.get('assignment') or {}

        # Lights that joined since the cycle started, or a cycle resumed from
        # disk with nothing recorded, need dealing in rather than being left
        # on whatever they happen to be showing.
        missing = [d.device_id for d in targets
                   if d.device_id not in assignment]
        if missing:
            assignment = dict(assignment)
            assignment.update(scene_lib.deal_assignment(
                len(scene['colors']), missing, shuffle_func))

        assignment = scene_lib.rotate_assignment(assignment,
                                                 len(scene['colors']))
        # Colour only: power and brightness are already where the previous
        # step left them, so re-sending them is two thirds of the traffic for
        # no visible effect.
        applied, errors = scene_lib.apply_scene(
            self.controller, scene, self.devices, log_func=utils.debug,
            assignment=assignment, colors_only=True)

        now = time.time() if now is None else now
        state['assignment'] = assignment
        state['next_at'] = now + int(state.get('interval') or 60)
        utils.write_json(self.CYCLE_FILE, state)

        utils.debug('Cycle step: %d light(s), %d error(s)'
                    % (applied, len(errors)))
        return True

    # -- scenes ------------------------------------------------------------

    @property
    def scenes(self):
        """Scene list, seeded with the defaults the first time it is read."""
        if self._scenes is None:
            raw = utils.read_json(scene_lib.SCENE_FILE, default=None)
            if raw is None:
                self._scenes = scene_lib.default_scenes()
                self.save_scenes()
            else:
                self._scenes = scene_lib.normalise_all(raw)
                if not self._scenes:
                    self._scenes = scene_lib.default_scenes()
        return self._scenes

    def save_scenes(self):
        if self._master_owns('scenes'):
            return False
        return utils.write_json(scene_lib.SCENE_FILE, self._scenes or [])

    def scene_by_name(self, name):
        return scene_lib.find(self.scenes, name)

    def capture_scene(self, name, timeout=3.0):
        """Snapshot what the lights are doing now into a named scene.

        Returns (scene, captured_count, skipped_names). Nothing is saved here;
        the caller decides whether to keep it.
        """
        devices = self.enabled_devices
        states = self.controller.get_states(devices, timeout=timeout)
        scene, captured, skipped = scene_lib.capture_scene(
            name, devices, states)

        # Logged unconditionally rather than behind verbose logging: capture
        # is a deliberate one-off action, and when the result looks wrong the
        # raw reading per bulb is the only thing that says why.
        utils.log('--- capture "%s": %d of %d light(s) ---'
                  % (name, captured, len(devices)))
        for device in devices:
            utils.log('  %s [%s] raw=%s -> %s'
                      % (device.name, device.ip,
                         states.get(device.device_id),
                         (scene.get('devices') or {}).get(device.device_id)))
        utils.log('--- end capture ---')
        return scene, captured, skipped

    @staticmethod
    def summarise_capture(scene):
        """Counts by mode and the brightness range, for the capture dialog.

        Wrong-looking captures have a shape: every bulb reading as white when
        they are coloured, or every brightness pinned at 100. Showing the
        spread makes that obvious on screen instead of only in the log.
        """
        entries = list((scene.get('devices') or {}).values())
        counts = {'off': 0, scene_lib.MODE_COLOR: 0, scene_lib.MODE_TEMP: 0,
                  scene_lib.MODE_NONE: 0}
        levels = []
        for entry in entries:
            if entry.get('power') == scene_lib.POWER_OFF:
                counts['off'] += 1
                continue
            counts[entry.get('mode', scene_lib.MODE_NONE)] += 1
            if entry.get('brightness') is not None:
                levels.append(entry['brightness'])

        bits = []
        if counts[scene_lib.MODE_COLOR]:
            bits.append('%d colour' % counts[scene_lib.MODE_COLOR])
        if counts[scene_lib.MODE_TEMP]:
            bits.append('%d white' % counts[scene_lib.MODE_TEMP])
        if counts[scene_lib.MODE_NONE]:
            bits.append('%d with no colour reading'
                        % counts[scene_lib.MODE_NONE])
        if counts['off']:
            bits.append('%d off' % counts['off'])
        if levels:
            low, high = min(levels), max(levels)
            if low == high:
                bits.append('brightness %d%%' % low)
            else:
                bits.append('brightness %d-%d%%' % (low, high))
        return ', '.join(bits)

    def save_scene(self, scene):
        """Add or replace a scene by name. Returns the normalised scene."""
        cleaned = scene_lib.normalise(scene)
        if cleaned is None:
            return None
        # Before the list is touched, not after: a scene added in memory and
        # refused on disk would show in the menu and be gone next start-up.
        if self._master_owns('scenes'):
            return None
        existing = scene_lib.find(self.scenes, cleaned['name'])
        if existing is not None:
            self._scenes[self._scenes.index(existing)] = cleaned
        else:
            self._scenes.append(cleaned)
        self.save_scenes()
        return cleaned

    def apply_scene(self, scene, announce=True):
        """Apply a scene dict and report the outcome. Returns True if any
        device accepted it.

        Applying anything stops a running cycle first. Otherwise dimming for a
        film would be overwritten by the party still stepping in the
        background, which is a confusing way to discover a cycle is running.
        """
        self.stop_cycle()

        assignment = None
        if scene.get('mode') == scene_lib.MODE_MIX and scene.get('colors'):
            targets = scene_lib.scene_targets(scene, self.devices,
                                               self.controller)
            assignment = scene_lib.deal_assignment(
                len(scene['colors']), [d.device_id for d in targets])

        with self.sent_by(scene.get('name') or 'a scene'):
            applied, errors = scene_lib.apply_scene(
                self.controller, scene, self.devices, log_func=utils.log,
                assignment=assignment)

        if applied and assignment and int(scene.get('cycle') or 0) > 0:
            self.start_cycle(scene, assignment)

        if applied and announce:
            utils.notify('%s applied to %d light(s)'
                         % (scene.get('name', 'Scene'), applied))
        if errors and not applied:
            utils.force_notify(errors[0])
        elif errors:
            utils.log('Scene applied with %d error(s): %s'
                      % (len(errors), '; '.join(errors[:3])))
        return applied > 0

    def apply_scene_by_name(self, name, announce=True):
        scene = self.scene_by_name(name)
        if scene is None:
            utils.log('No scene named "%s"' % name)
            if announce:
                utils.force_notify('No scene named "%s"' % name)
            return False
        return self.apply_scene(scene, announce=announce)

    # -- sequences -----------------------------------------------------------

    @property
    def sequences(self):
        """The saved sequences. Empty on a fresh install rather than seeded.

        Unlike scenes, there is no sensible starter set: a sequence refers to
        this house's own devices by name, and an invented one would be ten
        slots pointing at nothing.
        """
        if self._sequences is None:
            raw = utils.read_json(sequence_lib.SEQUENCE_FILE, default=None)
            if raw is None:
                # These were called reracks until v2.14. Read the old file
                # once and write the new one, so the rename costs nobody the
                # sequences they had already built.
                raw = utils.read_json(sequence_lib.LEGACY_FILE, default=None)
                if raw:
                    utils.log('Carrying %d sequence(s) over from %s'
                              % (len(raw), sequence_lib.LEGACY_FILE))
                    self._sequences = sequence_lib.normalise_all(raw)
                    self.save_sequences()
                    return self._sequences
            self._sequences = sequence_lib.normalise_all(raw or [])
        return self._sequences

    def save_sequences(self):
        if self._master_owns('sequences'):
            return False
        return utils.write_json(sequence_lib.SEQUENCE_FILE, self.sequences)

    def sequence_by_name(self, name):
        return sequence_lib.find(self.sequences, name)

    def save_sequence(self, sequence):
        """Add or replace a sequence by name. Returns the cleaned sequence."""
        cleaned = sequence_lib.normalise(sequence)
        if cleaned is None:
            return None
        if self._master_owns('sequences'):
            return None
        existing = sequence_lib.find(self.sequences, cleaned['name'])
        if existing is not None:
            self._sequences[self._sequences.index(existing)] = cleaned
        else:
            self._sequences.append(cleaned)
        self.save_sequences()
        return cleaned

    def rename_sequence(self, sequence, new_name):
        """Rename a sequence and take everything naming it along.

        Returns (renamed, moved) -- whether it happened, and how many places
        were pointed at the new name. A rename that left those behind would be
        a quiet way to break a shutdown.
        """
        cleaned = (new_name or '').strip()
        if not cleaned or cleaned == sequence.get('name'):
            return False, 0
        if self._master_owns('sequences'):
            return False, 0
        old = sequence.get('name')
        self.delete_sequence(sequence)
        sequence['name'] = cleaned
        self.save_sequence(sequence)

        moved = sequence_lib.repoint(self.sequences, old, cleaned)
        if moved:
            self.save_sequences()
        phases = rerack_lib.repoint(self.reracks, old, cleaned)
        if phases:
            self.save_reracks()
        return True, moved + phases

    def delete_sequence(self, sequence):
        if self._master_owns('sequences'):
            return False
        existing = sequence_lib.find(self.sequences, sequence.get('name'))
        if existing is None:
            return False
        self._sequences.remove(existing)
        self.save_sequences()
        self.forget_run(existing['name'])
        if self.sequence_state.pop(existing['name'], None) is not None:
            # Otherwise a new sequence given the same name would inherit a
            # "already ran today" it never earned.
            self.save_sequence_state()
        return True

    def run_sequence(self, sequence, announce=True, sleep_func=None,
                   on_step=None, start=0, defer=False, label=None):
        """Run a sequence and report the outcome. Returns True if any step ran.

        With `defer`, a long pause is written down and the sequence stops there
        rather than sleeping through it -- see defer_sequence. The caller does
        not have to do anything about that: run_due_resumes carries it on.

        `label` is who the lights it switches are said to have been switched
        by (see sent_by): the sequence's own name unless the caller knows
        better -- "Rising, Alpha" from the schedule, "the speed dial" for a
        button that is not a sequence of its own.
        """
        name = sequence.get('name')
        waited = []

        def _defer(index, seconds):
            waited.append((index, seconds))
            self.defer_sequence(name, index, seconds)

        # Any sequence this one runs is spliced in first, so what runs is one
        # flat list and every index below -- including the one a long pause
        # writes down -- counts the same steps. Re-expanded on a resume rather
        # than stored, which is what makes editing the nested sequence during a
        # wait behave the way editing the host already does.
        flat = dict(sequence,
                    steps=sequence_lib.expand(sequence, self.sequences))

        states = self.states_for_skipping(flat) \
            if sequence.get('skip_done') else None

        # What became of each step, kept so that "it did not do anything" can
        # be told apart from "there was nothing left to do" after the fact.
        # A resume appends to the run already recorded rather than starting a
        # new one: a sequence that waited twelve minutes in the middle is one
        # run, not three.
        outcomes = list((self.last_run(name) or {}).get('steps') or []) \
            if start else []

        def _outcome(index, step, outcome, why):
            outcomes.append({
                'n': index + 1,
                'what': sequence_lib.describe_step(step,
                                                   self._step_target(step)),
                'outcome': outcome,
                'why': why,
            })

        # The emergency stop reaches a sequence already running here, whoever
        # started it: the next step is not taken once it has been pressed.
        stops = self.stops

        def _carry_on(index, step):
            if self.stops != stops:
                return False
            if on_step is not None:
                return on_step(index, step)
            return None

        with self.sent_by(label or name):
            done, errors = sequence_lib.run(
                self, flat, log_func=utils.log, sleep_func=sleep_func,
                on_step=_carry_on, start=start,
                defer=_defer if defer else None, states=states,
                on_outcome=_outcome)
        skipped = [entry for entry in outcomes
                   if entry['outcome'] == sequence_lib.SKIPPED]
        not_today = [entry for entry in outcomes
                     if entry['outcome'] == sequence_lib.NOT_TODAY]
        self.record_run(name, outcomes, waiting=bool(waited))
        if announce:
            if waited:
                # Said out loud because the sequence is not over and the room
                # gives no sign that it is still going: the plug is on and
                # nothing more will happen for a quarter of an hour.
                utils.notify('%s: waiting %s'
                             % (name,
                                sequence_lib.describe_wait(waited[0][1])))
            elif done and not errors:
                utils.notify('%s: %d step(s) done%s'
                             % (name, done, self._also_skipped(skipped)))
            elif done:
                utils.force_notify('%s: %d done, %d failed'
                                   % (name, done, len(errors)))
            elif errors:
                utils.force_notify(errors[0])
            elif skipped:
                # The whole point of asking: everything it would have done was
                # already done, so say that rather than "no steps yet".
                utils.notify('%s: nothing to do' % name)
            elif not_today:
                utils.notify('%s: nothing for today' % name)
            else:
                utils.force_notify('%s has no steps yet' % name)
        # Skipped counts as having run. A sequence that found everything
        # already done did exactly what it was asked, and a caller told
        # otherwise says "has no steps yet" about a sequence full of steps.
        return done > 0 or bool(skipped) or bool(not_today)

    @staticmethod
    def _also_skipped(skipped):
        if not skipped:
            return ''
        return ', %d already done' % len(skipped)

    def states_for_skipping(self, sequence):
        """What every device this sequence could skip over is doing now.

        One read before anything runs, batched per driver by the Hub, rather
        than a read per step: five blinds is five cloud round trips either way,
        but one pass keeps them together and out of the middle of the run.

        Only the devices of steps that could ever be skipped. A step that fires
        an infrared code or applies a scene can never be skipped, so reading
        what its devices are doing would be a request spent on nothing.
        """
        devices = {}
        for step in sequence.get('steps') or []:
            if not sequence_lib.checkable(step):
                continue
            for device in sequence_lib.resolve_targets(step, self.devices):
                devices[device.device_id] = device
        if not devices:
            return {}
        try:
            states = self.controller.get_states(list(devices.values()))
            self._say_what_was_not_read(devices, states)
            return states
        except Exception as exc:
            # Nothing is skipped when nothing is known, which is the safe way
            # round: the sequence runs in full, as it did before.
            utils.log('Could not read what is already done: %s' % exc)
            return {}

    def _say_what_was_not_read(self, devices, states):
        """Log every device that would not say where it is, with what we told it.

        The step runs anyway -- a reading or nothing is the rule -- but "it did
        not answer" on its own leaves nothing to go on. What we last set it to,
        and when, is what turns that into something worth looking at.
        """
        told = getattr(self.controller, 'last_told', None) or {}
        for device_id, device in devices.items():
            if states.get(device_id):
                continue
            remembered = told.get(device_id) or {}
            known = ', '.join(
                '%s %s' % (key, remembered[key])
                for key in ('position', 'brightness', 'power')
                if remembered.get(key) is not None)
            if known:
                utils.log('Could not read %s. We last set it to %s%s'
                          % (device.name, known,
                             self._when(remembered.get('at'))))
            else:
                utils.log('Could not read %s, and nothing has been set on it '
                          'this session' % device.name)

    @staticmethod
    def _when(stamp):
        if not stamp:
            return ''
        return time.strftime(' at %H:%M', time.localtime(stamp))

    # -- what happened on the last run --------------------------------------
    #
    # One record per name, holding every step and what became of it. The Kodi
    # log already carries all of this, and the log is the wrong place: it is on
    # one box, it needs a file manager to read, and a sequence that ran at
    # 07:00 while nobody was watching is exactly the one worth asking about.

    RUN_FILE = 'last_runs.json'

    # How many names to keep. A house has a dozen sequences and ten dial
    # slots; the cap is there so that renaming things for a year cannot grow
    # the file without bound, not because anyone will reach it.
    MAX_RUNS = 50

    @property
    def runs(self):
        """Every name's last run, read fresh.

        Not cached, for the reason the pending sequences are not: the menus and
        the service are different interpreters and either can write this.
        """
        raw = utils.read_json(self.RUN_FILE, default={})
        return raw if isinstance(raw, dict) else {}

    def last_run(self, name):
        """What happened the last time `name` ran, or None."""
        found = self.runs.get((name or '').strip())
        return found if isinstance(found, dict) else None

    def record_run(self, name, outcomes, waiting=False, now=None):
        """Note what became of every step, replacing the previous run."""
        name = (name or '').strip()
        if not name or not outcomes:
            # A run of nothing is not a run. Recording it would replace a real
            # answer with "0 steps" the next time an empty slot was pressed.
            return None
        record = {
            'at': now if now is not None else time.time(),
            'waiting': bool(waiting),
            'steps': list(outcomes),
        }
        for outcome in (sequence_lib.DID, sequence_lib.SKIPPED,
                        sequence_lib.NOT_TODAY, sequence_lib.FAILED):
            record[outcome] = len([entry for entry in outcomes
                                   if entry.get('outcome') == outcome])

        runs = self.runs
        runs[name] = record
        if len(runs) > self.MAX_RUNS:
            # Oldest out. Sorted by the stamp rather than by insertion, because
            # a dict read back off disk has no insertion order worth trusting.
            keep = sorted(runs.items(),
                          key=lambda pair: (pair[1] or {}).get('at') or 0,
                          reverse=True)[:self.MAX_RUNS]
            runs = dict(keep)
        utils.write_json(self.RUN_FILE, runs)
        return record

    def forget_run(self, name):
        """Drop a name's record, so a deleted sequence leaves nothing behind."""
        runs = self.runs
        if (name or '').strip() not in runs:
            return False
        del runs[(name or '').strip()]
        utils.write_json(self.RUN_FILE, runs)
        return True

    def _step_target(self, step):
        """A step's device by its friendly name, for a record worth reading.

        "Blind One: 0% open" rather than "BLIND#1: 0% open". The name is what
        the record is read back with, months later, by somebody who does not
        know the ids.
        """
        kind = step.get('kind')
        if kind in (sequence_lib.KIND_SCENE, sequence_lib.KIND_SEQUENCE,
                    sequence_lib.KIND_NONE):
            return None
        try:
            found = sequence_lib.resolve_targets(step, self.devices)
        except Exception:
            return None
        return found[0].name if found else None

    # -- the speed dial ----------------------------------------------------

    @property
    def dial(self):
        """Ten slots, whatever the file holds."""
        if self._dial is None:
            self._dial = dial_lib.normalise(
                utils.read_json(dial_lib.DIAL_FILE, default=[]))
        return self._dial

    def save_dial(self, dial=None):
        if self._master_owns('scenes'):
            # The master owns what the house can be told to do, and the dial is
            # a shortcut to exactly that. A satellite holding its own would be
            # ten buttons that disagreed with the menus above them.
            return False
        if dial is not None:
            self._dial = dial_lib.normalise(dial)
        utils.write_json(dial_lib.DIAL_FILE, self.dial)
        return True

    def run_dial_slot(self, number, announce=True, sleep_func=None,
                      on_step=None):
        """Press one slot. Returns True if it did something.

        Run as a one-step sequence rather than by carrying the step out here,
        so that a dial press and the same step inside a sequence go through the
        same code: the unlock gate, a nested sequence being spliced in, a long
        pause being handed back, the way a failure is reported.

        A slot holding a sequence is the exception: it runs that sequence
        itself, under the sequence's own name, rather than wrapped in a
        one-step sequence named after the button.

        The wrapper was named after the button -- "Sequence: hardboiled" --
        and a name is not decoration here. It is the key a long pause is
        written down under, and the key the resume, the countdown on the
        phone, a press to cancel and the last-run record all look up. None of
        them could find a name that is a button label rather than a sequence,
        so pressing a slot holding a sequence with a long pause in it ran the
        first half, waited, and silently dropped the rest.

        Nothing is lost by unwrapping: a slot cannot carry a pause of its own,
        so the wrapper added a name and no behaviour. A slot naming a sequence
        that is no longer there keeps the wrapper, so that missing sequence is
        reported by the step that runs it, in the one place that says it.
        """
        index = int(number) - 1
        if index < 0 or index >= len(self.dial):
            return False
        slot = self.dial[index]
        if not dial_lib.is_filled(slot):
            return False

        sequence = self.sequence_for_step(slot.get('step'),
                                          self.dial_label(slot))
        # A slot that is a sequence of its own switches things as that
        # sequence; a lone step is the button.
        own = self.sequence_by_name(sequence.get('name')) is sequence
        return self.run_sequence(
            sequence, announce=announce, sleep_func=sleep_func,
            on_step=on_step, defer=True,
            label=None if own else 'the speed dial')

    def sequence_for_step(self, step, fallback_name):
        """The sequence that carries out one step, named so it can be resumed.

        A step naming a sequence gives back that sequence, under its own name.
        Anything else is wrapped in a sequence of one called `fallback_name`.

        The name is the point. It is the key a long pause is written down
        under, and the key the resume, the countdown on the phone, a press to
        stop it and the last-run record all look up -- so a wrapper named
        after a button, or after a phrase somebody said, is a name none of
        them can find. That is not hypothetical: it is what dropped the second
        half of every dial press that waited.

        The check is on the step's kind, not merely on whether the target
        names a sequence. A target is a device, a scene or a sequence
        depending on the kind, and nothing stops the same word being two of
        those -- a "Lamp" sequence beside a lamp. Looking it up without asking
        the kind first would run the sequence from a button that says Lamp.

        A step naming a sequence that is no longer there keeps the wrapper, so
        the missing name is reported by the step that runs it rather than
        disappearing into a run of nothing.
        """
        step = step or {}
        if step.get('kind') == sequence_lib.KIND_SEQUENCE:
            # A dial slot or a phrase for "Bedtime" is tonight's Bedtime.
            found = self.sequence_for_today(step.get('target') or '')
            if found is not None:
                return found
        return sequence_lib.one_step(step, fallback_name)

    def dial_label(self, slot):
        """What to call a slot, with a device's friendly name where it has one."""
        step = slot.get('step') or {}
        name = None
        if step.get('kind') not in (sequence_lib.KIND_SCENE,
                                    sequence_lib.KIND_SEQUENCE,
                                    sequence_lib.KIND_NONE):
            found = sequence_lib.resolve_targets(step, self.devices)
            if found:
                name = found[0].name
        return dial_lib.label_for(slot, name)

    # -- the phrase book ---------------------------------------------------
    #
    # What somebody said, and what the house does about it. Nothing here
    # listens: a microphone is somebody else's machine, and what reaches this
    # is text. That split is deliberate -- it keeps the part with the rules in
    # it testable without a microphone, and it means the ears can be replaced
    # without touching what the words mean.

    @property
    def phrases(self):
        """The phrase book, read fresh."""
        if self._phrases is None:
            self._phrases = voice_lib.normalise_book(
                utils.read_json(voice_lib.PHRASE_FILE, default=[]))
        return self._phrases

    def save_phrases(self, book=None):
        if self._master_owns('phrases'):
            return False
        if book is not None:
            self._phrases = voice_lib.normalise_book(book)
        utils.write_json(voice_lib.PHRASE_FILE, self.phrases)
        return True

    @property
    def unheard(self):
        """What was said that matched nothing, newest first."""
        if self._unheard is None:
            self._unheard = voice_lib.normalise_unheard(
                utils.read_json(voice_lib.HEARD_FILE, default=[]))
        return self._unheard

    def note_unheard(self, text, now=None):
        """Write down a phrase that matched nothing.

        Kept rather than only logged, because this is the list that makes the
        book converge. A phrase that missed is exactly the phrase worth adding
        as another way of asking, and the alternative is reading a log on a
        different machine to find out what the microphone really heard.
        """
        moment = now if now is not None else time.time()
        self._unheard = voice_lib.remember_miss(self.unheard, text, now=moment)
        utils.write_json(voice_lib.HEARD_FILE, self._unheard)

    def forget_unheard(self, text):
        """Drop one miss, which is what adding it as a phrase should do."""
        self._unheard = voice_lib.forget_miss(self.unheard, text)
        utils.write_json(voice_lib.HEARD_FILE, self._unheard)

    def phrase_target(self, entry):
        """A phrase's device by its friendly name, for a row worth reading."""
        return self._step_target((entry or {}).get('step') or {})

    def run_phrase(self, text, announce=True, sleep_func=None, on_step=None,
                   now=None):
        """Do what somebody said. Returns (it ran, what to say back).

        A phrase is matched exactly against the book and nothing else. No
        nearest match: a house acting on an approximation of what it heard
        does something nobody asked for, and the way you find that out is the
        time it was the door.
        """
        entry = voice_lib.match(self.phrases, text)
        if entry is None:
            self.note_unheard(text, now=now)
            said = voice_lib.normalise(text)
            utils.log('Voice: nothing is set for "%s"' % said)
            return False, 'Nothing is set for "%s"' % said

        step = entry['step']
        if step.get('kind') == sequence_lib.KIND_UNLOCK:
            # The second of two refusals; the picker does not offer an unlock
            # either. Both, because this file can be edited by hand and copied
            # between boxes, and because a phrase is not a PIN: anyone within
            # earshot is authenticated, including through an open window.
            utils.log('Voice: refused to unlock a door')
            return False, 'Paragon Home will not unlock a door by voice'

        label = sequence_lib.describe_step(step, self._step_target(step))
        sequence = self.sequence_for_step(step, label)
        own = self.sequence_by_name(sequence.get('name')) is sequence
        ran = self.run_sequence(
            sequence, announce=announce, sleep_func=sleep_func,
            on_step=on_step, defer=True,
            label=None if own else 'a phrase')
        return bool(ran), label if ran else '%s did nothing' % label

    # -- sequences part way through a long pause ----------------------------
    #
    # A sequence that stops at a long pause leaves an entry here saying what to
    # carry on, from where, and when. Nothing is cached: the menus are a
    # different interpreter from the service, either can write this, and a copy
    # held in memory for twelve minutes is a copy that is wrong. The file holds
    # one line per waiting sequence, so reading it back is cheap enough to do
    # on every look.

    @property
    def pending_sequences(self):
        """Every sequence waiting out a pause, soonest first."""
        raw = utils.read_json(sequence_lib.PENDING_FILE, default=[])
        if not isinstance(raw, list):
            return []
        entries = []
        for item in raw:
            entry = self._clean_pending(item)
            if entry is not None:
                entries.append(entry)
        entries.sort(key=lambda entry: entry['at'])
        return entries

    @staticmethod
    def _clean_pending(raw):
        """One stored entry, or None if it is not usable."""
        if not isinstance(raw, dict):
            return None
        name = (raw.get('name') or '').strip()
        if not name:
            return None
        try:
            step = int(raw.get('step'))
            at = float(raw.get('at'))
        except (TypeError, ValueError):
            return None
        if step < 0:
            return None
        return {'name': name, 'step': step, 'at': at}

    def _write_pending(self, entries):
        utils.write_json(sequence_lib.PENDING_FILE, entries)

    def defer_sequence(self, name, step, seconds, now=None):
        """Note that `name` is to carry on at `step` once `seconds` are up.

        Read straight back off disk and rewritten rather than edited in memory,
        because the menus and the service both write this file and each holds
        its own copy of everything else.

        One entry per sequence. Running a sequence that is already waiting
        replaces the wait rather than adding a second one, which is the only
        reading that does not end with two copies of its tail running.
        """
        moment = now if now is not None else time.time()
        entries = [e for e in self.pending_sequences if e['name'] != name]
        entries.append({'name': name, 'step': int(step),
                        'at': moment + float(seconds)})
        self._write_pending(entries)
        utils.log('Sequence "%s" waiting %s, then step %d'
                  % (name, sequence_lib.describe_wait(seconds), int(step) + 1))

    def pending_for(self, name):
        """What `name` is waiting on, or None."""
        for entry in self.pending_sequences:
            if entry['name'] == name:
                return entry
        return None

    def cancel_pending(self, name):
        """Drop a waiting sequence. Returns True if there was one."""
        entries = self.pending_sequences
        kept = [e for e in entries if e['name'] != name]
        if len(kept) == len(entries):
            return False
        self._write_pending(kept)
        utils.log('Sequence "%s" will not be carried on: cancelled' % name)
        return True

    def due_resumes(self, now=None):
        """The waiting sequences whose pause is over."""
        moment = now if now is not None else time.time()
        return [e for e in self.pending_sequences if e['at'] <= moment]

    def run_due_resumes(self, now=None, sleep_func=None, on_step=None):
        """Carry on whatever has finished waiting. Returns the names that ran.

        Taken off the list before being run, for the reason a due sequence is
        marked before it runs: a tail that fails must not be retried on every
        tick for the rest of the day.
        """
        moment = now if now is not None else time.time()
        ran = []
        for entry in self.due_resumes(moment):
            self.cancel_pending(entry['name'])
            sequence = self.sequence_by_name(entry['name'])
            if sequence is None:
                utils.log('Sequence "%s" was waiting, but it is not there any '
                          'more' % entry['name'])
                continue
            utils.log('Sequence "%s": carrying on from step %d'
                      % (entry['name'], entry['step'] + 1))
            self.run_sequence(sequence, announce=True, sleep_func=sleep_func,
                              on_step=on_step, start=entry['step'], defer=True)
            ran.append(entry['name'])
        return ran

    # -- scheduled sequences -------------------------------------------------

    @property
    def sequence_state(self):
        """When each sequence last ran, so a restart does not re-run it."""
        if self._sequence_state is None:
            raw = utils.read_json(sequence_lib.SEQUENCE_STATE_FILE,
                                  default=None)
            if raw is None:
                raw = utils.read_json(sequence_lib.LEGACY_STATE_FILE,
                                      default={})
            self._sequence_state = raw if isinstance(raw, dict) else {}
        return self._sequence_state

    def save_sequence_state(self):
        utils.write_json(sequence_lib.SEQUENCE_STATE_FILE, self.sequence_state)

    def resolved_times(self, sequence, now):
        """The ([times], days) a sequence really runs on: its hourly
        window's every hour, its one time, or Paragon TV's."""
        if not sequence_lib.follows_tv(sequence):
            return (sequence_lib.own_times(sequence),
                    list(sequence.get('days') or []))
        at_time, days = self.resolved_schedule(sequence, now)
        return ([at_time] if at_time else []), days

    def resolved_schedule(self, sequence, now):
        """The (time, days) a sequence really runs on.

        A sequence following Paragon TV has no time or days of its own: Paragon
        TV's weekly table decides whether today has a preset at all, and that
        preset decides when the phase falls. Resolving it here rather than
        inside the sequence engine keeps that engine free of any knowledge of
        another add-on.
        """
        if not sequence_lib.follows_tv(sequence):
            return sequence_lib.own_schedule(sequence)

        import paragon_tv

        if not paragon_tv.enabled():
            return '', []
        preset = paragon_tv.todays_preset(now)
        if not preset:
            return '', []
        at_time = paragon_tv.phase_time(preset, sequence['phase'])
        if not at_time:
            return '', []
        return at_time, [now.weekday()]

    def due_sequences(self, now=None, grace=0):
        """The sequences whose time has come and that have not run yet today.

        `grace` widens the catch-up window by however long the caller was too
        busy to look -- see sequences.due.
        """
        moment = now or sequence_lib.now()
        state = self.sequence_state
        due = []
        for sequence in self.sequences:
            # Each hour of an hourly window is a run of its own, marked with
            # its own time, so nine o'clock having run does not stop ten. If a
            # long pause leaves two hours due at once, it runs once, for the
            # later: ten o'clock's time check, not nine's and then ten's.
            times, days = self.resolved_times(sequence, moment)
            for at_time in reversed(times):
                if sequence_lib.due(sequence, moment,
                                    state.get(sequence['name'], ''),
                                    schedule=(at_time, days), grace=grace):
                    due.append((sequence, at_time))
                    break
        return due

    def run_due_sequences(self, now=None, sleep_func=None, on_step=None,
                          grace=0):
        """Run whatever is due. Returns the names of the sequences that ran.

        Each is marked as run *before* it runs, not after. A sequence can hold
        pauses adding up to minutes, and if something went wrong half way
        through, marking it afterwards would leave it due on the next tick and
        every tick after that -- a failing sequence retrying in a loop is worse
        than one that failed once.
        """
        if self.satellite_mode:
            # The master decides. Three boxes running the same schedule would
            # send every step three times.
            return []

        moment = now or sequence_lib.now()
        ran = []
        for sequence, at_time in self.due_sequences(moment, grace=grace):
            self.sequence_state[sequence['name']] = sequence_lib.stamp(
                sequence, moment, at_time)
            self.save_sequence_state()
            # Marked as run first, so a skipped run is as finished as a run
            # one and does not come due again on the next tick.
            if self._take_skip(own_run_key(
                    sequence['name'], self.sequence_state[sequence['name']])):
                continue
            if self.held(moment):
                utils.log('Sequence "%s" was due, but everything is stopped'
                          % sequence['name'])
                continue
            utils.log('Sequence "%s" is due (%s)'
                      % (sequence['name'], sequence_lib.describe_schedule(sequence)))
            self.run_sequence(sequence, announce=True, sleep_func=sleep_func,
                              on_step=on_step, defer=True,
                              label=self.scheduled_label(sequence['name'],
                                                         moment))
            ran.append(sequence['name'])
        return ran

    # -- reracks: a day in nine phases --------------------------------------

    def _load_reracks(self):
        """Fill in whichever of the three is still unread.

        Only the unread ones. They share a file and any of them can be the
        first to be asked for, so a plain assignment here let reading one
        discard another that had already been set.
        """
        raw = utils.read_json(rerack_lib.RERACK_FILE, default={}) or {}
        if not isinstance(raw, dict):
            raw = {}
        if self._reracks is None:
            self._reracks = rerack_lib.normalise_all(raw.get('presets'))
        if self._week is None:
            self._week = rerack_lib.clean_week(raw.get('week'))
        if self._week_follows_tv is None:
            self._week_follows_tv = bool(raw.get('week_follows_tv'))

    @property
    def reracks(self):
        """The nine presets. They always exist; an empty one costs nothing."""
        if self._reracks is None:
            self._load_reracks()
        return self._reracks

    @property
    def week(self):
        """Which rerack each day gets, as seven names or blanks."""
        if self._week is None:
            self._load_reracks()
        return self._week

    @property
    def week_follows_tv(self):
        """Whether the weekly table is Paragon TV's rather than our own."""
        if self._week_follows_tv is None:
            self._load_reracks()
        return self._week_follows_tv

    def set_week_follows_tv(self, following):
        self._week_follows_tv = bool(following)
        self.save_reracks()

    def tv_week(self):
        """Paragon TV's weekly table, or seven blanks if it has nothing to say."""
        import paragon_tv

        if not paragon_tv.enabled():
            return ['' for _ in range(7)]
        return rerack_lib.matching_week(paragon_tv.week())

    def effective_week(self):
        """The table actually in force, whichever it is."""
        if self.week_follows_tv:
            week = self.tv_week()
        else:
            week = self.week
        # The master publishes its resolved week so satellites can resolve
        # speed-dial families (Bedtime/Ignition/Shutdown) to the same nightly
        # variant it would. Written only on the master, and only when it
        # changes, so this stays a cheap side effect of a table that is read
        # far more often than it moves.
        if self.owns_data:
            self._publish_master_week(week)
        return week

    def _publish_master_week(self, week):
        """Write the master's week to MASTER_WEEK_FILE when it has changed."""
        try:
            week = list(week or [])
            if week == self._published_week:
                return
            if utils.write_json(rerack_lib.MASTER_WEEK_FILE, {'week': week}):
                self._published_week = week
        except Exception as exc:
            utils.log('Could not publish master week: %s' % exc)

    def _family_week(self):
        """The week to resolve a speed-dial family against.

        On the master this is its own week. On a satellite it is the master's
        published week (copied down in the sync), so "Bedtime" picks the same
        variant the master would -- the satellite has no schedule of its own to
        resolve it with, and its own TV week names satellite presets for which
        no family variant exists. Falls back to the local week if the master
        has not published one yet.
        """
        if self.owns_data:
            return self.effective_week()
        shared = utils.read_json(rerack_lib.MASTER_WEEK_FILE, default=None)
        if isinstance(shared, dict) and shared.get('week'):
            return rerack_lib.clean_week(shared.get('week'))
        return self.effective_week()

    def copy_week_from_tv(self):
        """Take Paragon TV's days once, as a starting point to edit.

        Kept separate from following it: one is a copy that can then be
        changed, the other is a table that is never ours to change.
        """
        taken = self.tv_week()
        self._week = list(taken)
        self.save_reracks()
        return len([name for name in taken if name])

    def save_reracks(self):
        utils.write_json(rerack_lib.RERACK_FILE,
                         {'presets': self.reracks, 'week': self.week,
                          'week_follows_tv': bool(self._week_follows_tv)})

    def set_day(self, weekday, name):
        if self.week_follows_tv:
            return
        if 0 <= weekday <= 6:
            self.week[weekday] = name or ''
            self.save_reracks()

    def rerack_by_name(self, name):
        return rerack_lib.find(self.reracks, name)

    def todays_rerack(self, now=None):
        return rerack_lib.todays_rerack(self.effective_week(), self.reracks,
                                        now or sequence_lib.now())

    def sequence_used_by(self, name):
        """Everywhere a sequence is used: rerack phases, and other sequences."""
        return (sequence_lib.used_by_sequences(self.sequences, name)
                + rerack_lib.used_by(self.reracks, name))

    @property
    def phase_state(self):
        """Which phases have already run, so a restart does not repeat one."""
        if self._phase_state is None:
            raw = utils.read_json(rerack_lib.RERACK_STATE_FILE, default=[])
            self._phase_state = set(raw if isinstance(raw, list) else [])
        return self._phase_state

    def save_phase_state(self, now=None):
        # Kept to a few days' worth: a phase key names its own date, so an old
        # one can never match again and would only grow the file forever. By
        # date, and against the moment the runner was asked about -- see
        # reracks.recent_marks for what keeping "the last 200" did.
        keys = rerack_lib.recent_marks(
            self.phase_state, (now or sequence_lib.now()).date())
        self._phase_state = set(keys)
        utils.write_json(rerack_lib.RERACK_STATE_FILE, keys)

    def tv_phase_times(self, rerack, now):
        """Paragon TV's times for the preset of the same name, if any phase
        is waiting on them. Most reracks are not, most of the time."""
        if not rerack_lib.needs_tv(rerack):
            return {}

        import paragon_tv

        if not paragon_tv.enabled():
            return {}
        times = {}
        for number in range(1, rerack_lib.PHASE_COUNT + 1):
            at_time = paragon_tv.phase_time(rerack['name'], number)
            if at_time:
                times[number] = at_time
        return times

    def run_due_phases(self, now=None, sleep_func=None, on_step=None,
                       grace=0):
        """Run whatever today's rerack says is due. Returns what ran."""
        if self.satellite_mode:
            return []

        moment = now or sequence_lib.now()
        rerack = self.todays_rerack(moment)
        if rerack is None:
            return []

        due = rerack_lib.due_phases(rerack, moment, self.phase_state,
                                    self.tv_phase_times(rerack, moment),
                                    grace=grace)
        ran = []
        for number, name, at_time, key in due:
            # Marked before running, for the same reason a sequence is: a
            # phase that fails half way must not be due again on every tick.
            self.phase_state.add(key)
            self.save_phase_state(moment)
            if self._take_skip(phase_run_key(key)):
                continue
            if self.held(moment):
                utils.log('%s phase %d (%s) was due, but everything is stopped'
                          % (rerack['name'], number, at_time))
                continue

            sequence = self.sequence_by_name(name)
            if sequence is None:
                utils.log('%s phase %d wanted the sequence "%s", which is '
                          'not there' % (rerack['name'], number, name))
                continue
            utils.log('%s phase %d (%s) is due: %s'
                      % (rerack['name'], number, at_time, name))
            self.run_sequence(sequence, announce=True, sleep_func=sleep_func,
                              on_step=on_step, defer=True,
                              label=self.scheduled_label(
                                  sequence['name'], moment, rerack['name']))
            ran.append('%s phase %d' % (rerack['name'], number))
        return ran

    # -- skipping one run -----------------------------------------------------

    @property
    def run_skips(self):
        """Scheduled runs to pass over when they come round, by run key --
        see upcoming_runs. One run each: the rest of the day, and the same
        sequence at another time, are untouched."""
        if self._run_skips is None:
            raw = utils.read_json(sequence_lib.SKIP_FILE, default={})
            self._run_skips = raw if isinstance(raw, dict) else {}
        return self._run_skips

    def save_run_skips(self):
        # A skip names its own date, so one whose day has gone can never be
        # used and would only sit in the file: a run is marked with the date
        # it runs on, so yesterday's skip cannot match anything today.
        cutoff = sequence_lib.now().strftime('%Y-%m-%d')
        for key in [key for key, entry in self.run_skips.items()
                    if (entry or {}).get('date', '') < cutoff]:
            del self.run_skips[key]
        utils.write_json(sequence_lib.SKIP_FILE, self.run_skips)

    def upcoming_runs(self, now=None):
        """Every run the schedule will make by itself from now to the end of
        tomorrow, earliest first: a phase of the day's rerack, or a sequence's
        own time (its clock or its Paragon TV phase).

        Worked out the same way the two runners decide what is due -- the same
        rerack for the day, the same times -- so the run a phone offers to
        skip is the run that would have happened. Only runs still ahead: one
        is marked as run no earlier than its own time, so nothing ahead of now
        can have run yet. Nothing on a satellite, which runs no schedule.
        """
        if self.satellite_mode:
            return []
        moment = now or sequence_lib.now()
        runs = []
        for offset in (0, 1):
            day = moment + datetime.timedelta(days=offset)
            rerack = self.todays_rerack(day)
            if rerack is not None:
                tv_times = self.tv_phase_times(rerack, day)
                for number, phase in rerack_lib.filled_phases(rerack):
                    at_time = rerack_lib.phase_time(
                        rerack, number, tv_times.get(number, ''))
                    if not at_time:
                        continue
                    stamp = rerack_lib.stamp(rerack, number, day, at_time)
                    runs.append(self._run(phase['sequence'], day, at_time,
                                          phase_run_key(stamp),
                                          rerack['name']))
            for sequence in self.sequences:
                times, days = self.resolved_times(sequence, day)
                if day.weekday() not in days:
                    continue
                for at_time in times:
                    stamp = sequence_lib.stamp(sequence, day, at_time)
                    runs.append(self._run(sequence['name'], day, at_time,
                                          own_run_key(sequence['name'],
                                                      stamp), ''))
        # The emergency stop passes over whatever falls due while it holds,
        # so those are not runs that will happen.
        start = max(moment, self.held_until(moment) or moment)
        runs = [run for run in runs
                if run['when'] > moment and run['when'] >= start]
        runs.sort(key=lambda run: run['when'])
        return runs

    def _run(self, name, day, at_time, key, rerack):
        # Read the way sequences.due reads it, so a time it could not run at
        # fails there first rather than being guessed at here.
        hour, minute = [int(part) for part in at_time.split(':')]
        when = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return {'key': key, 'sequence': name, 'at': at_time, 'when': when,
                'rerack': rerack, 'skipped': key in self.run_skips}

    def skip_run(self, key, now=None):
        """Pass over one upcoming run. Returns the run, or None when the key
        is not a run still to come -- it has happened, or the schedule moved
        since the phone was drawn -- so nothing is skipped that was not the
        run somebody was shown."""
        for run in self.upcoming_runs(now):
            if run['key'] == key:
                self.run_skips[key] = {'sequence': run['sequence'],
                                       'date': run['when'].strftime('%Y-%m-%d'),
                                       'at': run['at']}
                self.save_run_skips()
                utils.log('Will skip "%s" at %s %s'
                          % (run['sequence'], self.run_skips[key]['date'],
                             run['at']))
                return run
        return None

    def unskip_run(self, key):
        """Run it after all. Returns what was being skipped, or None."""
        entry = self.run_skips.pop(key, None)
        if entry is not None:
            self.save_run_skips()
            utils.log('No longer skipping "%s" at %s %s'
                      % (entry.get('sequence'), entry.get('date'),
                         entry.get('at')))
        return entry

    def _take_skip(self, key):
        """Whether this run was to be skipped, using the skip up if so."""
        entry = self.run_skips.pop(key, None)
        if entry is None:
            return False
        self.save_run_skips()
        utils.log('Skipped "%s" at %s, as asked'
                  % (entry.get('sequence'), entry.get('at')))
        return True

    # -- the emergency stop ----------------------------------------------------

    def held_until(self, now=None):
        """When things may run by themselves again, as a datetime, or None
        if they may now."""
        raw = (utils.read_json(sequence_lib.HOLD_FILE, default={}) or {})
        try:
            until = datetime.datetime.strptime(raw.get('until') or '',
                                               '%Y-%m-%d %H:%M:%S')
        except (AttributeError, TypeError, ValueError):
            return None
        if until <= (now or sequence_lib.now()):
            return None
        return until

    def held(self, now=None):
        return self.held_until(now) is not None

    def emergency_stop(self, now=None, minutes=sequence_lib.HOLD_MINUTES):
        """Stop everything Paragon Home is doing by itself, now.

        What is running stops before its next step; what is waiting out a
        long pause is dropped; every beacon stops playing; and nothing runs by
        itself -- schedule, rerack, door -- until `minutes` have passed or it
        is let go. Anything that comes due meanwhile is passed over rather
        than run late. Running one by hand still works: that is somebody
        choosing to.

        Aryez, 05:01: Rising running back to back, and the phone could stop
        only the run in front of it, not the next one.
        """
        moment = now or sequence_lib.now()
        until = moment + datetime.timedelta(minutes=minutes)
        utils.write_json(sequence_lib.HOLD_FILE,
                         {'until': until.strftime('%Y-%m-%d %H:%M:%S')})
        self.stops += 1
        dropped = [entry['name'] for entry in self.pending_sequences]
        self._write_pending([])
        from speaker_driver import STOP

        quietened = 0
        for device in self.enabled_devices:
            if CAP_PLAYBACK not in self.controller.capabilities(device):
                continue
            try:
                self.controller.send_command(device, STOP)
                quietened += 1
            except Exception as exc:
                utils.log('Emergency stop: %s did not stop: %s'
                          % (device.name, exc))
        utils.log('Emergency stop until %s: %d waiting dropped (%s), %d '
                  'beacon(s) stopped' % (until.strftime('%H:%M'), len(dropped),
                                         ', '.join(dropped) or 'none',
                                         quietened))
        return until

    def let_go(self):
        """Let things run by themselves again. True if they were held."""
        was = self.held()
        utils.write_json(sequence_lib.HOLD_FILE, {})
        if was:
            utils.log('Emergency stop let go: running by itself again')
        return was

    # -- a door that runs a sequence ----------------------------------------

    def door_sequences(self):
        """Every sequence a lock runs, as (sequence, lock id, event)."""
        return [(sequence, sequence['door']['device'], sequence['door']['on'])
                for sequence in self.sequences if sequence.get('door')]

    def watched_locks(self):
        """The locks some sequence is waiting on. Nothing on a satellite: the
        master watches the door, as it keeps the schedule, so one unlocking is
        announced once and not once per box."""
        if self.satellite_mode:
            return []
        wanted = set(device_id for _s, device_id, _e in self.door_sequences())
        return [device for device in self.enabled_devices
                if device.device_id in wanted
                and CAP_LOCK in self.controller.capabilities(device)]

    def read_locks(self, devices):
        """{lock id: its state, or None}. One device at a time through the
        driver, and nothing else: this is called away from the service's own
        thread, so it must not be the read that goes looking for devices that
        have moved and rewrites the device list."""
        states = {}
        for device in devices:
            try:
                states[device.device_id] = self.controller.get_state(device)
            except Exception as exc:
                utils.log('Could not read %s: %s' % (device.name, exc))
                states[device.device_id] = None
        return states

    def door_quiet(self, now=None):
        """Whether it is quiet hours for the door -- Settings, SwitchBot."""
        if not utils.get_bool('door_quiet', False):
            return False
        return sequence_lib.in_quiet_hours(
            now or sequence_lib.now(), utils.get_setting('door_quiet_from'),
            utils.get_setting('door_quiet_to'))

    def door_event(self, device_id, event, now=None, sleep_func=None,
                   on_step=None):
        """Run the sequences waiting on this lock doing this. Returns their
        names.

        Quiet hours hold back an unlock, which is somebody coming home. Not a
        jam: a bolt that did not throw at two in the morning is the one most
        worth hearing about, and the reason it is watched at all.
        """
        device = self.device_by_id(device_id)
        name = device.name if device is not None else device_id
        waiting = [sequence for sequence, lock, on in self.door_sequences()
                   if lock == device_id and on == event]
        if not waiting:
            return []
        if self.held(now):
            utils.log('%s %s, but everything is stopped' % (name, event))
            return []
        if event == sequence_lib.DOOR_UNLOCKED and self.door_quiet(now):
            utils.log('%s unlocked in quiet hours: not running %s'
                      % (name, ', '.join(s['name'] for s in waiting)))
            return []
        if event == sequence_lib.DOOR_JAMMED:
            utils.force_notify('%s is JAMMED' % name)
        ran = []
        for sequence in waiting:
            utils.log('%s %s: running "%s"' % (name, event, sequence['name']))
            self.run_sequence(sequence, announce=False, sleep_func=sleep_func,
                              on_step=on_step, defer=True)
            ran.append(sequence['name'])
        return ran

    # -- tonight's version of a sequence --------------------------------------

    def family_rerack(self, base):
        """The rerack a family's version is chosen for -- see
        reracks.family_rerack: Bedtime looks ahead from 8 pm."""
        import paragon_tv

        return rerack_lib.family_rerack(base, self._family_week(),
                                        sequence_lib.now(),
                                        paragon_tv.SHUTDOWN_TIMES)

    def sequence_family(self, name):
        """The family a name heads -- "Bedtime" for "Bedtime Alpha" and its
        siblings -- or None."""
        return rerack_lib.variant_groups(self.sequences).get(
            (name or '').strip().lower())

    def sequence_for_today(self, name):
        """The sequence a name means now: "Bedtime" is the version for the
        rerack family_rerack picks (tomorrow's from 8 pm), the plain
        "Bedtime" on a day none of its versions is for, and None if there is
        neither. Any other name is itself."""
        family = self.sequence_family(name)
        if family is not None:
            tonight = family['variants'].get(
                self.family_rerack(family['base']))
            if tonight:
                return self.sequence_by_name(tonight)
        return self.sequence_by_name(name)

    def run_sequence_by_name(self, name, announce=True):
        sequence = self.sequence_for_today(name)
        if sequence is None:
            family = self.sequence_family(name)
            why = ('No %s for %s' % (family['base'],
                                     self.family_rerack(family['base'])
                                     or 'today')
                   if family else 'No sequence named "%s"' % name)
            utils.log(why)
            if announce:
                utils.force_notify(why)
            return False
        name = sequence['name']
        waiting = self.pending_for(name)
        if waiting is not None:
            # Starting it again would run its opening steps a second time and
            # leave one tail for two openings.
            utils.log('Sequence "%s" is already waiting mid-run' % name)
            if announce:
                utils.force_notify('%s is already running' % name)
            return False
        return self.run_sequence(sequence, announce=announce, defer=True)

    # -- satellite mode ----------------------------------------------------
    #
    # One box owns the setup and the others follow it. See satellite.py for
    # why a satellite runs no schedule of its own.

    SATELLITE_STATE = 'satellite_state.json'

    @property
    def satellite_mode(self):
        return utils.get_bool('satellite_mode', False)

    @property
    def master_ip(self):
        return (utils.get_setting('master_ip') or '').strip()

    @property
    def sync_minutes(self):
        return max(5, utils.get_int('satellite_sync_minutes', 15))

    @property
    def last_sync(self):
        """When this box last copied from the master, as a display string."""
        state = utils.read_json(self.SATELLITE_STATE, default={}) or {}
        return state.get('at', '')

    def _stamp_sync(self, at=None):
        moment = at or sequence_lib.now()
        utils.write_json(self.SATELLITE_STATE,
                         {'at': moment.strftime('%Y-%m-%d %H:%M')})

    def sync_from_master(self, run=None, at=None):
        """Copy the shared files down. Returns (copied, [problems]).

        The caches are dropped afterwards rather than reloaded: the next
        reader picks the new files up, and a satellite that syncs while a
        menu is open would otherwise be looking at the old list.
        """
        if not self.satellite_mode:
            return [], ['This box is not a satellite']

        copied, problems = satellite_lib.pull(self.master_ip, run=run)
        if copied:
            self._devices = None
            self._scenes = None
            self._sequences = None
            self._palette = None
            # Emptied and refilled rather than replaced. The drivers were
            # handed these very dicts when the hub was built, so rebinding
            # the attribute leaves each driver holding the copy from before
            # the sync -- a Tuya key that arrived in this pull would sit in
            # the session unused until Kodi was restarted.
            self._codes.clear()
            self._codes.update(
                utils.read_json(self.CODE_FILE, default={}) or {})
            self._tuya_keys.clear()
            self._tuya_keys.update(
                utils.read_json(self.KEY_FILE, default={}) or {})
            self._clips.clear()
            self._clips.update(
                utils.read_json(self.CLIP_FILE, default={}) or {})
            self._stamp_sync(at)
        return copied, problems

    # -- noticing what another process changed -----------------------------

    # The files each cached list is read from. Both halves of this add-on
    # keep their own session -- the service that runs the schedule and the
    # web remote, and the menus you open from the add-on itself -- because
    # Kodi gives a script its own interpreter. So the copy in this process is
    # only as fresh as the last time it read.
    SHARED_STATE = (
        ('_devices', DEVICE_CACHE),
        ('_scenes', scene_lib.SCENE_FILE),
        ('_sequences', sequence_lib.SEQUENCE_FILE),
        ('_dial', dial_lib.DIAL_FILE),
        ('_phrases', voice_lib.PHRASE_FILE),
        # The misses especially: whatever is listening writes these from its
        # own request, and the menus are where they are turned into phrases.
        ('_unheard', voice_lib.HEARD_FILE),
        ('_palette', palette_lib.PALETTE_FILE),
    )

    def reload_changed(self):
        """Forget anything whose file has been rewritten since it was read.

        Cheap enough to call on every pass -- four stat calls, no reading --
        and the lists themselves are only rebuilt when one of them has
        actually moved.

        Without this, editing a sequence in the menus left the web remote
        showing the old one until Kodi was restarted: the menus wrote the
        file, and the service went on holding what it had read at startup.
        """
        changed = []
        for attribute, filename in self.SHARED_STATE:
            if not self._moved(filename):
                continue
            setattr(self, attribute, None)
            changed.append(filename)

        # The learned codes and the Tuya keys are handed to the drivers as
        # dicts and kept, so these are emptied and refilled rather than
        # replaced -- rebinding would leave each driver holding the old one.
        for filename, store in ((self.CODE_FILE, self._codes),
                                (self.KEY_FILE, self._tuya_keys),
                                (self.CLIP_FILE, self._clips)):
            if not self._moved(filename):
                continue
            store.clear()
            store.update(utils.read_json(filename, default={}) or {})
            changed.append(filename)

        if changed:
            utils.log('Re-reading %s: changed by something else'
                      % ', '.join(sorted(set(changed))))
        return changed

    def _moved(self, filename):
        """Whether `filename` has changed since this session last looked.

        False on the very first look, whatever the file is doing: a session
        that has only just started has not gone stale.

        A file that is not there yet is stamped as absent rather than skipped.
        Skipping it meant its first appearance read as a first look and was
        passed over -- so the first scene ever saved was not picked up until
        the one after it.
        """
        stamp = self._file_stamp(filename)
        seen = filename in self._stamps
        previous = self._stamps.get(filename)
        self._stamps[filename] = stamp
        return seen and previous != stamp

    @staticmethod
    def _file_stamp(filename):
        """(modified, size) for a saved file, or None when it is not there.

        Both, because a file can be rewritten inside the same second as it
        was last read -- which is exactly what happens when somebody edits
        two sequences one after the other.
        """
        try:
            full = utils.profile_file(filename)
        except Exception:
            return None
        try:
            info = os.stat(full)
        except (OSError, IOError):
            return None
        return (info.st_mtime, info.st_size)

    def describe_satellite(self):
        return satellite_lib.describe(self.master_ip, self.last_sync)

    # -- bulk actions ------------------------------------------------------

    def _each(self, action, targets=None):
        """Run `action(device)` over the targets, collecting failures.

        Every target here gets the same instruction, so a driver is allowed to
        fold several of them into one command -- a multi-outlet plug switches
        the whole box in a single packet rather than once per outlet.

        Any bulk action stops a running cycle, for the same reason applying a
        scene does: the cycle is a standing instruction about how the lights
        should look, and switching them off or dimming them by hand replaces
        it. Left running it would step again within the interval and undo what
        was just asked for -- or, with the lights off, keep talking to them all
        night and bring the cycle back the moment something switched them on.

        A cycle step does not come through here; it calls the scene engine
        directly, so this cannot stop the cycle it is driving.
        """
        from devices import ControlError

        self.stop_cycle()

        done = 0
        errors = []
        chosen = targets if targets is not None else self.enabled_devices
        for device in self._collapse(chosen):
            try:
                action(device)
                done += 1
            except ControlError as exc:
                utils.log('Command failed on %s: %s' % (device.name, exc))
                errors.append(str(exc))
        return done, errors

    def _collapse(self, devices):
        collapse = getattr(self.controller, 'collapse', None)
        if collapse is None:
            return list(devices)
        return collapse(devices)

    def power_all(self, on, targets=None):
        """Switch the named devices, or everything that can be switched.

        "Everything" means everything with CAP_POWER, not every enabled device.
        A deadbolt has no power and must never be reached by "switch everything
        off" -- the driver refuses it, but a rule enforced only by a refusal is
        a rule that shows up as an error on the television every night. It is
        cleaner for the door never to be in the list.
        """
        if targets is None:
            targets = [device for device in self.enabled_devices
                       if CAP_POWER in self.controller.capabilities(device)]
        return self._each(lambda d: self.controller.turn(d, on), targets)

    def brightness_all(self, percent, targets=None):
        return self._each(
            lambda d: self.controller.set_brightness(d, percent), targets)

    def color_all(self, rgb, targets=None):
        return self._each(
            lambda d: self.controller.set_color(d, rgb[0], rgb[1], rgb[2]),
            targets)

    def color_temp_all(self, kelvin, targets=None):
        return self._each(
            lambda d: self.controller.set_color_temp(d, kelvin), targets)

    def send_command_all(self, name, targets):
        """Fire a learned command on each target that sends commands.

        Deliberately not built on `_each`. That one falls back to every
        enabled device when given no targets, and stops a running colour
        cycle -- both wrong here. A learned code belongs to the blaster that
        learned it, so there is no sensible "all"; and firing a television's
        power code is no reason to stop the lights cycling.
        """
        from devices import CAP_COMMANDS, ControlError

        done = 0
        errors = []
        for device in (targets or []):
            if CAP_COMMANDS not in self.controller.capabilities(device):
                continue
            try:
                self.controller.send_command(device, name)
                done += 1
            except ControlError as exc:
                utils.log('Command failed on %s: %s' % (device.name, exc))
                errors.append(str(exc))
        return done, errors

    def position_all(self, percent, targets):
        """Drive each target that is a cover to `percent`.

        Built like send_command_all rather than on `_each`: there is no
        sensible "every device in the house" for a position, and moving a
        blind is no reason to stop the lights cycling. Targets that are not
        covers are passed over rather than failed -- "close the blinds" sent
        at a room should not report an error for each lamp in it.
        """
        from devices import CAP_POSITION, ControlError

        done = 0
        errors = []
        for device in (targets or []):
            if CAP_POSITION not in self.controller.capabilities(device):
                continue
            try:
                self.controller.set_position(device, percent)
                done += 1
            except ControlError as exc:
                utils.log('Position failed on %s: %s' % (device.name, exc))
                errors.append(str(exc))
        return done, errors

    def toggle_all(self, targets=None):
        """Flip the lights as a group.

        The group is treated as one switch: if any target reports itself on,
        the whole group goes off. When no state can be read -- LAN status needs
        UDP 4002, which may be busy -- it falls back to turning on, because a
        toggle that does nothing visible reads as a broken button.
        """
        devices = self._collapse(
            targets if targets is not None else self.enabled_devices)
        any_on = None
        for device in devices:
            state = self.controller.get_state(device)
            if not state:
                continue
            power = state.get('power')
            if power in ('on', 'off'):
                any_on = bool(any_on) or power == 'on'

        target_state = False if any_on else True
        return self.power_all(target_state, devices)
