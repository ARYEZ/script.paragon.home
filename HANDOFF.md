# Handoff — where Paragon Home stands

Read this first in a new session, then `CLAUDE.md` for how to work here.

## Who and what

Aryez runs the **Paragon TV Project**: Kodi 17.6 (Krypton) add-ons, Python
2.7 on the boxes, tests on Python 3 with `tests/kodistubs`. This repo is
**Paragon Home**, the home-control add-on. `script.paragontv` is the sibling
(the television half); it may need attaching to the session to read it.

Kodi boxes: a master and satellites; the office box's web remote is on port
8778. Unraid server DIVINITY at 10.0.0.39 serves the media over NFS.

## Standing rules, in Aryez's words

* *"I only need this to be accessible while on the LAN... not remotely."*
* *"stop. Icon is perfect as is. dont mess with it"* (the Harvester icon).
* A path is never built from what a caller asked for (the remote's route
  table; on the Pi the clip name is looked up in a listing, never joined).
* Tokens, keys, and any URL carrying one never reach a log.
* *"yes push it to main"* — every release is pulled from `main`. Develop on
  the session branch, push there, then push to `main`. The permission
  classifier sometimes blocks the push to main; say so and Aryez says
  "push to main" again.
* *"yes use the narrower approach from now on"* — mutation runs narrowed
  to the tests that could catch each mutant, re-run only survivors, full
  suite once at the end, `-B` with `__pycache__` cleared. Remove equivalent
  mutants. Watch for two guards covering each other; test them apart.
* A phrase cannot unlock a door.
* Nothing user-facing says "Speaker" any more: it is **Beacon**. The driver
  id stays `speaker` (it is in every devices.json and step).

## The beacon system (Aurora)

Raspberry Pis with speakers, one script (`tools/paragon_speaker.py`), clips
are files in `~/aurora` on each Pi, one clip = one file, named by filename.
Pi user `aryez`, hostname `beacon1` (kitchen); beacon2 and beacon3 to come.
Aryez copies from Windows with `scp -r aurora aryez@beacon1:` and restarts
the systemd service `paragon-speaker`.

v2.65.0 (this session's last release): beacons are players. mpv runs for
the life of the script, driven over its IPC socket; `/status`, `/pause`,
`/resume`, `/volume` beside `/play`, `/stop`, `/clips`. Without mpv: play
and stop only, `controls: false`. The web remote has a **Beacons** tab
(cards kept between polls; polls every 3 s while open; polls are not
logged). Hub verbs `pause`, `resume`, `set_volume` gated on `CAP_PLAYBACK`.
The beacon's seconds-in is `elapsed`, never `position` (a blind's).

