"""Thread-safe droid controller. Has no GUI dependency.

The droid accepts only ~8 commands a second, so every command runs on one worker
thread. Jobs submitted with a key replace an unsent job with the same key, which
keeps sliders and the joystick from building up a backlog.
"""
import inspect
import itertools
import queue
import struct
import threading
import time
from collections import OrderedDict
from concurrent import futures
from types import SimpleNamespace

from spherov2.commands.animatronic import Animatronic, R2DoLegActions, R2LegActions
from spherov2.commands.drive import DriveFlags, RawMotorModes, StabilizationIndexes
from spherov2.commands.io import AudioPlaybackModes
from spherov2.commands.power import BatteryStates, Power
from spherov2.commands.sensor import CollisionDetectionMethods
from spherov2.commands.system_info import SystemInfo
from spherov2.controls import CommandExecuteError
from spherov2.controls.v2 import Packet
from spherov2.scanner import find_toys
from spherov2.toy.bb9e import BB9E
from spherov2.toy.r2d2 import R2D2
from spherov2.toy.r2q5 import R2Q5

MODELS = (R2D2, R2Q5, BB9E)
DOME_MIN, DOME_MAX = -160, 180
RESPONSE_TIMEOUT = 4.0
DRIVE_REFRESH = 0.8  # the firmware stops the motors ~2 s after the last drive command
STANCE_TIMEOUT = 4.0
STOP_TRIES = 5
# Typical resting voltage of one lithium-polymer cell -> percent charged
CELL_CURVE = ((3.3, 0), (3.6, 5), (3.7, 15), (3.75, 30), (3.8, 45), (3.85, 55), (3.95, 70), (4.05, 85), (4.2, 100))


def clamp(value, low, high):
    """Limit ``value`` to the range ``low``..``high``."""
    return max(low, min(high, value))


def has_legs(model):
    """True for models with moving legs (R2-D2 and R2-Q5), given a spherov2 class or instance."""
    return hasattr(model, 'perform_leg_action')


def has_dome(model):
    """True for models whose dome can be turned by command."""
    return hasattr(model, 'set_head_position')


def has_audio(model):
    """True for models with a speaker and volume control."""
    return hasattr(model, 'set_audio_volume')


def estimate_battery(model, volts, state):
    """Rough percent charged to the nearest 5, or None on the charger, where voltage is misleading.

    The droids do not report a percentage. Cell counts are inferred from measured voltages.
    """
    if state in (BatteryStates.CHARGING, BatteryStates.CHARGED):
        return None
    cell = volts / (1 if has_legs(model) else 2)
    if cell <= CELL_CURVE[0][0]:
        return 0
    for (v0, p0), (v1, p1) in zip(CELL_CURVE, CELL_CURVE[1:]):
        if cell <= v1:
            return 5 * round((p0 + (p1 - p0) * (cell - v0) / (v1 - v0)) / 5)
    return 100


def toy_commands(model):
    """Every public spherov2 command for a droid model, as {name: argument names}."""
    commands = {}
    for name, member in inspect.getmembers(model, inspect.isfunction):
        if name.startswith(('_', 'add_', 'remove_')):
            continue
        params = list(inspect.signature(member).parameters.values())[1:]
        commands[name] = ', '.join(p.name for p in params if p.name != 'proc')
    return commands


def describe(error):
    """Turn an exception into a short explanation for the log."""
    if isinstance(error, CommandExecuteError):
        return f'droid answered {getattr(error.args[0], "name", error)}'
    if isinstance(error, futures.TimeoutError):
        return 'no response'
    return str(error.args[0]) if error.args else type(error).__name__


