"""Single-model editor. The four handles are demand levels, not the comparison chart's z shares."""
from __future__ import annotations

import math
import tkinter as tk

import radar_chart as radar
import score_overview
import ui_theme as theme


class ScoreRadar(tk.Canvas):
    """Drag along the pressed spoke, even when the pointer strays onto another one."""

    def __init__(self, parent, select, edit):
        super().__init__(parent, background=theme.CARD, width=1, height=1, highlightthickness=0)
        self.select_axis = select
        self.edit = edit
        self.axes = (*radar.ABILITY_AXES, 'economy')
        self.levels = {}
        self.selected = self.drag = None
        self.handles = {}
        self.enabled = True
        self.bind('<Configure>', self.draw)
        self.bind('<ButtonPress-1>', self.press)
        self.bind('<B1-Motion>', self.motion)
        self.bind('<ButtonRelease-1>', self.release)
        self.bind('<Motion>', self.hover)

    def display(self, levels, economy, selected, pending):
        self.levels, self.economy = levels, economy
        self.selected, self.pending = selected, pending
        self.draw()

    def draw(self, _event=None):
        self.delete('all')
        self.handles = {}
        if not self.levels:
            return
        k = theme.px
        w, h = self.winfo_width(), self.winfo_height()
        self.radius = max(1, min((h - k(100)) / 1.81, (w - k(180)) / 1.91))
        self.cx, self.cy = w / 2, h / 2 + self.radius * .095
        ring = lambda fraction: radar.ring(self.cx, self.cy, self.radius * fraction)
        for level in (4, 3, 2, 1):
            self.create_polygon(ring(level / 4), fill=theme.BG if level == 4 else '', outline=theme.BORDER)
        ends = ring(1)
        for key, end in zip(self.axes, ends):
            self.create_line(self.cx, self.cy, *end, fill=theme.FAINT if key == self.selected else theme.BORDER)
        values = [radar.clamp((self.levels.get(key) or 0) / 4) for key in radar.ABILITY_AXES]
        points = radar.polygon([*values, self.economy or 0], self.cx, self.cy, self.radius)
        self.create_polygon(points, fill='#E0E5FF', outline=theme.ACCENT, width=k(2), joinstyle='round')
        for i, ((key, title, _), (x, y), (ex, ey)) in enumerate(zip(radar.DNA_AXES, points, ends)):
            locked = key == 'economy'
            active = key == self.selected
            ink = theme.MUTED if locked else theme.ACCENT if active or key in self.pending else theme.TEXT
            if not locked:
                self.handles[key] = (x, y)
            self.create_line(self.cx, self.cy, x, y, fill='#A5B4FC' if active else '#C7D2FE')
            value = self.economy if locked else self.levels.get(key)
            label = f'{value:.0%}' if locked and value is not None else score_overview.level_text(value)
            if active:
                r = k(10)
                self.create_oval(x-r, y-r, x+r, y+r, fill=theme.SELECTED, outline='')
            r = k(4 if locked else 6)
            self.create_oval(x-r, y-r, x+r, y+r, fill=theme.MUTED if locked else theme.ACCENT if active else theme.CARD,
                             outline=theme.CARD if locked else theme.ACCENT, width=k(2))
            # Keep labels clear of the points and clickable even for a missing or zero score at the centre.
            dx, dy = ((0, -24), (43, 0), (18, 25), (-18, 25), (-44, 0))[i]
            lx, ly = ex + k(dx), ey + k(dy)
            tag = 'axis:' + key
            self.create_text(lx, ly-k(9), text=title, font=(theme.FONT, 9), fill=ink, tags=tag)
            self.create_text(lx, ly+k(9), text=label, font=(theme.FONT, 10, 'bold'), fill=ink, tags=tag)

    def hit(self, event):
        if not self.enabled or not self.handles:
            return None
        for tag in self.gettags('current'):
            if tag.startswith('axis:'):
                axis = tag.partition(':')[2]
                return axis if axis in self.handles else None
        nearby = [(math.hypot(event.x-x, event.y-y), key) for key, (x, y) in self.handles.items()]
        distance, key = min(nearby, key=lambda pair: (pair[0], pair[1] != self.selected))
        return key if distance <= theme.px(13) else None

    def hover(self, event):
        self.configure(cursor='hand2' if self.hit(event) else '')

    def press(self, event):
        self.drag = None
        key = self.hit(event)
        if key:
            self.select_axis(key)
            self.drag = (key, event.x, event.y)
            self.previous = self.pending.get(key, '')
            self.moved = False

    def motion(self, event):
        if not self.drag or not self.enabled:
            return
        key, x, y = self.drag
        if math.hypot(event.x-x, event.y-y) < theme.px(3):
            if self.moved:
                # Restore the exact draft, not a rounded point or the last value on the way back.
                self.edit(self.previous)
                self.moved = False
            return
        self.moved = True
        angle = radar.axis_angle(self.axes.index(key), len(self.axes))
        distance = (event.x-self.cx)*math.cos(angle) + (event.y-self.cy)*math.sin(angle)
        self.edit(f'{4 * radar.clamp(distance / self.radius):.1f}')

    def release(self, event):
        self.motion(event)
        self.drag = None