**Confirmed on beacon1** (2.65.0): play, pause and volume work through
mpv. 2.65.1 fixed the slider jumping back to the old number after a change
(the snapshot held the last poll's reading; the beacon is now read back
after pause, resume and volume) and turned every teal on the remote orange
-- Aryez wants no teal anywhere. 2.65.2: a device that is on is filled with
the Start Paragon TV button's gradient (`--hot`), ink inverted to #1c0a04.
2.66.0: the page reads every device when opened and when brought back to
the front (`readOnOpen`, quiet, no busy). The box skips that read if it read
everything in the last `OPENED_FRESH` (60 s), because cloud lights are
rationed requests; "Read the lights" is never skipped. 2.67.0: the
service's 10-min LAN sweep (`check_addresses(heard=...)`) hands its readings
to `RemoteServer.take_reading`, merged over the rest; a None reading keeps
the last one (WiFi bulbs miss replies); it does not reset `_states_at`,
since cloud devices are not in it. 2.68.0: Sequences, Scenes and All lights
fold like the driver sections (`FOLDS`, `foldSections`), open by default,
remembered per browser under `paragon.section.home.<body id>`. 2.69.0: a
beacon clip step (KIND_COMMAND) may carry `volume` 0-100, absent = leave as
is; set before the clip in `_run_step`; a refused volume still plays and
fails the step with "Played, but the volume was not set". Asked for in
`_step_device` (so the dial and phrases get it too), not for Stop. 2.70.0: the
Pi's /status carries `free` (bytes, `shutil.disk_usage` on the clip folder);
`clean_status` keeps it as int or None; `describe_free` words it in df -h
units; the snapshot sends `free` (words) and `ip` for beacons only; the card
shows "10.0.0.60 - 24 GB free". Needs the new paragon_speaker.py on each Pi.
2.71.0: songs live in `<folder>/songs` (or `--songs`), phrases in the clip
folder; the Pi's /clips and hello send `clips` (all names, phrases first)
and `songs`; a phrase hides a song of the same name. `POST /play
{"shuffle": true}` has the Pi pick a song, never the last one when there is
another. Kodi keeps songs in speaker_clips.json under `#songs`; the driver
offers `Random song` (RESERVED with Stop) only when a beacon has songs. The
card groups phrases, then Songs with Random song first.
2.72.0: a beacon step may be `after: True` ("in turn"): `_run_step` calls
`Hub.queue_command` (CAP_PLAYBACK) -> driver -> `POST /queue {clip|shuffle,
volume}`. The Pi keeps the queue (`Speaker.enqueue/advance`, a `serve_queue`
thread every 0.2 s, START_GRACE 1 s because mpv reads idle until a file
opens); the volume is set when the clip's turn comes. Stop or a straight-
away play clears it. /status has `queued`; the card says "N to come". An
older Pi answers /queue 404 "no such path" and the step says to update it
rather than falling back to cutting in. Checked on real mpv 0.37 (--ao=null).
Confirmed on beacon1 by Aryez: step volumes, Random song, and three beacon
steps in a row played in turn.
2.73.0: TV tab -- tv_tuneRow holds Quiet/Louder (data-press "quiet" and
"louder" -> tv.one_way: to the quiet or normal level from settings, only in
that direction, Kodi mute cleared). The old Channel down/up buttons had no
handler and did nothing. On now, Remote, Maintenance and Channels are in
FOLDS; Type on the TV deliberately is not.
2.74.0: Maintenance always shows where Paragon TV is installed. tv.ANY_TIME
= ('skin', 'reboot') may run with the TV on; run_task refuses the rest
while it runs, and task_list tells the page (`any_time`), which disables
and dims them with a line saying why. The job list redraws when the TV goes
on or off (it is in the signature).
2.74.1: Quiet/Louder light with class `on` (not `lit`, which a press
flashes) in the lit channel card's fill and ink; Louder at the normal level
via player_state()['normal'] / tv.at_normal_level.
2.74.2: MpvPlayer._property treats OSError (mpv gone) as no answer. systemd
stops the whole control group, mpv included; the script's tidy-up used to
crash on the dead socket and every restart logged exit status 1. beacon1's
songs now live on a USB NTFS partition: fstab mounts UUID 908C2D0B8C2CEE02
at /mnt/songs (ntfs3, nofail), the service has --songs /mnt/songs/Songs and
Wants/After mnt-songs.mount. sda1 on that stick is an old LibreELEC boot
partition -- harmless while the SD card boots first.
2.74.3: the Pi script logs through say() (print with flush); under systemd
plain print was buffered and journalctl showed none of it. The test
fixtures run the script via as_on_the_pi(), which drops PYTHONUNBUFFERED --
this container sets it, and that is what hid the bug.
2.75.0: beacon1 has ~480 songs, which made the hello ~21 KB: cut at Kodi's
old 8 KB recvfrom it was not JSON, and past 64 KB it could not be sent. The
Pi's hello now carries id/name/port and `listing: 'http'`; the driver then
calls transport.listing (GET /clips). A failed listing keeps the old lists
and warns. recvfrom is 65535 for older Pis. The card folds the songs under
a counted "Songs" heading (open up to SONGS_OPEN_UP_TO = 12), Random song
outside the fold, remembered per beacon as paragon.section.songs.<id>.
Seen in beacon1's /clips: nothing between "Spirits Of Europa" and "The
Twilight Realm" -- asked Aryez to check that range on the drive.
2.76.0: any step may carry `dates` (ints 1-31 and/or 'last'); run() checks
sequences.due_on(step, now()) first and, off-date, reports NOT_TODAY and
skips the pause. NOT_TODAY is its own outcome (not SKIPPED, which reads
"already done"), counted in the run record and summary. Editor row "Only on
certain dates" in edit_step; replacing a step's action keeps its dates, as
it keeps its pause. Aryez's use: a rent reminder on the 1st.
2.77.0: web remote keys hold like a remote. wireKeys: arrows and volume
(HOLD_REPEATS) press on pointerdown then repeat every 125 ms after 400 ms,
stopped by pointerup/leave/cancel, the page hiding, or HOLD_LIMIT (20 s);
OK held LONG_PRESS (500 ms) sends 'context' (Input.ContextMenu, action 117,
which Paragon TV reads as a long press), a tap sends 'select' on the lift.
The click after a touch is swallowed; a keyboard click still presses.
Checked in real Chromium with the mouse.
2.78.0: sequence families. "<Base> <Preset>" (PRESET_NAMES, any case) are
versions of <Base> when there are two or more, or a plain <Base>
(reracks.variant_groups). app.sequence_for_today(name) picks the version for
reracks.evening_rerack(effective_week, now, paragon_tv.SHUTDOWN_TIMES) --
today's rerack, or yesterday's before today's Initial Shutdown (04:00 with no
preset). Used by run_sequence_by_name, sequence_for_step (dial, phrases) and
the remote's 'sequence' action. Snapshot collapses a family into one tile
with runs/note; the page cancels by `runs`, and says the note instead of
sending when runs is ''. Nested sequence steps stay exact names on purpose.
2.78.1: Bedtime only looks ahead (Aryez). reracks.family_rerack(base, ...):
looks_ahead(base) (base == 'bedtime', any case) -> bedtime_rerack: tomorrow's
rerack from 20:00, today's before; every other family -> evening_rerack as in
2.78.0. app.family_rerack(base) is the one call site for picking, refusals
and tile notes; the Bedtime tile says "Next: ...", others "Tonight: ...".
The unused app.evening_rerack and sequence_for_today's `now` were removed.
2.79.0: skip one scheduled run (Aryez: up at 6:45, skip Rising's 07:00, keep
the day). app.upcoming_runs(now) lists today's and tomorrow's runs the two
runners would make -- rerack phases (todays_rerack per day, tv_phase_times)
and own/TV schedules (resolved_schedule) -- keyed by their "already ran" mark:
phase_run_key(rerack stamp) / own_run_key(name, sequence stamp). A skip is
run_skips.json {key: {sequence, date, at}} (never synced; pruned before
today); run_due_phases / run_due_sequences mark the run as run, then
_take_skip(key) passes over it. skip_run(key) only accepts a key still in
upcoming_runs. Remote: tile 'next' {key, sequence, skipped, text, offer,
ask}; actions skip_run / unskip_run (allow_sequences gate, refused on a
satellite). Page: wireHold (600 ms) marks node.held so the lift's click is
dropped; the offer sheet ignores clicks until a pointerdown lands on it
(touch lift lands on the veil) or a keyboard click (detail 0). Checked in
real Chromium with mouse and CDP touch. Also: default.py imports
Request/urlopen from compat (py2 gate), and the drift test now builds a
ptv_preset_timer.py instead of asserting the settings-copy behaviour bcf2ee7
removed.
2.80.0: a door runs a sequence (Aryez: beacon phrase on every unlock, quiet
hours for unlocks, jammed alert). sequence['door'] = {device, on:
unlocked|jammed} (sequences.clean_door), set in gui's "when it runs" ->
When a door. service.DoorPoller reads app.watched_locks() every 15 s on its
own thread via app.read_locks (Hub.get_state per lock only -- never
get_states, which can rewrite the device list), doorwatch.DoorWatch turns
readings into changes (first reading and missed readings are silent), and
GoveeService._check_door runs app.door_event on the loop. Quiet hours
(door_quiet/_from/_to, Kodi time settings) hold back unlocks only. Master
only. Next, agreed in outline: read the lock's own Bluetooth broadcast from a
beacon Pi instead of SwitchBot's cloud (pySwitchbot's adv_parser decodes lock
state without a key on the original Lock; needs Aryez's model and a capture),
feeding the same DoorWatch.
2.80.1: rerack phase marks were trimmed with sorted(state)[-200:]. Marks
start with the rerack name, so past 200 (about three weeks) Alpha's were
dropped first -- including the one just written -- and the phase re-ran on
every check for its 5-minute catch-up window (Aryez, Rising at 05:00).
reracks.recent_marks keeps marks by the date inside them, relative to the
runner's moment (save_phase_state(now)), so today's mark is always kept.
2.81.0: emergency stop (Aryez, after the 05:00 loop). app.emergency_stop():
automation_hold.json {until} (+15 min, never synced), app.stops += 1 (run_
sequence wraps on_step so a running sequence stops before its next step,
whoever started it; service._pause breaks early), pending dropped, Stop sent
to every CAP_PLAYBACK device. While held(), run_due_sequences/_phases mark
due runs as run and pass over them, door_event returns [], upcoming_runs
omits runs inside the hold. Manual runs are not held. Remote: stop_all /
let_go, not behind allow_sequences; snapshot held_until; red #stopAll bar
above the Home sections (renderStop). Checked in real Chromium.

