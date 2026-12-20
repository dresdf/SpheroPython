"""Tkinter front end for droidsapp.droid.Droid."""
import ast
import colorsys
import math
import os
import queue
import random
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import colorchooser, messagebox, ttk

from spherov2.commands.animatronic import R2LegActions
from spherov2.commands.io import AudioPlaybackModes

from droidsapp import gamepad
from droidsapp.droid import DOME_MAX, DOME_MIN, Droid, has_audio, has_dome, has_legs, toy_commands

PAD = 6
TICK_MS = 100
TURN_PER_TICK = 10  # degrees; 100 degrees a second
BATTERY_POLL_MS = 60_000
PAD_POLL_MS = 30  # short enough to catch quick button presses
DOME_PER_TICK = 10  # degrees
SPEED_STEP = 15
PAD_COLORS = ((255, 0, 0), (255, 120, 0), (255, 255, 0), (0, 255, 0), (0, 255, 255), (0, 0, 255), (255, 0, 255),
              (255, 255, 255), (0, 0, 0))
DRIVE_KEYS = {'w': 'up', 'up': 'up', 's': 'down', 'down': 'down',
              'a': 'left', 'left': 'left', 'd': 'right', 'right': 'right'}
RISKY_COMMANDS = {
    'enter_deep_sleep': 'The droid will not wake over Bluetooth until it is put on its charger.',
    'enter_factory_mode': 'This is an undocumented manufacturer mode.',
    'send_command_to_shell': 'This sends an undocumented command to the firmware.',
    'set_bluetooth_name': 'If its prefix (such as D2- or GB-) changes, the app can no longer find the droid.',
}


def friendly(name):
    """Turn a name such as HOLO_PROJECTOR into 'Holo Projector'."""
    return name.replace('_', ' ').title()


class Joystick(tk.Canvas):
    """Drag to drive: direction is the heading, distance is the speed (0..1)."""

    SIZE, KNOB = 240, 20

    def __init__(self, parent, on_move, on_release):
        """Draw the pad. ``on_move(heading, amount)`` runs while dragging, ``on_release()`` when let go."""
        super().__init__(parent, width=self.SIZE, height=self.SIZE, highlightthickness=0)
        c, r = self.SIZE / 2, self.SIZE / 2 - self.KNOB
        self._center, self._radius = c, r
        self._on_move, self._on_release = on_move, on_release
        self.active = False
        self.create_oval(c - r, c - r, c + r, c + r, outline='#8a94a6', width=2, fill='#eef1f6')
        self.create_line(c, c - r, c, c + r, fill='#c9d0dc')
        self.create_line(c - r, c, c + r, c, fill='#c9d0dc')
        for x, y, label in ((c, 9, '0°'), (self.SIZE - 8, c, '90°'), (c, self.SIZE - 9, '180°'), (9, c, '270°')):
            self.create_text(x, y, text=label, fill='#5c6678', font=('Segoe UI', 8))
        self._needle = self.create_line(c, c, c, c - r, fill='#e07a1f', width=3, arrow='last')
        self._knob = self.create_oval(0, 0, 0, 0, fill='#2b5cb8', outline='')
        self._place(0, 0)
        self.bind('<ButtonPress-1>', self._drag)
        self.bind('<B1-Motion>', self._drag)
        self.bind('<ButtonRelease-1>', lambda _: self.release())

    def _place(self, dx, dy):
        """Move the knob to an offset from the center, in pixels."""
        x, y, k = self._center + dx, self._center + dy, self.KNOB
        self.coords(self._knob, x - k, y - k, x + k, y + k)

    def _drag(self, event):
        """Follow the mouse and report heading and speed; near the center the heading is None."""
        self.focus_set()
        self.active = True
        dx, dy = event.x - self._center, event.y - self._center
        distance = math.hypot(dx, dy)
        scale = min(1, self._radius / distance) if distance else 0
        self._place(dx * scale, dy * scale)
        if distance > self._radius * .1:
            self._on_move(math.degrees(math.atan2(dx, -dy)) % 360, min(1, distance / self._radius))
        else:
            self._on_move(None, 0)

    def release(self):
        """Return the knob to the center and report the release if it was being dragged."""
        self._place(0, 0)
        if self.active:
            self.active = False
            self._on_release()

    def show_heading(self, heading):
        """Point the needle at ``heading`` degrees."""
        a, c, r = math.radians(heading), self._center, self._radius
        self.coords(self._needle, c, c, c + r * math.sin(a), c - r * math.cos(a))