class Droid:
    """``emit(kind, payload)`` is called from background threads."""

    def __init__(self, emit, transport):
        """Set up the state and start the worker thread; nothing is connected yet."""
        self._emit = emit
        self._transport = transport
        self._toy = None
        self._link = None
        self._ids = itertools.count()
        self._pending = OrderedDict()
        self._cv = threading.Condition()
        self._closing = False

        self._target = None  # ('roll', speed, heading, turbo) or ('raw', left, right); None = stopped
        self._duration = None  # seconds to run the target for, counted from when it is first sent
        self._last_drive = 0.0
        self._stance = None  # last known R2DoLegActions, None = ask the droid
        self._leg_done = threading.Event()
        self._answers = {}  # notification key -> queue of packets
        self._leds = {}
        self._raw = False  # True while the motors are powered directly
        self._stabilize = True
        self.heading = 0  # heading last sent to the droid
        self.auto_tripod = True
        self.keep_awake = True

        self._worker = threading.Thread(target=self._run, name='droid', daemon=True)
        self._worker.start()

    @property
    def connected(self):
        """True while a droid is connected."""
        return self._toy is not None

    # ---- worker -------------------------------------------------------------------------

    def _submit(self, job, key=None, front=False):
        """Queue ``job`` for the worker, replacing any waiting job with the same ``key``; ``front`` puts it first."""
        with self._cv:
            if self._closing:
                return
            key = key or next(self._ids)
            self._pending[key] = job
            if front:
                self._pending.move_to_end(key, last=False)
            self._cv.notify()

    def _command(self, job, key=None, front=False):
        """Queue ``job(toy)``; ignored when nothing is connected."""
        self._submit(lambda: job(self._toy) if self._toy else None, key, front)

    def _next_job(self):
        """Wait for and return the next job: a due drive refresh, then the queue. None means shut down."""
        with self._cv:
            while True:
                due = None
                if self._target and self._toy:
                    due = self._last_drive + DRIVE_REFRESH - time.monotonic()
                    if due <= 0:
                        self._pending.pop('drive', None)  # this sends the latest target anyway
                        return self._send_drive
                if self._pending:
                    return self._pending.popitem(last=False)[1]
                if self._closing:
                    return None
                self._cv.wait(due)

    def _run(self):
        """Worker loop: run jobs one at a time, log their errors and clean up if the connection is lost."""
        while (job := self._next_job()) is not None:
            try:
                job()
            except futures.TimeoutError:
                self._log('No response from the droid')
            except CommandExecuteError as e:
                self._log(f'Droid rejected the command: {getattr(e.args[0], "name", e)}')
            except Exception as e:
                self._log(f'{type(e).__name__}: {e.args[0] if e.args else ""}')
            if self._link and self._link.lost:
                self._log('Bluetooth connection lost')
                self._teardown()

    def _log(self, text):
        """Send a line of text to the app's log."""
        self._emit('log', text)

    def _attempt(self, what, fn, *args):
        """Run an optional step, reporting but tolerating failure."""
        try:
            return fn(*args)
        except Exception as e:
            self._log(f'{what} failed: {describe(e)}')
            return None

    # ---- connection ---------------------------------------------------------------------

    def scan(self, timeout=5.0):
        """Search for supported droids and emit the result as a 'toys' event."""
        def job():
            """Scan, reporting an empty list if scanning fails."""
            toys = []
            try:
                toys = find_toys(timeout=timeout, toy_types=MODELS, adapter=self._transport)
            finally:
                self._emit('toys', toys)

        self._submit(job, 'scan')

    def connect(self, found):
        """Connect to a droid returned by ``scan`` and prepare it for use."""
        def job():
            """Open the link, wake the droid and announce the connection, or clean up on failure."""
            if self._toy:
                return
            self._emit('state', 'connecting')
            # A fresh object each time: spherov2 keeps listeners and sensor state on the toy.
            toy = type(found)(SimpleNamespace(address=found.address, name=found.name), self._open_link)
            wait = toy._wait_packet
            # spherov2 ignores error replies unless asked to check them.
            toy._wait_packet = lambda key, timeout=RESPONSE_TIMEOUT, check_error=True: wait(key, timeout, check_error)
            try:
                toy.__enter__()
                self._toy = toy
                toy.wake()
                self._initialise(toy)
            except BaseException:
                self._teardown()
                raise
            self._emit('state', 'connected')
            if has_audio(toy):
                volume = self._attempt('Read volume', toy.get_audio_volume)
                if volume is not None:
                    self._emit('volume', volume)
            self._log(f'Connected to {toy.name}')

        self._submit(job, 'connect')

    def _open_link(self, address):
        """Open the Bluetooth link for spherov2 and keep it, so that a lost connection can be noticed."""
        self._link = self._transport(address)
        return self._link

    def _initialise(self, toy):
        """Reset the controller's state and switch on the droid's notifications after connecting."""
        self._target = self._stance = None
        self._leds = {}
        self._raw, self._stabilize = False, True
        self._add_listeners(toy)
        self._attempt('Reset heading', toy.reset_yaw)
        self.heading = 0
        self._attempt('Battery notifications', toy.enable_battery_voltage_state_change_notify, True)
        self._attempt('Charging notifications', toy.enable_battery_state_changed_notify, True)
        if has_legs(toy):
            self._attempt('Leg notifications', toy.enable_leg_action_notify, True)
            self._attempt('Dome notifications', toy.enable_head_reset_to_zero_notify, True)
        else:  # a ball cannot balance if an earlier session left this off
            self._attempt('Stabilization', toy.set_stabilization, StabilizationIndexes.FULL_CONTROL_SYSTEM)
        self._attempt('Collision detection', self._configure_collisions, toy, True, 90)

    def _add_listeners(self, toy):
        """Forward the droid's notifications (collisions, battery, sleep, sensors and so on) as events."""
        def event(name):
            """Make a listener that emits an 'event' with this name and the notification's values."""
            return lambda *args: self._emit('event', (name, *args))

        toy.add_collision_detected_notify_listener(event('Collision'))
        toy.add_gyro_max_notify_listener(event('Gyro limit reached'))
        toy.add_gyro_activity_notify_listener(event('Gyro activity'))
        toy.add_accelerometer_activity_notify_listener(event('Accelerometer activity'))
        toy.add_battery_state_changed_notify_listener(event('Battery'))
        toy.add_battery_voltage_state_change_notify_listener(event('Battery level'))
        toy.add_did_sleep_notify_listener(event('Droid went to sleep'))
        # spherov2 defines the leg and console notifications without a usable listener wrapper.
        if has_legs(toy):
            toy.add_head_reset_to_zero_notify_listener(event('Dome returned to zero'))
            toy._add_listener((Animatronic.leg_action_complete_notify, lambda f, _: f()), self._on_leg_done)
        toy._add_listener(((16, 3, 0xff), lambda f, p: f(bytes(p.data).rstrip(b'\0').decode(errors='replace'))),
                          event('Console'))
        # Registered up front: changing listeners while notifications arrive is not thread-safe in spherov2.
        for key in (SystemInfo.secondary_main_app_version_notify, SystemInfo.secondary_mcu_bootloader_version_notify):
            self._answers[key] = queue.SimpleQueue()
            toy._add_listener((key, lambda f, p: f(p)), self._answers[key].put)
        toy.add_will_sleep_notify_listener(self._on_will_sleep)
        toy.sensor_control.add_sensor_data_listener(lambda data: self._emit('sensors', data))

    def _on_leg_done(self):
        """Note that a leg movement finished, which ``_ensure_tripod`` may be waiting for."""
        self._leg_done.set()
        self._emit('event', ('Leg movement complete',))

    def _on_will_sleep(self):
        """Answer the droid's warning that it is about to sleep, pinging it if it should stay awake."""
        if self.keep_awake:
            self._command(lambda toy: toy.ping(b''), 'ping', front=True)
        else:
            self._log('Droid is about to sleep')

    def disconnect(self, sleep=True):
        """Drop queued jobs, then stop the droid and disconnect, putting it to sleep if ``sleep`` is set."""
        self._clear_queue()
        self._command(lambda toy: self._finish(toy, sleep), 'disconnect')

    def _finish(self, toy, sleep):
        """Stop motors, audio and sensors, optionally put the droid to sleep, and close the link."""
        if not self._link.lost:
            self._attempt('Stop', self._stop_motors, toy)
            if has_audio(toy):
                self._attempt('Stop audio', toy.stop_all_audio)
            self._attempt('Stop sensors', toy.sensor_control.disable_all)
            if sleep:
                self._attempt('Sleep', toy.sleep)
        self._teardown()

    def _teardown(self):
        """Close the connection, forget the droid and announce 'disconnected'."""
        toy, self._toy, self._link, self._target = self._toy, None, None, None
        if toy:
            try:
                toy.__exit__(None, None, None)
            except Exception as e:
                self._log(f'Disconnect: {e}')
        self._emit('state', 'disconnected')

    def shutdown(self, sleep=True, timeout=10.0):
        """Stop the droid and end the worker. Returns False if it is still busy."""
        self.disconnect(sleep)
        with self._cv:
            self._closing = True
            self._cv.notify()
        self._worker.join(timeout)
        return not self._worker.is_alive()

    def _clear_queue(self):
        """Forget every waiting job and the current drive target."""
        with self._cv:
            self._pending.clear()
            self._target = None

    # ---- driving ------------------------------------------------------------------------

    def drive(self, speed, heading, turbo=False, duration=None):
        """Drive facing ``heading`` (0-359) at ``speed`` (-255..255, negative = reverse)."""
        self._set_target(('roll', round(clamp(speed, -255, 255)), round(heading) % 360, turbo), duration)

    def raw_motors(self, left, right, duration=None):
        """Power each motor directly (-255..255), bypassing the heading control."""
        self._set_target(('raw', round(clamp(left, -255, 255)), round(clamp(right, -255, 255))), duration)

    def _set_target(self, target, duration):
        """Store what the motors should do and queue sending it; ignored when not connected."""
        with self._cv:
            if not self._toy:
                return
            self._target, self._duration = target, duration
        self._submit(self._send_drive, 'drive')

    def halt(self):
        """Stop driving, keeping the current heading."""
        with self._cv:
            self._target = None
            self._pending.pop('drive', None)
        self._command(self._stop_motors, 'halt', front=True)

    def _halt_if_driving(self):
        """Stop driving, but send nothing if the droid is not being driven."""
        if self._target:
            self.halt()

    def emergency_stop(self):
        """Drop everything queued and stop motors, animation, waddle and audio."""
        self._clear_queue()

        def job(toy):
            """Send each stop command, carrying on if one fails."""
            self._attempt('Stop motors', self._stop_motors, toy)
            self._attempt('Stop animation', toy.stop_animation)
            if self._stance == R2DoLegActions.WADDLE:
                self._attempt('Stop waddle', toy.perform_leg_action, R2LegActions.STOP)
            self._stance = None
            if has_audio(toy):
                self._attempt('Stop audio', toy.stop_all_audio)

        self._command(job, 'halt', front=True)

    def _stop_motors(self, toy):
        """Send every stop command, even if one fails; the droid can answer 'busy' while its legs move."""
        roll = 'Stop driving', lambda: toy.drive_with_heading(0, self.heading, DriveFlags.FORWARD)
        raw = 'Stop motors', lambda: toy.set_raw_motors(RawMotorModes.OFF, 0, RawMotorModes.OFF, 0)
        balance = 'Stabilization', lambda: toy.set_stabilization(self._stabilization_index())
        if has_legs(toy):
            steps = roll, raw
        elif self._raw:
            steps = raw, balance, roll
        else:
            steps = roll,  # cutting the motors as well would make a ball coast instead of brake
        self._raw = False
        for what, stop in steps:
            for tries_left in reversed(range(STOP_TRIES)):
                try:
                    stop()
                    break
                except Exception as e:
                    busy = isinstance(e, CommandExecuteError) and e.args[0] == Packet.Error.busy
                    if not busy or not tries_left:
                        self._log(f'{what} failed: {describe(e)}')
                        break
                    time.sleep(.1)

    def _send_drive(self):
        """Send the latest drive target, lowering the third leg first if needed. Repeated while driving."""
        toy, target = self._toy, self._target
        if not toy or not target:
            return
        if target[0] == 'roll':
            moves = target[1] != 0 or target[2] != self.heading
        else:
            moves = any(target[1:])
        if moves and self.auto_tripod and has_legs(toy):
            self._ensure_tripod(toy)
        with self._cv:
            target, duration, self._duration = self._target, self._duration, None
            self._last_drive = time.monotonic()
        if not target:  # stopped while the leg was coming down
            return
        if target[0] == 'roll':
            _, speed, heading, turbo = target
            flags = DriveFlags.TURBO if turbo else DriveFlags.FORWARD
            if speed < 0:
                # The heading is where the droid faces, also in reverse. spherov2's own DriveControl
                # adds 180 degrees here, which makes a real droid turn around before backing up.
                flags |= DriveFlags.BACKWARD
            if self._raw and not has_legs(toy):
                toy.set_stabilization(self._stabilization_index())
            self._raw = False
            toy.drive_with_heading(abs(speed), heading, flags)
            self.heading = heading
        else:
            modes = [RawMotorModes.REVERSE if v < 0 else RawMotorModes.FORWARD if v else RawMotorModes.OFF
                     for v in target[1:]]
            if not self._raw and not has_legs(toy):  # a ball's balancing would fight direct motor power
                toy.set_stabilization(StabilizationIndexes.NO_CONTROL_SYSTEM)
            self._raw = True
            toy.set_raw_motors(modes[0], abs(target[1]), modes[1], abs(target[2]))
        if duration is not None:
            def expire():
                """End a timed move, unless a newer target has replaced it."""
                if self._target is target:
                    self.halt()

            timer = threading.Timer(duration, expire)
            timer.daemon = True
            timer.start()

    def _ensure_tripod(self, toy):
        """Lower the third leg: driving on two legs tips the droid over."""
        if self._stance == R2DoLegActions.THREE_LEGS:
            return
        self._stance = self._attempt('Read stance', toy.get_leg_action)
        if self._stance == R2DoLegActions.THREE_LEGS:
            return
        self._leg_done.clear()
        toy.perform_leg_action(R2LegActions.THREE_LEGS)
        deadline = time.monotonic() + STANCE_TIMEOUT
        while self._target and not self._link.lost:
            # Real droids can report UNKNOWN, so the completion notice counts too.
            if self._leg_done.is_set() or toy.get_leg_action() == R2DoLegActions.THREE_LEGS:
                self._stance = R2DoLegActions.THREE_LEGS
                return
            if time.monotonic() > deadline:
                with self._cv:
                    self._target = None
                self._log('Not driving: the droid did not confirm that its third leg is down')
                return
            time.sleep(.1)

    def reset_aim(self):
        """Make the direction the droid faces now heading 0."""
        def job(toy):
            """Reset the heading on the droid and in the controller."""
            toy.reset_yaw()
            self.heading = 0

        self._halt_if_driving()
        self._command(job, 'aim')

    def set_stabilization(self, enable):
        """Switch the control system that keeps the droid balanced and on course on or off."""
        self._stabilize = enable
        self._command(lambda toy: toy.set_stabilization(self._stabilization_index()), 'stabilization')

    def _stabilization_index(self):
        """Return the spherov2 value for the user's stabilization setting."""
        return StabilizationIndexes.FULL_CONTROL_SYSTEM if self._stabilize else StabilizationIndexes.NO_CONTROL_SYSTEM

    # ---- body ---------------------------------------------------------------------------

    def set_dome(self, angle):
        """Turn the dome to ``angle`` degrees (-160..180, 0 = forward)."""
        self._command(lambda toy: toy.set_head_position(clamp(float(angle), DOME_MIN, DOME_MAX)), 'dome')

    def leg_action(self, action):
        """Perform an R2LegActions member: THREE_LEGS, TWO_LEGS, WADDLE or STOP."""
        self._halt_if_driving()

        def job(toy):
            """Send the leg command and remember what it says about the stance."""
            toy.perform_leg_action(action)
            # Legs take time to move, so only waddling is certain at this point.
            self._stance = R2DoLegActions.WADDLE if action == R2LegActions.WADDLE else None

        self._command(job, 'legs')

    def play_animation(self, animation):
        """Stop driving and play a member of the model's Animations."""
        self._halt_if_driving()

        def job(toy):
            """Start the animation and forget the stance, so it is checked again before driving."""
            self._stance = None  # animations move the legs
            toy.play_animation(animation)

        self._command(job, 'animation')

    def stop_animation(self):
        """Stop the current animation, ahead of other queued jobs."""
        self._command(lambda toy: toy.stop_animation(), 'animation', front=True)

    def set_idle_animations(self, enable):
        """Allow or prevent the droid playing animations by itself when idle."""
        self._command(lambda toy: toy.enable_idle_animations(enable), 'idle')

    def set_trophy_mode(self, enable):
        """Switch the droid's built-in trophy mode on or off."""
        self._command(lambda toy: toy.enable_trophy_mode(enable), 'trophy')

    # ---- lights and sound ---------------------------------------------------------------

    def set_leds(self, **values):
        """e.g. ``set_leds(FRONT_RED=255, HOLO_PROJECTOR=0)``; names are members of the model's LEDs."""
        toy = self._toy
        if not toy:
            return
        with self._cv:
            self._leds.update({toy.LEDs[name]: round(clamp(v, 0, 255)) for name, v in values.items()})

        def job(toy):
            """Send all light changes collected since the last send as one command."""
            with self._cv:
                leds, self._leds = self._leds, {}
            toy.multi_led_control.set_leds(leds)

        self._command(job, 'leds')

    def start_idle_leds(self):
        """Start the droid's built-in idle light animation."""
        self._command(lambda toy: toy.start_idle_led_animation(), 'idle leds')

    def play_sound(self, sound, mode=AudioPlaybackModes.PLAY_IMMEDIATELY):
        """Play a member of the model's Audio; ``mode`` says what to do if a sound is already playing."""
        self._command(lambda toy: toy.play_audio_file(sound, mode))

    def stop_sound(self):
        """Stop all sounds, ahead of other queued jobs."""
        self._command(lambda toy: toy.stop_all_audio(), 'stop audio', front=True)

    def set_volume(self, volume):
        """Set the speaker volume (0..255)."""
        self._command(lambda toy: toy.set_audio_volume(round(clamp(volume, 0, 255))), 'volume')

    # ---- sensors ------------------------------------------------------------------------

    def set_streaming(self, enable, interval_ms=150):
        """Start or stop live readings from every sensor, sent every ``interval_ms`` milliseconds."""
        def job(toy):
            """Configure the sensor stream on the droid."""
            control = toy.sensor_control
            if enable:
                control.set_interval(interval_ms)
                control.enable(*toy.sensors, *toy.extended_sensors)
            else:
                control.disable_all()

        self._command(job, 'stream')

    def reset_locator(self):
        """Make the droid's current position the origin (0, 0)."""
        self._command(lambda toy: toy.reset_locator_x_and_y(), 'locator')

    @staticmethod
    def _configure_collisions(toy, enable, threshold):
        """Send the collision settings, using one threshold for both axes and for speed."""
        method = CollisionDetectionMethods.ACCELEROMETER_BASED_DETECTION if enable \
            else CollisionDetectionMethods.NO_COLLISION_DETECTION
        toy.configure_collision_detection(method, threshold, threshold, threshold, threshold, 10)

    def set_collisions(self, enable, threshold):
        """Switch collision events on or off; a higher ``threshold`` (0..255) needs a harder hit."""
        self._command(lambda toy: self._configure_collisions(toy, enable, round(clamp(threshold, 0, 255))), 'collide')

    def set_activity_events(self, gyro_max, gyro, accelerometer):
        """Choose which gyro and accelerometer events the droid reports."""
        def job(toy):
            """Send the three event settings."""
            toy.enable_gyro_max_notify(gyro_max)
            toy.enable_gyro_activity_notify(gyro)
            toy.enable_accelerometer_activity_notify(accelerometer)

        self._command(job, 'activity')

    # ---- system -------------------------------------------------------------------------

    def read_battery(self):
        """Read the battery and emit a 'battery' event with volts, state and estimated percent."""
        def job(toy):
            """Read voltage and state, then emit them with the estimate."""
            volts = toy.get_battery_voltage()
            state = toy.get_battery_state()
            self._emit('battery', (volts, state.name, estimate_battery(toy, volts, state)))

        self._command(job, 'battery')

    def read_info(self):
        """Read the droid's details, emitting an 'info' event with everything so far after each one."""
        def version(v):
            """Format version numbers as, for example, 7.0.101."""
            return '.'.join(map(str, v))

        def text(b):
            """Decode bytes as text, or show them as hex if they are not printable."""
            b = bytes(b).rstrip(b'\0')
            return b.decode() if b.isascii() and b.decode().isprintable() else b.hex(':')

        def secondary(toy, command, key):
            """Request a version number from the second processor and wait for its notification."""
            # The answer is a notification that can beat spherov2's own wait.
            answers = self._answers[key]
            while not answers.empty():
                answers.get()
            toy._execute(SystemInfo._encode(toy, command, None))
            return version(struct.unpack('>3H', answers.get(timeout=RESPONSE_TIMEOUT).data))

        def job(toy):
            """Read each value in turn, noting the ones this droid cannot provide."""
            reads = {
                'Name': lambda: text(toy.get_bluetooth_name()),
                'Model': lambda: toy.toy_type.display_name,
                'SKU': lambda: text(toy.get_three_character_sku()),
                'MAC address': lambda: text(toy.get_mac_address()),
                'Firmware': lambda: version(toy.get_main_app_version()),
                'Bootloader': lambda: version(toy.get_bootloader_version()),
                'Secondary firmware': lambda: secondary(toy, 23, SystemInfo.secondary_main_app_version_notify),
                'Secondary bootloader': lambda: secondary(toy, 36, SystemInfo.secondary_mcu_bootloader_version_notify),
                'Board revision': toy.get_board_revision,
                'Processor': lambda: text(toy.get_processor_name()),
                'API protocol': lambda: version(toy.get_api_protocol_version()),
                'Stats ID': lambda: text(toy.get_stats_id()),
                'Chassis ID': toy.get_chassis_id,
                'Pending updates': lambda: int(toy.get_pending_update_flags()) or 'none',
                'Battery voltage': lambda: f'{toy.get_battery_voltage():.2f} V',
                'Battery state': lambda: toy.get_battery_state().name,
                # spherov2 omits this command for BB-9E, but the droid supports it.
                'Battery level': lambda: Power.get_battery_voltage_state(toy).name,
                'Trophy mode': toy.get_trophy_mode_enabled,
            }
            if has_legs(toy):
                reads |= {
                    'Dome position': lambda: f'{toy.get_head_position():.0f}°',
                    'Leg position': lambda: f'{toy.get_leg_position():.2f}',
                    'Leg state': lambda: toy.get_leg_action().name,
                    'Volume': toy.get_audio_volume,
                }
            info = {}
            for name, read in reads.items():
                if self._link.lost or self._closing:
                    return
                try:
                    info[name] = str(read()) or '(empty)'
                except Exception as e:
                    info[name] = f'not available ({describe(e)})'
                self._emit('info', dict(info))

        self._command(job, 'info')

    def rename(self, name):
        """Change the Bluetooth name; raises ValueError if the app could no longer find the droid by it."""
        toy = self._toy
        if not toy:
            return
        data, prefix = name.encode(), toy.toy_type.prefix
        if not name.startswith(prefix) or not 4 <= len(data) <= 12:
            raise ValueError(f'The name must start with {prefix} and be 4 to 12 bytes long. '
                             'Without that prefix spherov2 can no longer find the droid.')

        def job(toy):
            """Send the new name and log it."""
            toy.set_bluetooth_name(data)
            self._log(f'Renamed to {name}')

        self._command(job)

    def wake(self):
        """Wake the droid from sleep."""
        self._command(lambda toy: toy.wake())

    def sleep(self):
        """Stop the droid and put it to sleep; it can be woken over Bluetooth."""
        self._stop_then(lambda toy: toy.sleep())

    def deep_sleep(self):
        """Stop the droid and put it in deep sleep, which only the charger ends."""
        self._stop_then(lambda toy: toy.enter_deep_sleep(0))

    def _stop_then(self, action):
        """Drop queued jobs, stop the motors and then run ``action(toy)``."""
        self._clear_queue()

        def job(toy):
            """Stop the motors, then run the action even if stopping failed."""
            self._attempt('Stop', self._stop_motors, toy)
            action(toy)

        self._command(job)

    def call(self, name, args):
        """Run any spherov2 toy command by name and log its result."""
        def job(toy):
            """Check that the model has the command, run it and log the result."""
            if name not in toy_commands(type(toy)):
                raise ValueError(f'Unknown command {name}')
            self._stance = None
            if name == 'set_raw_motors':
                self._raw = True  # so that stopping restores a ball's balance
            result = getattr(toy, name)(*args)
            self._log(f'{name}({", ".join(map(repr, args))}) -> {"OK" if result is None else repr(result)}')

        self._command(job)