2.82.0: hourly schedules (Aryez: AJAX time checks on beacon3, 9am-midnight).
sequence['hourly'] = {'from','to'} (clean_hourly; both or None), mutually
exclusive with 'time' in the menu. hourly_times is inclusive and wraps
midnight; own_times() feeds scheduled(), app.resolved_times(), due_sequences
(checks newest-first and breaks, so a long grace runs the later hour once) and
upcoming_runs (each hour its own run key, so skips are per hour). A command
step whose action holds '{hour}' is resolved at run time in _clip_now against
the beacon's clip list (hour_words: 0 -> MIDNIGHT/12AM, 12 -> 12PM/NOON;
match ignores space and case); a missing hour raises ControlError naming it.
hour_clip_sets offers 'PREFIX (the clip for the hour)' for any prefix with two
or more hour-named clips.

2.83.0: beacon alerts (beaconwatch.BeaconWatch, 2 misses, 30 s, reminders).
2.84.0: the beacon alerts grew into a whole-home network watch (Aryez: "make
it like a whole home network monitoring system"). netwatch.NetworkWatch.round
runs once a minute on service.NetworkPoller's thread, master only: this box's
address -> router (knock 80/443/53) -> internet (1.1.1.1/8.8.8.8) -> DNS (own
lookups + router's DNS + 1.1.1.1) -> NAS -> Transit's boxes (places.json in
Transit's profile, less 'local' and this box's address; JSONRPC.Ping on
Transit's rpc_port/user/password, any HTTP answer = up) -> beacons (GET
/status) -> device1-3. Knock/DNS adapted from Transit's network.py. Behind a
failed router everything is None (BeaconWatch.observe: neither counts nor
answers). Lights: Hub.turn -> on_power -> ParagonHome.note_power writes
power_log.json {id: power, at, by, name}; `by` from sent_by() contexts
(outermost named wins; 'the phone'/'the Kodi menu' generic; pump, playback
and cycle start fresh); scheduled runs say "Name, <today's rerack or TV
preset>". Judged on the service's ADDRESS_CHECK sweep (take_reading), LAN
only (can_locate, not cloud), last command on, reading newer than it; LIGHT
words. A satellite forwards its notes to the master's web remote
('power_note', token header). History/CSV/status in profile/network/. Web
remote Network tab (snapshot 'network' = netwatch.view), Kodi menu Network
entry. Settings - Network watch; beacon_alerts/beacon_alert_repeat ids kept.

Future, agreed in outline: a mic Pi (Pi 4) with wake word "Aurora" sending
text to a `say` endpoint on the web remote, matched by the phrase book
(`voice.py`, exact match after normalisation, aliases per action).

## Other releases this session

* 2.64.0 — a device that gives no reading on a state read is looked for
  (`Hub._find_the_silent`, driver `locate`); the service sweeps every 10
  min and on startup; hold-off 5 min per silent device.
* 2.64.1 — the web remote logs every action with the phone's address:
  `Web remote: 10.0.0.37 asked for sequence "shutdown"`. Reads are not
  logged.
* Earlier: 2.59 (dial to 10 slots), 2.60 (menus re-read files; Broadlink
  diagnostic), 2.60.1 (dial slot runs a sequence under its own name), 2.61
  (phrase book), 2.62 (speakers), 2.63 (stop and replace).

## Open threads

* Aryez was reserving DHCP addresses for every device (Govee lights moved
  after a router event; refresh fixed it). Broadlinks at 10.0.0.164 and
  10.0.0.11 were failing all evening — probably moved to their new
  reservations; Diagnose device search → Broadlink says HAS MOVED.
* Bedroom TV backlight at 10.0.0.204: "No route to host" for hours.
* Unraid: emhttpd hung (monitor exit 255, nginx upstream timeout); sshd
  fixed with `/etc/rc.d/rc.sshd start` from the web terminal. Cause not
  found; suggested syslog mirror to flash and Fix Common Problems.
* At 00:29 Paragon TV's preset Phase 1 "Initial Shutdown" ran and then the
  sequence **ignition** ran from a script invocation — looks backwards.
* Offered, not taken: a blaster looked for after a failed send (like the
  state-read heal, for devices with no state); Paragon TV NFO renamer
  dry-run and real counts; SwitchBot K11+ Pro vacuum driver (API lists
  K11+, not K11+ Pro).
* Known gap: a satellite can never have a speed dial or phrase book
  (`speeddial.json`, `phrases.json` not in `SHARED_FILES`).