class App(tk.Tk):
    """The main window: a droid selection screen, and a control screen while connected."""

    def __init__(self, transport, simulated=False, pad=None):
        """Build the window, bind the keys, start the repeating timers and scan for droids."""
        super().__init__()
        self.simulated = simulated
        self.minsize(820, 680)
        if os.name == 'nt':
            self.iconbitmap(default=str(Path(__file__).with_name('droidsapp.ico')))
        self.events = queue.SimpleQueue()
        self.droid = Droid(lambda kind, payload: self.events.put((kind, payload)), transport)
        self.toys = []
        self.model = None  # spherov2 class of the droid being controlled
        self.control = None  # the control screen; exists only while connected
        self.state_name = 'disconnected'
        self.sleep_on_exit = tk.BooleanVar(value=True)
        self.keys = set()
        self.pad = pad or gamepad.Gamepad()
        self.pad_state = None  # latest controller reading, None = no controller
        self.pad_ready = False  # False until the sticks are centered, so that a held stick cannot undo a stop
        self.pad_driving = False
        self.pad_color = -1
        self._log_times = {}
        self._quiet = False  # True while a control is being set from code

        self._build_log()
        self._build_picker()
        self.bind('<KeyPress>', self._key_down)
        self.bind('<KeyRelease>', self._key_up)
        self.bind('<Escape>', lambda _: self._stop())
        self.bind('<FocusOut>', lambda _: self.after_idle(self._focus_out))
        self.protocol('WM_DELETE_WINDOW', self._close)

        self._show_picker()
        self._poll()
        self._tick()
        self._pad_tick()
        self._effect_tick()
        self._poll_battery()
        self._scan()

    # ---- helpers ------------------------------------------------------------------------

    def _check(self, parent, text, command, value=False, var=None):
        """Add a checkbox that calls ``command(checked)`` when clicked, and return its variable."""
        var = var or tk.BooleanVar(value=value)
        ttk.Checkbutton(parent, text=text, variable=var, command=lambda: command(var.get())).pack(anchor='w', pady=2)
        return var

    def _slider(self, parent, text, low, high, value, command=None, suffix=''):
        """Add a labelled slider that calls ``command(value)`` when it changes, and return its variable."""
        row = ttk.Frame(parent)
        row.pack(fill='x', pady=3)
        ttk.Label(row, text=text, width=16).pack(side='left')
        shown = ttk.Label(row, width=6, anchor='e')
        shown.pack(side='right')
        var = tk.DoubleVar(value=value)

        def changed(*_):
            """Show the new value and pass it on, unless it was set from code."""
            shown['text'] = f'{round(var.get())}{suffix}'
            if command and not self._quiet:
                command(round(var.get()))

        ttk.Scale(row, from_=low, to=high, variable=var).pack(side='left', fill='x', expand=True)
        var.trace_add('write', changed)
        shown['text'] = f'{round(value)}{suffix}'
        return var

    def _set_quietly(self, var, value):
        """Set a slider without sending its value to the droid."""
        self._quiet = True
        try:
            var.set(value)
        finally:
            self._quiet = False

    def _listbox(self, parent, on_activate):
        """Add a scrollable list that calls ``on_activate()`` on double-click or Enter."""
        frame = ttk.Frame(parent)
        box = tk.Listbox(frame, activestyle='none', exportselection=False, font=('Segoe UI', 10))
        bar = ttk.Scrollbar(frame, command=box.yview)
        box.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        box.pack(side='left', fill='both', expand=True)
        box.bind('<Double-Button-1>', lambda _: on_activate())
        box.bind('<Return>', lambda _: on_activate())
        frame.pack(fill='both', expand=True, pady=PAD)
        return box

    def report_callback_exception(self, kind, error, trace):
        """Log an unexpected error from a button or timer; the standalone app has no console to show it."""
        where = traceback.extract_tb(trace)[-1]
        self.log(f'Internal error: {kind.__name__}: {error} ({Path(where.filename).name}, line {where.lineno})')

    def log(self, text):
        """Add a line with the time to the log, dropping the oldest lines when it gets long."""
        self.log_box.configure(state='normal')
        self.log_box.insert('end', f'{time.strftime("%H:%M:%S")}  {text}\n')
        if int(self.log_box.index('end-1c').split('.')[0]) > 500:
            self.log_box.delete('1.0', '100.0')
        self.log_box.configure(state='disabled')
        self.log_box.see('end')

    # ---- layout -------------------------------------------------------------------------

    def _build_picker(self):
        """Build the 'Choose a droid' screen."""
        self.picker = ttk.Frame(self, padding=PAD * 4)
        ttk.Label(self.picker, text='Choose a droid', font=('Segoe UI', 18)).pack(anchor='w')
        ttk.Label(self.picker, foreground='#5c6678', text='Works with R2-D2, R2-Q5 and BB-9E. Keep the droid charged and '
                  'close by, and close the Sphero phone app.').pack(anchor='w', pady=(0, PAD * 2))
        self.droid_list = ttk.Treeview(self.picker, columns=('model', 'address'), selectmode='browse', height=8)
        for column, title, width in (('#0', 'Name', 220), ('model', 'Model', 160), ('address', 'Address', 220)):
            self.droid_list.heading(column, text=title, anchor='w')
            self.droid_list.column(column, width=width)
        self.droid_list.pack(fill='both', expand=True)
        self.droid_list.bind('<Double-Button-1>', lambda e: self._connect(self.droid_list.identify_row(e.y)))
        self.droid_list.bind('<Return>', lambda _: self._connect())
        row = ttk.Frame(self.picker)
        row.pack(fill='x', pady=(PAD * 2, 0))
        self.connect_button = ttk.Button(row, text='Connect', command=self._connect)
        self.connect_button.pack(side='left')
        self.scan_button = ttk.Button(row, text='Scan again', command=self._scan)
        self.scan_button.pack(side='left', padx=PAD)
        self.status = ttk.Label(row)
        self.status.pack(side='left', padx=PAD)

    def _build_control(self, name):
        """Build the control screen with only what this model supports."""
        self.heading = 0
        self.path = []
        self.effect_step = 0
        self.control = ttk.Frame(self)
        self.control.pack(fill='both', expand=True)
        bar = ttk.Frame(self.control, padding=PAD)
        bar.pack(fill='x')
        ttk.Label(bar, text=f'{self.model.toy_type.display_name}  ·  {name}', font=('Segoe UI', 12)).pack(side='left')
        ttk.Button(bar, text='Disconnect', command=self._disconnect).pack(side='left', padx=PAD * 2)
        tk.Button(bar, text='STOP (Esc)', command=self._stop, bg='#c62828', fg='white', activebackground='#8e1c1c',
                  activeforeground='white', font=('Segoe UI', 10, 'bold'), padx=14).pack(side='right')
        self.battery = ttk.Label(bar)
        self.battery.pack(side='right', padx=PAD * 2)

        self.tabs = ttk.Notebook(self.control)
        self.tabs.pack(fill='both', expand=True, padx=PAD)
        sounds = [('Sounds', self._build_sounds)] if has_audio(self.model) else []
        for title, build in (('Drive', self._build_drive), ('Lights', self._build_lights), *sounds,
                             ('Animations', self._build_animations), ('Sensors', self._build_sensors),
                             ('System', self._build_system), ('All commands', self._build_commands)):
            frame = ttk.Frame(self.tabs, padding=PAD * 2)
            self.tabs.add(frame, text=title)
            build(frame)
        self.drive_tab = self.tabs.tabs()[0]
        self.tabs.bind('<<NotebookTabChanged>>', lambda _: self._tab_changed())

    def _build_log(self):
        """Build the log at the bottom of the window."""
        frame = ttk.LabelFrame(self, text='Log', padding=PAD)
        frame.pack(side='bottom', fill='x', padx=PAD, pady=PAD)
        self.log_box = tk.Text(frame, height=7, state='disabled', wrap='word', font=('Consolas', 9))
        bar = ttk.Scrollbar(frame, command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        self.log_box.pack(fill='x')

    def _build_drive(self, tab):
        """Build the Drive tab: joystick, aiming, driving options, dome, legs and timed moves."""
        left = ttk.Frame(tab)
        left.pack(side='left', anchor='n', padx=(0, PAD * 3))
        self.joystick = Joystick(left, self._joystick_move, self.droid.halt)
        self.joystick.pack()
        self.heading_label = ttk.Label(left, text='Heading 0°')
        self.heading_label.pack()
        ttk.Label(left, foreground='#5c6678', justify='center', text='Drag to drive, or use the keyboard:\n'
                  'W/S or ↑/↓  forward and reverse\nA/D or ←/→  turn').pack(pady=PAD)
        turn = ttk.Frame(left)
        turn.pack(pady=PAD)
        for angle in (-90, -15, 15, 90):
            ttk.Button(turn, text=f'{angle:+}°', command=lambda a=angle: self._turn(a), width=6).pack(side='left', padx=1)
        ttk.Button(left, text='Set current direction as 0°', command=self._reset_aim).pack(fill='x')
        self.pad_label = ttk.Label(left, foreground='#5c6678', justify='center')
        self.pad_label.pack(pady=PAD)
        self._show_pad()

        right = ttk.Frame(tab)
        right.pack(side='left', fill='both', expand=True)
        box = ttk.LabelFrame(right, text='Driving', padding=PAD)
        box.pack(fill='x')
        self.max_speed = self._slider(box, 'Maximum speed', 0, 255, 100)
        self.turbo = self._check(box, 'Turbo', lambda _: None)
        if has_legs(self.model):
            self._check(box, 'Lower the third leg automatically before driving',
                        lambda on: setattr(self.droid, 'auto_tripod', on), self.droid.auto_tripod)
        self._check(box, 'Stabilization', self.droid.set_stabilization, True)

        if 'AIMING' in self.model.LEDs.__members__:
            self._check(box, 'Aiming light (marks the back of the droid)',
                        lambda on: self.brightness['AIMING'].set(255 * on))

        if has_dome(self.model):
            self._build_dome(right)
        if has_legs(self.model):
            self._build_legs(right)
        self._build_timed_moves(right)

    def _build_dome(self, right):
        """Add the dome angle slider."""
        box = ttk.LabelFrame(right, text='Dome', padding=PAD)
        box.pack(fill='x', pady=(PAD, 0))
        self.dome = self._slider(box, 'Angle', DOME_MIN, DOME_MAX, 0, self.droid.set_dome, '°')
        ttk.Button(box, text='Center', command=lambda: self.dome.set(0)).pack(anchor='e')

    def _build_legs(self, right):
        """Add the stance and waddle buttons."""
        box = ttk.LabelFrame(right, text='Legs', padding=PAD)
        box.pack(fill='x', pady=(PAD, 0))
        for text, action in (('Three legs', R2LegActions.THREE_LEGS), ('Two legs', R2LegActions.TWO_LEGS),
                             ('Waddle', R2LegActions.WADDLE), ('Stop legs', R2LegActions.STOP)):
            ttk.Button(box, text=text, command=lambda a=action: self.droid.leg_action(a)).pack(side='left', expand=True, fill='x')

    def _build_timed_moves(self, right):
        """Add the controls for rolling or running the motors for a set time."""
        box = ttk.LabelFrame(right, text='Timed moves', padding=PAD)
        box.pack(fill='x', pady=PAD)
        self.timed = {}

        def fields(row, specs):
            """Add number fields to a row and register them in ``self.timed`` with their limits."""
            for name, low, high, value in specs:
                ttk.Label(row, text=name).pack(side='left', padx=(PAD, 2))
                spin = ttk.Spinbox(row, from_=low, to=high, width=5)
                spin.set(value)
                spin.pack(side='left')
                self.timed[name] = spin, low, high

        row = ttk.Frame(box)
        row.pack(fill='x', pady=2)
        fields(row, (('Heading', 0, 359, 0), ('Speed', -255, 255, 80), ('Seconds', .1, 60, 2)))
        ttk.Button(row, text='Roll', command=self._timed_roll).pack(side='right')
        row = ttk.Frame(box)
        row.pack(fill='x', pady=2)
        fields(row, (('Left motor', -255, 255, 80), ('Right motor', -255, 255, 80)))
        ttk.Button(row, text='Run motors', command=self._timed_raw).pack(side='right')

    def _build_lights(self, tab):
        """Build the Lights tab from the lights this model has."""
        self.colors = {}
        leds = [led.name for led in self.model.LEDs]
        for name in (led.removesuffix('_RED') for led in leds if led.endswith('_RED')):
            box = ttk.LabelFrame(tab, text=f'{friendly(name)} light', padding=PAD)
            box.pack(fill='x', pady=(0, PAD))
            swatch = tk.Label(box, width=10, bg='#000000', relief='solid', borderwidth=1)
            swatch.pack(side='left', fill='y', padx=PAD)
            buttons = ttk.Frame(box)
            buttons.pack(side='left')
            self.colors[name] = {'rgb': (0, 0, 0), 'swatch': swatch}
            ttk.Button(buttons, text='Choose color…', command=lambda n=name: self._pick_color(n)).pack(side='left')
            for label, rgb in (('Red', (255, 0, 0)), ('Green', (0, 255, 0)), ('Blue', (0, 0, 255)),
                               ('White', (255, 255, 255)), ('Off', (0, 0, 0))):
                ttk.Button(buttons, text=label, command=lambda n=name, c=rgb: self._choose_color(n, c), width=7).pack(side='left')

        box = ttk.LabelFrame(tab, text='Brightness', padding=PAD)
        box.pack(fill='x')
        self.brightness = {
            name: self._slider(box, friendly(name), 0, 255, 0, lambda v, n=name: self.droid.set_leds(**{n: v}))
            for name in leds if not name.endswith(('_RED', '_GREEN', '_BLUE'))}

        box = ttk.LabelFrame(tab, text='Color effects', padding=PAD)
        box.pack(fill='x', pady=PAD)
        self.effect = tk.StringVar(value='None')
        alternate = ['Alternate'] if len(self.colors) > 1 else []
        for name in ('None', 'Blink', *alternate, 'Fade', 'Rainbow'):
            ttk.Radiobutton(box, text=name, value=name, variable=self.effect,
                            command=self._effect_changed).pack(side='left', padx=PAD)
        row = ttk.Frame(tab)
        row.pack(fill='x')
        ttk.Button(row, text='Run built-in idle light animation', command=self._idle_leds).pack(side='left')
        ttk.Button(row, text='All lights off', command=self._lights_off).pack(side='left', padx=PAD)

    def _build_sounds(self, tab):
        """Build the Sounds tab: filter, sound list, playback buttons and volume."""
        row = ttk.Frame(tab)
        row.pack(fill='x')
        groups = dict.fromkeys(sound.name.partition('_')[0] for sound in self.model.Audio)
        ttk.Label(row, text='Droid').pack(side='left')
        self.sound_droid = ttk.Combobox(row, state='readonly', width=8, values=['All', *groups])
        self.sound_droid.set('R2')
        self.sound_droid.pack(side='left', padx=PAD)
        self.sound_droid.bind('<<ComboboxSelected>>', lambda _: self._filter_sounds())
        ttk.Label(row, text='Search').pack(side='left')
        self.sound_search = tk.StringVar()
        self.sound_search.trace_add('write', lambda *_: self._filter_sounds())
        ttk.Entry(row, textvariable=self.sound_search).pack(side='left', fill='x', expand=True, padx=PAD)
        self.sound_mode = ttk.Combobox(row, state='readonly', width=24,
                                       values=['Interrupt current sound', 'Only if silent', 'After current sound'])
        self.sound_mode.current(0)
        self.sound_mode.pack(side='left')

        self.sound_list = self._listbox(tab, self._play_sound)
        self._filter_sounds()
        row = ttk.Frame(tab)
        row.pack(fill='x')
        ttk.Button(row, text='Play', command=self._play_sound).pack(side='left')
        ttk.Button(row, text='Random', command=self._play_random).pack(side='left', padx=PAD)
        ttk.Button(row, text='Stop sound', command=self.droid.stop_sound).pack(side='left')
        self.volume = self._slider(tab, 'Volume', 0, 255, 128, self.droid.set_volume)

    def _build_animations(self, tab):
        """Build the Animations tab."""
        ttk.Label(tab, text='Animations can move the droid as well as its lights. Give the droid room to move.').pack(anchor='w')
        self.animations = list(self.model.Animations)
        self.animation_list = self._listbox(tab, self._play_animation)
        self.animation_list.insert('end', *(friendly(a.name) for a in self.animations))
        row = ttk.Frame(tab)
        row.pack(fill='x')
        ttk.Button(row, text='Play', command=self._play_animation).pack(side='left')
        ttk.Button(row, text='Stop animation', command=self.droid.stop_animation).pack(side='left', padx=PAD)
        self._check(tab, 'Idle animations (the droid moves by itself)', self.droid.set_idle_animations)
        self._check(tab, 'Trophy mode', self.droid.set_trophy_mode)

    def _build_sensors(self, tab):
        """Build the Sensors tab: live values, path map and event settings."""
        left = ttk.Frame(tab)
        left.pack(side='left', fill='both', expand=True)
        row = ttk.Frame(left)
        row.pack(fill='x')
        streaming = ttk.Frame(row)
        streaming.pack(side='left')
        self.streaming = self._check(streaming, 'Stream sensors', self.droid.set_streaming)
        ttk.Button(row, text='Reset location', command=self._reset_locator).pack(side='right')
        self.sensor_table = ttk.Treeview(left, columns=('value',), height=8)
        self.sensor_table.heading('#0', text='Sensor', anchor='w')
        self.sensor_table.heading('value', text='Value', anchor='w')
        self.sensor_table.column('#0', width=130, stretch=False)
        self.sensor_table.pack(fill='both', expand=True, pady=PAD)
        for name, unit in (('attitude', '°'), ('accelerometer', 'g'), ('gyroscope', '°/s'), ('locator', 'cm'),
                           ('velocity', 'cm/s'), ('speed', ''), ('r2_head_angle', '°'), ('quaternion', ''),
                           ('accel_one', ''), ('core_time', '')):
            if name not in self.model.sensors and name not in self.model.extended_sensors:
                continue
            label = 'Dome angle' if name == 'r2_head_angle' else friendly(name)
            self.sensor_table.insert('', 'end', iid=name, text=f'{label} ({unit})' if unit else label, values=('–',))

        right = ttk.Frame(tab)
        right.pack(side='left', fill='y', padx=(PAD * 2, 0))
        ttk.Label(right, text='Path travelled').pack(anchor='w')
        self.path_canvas = tk.Canvas(right, width=260, height=220, bg='#eef1f6', highlightthickness=0)
        self.path_canvas.pack()
        self.path_label = ttk.Label(right, text='x 0 cm, y 0 cm')
        self.path_label.pack(anchor='w')
        box = ttk.LabelFrame(right, text='Report in the log', padding=PAD)
        box.pack(fill='x', pady=PAD)
        self.collisions = self._check(box, 'Collisions', lambda _: self._send_collisions(), True)
        self.collision_level = self._slider(box, 'Threshold', 10, 255, 90, lambda _: self._send_collisions())
        self.activity = [self._check(box, text, lambda _: self._send_activity())
                         for text in ('Gyro limit', 'Gyro activity', 'Accelerometer activity')]

    def _build_system(self, tab):
        """Build the System tab: droid information, power and renaming."""
        left = ttk.Frame(tab)
        left.pack(side='left', fill='both', expand=True)
        ttk.Button(left, text='Read droid information', command=self.droid.read_info).pack(anchor='w')
        self.info_table = ttk.Treeview(left, columns=('value',))
        self.info_table.heading('#0', text='Property', anchor='w')
        self.info_table.heading('value', text='Value', anchor='w')
        self.info_table.column('#0', width=160, stretch=False)
        self.info_table.pack(fill='both', expand=True, pady=PAD)

        right = ttk.Frame(tab)
        right.pack(side='left', fill='y', padx=(PAD * 2, 0))
        box = ttk.LabelFrame(right, text='Power', padding=PAD)
        box.pack(fill='x')
        self._check(box, 'Keep the droid awake', lambda on: setattr(self.droid, 'keep_awake', on),
                    self.droid.keep_awake)
        self._check(box, 'Sleep when disconnecting', lambda _: None, var=self.sleep_on_exit)
        ttk.Button(box, text='Wake', command=self.droid.wake).pack(fill='x')
        ttk.Button(box, text='Sleep', command=self.droid.sleep).pack(fill='x')
        ttk.Button(box, text='Deep sleep…', command=self._deep_sleep).pack(fill='x')
        box = ttk.LabelFrame(right, text='Bluetooth name', padding=PAD)
        box.pack(fill='x', pady=PAD)
        self.new_name = ttk.Entry(box)
        self.new_name.insert(0, self.model.toy_type.prefix)
        self.new_name.pack(fill='x')
        ttk.Button(box, text='Rename…', command=self._rename).pack(fill='x', pady=(PAD, 0))

    def _build_commands(self, tab):
        """Build the All commands tab, which can run any spherov2 command."""
        ttk.Label(tab, wraplength=740, justify='left', text=(
            f'Every spherov2 command for {self.model.toy_type.display_name}. Enter arguments as Python values separated by commas, '
            "for example 45.0 or 2, 1, [100] or b'text'. These go to the droid as typed, without safety checks."
        )).pack(anchor='w')
        self.commands = toy_commands(self.model)
        self.command_list = self._listbox(tab, lambda: self.command_args.focus_set())
        self.command_list.insert('end', *(f'{name}({args})' for name, args in self.commands.items()))
        row = ttk.Frame(tab)
        row.pack(fill='x')
        ttk.Label(row, text='Arguments').pack(side='left')
        self.command_args = ttk.Entry(row)
        self.command_args.pack(side='left', fill='x', expand=True, padx=PAD)
        self.command_args.bind('<Return>', lambda _: self._run_command())
        ttk.Button(row, text='Run', command=self._run_command).pack(side='left')

    # ---- connection ---------------------------------------------------------------------

    def _scan(self):
        """Start a scan for droids."""
        self._set_state('scanning')
        self.droid.scan()

    def _connect(self, row=None):
        """Connect to the droid in list row ``row``, or to the selected one."""
        selected = self.droid_list.selection() if row is None else (row,)
        if self.state_name == 'disconnected' and selected and selected[0]:
            found = self.toys[int(selected[0])]
            self.model, self.droid_name = type(found), found.name
            self._set_state('connecting')
            self.droid.connect(found)

    def _disconnect(self):
        """Disconnect, following the 'Sleep when disconnecting' setting."""
        self.droid.disconnect(self.sleep_on_exit.get())

    def _set_state(self, state):
        """Show the screen, buttons and status text for a connection state."""
        self.state_name = state
        if state == 'connected':
            self.picker.pack_forget()
            self._build_control(self.droid_name)
            self.title(f'{self.droid_name} – DroidsApp')
            self.droid.read_battery()
            return
        self._show_picker()
        idle = state == 'disconnected'
        self.status['text'] = {'scanning': 'Scanning…', 'connecting': f'Connecting to {self.model and self.droid_name}…',
                               'disconnected': '' if self.toys else 'No droid found'}[state]
        self.scan_button['state'] = 'normal' if idle else 'disabled'
        self.connect_button['state'] = 'normal' if idle and self.toys else 'disabled'

    def _show_picker(self):
        """Remove the control screen, if any, and show the selection screen."""
        if self.control:
            self.keys.clear()
            self.control.destroy()
            self.control = None
        self.title('DroidsApp' + (' (simulated droids)' if self.simulated else ''))
        self.picker.pack(fill='both', expand=True)

    def _close(self):
        """Stop and disconnect the droid, then close the window."""
        self.withdraw()
        self.update_idletasks()
        if not self.droid.shutdown(self.sleep_on_exit.get()):
            os._exit(0)  # a Bluetooth call is stuck; its threads would keep the process alive
        for timer in self.tk.splitlist(self.tk.call('after', 'info')):
            self.after_cancel(timer)
        self.destroy()

    # ---- events from the droid ----------------------------------------------------------

    def _poll(self):
        """Pass events from the droid's threads to the ``_on_...`` methods; runs every 50 ms."""
        latest = {}
        while not self.events.empty():
            kind, payload = self.events.get()
            if kind in ('sensors', 'info', 'volume', 'battery') and not self.control:
                continue  # arrived after disconnecting
            if kind in ('sensors', 'info'):
                latest[kind] = payload
            else:
                getattr(self, f'_on_{kind}')(payload)
        for kind, payload in latest.items() if self.control else ():
            getattr(self, f'_on_{kind}')(payload)
        self.after(50, self._poll)

    def _on_log(self, text):
        """Show a log line from the controller."""
        self.log(text)

    def _on_state(self, state):
        """React to connecting or disconnecting."""
        self._set_state(state)

    def _on_toys(self, toys):
        """List the droids a scan found and select the first."""
        self.toys = toys
        self.droid_list.delete(*self.droid_list.get_children())
        for i, toy in enumerate(toys):
            self.droid_list.insert('', 'end', iid=str(i), text=toy.name,
                                   values=(toy.toy_type.display_name, toy.address))
        if toys:
            self.droid_list.selection_set('0')
            self.droid_list.focus('0')
            self.droid_list.focus_set()
            self.log(f'Found {len(toys)} droid(s)')
        else:
            self.log('No droid found. Check that Bluetooth is on, the droid is charged and close by, '
                     'and the Sphero phone app is not connected to it.')
        self._set_state('disconnected')

    def _on_event(self, event):
        """Log a droid event, limiting the frequent activity ones to one a second."""
        name, *args = event
        now = time.monotonic()
        if now - self._log_times.get(name, 0) < 1 and name.endswith('activity'):
            return
        self._log_times[name] = now
        if name == 'Collision':
            hit = args[0]
            detail = f'power x {hit.power_x}, y {hit.power_y}, speed {hit.speed}'
        else:
            detail = ', '.join(friendly(a.name) if hasattr(a, 'name') else str(a) for a in args)
        self.log(f'{name}: {detail}' if detail else name)
        if name.startswith('Battery'):
            self.droid.read_battery()

    def _on_volume(self, volume):
        """Move the volume slider to the droid's actual volume."""
        self._set_quietly(self.volume, volume)

    def _on_battery(self, payload):
        """Show the battery voltage, state and estimated percent."""
        volts, state, percent = payload
        text = f'{volts:.2f} V, {friendly(state).lower()}'
        self.battery['text'] = f'Battery {text}' if percent is None else f'Battery approx. {percent}% ({text})'

    def _on_info(self, info):
        """Update the droid information table."""
        for name, value in info.items():
            if self.info_table.exists(name):
                self.info_table.item(name, values=(value,))
            else:
                self.info_table.insert('', 'end', iid=name, text=name, values=(value,))

    def _on_sensors(self, data):
        """Update the sensor table and extend the path map."""
        for name, parts in data.items():
            if self.sensor_table.exists(name):
                value = '   '.join(f'{v:.2f}' if len(parts) == 1 else f'{p} {v:.2f}' for p, v in parts.items())
                self.sensor_table.item(name, values=(value,))
        if 'locator' in data:
            point = data['locator']['x'], data['locator']['y']
            if not self.path or math.dist(point, self.path[-1]) >= 1:
                self.path = [*self.path[-999:], point]
                self._draw_path()
            self.path_label['text'] = f'x {point[0]:.0f} cm, y {point[1]:.0f} cm'

    def _draw_path(self):
        """Redraw the path map, scaled to fit the whole path."""
        canvas = self.path_canvas
        canvas.delete('all')
        w, h = int(canvas['width']), int(canvas['height'])
        reach = max(50, *(max(abs(x), abs(y)) for x, y in self.path))
        scale = (min(w, h) / 2 - 12) / reach
        points = [(w / 2 + x * scale, h / 2 - y * scale) for x, y in self.path]
        canvas.create_line(w / 2, 0, w / 2, h, fill='#c9d0dc')
        canvas.create_line(0, h / 2, w, h / 2, fill='#c9d0dc')
        canvas.create_text(4, h - 4, anchor='sw', text=f'±{reach:.0f} cm', fill='#5c6678')
        if len(points) > 1:
            canvas.create_line(*points, fill='#2b5cb8', width=2)
        x, y = points[-1]
        canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill='#e07a1f', outline='')

    def _poll_battery(self):
        """Read the battery once a minute while connected."""
        if self.state_name == 'connected':
            self.droid.read_battery()
        self.after(BATTERY_POLL_MS, self._poll_battery)

    # ---- driving ------------------------------------------------------------------------

    def _show_heading(self, heading):
        """Store the heading and show it on the joystick and its label."""
        self.heading = heading % 360
        self.joystick.show_heading(self.heading)
        self.heading_label['text'] = f'Heading {round(self.heading)}°'

    def _joystick_move(self, heading, amount):
        """Drive in the joystick's direction, with its distance scaled by the maximum speed."""
        if heading is not None:
            self._show_heading(heading)
        self.droid.drive(amount * self.max_speed.get(), self.heading, self.turbo.get())

    def _turn(self, angle):
        """Turn on the spot by ``angle`` degrees."""
        self._show_heading(self.heading + angle)
        self.droid.drive(0, self.heading, duration=1)

    def _reset_aim(self):
        """Make the droid's current direction heading 0."""
        self.droid.reset_aim()
        self._show_heading(0)

    def _stop(self):
        """Emergency stop, from the red button or Esc."""
        if not self.control:
            return
        self.effect.set('None')
        self.keys.clear()
        self.pad_ready = self.pad_driving = False
        self.joystick.release()
        self.droid.emergency_stop()

    def _release_controls(self):
        """Let go of the joystick, controller and all keys, stopping the droid if it was being driven."""
        if not self.control:
            return
        self.joystick.release()
        if self.keys or self.pad_driving:
            self.keys.clear()
            self.droid.halt()
        self.pad_ready = self.pad_driving = False

    def _tab_changed(self):
        """Stop driving when the tab changes."""
        self._release_controls()
        if self.tabs.select() == self.drive_tab:
            self.joystick.focus_set()  # otherwise the arrow keys would switch tabs

    def _has_focus(self):
        """True while this window, not a dialog or another program, has the keyboard focus."""
        focus = self.tk.call('focus')
        return bool(focus) and self.tk.call('winfo', 'toplevel', focus) == self._w

    def _focus_out(self):
        """Stop driving when another window takes the keyboard focus."""
        if not self._has_focus():  # key releases would be missed
            self._release_controls()

    def _key_down(self, event):
        """Remember a pressed drive key, unless the user is typing or on another tab."""
        key = DRIVE_KEYS.get(event.keysym.lower())
        typing = isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Listbox))
        if key and not typing and self.control and self.tabs.select() == self.drive_tab and self.droid.connected:
            self.keys.add(key)

    def _key_up(self, event):
        """Forget a released drive key, and stop when none are left."""
        key = DRIVE_KEYS.get(event.keysym.lower())
        if key in self.keys:
            self.keys.remove(key)
            if not self.keys:
                self.droid.halt()

    def _tick(self):
        """Drive according to the keys held down or the controller; runs every 100 ms."""
        if self.control and self.keys and not self.joystick.active:
            turn = ('right' in self.keys) - ('left' in self.keys)
            direction = ('up' in self.keys) - ('down' in self.keys)
            if turn:
                self._show_heading(self.heading + turn * TURN_PER_TICK)
            self.droid.drive(direction * self.max_speed.get(), self.heading, self.turbo.get())
        elif self.control and self.pad_driving and not self.joystick.active:
            pad = self.pad_state
            self._show_heading(self.heading + pad.turn * TURN_PER_TICK)
            self.droid.drive(pad.drive * self.max_speed.get(), self.heading, pad.turbo or self.turbo.get())
        if self.control and self.pad_ready and self.pad_state.dome and has_dome(self.model):
            angle = self.dome.get() + self.pad_state.dome * DOME_PER_TICK
            self.dome.set(max(DOME_MIN, min(DOME_MAX, angle)))
        self.after(TICK_MS, self._tick)

    # ---- Xbox controller ----------------------------------------------------------------

    def _pad_tick(self):
        """Read the controller, start or stop driving with it and run newly pressed buttons; runs every 30 ms."""
        before, pad = self.pad_state, self.pad.poll()
        self.pad_state = pad
        if (before is None) != (pad is None):
            self.log('Controller connected' if pad else 'Controller disconnected')
            self._show_pad()
        pressed = pad.buttons & ~(before.buttons if before else 0) if pad else 0
        if self.control and pressed & gamepad.B:  # stopping works even while another window is in front
            self._stop()
        elif not pad or not self.control or not self._has_focus():
            if self.pad_driving:
                self.droid.halt()
            self.pad_ready = self.pad_driving = False
        else:
            if not (pad.drive or pad.turn or pad.dome):
                self.pad_ready = True
            moving = self.pad_ready and bool(pad.drive or pad.turn)
            if self.pad_driving and not moving:
                self.droid.halt()
            self.pad_driving = moving
            self._pad_buttons(pressed)
        self.after(PAD_POLL_MS, self._pad_tick)

    def _pad_buttons(self, pressed):
        """Run the actions of the buttons that were just pressed."""
        if pressed & gamepad.A:
            if has_audio(self.model):
                self._play_random()
            else:
                self._random_animation()
        if pressed & gamepad.X:
            self.effect.set('None')
            self.pad_color = (self.pad_color + 1) % len(PAD_COLORS)
            for name in self.colors:
                self._choose_color(name, PAD_COLORS[self.pad_color])
        if pressed & gamepad.Y:
            self._random_animation()
        if pressed & (gamepad.LEFT | gamepad.RIGHT):
            step = SPEED_STEP if pressed & gamepad.RIGHT else -SPEED_STEP
            self.max_speed.set(max(SPEED_STEP, min(255, self.max_speed.get() + step)))
        if pressed & (gamepad.UP | gamepad.DOWN) and has_legs(self.model):
            self.pad_ready = self.pad_driving = False  # a held stick would lower the leg again
            self.droid.leg_action(R2LegActions.TWO_LEGS if pressed & gamepad.UP else R2LegActions.THREE_LEGS)
        if pressed & gamepad.START:
            self._reset_aim()

    def _show_pad(self):
        """Show on the Drive tab whether a controller is connected."""
        if self.control:
            self.pad_label['text'] = ('Xbox controller connected:\nleft stick drives, B stops' if self.pad_state
                                      else 'No Xbox controller')

    def _timed_values(self, *names):
        """Return the named timed-move fields as numbers, or None after showing an error."""
        values = []
        for name in names:
            spin, low, high = self.timed[name]
            try:
                value = float(spin.get())
            except ValueError:
                value = math.nan
            if not low <= value <= high:
                messagebox.showerror('Invalid value', f'{name} must be a number from {low} to {high}.')
                return None
            values.append(value)
        return values

    def _timed_roll(self):
        """Roll with the heading, speed and time entered."""
        if values := self._timed_values('Heading', 'Speed', 'Seconds'):
            heading, speed, seconds = values
            self._show_heading(heading)
            self.droid.drive(speed, heading, self.turbo.get(), seconds)

    def _timed_raw(self):
        """Run the motors with the power and time entered."""
        if values := self._timed_values('Left motor', 'Right motor', 'Seconds'):
            self.droid.raw_motors(*values)

    # ---- lights -------------------------------------------------------------------------

    def _send_color(self, name, rgb):
        """Send an RGB color to a light, such as FRONT or BODY."""
        self.droid.set_leds(**{f'{name}_{c}': v for c, v in zip(('RED', 'GREEN', 'BLUE'), rgb)})

    def _choose_color(self, name, rgb):
        """Set a light's color and remember it for the swatch and the effects."""
        self.colors[name]['rgb'] = rgb
        self.colors[name]['swatch']['bg'] = '#%02x%02x%02x' % rgb
        self._send_color(name, rgb)

    def _pick_color(self, name):
        """Choose a light's color in the system color dialog."""
        rgb, _ = colorchooser.askcolor(self.colors[name]['swatch']['bg'], parent=self)
        if rgb and self.control:  # the droid may have disconnected meanwhile
            self._choose_color(name, tuple(map(int, rgb)))

    def _effect_changed(self):
        """Restart the effect, or restore the chosen colors when it is switched off."""
        self.effect_step = 0
        if self.effect.get() == 'None':
            for name, color in self.colors.items():
                self._send_color(name, color['rgb'])

    def _effect_tick(self):
        """Send the next step of the selected color effect; runs every 300 ms."""
        effect = self.effect.get() if self.control else 'None'
        if effect != 'None':
            step = self.effect_step = self.effect_step + 1
            for i, (name, color) in enumerate(self.colors.items()):
                if effect == 'Rainbow':
                    rgb = tuple(round(c * 255) for c in colorsys.hsv_to_rgb(step % 20 / 20, 1, 1))
                else:
                    base = color['rgb'] if any(color['rgb']) else (255, 255, 255)
                    level = {'Blink': step % 2, 'Alternate': (step + i) % 2,
                             'Fade': (1 - math.cos(step * math.pi / 6)) / 2}[effect]
                    rgb = tuple(round(c * level) for c in base)
                self._send_color(name, rgb)
        self.after(300, self._effect_tick)

    def _idle_leds(self):
        """Run the droid's built-in light animation instead of an app effect."""
        self.effect.set('None')
        self.droid.start_idle_leds()

    def _lights_off(self):
        """Switch off every light and effect."""
        self.effect.set('None')
        for name in self.colors:
            self._choose_color(name, (0, 0, 0))
        for level in self.brightness.values():
            level.set(0)

    # ---- sounds and animations ----------------------------------------------------------

    def _filter_sounds(self):
        """List the sounds that match the chosen droid and search text."""
        droid, text = self.sound_droid.get(), self.sound_search.get().lower()
        self.sounds = [s for s in self.model.Audio if (droid == 'All' or s.name.startswith(droid + '_'))
                       and text in friendly(s.name).lower()]
        self.sound_list.delete(0, 'end')
        self.sound_list.insert('end', *(friendly(s.name) for s in self.sounds))

    def _play_sound(self):
        """Play the selected sound."""
        if selected := self.sound_list.curselection():
            self.droid.play_sound(self.sounds[selected[0]], AudioPlaybackModes(self.sound_mode.current()))

    def _play_random(self):
        """Select and play a random sound from the filtered list."""
        if self.sounds:
            index = random.randrange(len(self.sounds))
            self.sound_list.selection_clear(0, 'end')
            self.sound_list.selection_set(index)
            self.sound_list.see(index)
            self._play_sound()

    def _play_animation(self):
        """Play the selected animation."""
        if selected := self.animation_list.curselection():
            self.effect.set('None')
            self.droid.play_animation(self.animations[selected[0]])

    def _random_animation(self):
        """Select and play a random animation."""
        index = random.randrange(len(self.animations))
        self.animation_list.selection_clear(0, 'end')
        self.animation_list.selection_set(index)
        self.animation_list.see(index)
        self.pad_ready = self.pad_driving = False  # a held stick would interrupt it
        self._play_animation()

    # ---- sensors and system -------------------------------------------------------------

    def _reset_locator(self):
        """Reset the droid's position and clear the path map."""
        self.droid.reset_locator()
        self.path = []
        self.path_canvas.delete('all')

    def _send_collisions(self):
        """Send the collision settings to the droid."""
        self.droid.set_collisions(self.collisions.get(), self.collision_level.get())

    def _send_activity(self):
        """Send the gyro and accelerometer event settings to the droid."""
        self.droid.set_activity_events(*(v.get() for v in self.activity))

    def _deep_sleep(self):
        """Ask for confirmation, then put the droid in deep sleep."""
        if messagebox.askokcancel('Deep sleep', RISKY_COMMANDS['enter_deep_sleep'], icon='warning'):
            self.droid.deep_sleep()

    def _rename(self):
        """Ask for confirmation, then rename the droid."""
        name = self.new_name.get().strip()
        if messagebox.askokcancel('Rename', f'Change the Bluetooth name of the droid to {name}?'):
            try:
                self.droid.rename(name)
            except ValueError as e:
                messagebox.showerror('Rename', str(e))

    def _run_command(self):
        """Run the selected command with the arguments entered, confirming risky ones first."""
        selected = self.command_list.curselection()
        if not selected or not self.droid.connected:
            return
        name = list(self.commands)[selected[0]]
        text = self.command_args.get().strip()
        try:
            args = ast.literal_eval(f'({text},)') if text else ()
        except (ValueError, SyntaxError):
            messagebox.showerror('Arguments', 'Enter Python values separated by commas.')
            return
        if name in RISKY_COMMANDS and not messagebox.askokcancel(name, RISKY_COMMANDS[name], icon='warning'):
            return
        self.droid.call(name, args)


def run(simulate=False):
    """Open the app with real Bluetooth or, if ``simulate`` is set, with simulated droids."""
    if simulate:
        from droidsapp.simulator import SimTransport as Transport
    else:
        from droidsapp.transport import BleTransport as Transport
    App(Transport(), simulate).mainloop()
