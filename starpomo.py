#!/usr/bin/env python3
"""StarPomo • A keyboard-driven focus timer with a living, local starfield."""
import argparse
import codecs
import contextlib
from datetime import date, timedelta
import functools
import json
import math
import os
from pathlib import Path
import random
import select
import shutil
import signal
import sqlite3
import sys
import termios
import time
import tty
import unicodedata
import uuid

VERSION = "1.2.0"
TAGLINE = "A cool, short Pomodoro timer in your terminal."
STAGES = (
    ("stars", "First light", 0),
    ("star", "Lone star", 1),
    ("planet", "Ringed planet", 2),
    ("system", "Solar system", 4),
    ("constellation", "Constellation", 6),
    ("nebula", "Butterfly nebula", 9),
    ("galaxy", "Spiral galaxy", 12),
    ("blackhole", "Black hole", 24),
    ("merger", "Galaxy merger", 40),
    ("web", "Cosmic web", 64),
    ("aurora", "Galaxy Aurora", 100),
)
ATLAS_KEYS = "1234567890f"
PHASE = {"focus": "Focus", "short": "Short break", "long": "Long break"}
LIMITS = {"focus": 180, "short": 90, "long": 120, "every": 12, "daily": 40}
LABELS = {"focus": "Focus length", "short": "Short break", "long": "Long break",
          "every": "Long break every", "daily": "Daily goal"}
BG = (10, 13, 29)
PANEL = (18, 23, 45)
SELECT = (35, 44, 76)
RULE = (59, 72, 108)
MUTED = (157, 174, 207)
WHITE = (238, 242, 255)
MINT = (115, 239, 205)
LILAC = (193, 163, 255)
GOLD = (255, 202, 138)
PINK = (255, 152, 196)
RESET = "\033[0m"


def clean(text):
    return "".join(c for c in text if not unicodedata.category(c).startswith("C")).strip()[:160]


def cellwidth(char):
    if unicodedata.combining(char) or unicodedata.category(char) in ("Me", "Mn"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def clip(text, width, tail=False):
    """Leave room for a continuation marker without splitting double-width cells."""
    if width <= 0:
        return ""
    if sum(map(cellwidth, text)) <= width:
        return text
    out, used = [], 1
    for char in reversed(text) if tail else text:
        used += cellwidth(char)
        if used > width:
            break
        out.append(char)
    if tail:
        return "…" + "".join(reversed(out)).lstrip()
    return "".join(out) + "…"


def idle(phase, settings):
    duration = settings[phase] * 60
    return {"id": uuid.uuid4().hex, "phase": phase, "status": "ready", "duration": duration,
            "left": duration, "due": None, "task": None}


def initial():
    settings = {"focus": 25, "short": 5, "long": 15, "every": 4, "daily": 4}
    return {"settings": settings, "clock": idle("focus", settings), "tasks": [],
            "selected": None, "next_id": 1, "sessions": 0, "seconds": 0,
            "cycle": 0, "motion": True, "last": "", "days": {}, "revision": 0}


def upgrade(s):
    # Older releases recorded totals but no completion dates.
    s.setdefault("days", {})
    s.setdefault("revision", 0)
    s["clock"].setdefault("id", "legacy")
    s["settings"].setdefault("daily", 4)
    for task in s["tasks"]:
        task.setdefault("goal", max(1, task["sessions"]))
    return s


def time_left(clock, now):
    left = clock["due"] - now if clock["status"] == "running" else clock["left"]
    return min(clock["duration"], max(0., left))


def remaining(clock, now):
    return math.ceil(time_left(clock, now))


def stage_for(count):
    return max(i for i, stage in enumerate(STAGES) if count >= stage[2])


def day_record(s, day):
    return s["days"].get(day.isoformat(), {"rounds": 0, "seconds": 0})


def get_task(s, number):
    return next((task for task in s["tasks"] if task["id"] == number), None)


def active_focus(s):
    return s["clock"]["phase"] == "focus" and s["clock"]["status"] != "ready"


def focus_task(s):
    key = s["clock"]["task"] if active_focus(s) else s["selected"]
    return get_task(s, key)


def current_task(s):
    task = focus_task(s)
    return task["title"] if task else "Open focus"


def settle(s, now):
    c = s["clock"]
    if c["status"] != "running" or now < c["due"]:
        return
    if c["phase"] == "focus":
        old = stage_for(s["sessions"])
        s["sessions"] += 1
        s["seconds"] += c["duration"]
        s["cycle"] += 1
        day = date.fromtimestamp(c["due"]).isoformat()
        stats = s["days"].setdefault(day, {"rounds": 0, "seconds": 0})
        stats["rounds"] += 1
        stats["seconds"] += c["duration"]
        task = get_task(s, c["task"])
        if task:
            task["sessions"] += 1
        phase = "long" if s["cycle"] >= s["settings"]["every"] else "short"
        if phase == "long":
            s["cycle"] = 0
        stage = stage_for(s["sessions"])
        if stage != old:
            s["last"] = "Unlocked " + STAGES[stage][1]
        elif stats["rounds"] == s["settings"]["daily"]:
            s["last"] = "Daily goal reached"
        elif task and task["sessions"] == task["goal"]:
            s["last"] = "Task target reached"
        else:
            s["last"] = "Focus complete"
    else:
        phase = "focus"
        s["last"] = "Break complete"
    s["clock"] = idle(phase, s["settings"])


def toggle(s, now):
    c = s["clock"]
    if c["status"] == "running":
        c.update(left=time_left(c, now), status="paused", due=None)
    else:
        if c["status"] == "ready" and c["phase"] == "focus":
            c["task"] = s["selected"]
        c.update(status="running", due=now + c["left"])
        s["last"] = ""


def skip_phase(s, now):
    # A skip never creates a completion record or advances the long-break cycle.
    focus = s["clock"]["phase"] == "focus"
    s["clock"] = idle("short" if focus else "focus", s["settings"])
    s["last"] = "Focus skipped" if focus else "Break skipped"


class WouldFinish(ValueError):
    """Shortening a live timer past its elapsed time requires an explicit choice."""


def configure(s, changes, now=None, finish=False):
    for key, value in changes.items():
        if key not in LIMITS or not 1 <= value <= LIMITS[key]:
            raise ValueError("Choose a value from 1 to %d." % LIMITS.get(key, 1))
    clock = s["clock"]
    phase = clock["phase"]
    if phase not in changes:
        s["settings"].update(changes)
        return
    now = time.time() if now is None else now
    duration = changes[phase] * 60
    left = duration - (clock["duration"] - time_left(clock, now))
    if left <= 0 and not finish:
        raise WouldFinish("That would end the timer now. Use --finish to confirm.")
    s["settings"].update(changes)
    clock.update(duration=duration, left=max(0, left))
    if left <= 0:
        clock.update(status="running", due=now)
        settle(s, now)
    elif clock["status"] == "running":
        clock["due"] = now + left


def title_for(text):
    title = clean(text)
    if not title:
        raise ValueError("Type a task name first.")
    return title


def assign(s, task):
    if task["done"]:
        raise ValueError("Reopen this task first.")
    s["selected"] = task["id"]
    if active_focus(s):
        s["clock"]["task"] = task["id"]


def add_task(s, title, goal=1, select=False):
    if not 1 <= goal <= 99:
        raise ValueError("Choose 1 to 99 focus sessions.")
    task = {"id": s["next_id"], "title": title_for(title), "done": False,
            "sessions": 0, "goal": goal}
    s["next_id"] += 1
    s["tasks"].append(task)
    if select or s["selected"] is None:
        if active_focus(s) and s["clock"]["task"] is not None:
            # Creating another task must never steal the current round.
            s["selected"] = task["id"]
        else:
            assign(s, task)


def task_action(s, number, action, value=None):
    task = get_task(s, number)
    if not task:
        raise ValueError("Task not found. Check starpomo tasks.")
    if action == "select":
        assign(s, task)
    elif action == "rename":
        task["title"] = title_for(value)
    elif action == "goal":
        task["goal"] = max(1, min(99, task["goal"] + value))
    elif action in ("done", "reopen"):
        task["done"] = action == "done"
        if task["done"] and s["selected"] == number:
            s["selected"] = next((t["id"] for t in s["tasks"] if not t["done"]), None)
        elif not task["done"] and s["selected"] is None:
            s["selected"] = number
    else:
        raise ValueError("Unknown task action.")


class Store:
    def __init__(self, folder=None):
        if folder is None:
            root = os.environ.get("XDG_DATA_HOME")
            base = Path(root) if root else Path.home() / (
                "Library/Application Support" if sys.platform == "darwin" else ".local/share")
            folder = base / "StarPomo"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = folder / "sky.sqlite3"
        self.db = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS observatory (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute("INSERT OR IGNORE INTO observatory VALUES (1, ?)", (json.dumps(initial()),))

    def read(self):
        return upgrade(json.loads(self.db.execute("SELECT data FROM observatory WHERE id=1").fetchone()[0]))

    def backup(self, destination=None):
        if destination is None:
            folder = self.path.parent / "backups"
            folder.mkdir(mode=0o700, exist_ok=True)
            destination = folder / time.strftime("starpomo-%Y%m%d-%H%M%S.sqlite3")
        path = Path(destination).expanduser()
        # Reserve a new private file. Never overwrite an existing backup or save.
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600))
        with contextlib.closing(sqlite3.connect(str(path))) as dest:
            self.db.backup(dest)
        return path

    def change(self, action=None, now=None, expected=None):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            s = self.read()
            stamp = time.time() if now is None else now
            settle(s, stamp)
            # A stale key press in another tab cannot pause or reset a newer session.
            if action and (expected is None or expected == s["clock"]):
                action(s, stamp)
            s["revision"] += 1
            self.db.execute("UPDATE observatory SET data=? WHERE id=1", (json.dumps(s, ensure_ascii=False),))
            self.db.commit()
            return s
        except BaseException:
            self.db.rollback()
            raise

    def data_version(self):
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def current(self):
        state = self.read()
        clock = state["clock"]
        if clock["status"] == "running" and time.time() >= clock["due"]:
            return self.change()
        return state


def clock_text(seconds):
    return "%02d:%02d" % divmod(seconds, 60)


# Positions are continuous; the terminal itself draws every spark as a character.
FPS = 12
FORMATION_SECONDS = 3.4
TOUR_SECONDS = 7.5
ICE = (139, 203, 255)
PEARL = (255, 236, 206)
DUST = (129, 145, 213)
SKY_COLORS = (ICE, MINT, LILAC, GOLD, PINK, PEARL, DUST)


def smooth(value):
    value = max(0., min(1., value))
    return value * value * (3. - 2. * value)


@functools.lru_cache(maxsize=256)
def tint(color, level):
    gain = .08 + .92 * level / 12
    return tuple(round(dark + (bright - dark) * gain) for dark, bright in zip(BG, color))


@functools.lru_cache(maxsize=4)
def dust_seeds(size):
    rng = random.Random(44121)
    return [(rng.random(), rng.random(), rng.random(), rng.random()) for _ in range(size)]


def ellipse(radius, angle, flatten, tilt):
    x = radius * math.cos(angle)
    y = radius * math.sin(angle) * flatten
    return x * math.cos(tilt) - y * math.sin(tilt), x * math.sin(tilt) + y * math.cos(tilt)


def first_light(field, t, spread, opacity):
    # Keep each star's phase and position stable while the whole field spirals in.
    w, h = field.w, field.h
    count = min(540, max(18, w*h//14))
    for i, (u, v, k, a) in enumerate(dust_seeds(count)):
        pulse = (.5 + .5*math.sin(t*(1.25+1.7*k)+a*math.tau))**3
        dx, dy = (u-.5)*(w-1), (v-.5)*(h-1)
        if spread < 1:
            angle = (1-spread)*(1.7+k)
            c, s = math.cos(angle)*spread, math.sin(angle)*spread
            dx, dy = c*dx-2*s*dy, c*dy+s*dx*.5
        x, y = round((w-1)*.5+dx), round((h-1)*.5+dy)
        color = (ICE, PEARL, MINT, LILAC, PINK, GOLD)[i%6]
        bright = i%5 == 0
        power = opacity*((.66 if bright else .13+.21*k)+pulse*(.63 if bright else .50))
        field.cell(x,y,power,color)
        if bright and power > .84 and h >= 6:
            for sign in (-1,1):
                ray = (power-.84)*1.9
                field.cell(x+sign,y,ray,color,"─")
                field.cell(x,y+sign,ray*.67,color,"│")
                field.cell(x+2*sign,y,ray*.45,color,"·")


def star_particle(index, seed, t):
    # Fine loops of plasma rolling out of one star. No background stars here.
    u, v, k, a = seed
    life = (u + t * (.09 + .05 * k)) % 1
    angle = math.tau*v + t*.12 + .23*math.sin(6*life + k)
    pulse = math.sin(math.pi * life)
    radius = .14 + (.09 + a**3 * .22) * pulse
    return (radius*math.cos(angle), radius*math.sin(angle),
            (.18 + .72*k)*pulse, (GOLD, PINK, PEARL)[index % 3])


@functools.lru_cache(maxsize=3)
def star_rays(scale):
    # Precompute a diffraction pattern once per terminal size.
    cells = []
    for row in range(-int(scale*.37), int(scale*.37)+1):
        for col in range(-int(scale*.94), int(scale*.94)+1):
            x, y = abs(col/scale), abs(row/(scale*.49))
            radius = math.hypot(x, y)
            if radius > .92:
                continue
            light = max(1.25-2.85*radius, .93-1.03*radius-10*min(x,y),
                        .72-1.65*radius-6*abs(x-y))
            if light > .08:
                cells.append((col, row, light, radius))
    return cells


def lone_star(field, t, opacity):
    pulse = .5+.5*math.sin(t*1.85)
    cx, cy = (field.w-1)//2, (field.h-1)//2
    for dx, dy, power, radius in star_rays(field.scale):
        glow = power * opacity * (.90+.16*pulse)
        if radius < .145:
            # A slow ripple across the photosphere.
            glow *= 1+.12*math.sin(t*2.1+.73*dx+dy)*math.cos(dy*.45-t)
            ink = WHITE if radius < .07 else PEARL
            ch = "█" if glow > 1 else ("▓" if glow > .8 else "▒")
        else:
            ink = GOLD if radius < .27 else (PINK if radius < .46 else LILAC)
            if not dx or not dy:
                ch = "│" if not dx else "─"
            else:
                ch = "·" if glow < .38 else ("•" if glow < .60 else "░")
        field.cell(cx+dx, cy+dy, glow, ink, ch)
    field.cell(cx, cy, opacity*1.4, WHITE, "✦" if field.scale < 17 else "█")


def constellation_particle(index, seed, t):
    u, v, k, a = seed
    life = (u+t*.12) % 1
    return ((v-.5)*1.98+.04*math.sin(t+a), (k-.5)*1.25-.12*life,
            (.14+.32*a)*math.sin(math.pi*life), DUST)


def nebula_particle(index, seed, t):
    # Two expanding lobes of gas coming from the same central star.
    u, v, k, a = seed
    phase = (u+t*.062) % 1
    angle = math.tau*v+t*.19
    side = 1 if index%2 else -1
    envelope = math.sin(math.pi*phase)
    radius = .43*math.sin(phase*2.38)**1.5*(.72+.28*k)
    x = side*(.91*phase + .08*math.cos(angle)*envelope)
    y = radius*math.sin(angle)
    power = (.32+.76*a)*min(1, envelope*4)
    ink = (PEARL if k>.65 else GOLD) if phase < .28 else (
        (PINK if k>.3 else LILAC) if phase < .67 else (ICE if k>.4 else MINT))
    return .96*x+.28*y, -.28*x+.96*y, power, ink


def hole_particle(index, seed, t):
    # An edge-on disk, with the far side bending around the shadow.
    u, v, k, a = seed
    if index % 3:
        r = .30 + .68*u
        angle = math.tau*v+t*.44/(r**1.5)
        x = r*math.cos(angle)
        y = .16*r*math.sin(angle)+.04*(k-.5)
        if x*x+y*y < .27**2 and math.sin(angle)<0:
            return x, y, 0., GOLD
        light = .28+.55*(1-u)+.21*a-.18*x
        ink = PEARL if u < .16 else (GOLD if u < .60 else PINK)
    else:
        angle = math.tau*v+t*.45
        upper = math.sin(angle) < 0
        r = .27+u**2*(.18 if upper else .054)
        x, y = r*math.cos(angle), r*math.sin(angle)
        light = (.52+.56*k)*(1-.54*u)
        ink = PEARL if u < .24 else (GOLD if upper else LILAC)
    return .986*x+.165*y, -.165*x+.986*y, light, ink


def merger_particle(index, seed, t):
    u, v, k, a = seed
    side = 1 if index%2 else -1
    radius = .54*math.sqrt(u)
    angle = (index//2 % 2)*math.pi + 8*radius + t*.29 + (v-.5)*.7
    x, y = ellipse(radius, angle, .61, .56)
    x += .38 + .03*math.sin(t*.37)
    y -= .17
    if index % 7 == 0:
        x = .76*(u-.5)
        y = .16*math.sin(5*x+t*.3) - .22*x + .10*(k-.5)
    ink = PEARL if radius < .14 else ((MINT, ICE) if side>0 else (PINK,LILAC))[int(k>.6)]
    return side*x, side*y, .31+.65*a, ink


NODES = ((-.94,-.12),(-.69,.43),(-.52,-.46),(-.33,.04),(-.15,.62),
         (.02,-.28),(.21,.23),(.44,-.57),(.56,-.01),(.72,.46),(.96,-.22))
LINKS = ((0,1),(0,2),(0,3),(1,3),(1,4),(2,3),(2,5),(3,4),(3,5),(3,6),
         (4,6),(5,6),(5,7),(5,8),(6,8),(6,9),(7,8),(7,10),(8,9),(8,10),(9,10))


def web_particle(index, seed, t):
    u, v, k, a = seed
    left, right = LINKS[index % len(LINKS)]
    x0, y0 = NODES[left]
    x1, y1 = NODES[right]
    phase = (t*.11 + u) % 1
    f = .5-.5*math.cos(phase*math.pi)
    spread = .14-.095*math.sin(math.pi*f)
    x = x0+(x1-x0)*f+(v-.5)*spread
    y = y0+(y1-y0)*f+(k-.5)*spread+.066*math.sin(math.pi*f+left)*math.sin(math.pi*f)
    light = .23+.51*a+.18*math.sin(t*1.6+index)
    return x, y, light, SKY_COLORS[(left if f<.5 else right)%6]


def planet_particle(index, seed, t):
    u, v, k, a = seed
    if index % 3:
        lat = math.asin(v * 2 - 1)
        lon = u * math.tau + t * .20
        z = math.cos(lat) * math.cos(lon)
        x, y = .44 * math.cos(lat) * math.sin(lon), .44 * math.sin(lat)
        light = max(.1, .48 * z - .56 * x / .44 - .33 * y / .44)
        band = math.sin(lat * 17 + .75 * math.sin(lon * 3))
        color = MINT if band > .3 else (ICE if band > -.65 else LILAC)
        return x, y, (.26 + .68 * light) * (1 if z >= 0 else .07), color
    angle = u * math.tau + t * (.31 + k * .07)
    radius = .58 + .21 * v
    x, y = ellipse(radius, angle, .27, -.35)
    hidden = x*x + y*y < .44**2 and math.sin(angle) < 0
    return x, y, .04 if hidden else .28 + .63 * a, (LILAC, GOLD, ICE)[(index // 3) % 3]


def system_particle(index, seed, t):
    u, v, k, a = seed
    orbit = index % 4
    radius = (.27, .49, .73, .98)[orbit]
    speed = (.67, .45, .30, .20)[orbit]
    head = (1.1, 3.2, 5.2, 2.4)[orbit] + speed * t
    color = (MINT, GOLD, ICE, LILAC)[orbit]
    if k < .55:
        angle = head - u * 1.3
        intensity = .72 * (1 - u) + .10
    else:
        angle = math.tau * u + t * speed * .25
        intensity = .13 + a * .32
    x, y = ellipse(radius + (v - .5) * .016, angle, .48, -.24)
    return x, y, intensity, color


def galaxy_particle(index, seed, t):
    u, v, k, a = seed
    radius = .035 + .96 * math.sqrt(u)
    arm = index % 3
    angle = arm * math.tau / 3 + 4.7 * radius + (v + k - 1) * (.12 + radius * .77)
    angle += t * (.14 + .075 / (.3 + radius))
    x, y = ellipse(radius, angle, .54, -.40)
    y += (a - .5) * .055
    intensity = .25 + .66 * abs(math.sin(t * .8 + a * 12)) ** 2
    color = PEARL if radius < .27 or k > .95 else (MINT, LILAC, ICE)[arm]
    return x, y, intensity, color


FORMATIONS = {
    "star": (star_particle, .24), "planet": (planet_particle, 1.),
    "system": (system_particle, .67), "constellation": (constellation_particle, .17),
    "nebula": (nebula_particle, 1.), "galaxy": (galaxy_particle, 1.),
    "blackhole": (hole_particle, .90), "merger": (merger_particle, 1.),
    "web": (web_particle, 1.),
}


class SkyMotion:
    """Keep the source and age of a formation independent of timer deadlines."""
    def __init__(self, duration=FORMATION_SECONDS):
        self.duration = duration
        self.stage = None
        self.source = None
        self.since = 0.

    def sample(self, stage, t, still):
        if stage != self.stage:
            self.source = self.stage
            self.stage, self.since = stage, t
            if still:
                self.source, self.since = None, t-10.
        if still:
            return None, 1., 10.
        age = max(0., t - self.since)
        if self.source is None:
            return None, 1., age
        blend = min(1., age / self.duration)
        return self.source if blend < 1 else None, blend, age


class Starfield:
    def __init__(self, canvas, x, y, w, h):
        self.canvas, self.x, self.y = canvas, x, y
        self.w, self.h = w, h
        self.scale = min(w * .45, h * 1.22, 135.)
        self.levels = [[-1.] * w for _ in range(h)]

    def light(self, x, y, strength, color, glyph=None):
        col = round((self.w - 1) * .5 + x * self.scale)
        row = round((self.h - 1) * .5 + y * self.scale * .49)
        self.cell(col, row, strength, color, glyph)

    def cell(self, col, row, strength, color, glyph=None):
        if strength < .085 or not (0 <= col < self.w and 0 <= row < self.h):
            return
        if strength < self.levels[row][col]:
            return
        self.levels[row][col] = strength
        if glyph is None:
            palette = ("·", "░", "▒", "▓", "█") if self.canvas.blocks else ("·", ".", "•", "+", "✦")
            glyph = palette[(strength >= .33) + (strength >= .54) + (strength >= .76) + (strength >= .94)]
        ink = tint(color, min(12, int(strength * 12)))
        self.canvas.rows[self.y + row][self.x + col] = (glyph, ink, BG)

    def flare(self, x, y, power, color, size=1):
        self.light(x, y, power, color, "✦" if power > .8 else "+")
        if power > .87 and self.scale > 8:
            for sign in (-1, 1):
                self.light(x + sign / self.scale, y, power * .52 * size, color, "─")
                self.light(x, y + sign / (self.scale * .49), power * .38 * size, color, "│")


def constellation(field, t, opacity):
    # A traveling spark connects seven stars. Each link fades behind the spark.
    nodes = [(-.92, .24), (-.62, -.14), (-.38, .03), (-.11, -.40),
             (.19, -.12), (.52, -.24), (.83, .13)]
    points = [(x + .04*math.sin(t*.28+i), y + .07*math.cos(t*.34+i))
              for i, (x, y) in enumerate(nodes)]
    cursor = (t * .79) % (len(points)+2)
    for i, (x, y) in enumerate(points):
        pulse = .93 + .15*math.cos(t*1.6 + i*2.5)
        field.flare(x, y, opacity * pulse, (ICE, LILAC, MINT, GOLD)[i % 4])
        if i == 0:
            continue
        start_x, start_y = points[i-1]
        steps = max(2, round(field.scale * math.hypot(x-start_x, y-start_y)))
        for j in range(1, steps):
            u = j / steps
            delay = cursor - (i-1+u)
            field.light(start_x+(x-start_x)*u, start_y+(y-start_y)*u, .42*opacity, ICE, "·")
            if 0 <= delay <= 2.35:
                strength = .20 + .63 * math.exp(-delay*3) - delay*.05
                field.light(start_x+(x-start_x)*u, start_y+(y-start_y)*u,
                            strength * opacity, MINT, "·" if delay > .20 else "•")


def celebrate(field, t):
    for i in range(46):
        angle = math.tau * i / 46
        elapsed = t - (i % 5)*.05
        if 0 <= elapsed < 1.65:
            phase = elapsed / 1.65
            radius = (.45 + .62 * (i % 7) / 6) * (1 - (1-phase)**3)
            x, y = radius * math.cos(angle), .72*radius*math.sin(angle)
            field.light(x, y, 1.2 * (1-phase**2), SKY_COLORS[i%6], "✦" if i%6==0 else "·")


def landmarks(field, stage, t, opacity):
    if opacity < .08:
        return
    name = STAGES[stage][0]
    if name == "star":
        lone_star(field, t, opacity)
    elif name == "constellation":
        constellation(field, t, opacity)
    elif name == "planet":
        x, y = ellipse(.92, t * .49 + 1.1, .57, -.32)
        field.flare(x, y, opacity, PEARL)
    elif name == "system":
        field.flare(0, 0, opacity * (1. + .12 * math.sin(t * 2)), GOLD)
        for i, (radius, speed, start) in enumerate(zip((.27,.49,.73,.98),(.67,.45,.30,.20),(1.1,3.2,5.2,2.4))):
            x, y = ellipse(radius, start + speed * t, .48, -.24)
            field.light(x, y, opacity * 1.1, (MINT,GOLD,ICE,LILAC)[i], "●")
    elif name == "merger":
        for side in (-1,1):
            field.flare(side*(.38+.03*math.sin(t*.37)), -.17*side, opacity*1.1, PEARL)
    elif name == "web":
        for i, (x,y) in enumerate(NODES):
            field.flare(x, y, opacity*(.93+.19*math.sin(t+i)), SKY_COLORS[i%6])
    elif name != "blackhole":
        field.flare(0, 0, opacity * 1.12, PEARL)


# Ordered from the upper fringe to the bright lower rim of each curtain.
AURORA_COLORS = ((145,99,241), (217,121,255), (255,139,210), (156,140,255),
                 (95,154,255), (69,216,255), (56,250,205), (137,255,203), (221,255,228))


def moon(field, t, opacity):
    """A backlit moon drifts across the curtains. An offset disk masks the shadow."""
    r = min(field.w*.077,field.h*.24)
    if r < 1.7:
        return
    cx,cy = round(field.w*(.79+.055*math.sin(t*.09))),round(field.h*.34)
    reach = int(r*1.15)
    for dy in range(-reach//2,reach//2+1):
        for dx in range(-reach,reach+1):
            x,y = dx/r,dy/(.49*r)
            d = math.hypot(x,y)
            if d>1.08:
                continue
            lit = math.hypot(x-.36,y+.18)
            if d>1:
                ch,ink,power = ".",ICE,.44
            elif lit>1:
                ch,ink,power = ("@" if d<.87 else "#"),PEARL,1.1
            elif lit>.91:
                ch,ink,power = "+",GOLD,.85
            elif d>.90:
                ch,ink,power = ":",LILAC,.64
            else:
                ch,ink,power = " ",BG,.3
            col,row = cx+dx,cy+dy
            if 0<=col<field.w and 0<=row<field.h:
                if opacity>.65:
                    field.levels[row][col] = -1.
                field.cell(col,row,power*opacity,ink,ch)


def galaxy_band(field, t, opacity):
    # Foreshortened spiral arms form a tilted band. Stars orbit faster at the core.
    w,h = field.w,field.h
    count = min(1460, max(35, w*h//5))
    for i,(u,v,k,a) in enumerate(dust_seeds(count)):
        radius = .64*u**1.4
        angle = (i%3)*math.tau/3 + radius*10 + .55*(v-.5) + t*.17/(radius+.21)
        dx = radius*math.cos(angle)
        dy = radius*.13*math.sin(angle)+(k-.5)*(.06+.14*u)
        x,y = round((.40+dx)*w),round((.61-.37*dx+dy)*h)
        if y>=h*.83:
            continue
        power = opacity*(.26+.45*a+.15*math.sin(t*1.6+k*9)+.33*(1-u))
        ink = PEARL if u<.16 else (PINK,GOLD,LILAC,ICE)[i%4]
        field.cell(x,y,power,ink,"*" if power>.88 else ("+" if power>.67 else "."))
    # Diffraction spikes around the nucleus.
    for d in range(-4,5):
        field.cell(round(.4*w)+d,round(.61*h),opacity*(1.34-.19*abs(d)),PEARL,
                   "*" if d==0 else "-")


@functools.lru_cache(maxsize=2)
def curtain_ramps(blocks):
    # Quantize light so adjacent columns often share an ANSI color.
    glyphs = " ..:!|iIYX%#@" if not blocks else " ··░░░▒▒▒▓▓██"
    return [[(glyphs[i], tint(color,min(12,2*(i//2)+2)), BG)
             for i in range(len(glyphs))] for color in AURORA_COLORS]


def aurora(field, t, opacity):
    """A sky-wide aurora, a spiral seen edge-on and a luminous planetary limb."""
    if opacity < .04:
        return
    w,h = field.w,field.h
    for u,v,k,a in dust_seeds(min(240, w*h//32)):
        x = int(u*w)
        power = (.22+.64*k+.17*math.sin(t*1.7+a*14))*opacity
        field.cell(x,int(v*h*.8),power,PEARL if k>.8 else ICE,"+" if power>.85 else ".")
    # Two slightly offset waves fold back across one another. Trigonometry is
    # per column. The inner loop only indexes a short character/color ramp.
    ramps = curtain_ramps(field.canvas.blocks)
    rows = field.canvas.rows[field.y:field.y+h]
    limb = "._-=+*#"
    for x in range(w):
        u = x/max(1,w-1)
        phase = u*math.tau
        bend = math.sin(phase*1.4+t*.38)
        fold = math.sin(phase*3.5-t*.52+.8*bend)
        rays = math.sin(x*1.85+t*.64+3*fold)
        shimmer = .77+.15*math.cos(phase*9+t*1.1)+.08*rays
        horizon = (.815+.19*(2*u-1)**2)*h
        edge = min(h-1,int(horizon))
        for layer in (0,1):
            if layer:
                rim = .405+.13*bend+.073*fold
                power = opacity*shimmer*(.87+.24*math.cos(phase*4+t*.48))
                hue = 0
            else:
                rim = .31-.16*bend+.05*math.cos(phase*2.6+t*.31)
                power = opacity*shimmer*.86
                hue = -4
            base = rim*h
            length = max(2,h*(.34+.105*math.sin(phase*5+t*.39+layer)+.057*rays))
            for y in range(max(0,int(base-length)), min(edge,int(base)+2)):
                q = (base-y)/length
                light = (1-q if q>=0 else 1+q*length*.88)*power
                if light > .085 and light >= field.levels[y][x]:
                    field.levels[y][x] = light
                    hue_index = max(0,8+hue-int(abs(q)*9))
                    rows[y][field.x+x] = ramps[hue_index][min(12,int(light*12)+1)]
        # Soft, antialiased atmosphere with slowly passing bands of cloud below.
        for y in range(max(0,edge-max(2,h//18)),h):
            distance = (y+.5-horizon)/max(1,h*.04)
            if distance < .65:
                strength = max(.12,1.11-.88*abs(distance))
                color = ICE if distance<0 else MINT
                ch = limb[min(6,int(strength*6))]
            else:
                wave = math.sin(phase*6+distance*3+t*.35+1.3*math.sin(phase*4-t*.23))
                strength = .12+.43*(.5+.5*wave)**3
                color = LILAC if wave>.93 else ICE
                ch = "=" if strength>.47 else ("-" if strength>.31 else ".")
            field.cell(x,y,opacity*strength,color,ch)
    galaxy_band(field,t,opacity)
    moon(field,t,opacity)


def paint_sky(canvas, x, y, w, h, stage, t, count):
    field = Starfield(canvas, x, y, w, h)
    old, blending, age = canvas.motion.sample(stage, t, canvas.still)
    name = STAGES[stage][0]
    # Limit particle counts on large terminals. The aurora fills the whole grid.
    size = max(32, min(1620, int(field.scale**2*1.18), int(w*h*.94)))
    seeds = dust_seeds(size)
    present = smooth(blending)
    origin = STAGES[old][0] if old is not None else None
    if name == "stars" or origin == "stars":
        entering = name == "stars"
        opacity = present if entering else 1-present
        spread = opacity if "star" in (name,origin) else 1.
        if spread < 1:
            opacity = min(1.,spread*4)
        first_light(field,t,spread,opacity)
    if name == "aurora" or origin == "aurora":
        aurora(field,t,present if name == "aurora" else 1-present)
    bare = (None,"stars","star","aurora")
    dust = (present if name not in bare else 0.) + (1-present if origin not in bare else 0.)
    if dust:
        for u, v, k, a in seeds[:max(6, len(seeds)//13)]:
            xx, yy = (u-.5)*w/field.scale, (v-.5)*h/(.49*field.scale)
            if name == "blackhole" and xx*xx+yy*yy < .27**2:
                continue
            field.light(xx, yy, dust*(.21+.085*math.sin(t + k*8)), DUST, "·")
    target, density = FORMATIONS.get(name,(None,0))
    source, previous_density = FORMATIONS.get(origin,(None,0))
    limit, previous = int(size*density), int(size*previous_density)
    for index in range(max(limit,previous)):
        seed = seeds[index]
        if target:
            px, py, power, color = target(index, seed, t)
        else:
            px, py, power, color = 0., 0., 0., PEARL
        if source and target:
            ox, oy, old_power, old_color = source(index, seed, t)
            mix = smooth((blending - seed[1] * .20) / .80)
            arc = math.sin(mix * math.pi) * (seed[2] - .5) * .53
            px, py = ox+(px-ox)*mix+arc, oy+(py-oy)*mix-arc*.65
            power = (old_power if index<previous else 0.)*(1-mix) + (power if index<limit else 0.)*mix
            color = old_color if mix < .5 else color
        elif source:
            px, py, power, color = source(index, seed, t)
            power *= 1-present
        elif origin:
            power *= present
        elif age < 1.1:
            power *= .45+.55*smooth((age - seed[1]*.6)/.5)
        field.light(px, py, power, color)
    if source:
        landmarks(field, old, t, 1-present)
    if target:
        landmarks(field, stage, t, present)
    if name == "web":
        # Each additional round lights a pulse along a filament.
        for i in range(min(80, max(0, count-STAGES[stage][2]))):
            xx, yy, _, _ = web_particle(i, seeds[i % len(seeds)], t*1.7)
            field.light(xx, yy, .99*present, WHITE, "+")
    if 0 <= canvas.burst < 2:
        celebrate(field, canvas.burst)
    if name in ("stars","star","blackhole","aurora"):
        return
    # A comet crosses diagonally every few seconds, with a finite, fading tail.
    cycle = int((t + 1.1) / 6.5)
    flight = ((t + 1.1) % 6.5) / 2.35
    if flight <= 1.25:
        side = 1 if cycle % 2 == 0 else -1
        for n in reversed(range(8)):
            d = flight - n*.022
            xx = side * (d*2.65-1.33)
            yy = (cycle*.47 % .55) - .60 + d*.83
            strength = present * (1-n/8)**1.45 * smooth(d*10) * smooth((1.18-d)*8)
            field.light(xx, yy, strength, ICE, "✧" if n == 0 else "·")


DIGITS = ("111/101/101/101/111","010/110/010/010/111","111/001/111/100/111",
          "111/001/111/001/111","101/101/111/001/001","111/100/111/001/111",
          "111/100/111/101/111","111/001/010/010/010","111/101/111/101/111","111/101/111/001/111")


class Canvas:
    def __init__(self,w,h,blocks=False,motion=None,still=False):
        self.blocks, self.still = blocks, still
        self.burst = -1
        self.motion = motion if motion is not None else SkyMotion()
        self.w, self.h = w,h
        self.rows = [[(" ",WHITE,BG)]*w for _ in range(h)]

    def text(self,x,y,text,fg=WHITE,bg=BG,limit=None):
        if not 0 <= y < self.h:
            return
        end = min(self.w,x+limit) if limit is not None else self.w
        for char in text:
            n = cellwidth(char)
            if n == 0:
                if 0 < x <= end:
                    prev = x-1 if self.rows[y][x-1][0] else x-2
                    if prev >= 0:
                        old, _, _ = self.rows[y][prev]
                        self.rows[y][prev] = (old+char,fg,bg)
                continue
            if x+n > end:
                break
            if x >= 0:
                self.rows[y][x]=(char,fg,bg)
                if n==2:
                    self.rows[y][x+1]=("",fg,bg)
            x+=n

    def fill(self,x,y,w,h,bg):
        for row in range(max(0,y), min(self.h,y+h)):
            self.rows[row][x:x+w]=[(" ",WHITE,bg)]*w

    def hline(self,x,y,w):
        self.text(x,y,"─"*w,RULE)

    def art(self,x,y,w,h,stage,t,count):
        paint_sky(self, x, y, w, h, stage, t, count)


@functools.lru_cache(maxsize=1024)
def ink_code(fg):
    return "\033[38;2;%d;%d;%dm" % fg


def ansi_row(row,color):
    if not color:
        return "".join(c for c,_,_ in row)
    pieces,fg,bg = [],None,None
    for char,f,b in row:
        if not char:
            continue
        if b != bg:
            pieces.append("\033[48;2;%d;%d;%dm" % b)
            bg=b
        if char != " " and f != fg:
            pieces.append(ink_code(f))
            fg=f
        pieces.append(char)
    return "".join(pieces)+RESET


def frame_diff(previous, rows, color):
    """Repaint changed spans only. Never enter halfway through a wide glyph."""
    lines = []
    for y, row in enumerate(rows):
        start,end = 0,len(row)
        if previous:
            old = previous[y]
            if old == row:
                continue
            while old[start] == row[start]:
                start += 1
            while end > start and old[end-1] == row[end-1]:
                end -= 1
            while start and (not row[start][0] or not old[start][0]):
                start -= 1
            while end < len(row) and (not row[end][0] or not old[end][0]):
                end += 1
        lines.append("\033[%d;%dH" % (y+1,start+1)+ansi_row(row[start:end],color))
    return lines


def viewport():
    # Query the actual output device again after a resize, even with stale COLUMNS.
    try:
        cols, rows = os.get_terminal_size(sys.stdout.fileno())
    except (OSError,ValueError):
        cols, rows = shutil.get_terminal_size((80,24))
    if cols*rows > 1000000:  # Ignore pathological PTY sizes.
        return 80,24
    return max(1,cols),max(1,rows)


def big_time(c,x,y,value,color,bg):
    for char in value:
        pattern = ("0","1","0","1","0") if char==":" else DIGITS[int(char)].split("/")
        for j,line in enumerate(pattern):
            for i,p in enumerate(line):
                if p=="1":
                    c.text(x+i,y+j,"█",color,bg)
        x+=len(pattern[0])+1


def gradient(a, b, mix):
    return tuple(round(x + (y-x)*mix) for x,y in zip(a,b))


def bar(c, x, y, size, fraction, color, bg=BG, pulse=None):
    """Use fractional cells, so a long timer shows even small amounts of progress."""
    if size < 1:
        return
    value = max(0., min(1., fraction)) * size
    whole = int(value)
    for i in range(size):
        if i < whole:
            ink = gradient(ICE, color, i / max(1, size-1))
            if pulse is not None:
                ink = gradient(ink, WHITE, .60 * max(0., 1-abs(i-pulse)/2))
            c.text(x+i, y, "█", ink, bg)
        elif i == whole and value > whole:
            c.text(x+i, y, "▏▎▍▌▋▊▉"[min(6, int((value-whole)*7))], color, bg)
        else:
            c.text(x+i, y, "━", RULE, bg)


def meter(c, x, y, width, value, goal, color, bg=PANEL):
    label = "%d/%d" % (value, goal)
    bar(c, x, y, width-len(label)-2, value/goal, color, bg)
    c.text(x+width-len(label), y, label, color, bg)


def keyline(c, y, items, x=2, end=None, bg=BG):
    end = c.w-1 if end is None else end
    for key, label in items:
        if x+len(key)+len(label)+1 > end:
            break
        c.text(x, y, key, MINT, bg)
        c.text(x+len(key)+1, y, label, MUTED, bg)
        x += len(key)+len(label)+4


def next_stage_info(s):
    count = s["sessions"]
    current = stage_for(count)
    if current == len(STAGES)-1:
        return "All skies unlocked   ·   " + sessions(count), 1.
    name, goal = STAGES[current+1][1:]
    start = STAGES[current][2]
    return "Next   %s   ·   %s left" % (name, sessions(goal-count)), (count-start)/(goal-start)


def day_summary(s, day):
    record = day_record(s, day)
    return record["rounds"], s["settings"]["daily"], record["seconds"]//60


def task_caption(s):
    task = focus_task(s)
    if not task:
        return "Open focus"
    return ("✓ " if task["done"] else "") + task["title"]


def timer_bar(c, x, y, width, clock, now, frame, accent, bg):
    progress = 1 - time_left(clock, now) / clock["duration"]
    percent = "%d%%" % int(progress*100)
    pulse = None
    if clock["status"] == "running" and not c.still:
        pulse = (frame*.26 % 1.0) * (width+8) - 4
    bar(c, x, y, width-6, progress, accent, bg, pulse)
    c.text(x+width-len(percent), y, percent, accent, bg)


def dashboard(c, s, now, frame, note):
    w, h = c.w, c.h
    clock = s["clock"]
    phase, status = clock["phase"], clock["status"]
    accent = GOLD if phase != "focus" else MINT
    action = {"ready":"Start", "running":"Pause", "paused":"Resume"}[status]
    stage = stage_for(s["sessions"])
    left = clock_text(remaining(clock, now))
    today = date.fromtimestamp(now)
    rounds, target, minutes = day_summary(s, today)
    task = focus_task(s)
    message = note or s["last"]
    c.text(2,0,"StarPomo",WHITE)
    badge = "Paused sky" if c.still else ""
    if w>=48:
        total = focus_time(s["seconds"]//60)
        badge = total + " focused" + ("    ·    "+badge if badge else "")
    c.text(w-len(badge)-2,0,badge,MUTED)
    c.hline(0,1,w)
    level = "%02d / %02d" % (stage+1,len(STAGES))
    if w >= 72 and h >= 19:
        side = min(50, max(30, w//3+2))
        split = w-side-1
        c.fill(split+1, 2, side, h-4, PANEL)
        for y in range(2, h-2):
            c.text(split, y, "│", RULE)
        margin = max(2,min(6,split//22))
        c.text(margin, 3, STAGES[stage][1], WHITE)
        c.text(split-margin-len(level),3,level,MUTED)
        c.art(1,4,split-2,h-10,stage,frame,s["sessions"])
        label, fraction = next_stage_info(s)
        size = split-2*margin
        c.text(margin,h-6,clip(label,size),LILAC)
        bar(c,margin,h-5,size,fraction,LILAC)
        hint = "a  Add a task" if not task else "x  Mark task done"
        if task and task["done"]:
            hint = "Done   ·   t  Choose next task"
        if phase != "focus":
            hint = "Space  Take a break"
        if active_focus(s) and clock["task"] != s["selected"] and s["selected"]:
            hint = "Next  " + get_task(s,s["selected"])["title"]
        c.text(margin,h-3,clip(message or hint,size),GOLD if message else MUTED)
        # Space out the sidebar on tall screens, leaving the sky as the centrepiece.
        pad = max(2,side//10)
        px, pw = split+1+pad, side-2*pad
        gap = min(4,max(0,(h-29)//5))
        top = 3+max(0,(h-29-4*gap)//2)
        def line(y, label, ink=WHITE, right="", right_ink=MUTED):
            c.text(px,y,clip(label,pw-len(right)),ink,PANEL)
            if right:
                c.text(px+pw-len(right),y,right,right_ink,PANEL)
        line(top,PHASE[phase],accent,status.capitalize())
        big_time(c,px+(pw-(4*len(left)-3))//2,top+2,left,WHITE,PANEL)
        timer_bar(c,px,top+8,pw,clock,now,frame,accent,PANEL)
        row = top+10+gap
        line(row,"Up next" if phase!="focus" else "Current task",MUTED)
        line(row+1,task_caption(s))
        if task:
            meter(c,px,row+2,pw,task["sessions"],task["goal"],LILAC)
        else:
            line(row+2,"a  Add a task",LILAC)
        row += 4+gap
        if row+1<h-2:
            line(row,"Today",MUTED,focus_time(minutes),WHITE)
            meter(c,px,row+1,pw,rounds,target,MINT)
            if row+2<h-2:
                line(row+2,daily_note(s,today),MUTED)
        else:
            badge = "Today   %d/%d    %s" % (rounds,target,focus_time(minutes))
            c.fill(15,0,w-15,1,BG)
            c.text(w-2-len(badge),0,badge,MUTED)
        row += 4+gap
        if row+1<h-2:
            until = max(1,s["settings"]["every"]-s["cycle"])
            line(row,"Long break",MUTED)
            line(row+1,"In "+sessions(until))
        row += 3+gap
        if row+1<h-2:
            upcoming = get_task(s,s["selected"])
            if upcoming is None or upcoming==task:
                upcoming = next((t for t in s["tasks"] if t!=task and not t["done"]),None)
            if upcoming:
                line(row,"In queue",MUTED)
                line(row+1,upcoming["title"],LILAC)
            else:
                line(row,"This week",MUTED)
                run = streak(s,today)
                line(row+1,"%d day streak"%run if run else "s  View history",LILAC)
    else:
        c.text(2, 2, STAGES[stage][1], LILAC)
        c.text(w-2-len(level), 2, level, MUTED)
        height = max(1,h-13)
        c.art(1, 3, w-2, height, stage, frame, s["sessions"])
        y = height+3
        c.text(2, y, left, WHITE)
        c.text(10, y, PHASE[phase]+" · "+status, accent)
        timer_bar(c, 2, y+1, w-4, clock, now, frame, accent, BG)
        c.text(2, y+3, clip(task_caption(s), w-4), WHITE)
        if task:
            meter(c, 2, y+4, w-4, task["sessions"], task["goal"], LILAC, BG)
        else:
            c.text(2, y+4, "a  Add a task", LILAC)
        c.text(2, y+5, "Today", MUTED)
        meter(c, 9, y+5, w-11, rounds, target, MINT, BG)
        compact = "n  Skip break" if phase != "focus" and not note else message
        if not compact and stage < len(STAGES)-1:
            compact = "Next sky in "+sessions(STAGES[stage+1][2]-s["sessions"])
        c.text(2, y+6, clip(compact or next_stage_info(s)[0], w-4), GOLD if message else MUTED)
    c.hline(0, h-2, w)
    keys = [("Space",action), ("t","Tasks"), ("?","Help"), ("q","Quit")]
    if w >= 48:
        keys.insert(2, ("c","Timer"))
    if w >= 58:
        keys.insert(3, ("s","Stats"))
    if w >= 68:
        keys.insert(4, ("g","Sky"))
    if w >= 82:
        keys.insert(5, ("m","Motion"))
    if w >= 78:
        keys.insert(1, ("n","Skip"))
    if w < 44:
        keys = [("Space",action), ("t","Tasks"), ("?","Help")] if w>=36 else [
            ("Space",action),("n","Skip"),("?","Help")]
    keyline(c,h-1,keys)


def sessions(n):
    return "%d session%s" % (n, "" if n == 1 else "s")


def focus_time(minutes):
    if minutes < 60:
        return "%d min" % minutes
    return ("%dh %02dm" % divmod(minutes,60)) if minutes%60 else "%dh" % (minutes//60)


def compare_day(s, day):
    """Don't invent a comparison for dates before the first available record."""
    previous = day - timedelta(days=1)
    if not s["days"] or previous.isoformat() < min(s["days"]):
        return None
    return (day_record(s, day)["seconds"] - day_record(s, previous)["seconds"])//60


def streak(s, today):
    # Today's streak stays alive until midnight, even before the first round.
    day = today if day_record(s,today)["rounds"] else today-timedelta(days=1)
    length = 0
    while day_record(s,day)["rounds"]:
        length += 1
        day -= timedelta(days=1)
    return length


def daily_note(s, today):
    diff = compare_day(s,today)
    done, goal, _ = day_summary(s,today)
    if diff is None:
        return "Daily goal reached" if done>=goal else sessions(goal-done)+" to goal"
    if not done:
        return "Yesterday   " + focus_time(-diff)
    if diff == 0:
        return "Matched yesterday"
    return "%+d min vs yesterday" % diff


def atlas_panel(c, s, stage, frame, preview, tour):
    w, h = c.w, c.h
    _, title, threshold = STAGES[stage]
    current = stage_for(s["sessions"])
    color = LILAC if preview or stage > current else MINT
    if preview:
        info = "Starting sky" if not threshold else "After " + sessions(threshold)
    elif stage == current:
        info = "Your sky"
        if stage+1 < len(STAGES):
            _, next_name, goal = STAGES[stage+1]
            info = ("Next   " + next_name + " in " if w>=48 else "Next in ") + sessions(goal-s["sessions"])
    elif stage < current:
        info = "Unlocked"
    else:
        info = sessions(threshold-s["sessions"])+" to unlock"
    if w<65:
        title = "%02d   %s" % (stage+1,title)
    y = h-6 if h>=20 else h-5
    c.art(0,2,w,y-2,stage,frame,max(s["sessions"],threshold))
    c.text((w-len(title))//2,y,title,WHITE)
    info = clip(info,w-2)
    c.text((w-len(info))//2,y+1,info,color)
    if h >= 20:
        step = max(2,min(10,(w-6)//(len(STAGES)-1)))
        start = (w-1-step*(len(STAGES)-1))//2
        for i in range(len(STAGES)):
            x = start+i*step
            if i:
                c.text(x-step+1,h-3,"─"*(step-1), RULE)
            unlocked = not preview and i<=current
            c.text(x,h-3, "◆" if i==stage else ("●" if unlocked else "○"),
                   WHITE if i==stage else (MINT if unlocked else MUTED))
    if w>=65:
        label = "Tour" if tour else ("Preview" if preview else "Sky atlas")
        c.text(0,3,"  "+label+"  ",MUTED)
        number = "%02d / %02d"%(stage+1,len(STAGES))
        c.text(w-4-len(number),3,"  "+number+"  ",MUTED)


def stats_panel(c, s, today, offset=0):
    # Show completed time on one common scale, even with mixed session lengths.
    days = [today-timedelta(days=i) for i in range(6,-1,-1)]
    day = days[6-offset]
    records = [day_record(s,d) for d in days]
    peak = max(60,max(r["seconds"] for r in records))
    weekly = sum(r["seconds"] for r in records)//60
    w,h = c.w,c.h
    width = min(w-4,84)
    x = (w-width)//2
    right = x+width
    roomy = width>=52
    stride = 2 if h>=30 else 1
    top = max(2, (h-(7*stride+11))//2)
    title = "Focus history" if roomy else "7 days"
    c.text(x,top,title,WHITE)
    total = ("7 days   " if roomy else "") + focus_time(weekly)
    c.text(right-len(total),top,total,MINT)
    y0 = top+(3 if h>=21 else 1)
    if h>=21:
        c.text(x,y0-1,"Day",MUTED)
        c.text(right-19 if roomy else right-12,y0-1,
               "Sessions      Focus" if roomy else "   #   Focus",MUTED)
    for i, (dt, record) in enumerate(zip(days,records)):
        y = y0+i*stride
        selected = day == dt
        shade = PANEL if selected else BG
        color = MINT if selected else (ICE if dt==today else MUTED)
        label = "Today" if dt==today else dt.strftime("%a %d %b" if roomy else "%a")
        if selected:
            c.fill(x-1,y,width+2,1,shade)
            c.text(x,y,"›",MINT,shade)
        c.text(x+2,y,label,color,shade)
        start = x+(13 if roomy else 8)
        end = right-(19 if roomy else 12)
        bar(c,start,y,end-start,record["seconds"]/peak,MINT if selected else LILAC,shade)
        count = str(record["rounds"])
        tm = focus_time(record["seconds"]//60)
        c.text(right-(11 if roomy else 8)-len(count),y,count,color,shade)
        c.text(right-len(tm),y,tm,color,shade)
    y = y0+6*stride+(2 if h>=17 else 1)
    diff = compare_day(s,day)
    vs = "yesterday" if day==today else (day-timedelta(days=1)).strftime("%a")
    if diff is None:
        line = "No earlier day recorded"
    elif diff == 0:
        line = "Same time as " + vs
    else:
        line = "%+d min vs %s" % (diff,vs)
    if roomy:
        line = ("Today" if day==today else day.strftime("%a %d %b")) + "    " + line
    c.text(x, y,clip(line,width),MINT)
    if y+2<h-2:
        run = streak(s,today)
        summary = ("%d day streak" % run) if run else "One session starts a streak"
        c.text(x,y+2,summary,WHITE)
        if roomy:
            active = sum(bool(r["rounds"]) for r in records)
            extra = "%d of 7 days active"%active
            c.text(right-len(extra),y+2,extra,MUTED)
    if y+4<h-2:
        all_time = "All time   %s   ·   %s" % (sessions(s["sessions"]),focus_time(s["seconds"]//60))
        c.text(x,y+4,clip(all_time,width),MUTED)


class UI:
    def __init__(self, store, still):
        self.store = store
        self.force_still = still
        self.motion = SkyMotion()
        self.atlas_motion = SkyMotion(1.12)
        self.preview = self.tour = self.immersive = False
        self.screen = "home"
        self.pos = 0
        self.field = None
        self.add_from_home = False
        self.entry = self.note = ""
        self.expires = 0.
        self.celebration = None
        self.previous_sessions = None
        self.confirm_clock = self.pending_setting = None
        self.edit_id = None

    def switch(self, name, pos=0):
        self.screen, self.pos = name, pos
        self.immersive = False
        self.field, self.note = None, ""

    def tell(self, message):
        self.note = message
        self.expires = time.monotonic()+3.

    def draw(self, s, w, h, now, frame, color=True, blocks=False):
        still = self.force_still or not s["motion"]
        motion = self.atlas_motion if self.screen == "atlas" else self.motion
        c = Canvas(w, h, blocks, motion, still)
        if self.note and time.monotonic() > self.expires:
            self.note = ""
        if w < 32 or h < 14:
            c.text(0, 0, "StarPomo   "+clock_text(remaining(s["clock"], now)), MINT)
            c.text(0, 2, "Enlarge to 32 × 14", MUTED)
            c.text(0, 3, "Space timer    q quit", MUTED)
            return c
        if self.screen == "atlas" and self.immersive:
            c.art(0,0,w,h,self.pos,frame,max(s["sessions"],STAGES[self.pos][2]))
            return c
        if self.screen == "home":
            if self.previous_sessions is not None and s["sessions"] > self.previous_sessions and not still:
                self.celebration = frame
            self.previous_sessions = s["sessions"]
            if self.celebration is not None and not still:
                c.burst = frame-self.celebration
            dashboard(c, s, now, frame, self.note)
            return c
        c.text(2,0,"StarPomo",WHITE)
        if not self.preview and w >= 45:
            c.text(14,0,PHASE[s["clock"]["phase"]] + "  " + clock_text(remaining(s["clock"],now)), MINT)
        c.text(w-11, 0, "q   Close" if self.preview else "Esc  Back", MUTED)
        c.hline(0, 1, w)
        outer = c
        if self.screen not in ("atlas","stats"):
            max_height = {"tasks":max(19,len(s["tasks"])+11),"settings":19,"help":19}.get(self.screen,11)
            w,h = min(w,84),min(h,max_height)
            c = Canvas(w,h,still=True)
        hint = [("Esc","Back")]
        if self.screen == "atlas":
            atlas_panel(c,s,self.pos,frame,self.preview,self.tour)
            hint = [("← →","Browse"), ("z","Fullscreen"), ("1–9 0 f","Jump"), ("m","Motion"), ("q","Close")]
        elif self.screen == "tasks":
            self.task_panel(c, s)
            hint = [("a","Add"), ("x","Done"), ("+/-","Goal"), ("e","Rename"), ("Enter","Select"), ("↑ ↓","Move")]
        elif self.screen == "stats":
            stats_panel(c,s,date.fromtimestamp(now),self.pos)
            hint = [("← →","Compare"), ("0","Today"), ("Esc","Back")]
        elif self.screen == "settings":
            c.text(2,3,"Timer settings",WHITE)
            for i, key in enumerate(LIMITS):
                y = 5+i
                bg = SELECT if i==self.pos else BG
                c.fill(1,y,w-2,1,bg)
                suffix = " min" if key in PHASE else " rounds"
                val = str(s["settings"][key])+suffix
                c.text(2,y,("› " if i==self.pos else "  ")+LABELS[key],WHITE,bg,w-5-len(val))
                c.text(w-len(val)-2,y,val,MINT,bg)
            if h >= 17:
                c.text(2,11,"Edits keep elapsed time.",MUTED,limit=w-4)
                c.text(2,12,"n  Skip from the dashboard",MUTED,limit=w-4)
            hint = [("← →","Adjust"), ("Enter","Type"), ("↑ ↓","Move")]
        elif self.screen == "help":
            c.text(2,3,"Keyboard guide",WHITE)
            keys = [("Space","Start, pause or resume"), ("a / t","Add or view tasks"),
                    ("x","Finish current task"), ("c / s","Timer or history"), ("g / m","Sky or motion"),
                    ("r / n","Reset or skip phase"), ("q","Quit, keep timing")]
            for i,(key,desc) in enumerate(keys):
                c.text(2,4+i,key,MINT)
                c.text(10,4+i,desc,WHITE)
            if h >= 18:
                c.text(2,12,"Tasks    + / −  set target    e  rename    x  done / reopen",LILAC,limit=w-4)
                c.text(2,13,"Selecting a task assigns the entire current focus to it.",MUTED,limit=w-4)
        elif self.screen in ("reset","skip","finish"):
            if self.screen == "finish":
                key, minutes = self.pending_setting
                prompt = "Finish %s now?" % PHASE[key].lower()
                detail = ("Count %d focus minutes" if key=="focus" else "Set break to %d min") % minutes
                action = "Finish"
            elif self.screen == "skip":
                prompt, detail, action = "Skip this focus?", "No credit. Short break next.", "Skip"
            else:
                prompt, detail, action = "Reset this timer?", "Discard time on this timer.", "Reset"
            c.text(2,3,prompt,WHITE)
            c.text(2,5,detail,MUTED)
            hint = [("y",action), ("Esc","Cancel")]
        if self.field:
            label = {"task":"New task", "rename":"Rename task"}.get(self.field, LABELS.get(self.field))
            c.fill(0,h-4,w,3,PANEL)
            c.text(2,h-4,label,MINT,PANEL)
            c.text(2,h-3,clip(self.entry,w-6,tail=True)+"▏",WHITE,PANEL,w-4)
            hint = [("Enter","Save"),("Esc","Cancel")]
        if c is not outer:
            x,y = (outer.w-w)//2, (outer.h-h)//2
            for i in range(2,h-2):
                outer.rows[y+i][x:x+w] = c.rows[i]
            c,w,h = outer,outer.w,outer.h
        if self.note:
            c.text(2,h-2,clip(self.note,w-4),GOLD)
        else:
            c.hline(0,h-2,w)
        keyline(c,h-1,hint)
        return c

    def task_panel(self, c, s):
        tasks, w, h = s["tasks"], c.w, c.h
        self.pos = max(0,min(self.pos,len(tasks)-1))
        done = sum(t["done"] for t in tasks)
        c.text(2,3,"Tasks",WHITE)
        if not tasks:
            c.text(2,6,"Press a to add a task.",MINT)
            return
        meter(c, 10,3,w-12,done,len(tasks),MINT,BG)
        c.text(2, 4, "Enter moves this focus" if active_focus(s)
               else "Enter selects the next task", MUTED, limit=w-4)
        capacity = max(1,h-11)
        start = max(0,self.pos-capacity+1)
        width = min(26,w//3)
        for i,task in enumerate(tasks[start:start+capacity],start):
            y = 6+i-start
            bg = SELECT if i==self.pos else BG
            c.fill(1,y,w-2,1,bg)
            mark = "✓" if task["done"] else ("◆" if task["id"]==s["selected"] else "○")
            if active_focus(s) and task["id"]==s["clock"]["task"]:
                mark = "✦" if not task["done"] else "✓"
            c.text(2,y,("› " if i==self.pos else "  ")+mark,MINT if not task["done"] else MUTED,bg)
            c.text(6,y,clip(task["title"],w-width-10),MUTED if task["done"] else WHITE,bg)
            meter(c,w-width-2,y,width,task["sessions"],task["goal"],LILAC,bg)
        if not self.field:
            c.text(2,h-4,clip(tasks[self.pos]["title"],w-4),WHITE)
            c.text(2,h-3,clip("Target in focus sessions    x   Done or reopen",w-4),MUTED)

    def adjust(self, setting, value=None, delta=0):
        def update(d, now):
            amount = value if value is not None else max(1,min(LIMITS[setting],d["settings"][setting]+delta))
            try:
                configure(d,{setting:amount},now)
            except WouldFinish:
                self.pending_setting = setting, amount
                self.confirm_clock = d["clock"].copy()
                raise
        try:
            self.store.change(update)
        except WouldFinish:
            self.switch("finish",self.pos)

    def submit(self):
        if self.field == "task":
            # Add from the dashboard to focus now. In the list, Enter explicitly selects.
            from_home = self.add_from_home
            state = self.store.change(lambda d,_: add_task(d,self.entry,select=from_home))
            self.pos = len(state["tasks"])-1
            if from_home:
                self.switch("home")
                self.tell("Queued for next focus" if active_focus(state) and
                          state["clock"]["task"] != state["selected"] else "Task selected")
        elif self.field == "rename":
            self.store.change(lambda d,_: task_action(d,self.edit_id,"rename",self.entry))
        else:
            if not self.entry.isascii() or not self.entry.isdigit():
                raise ValueError("Type a whole number.")
            self.adjust(self.field,int(self.entry))
        self.field = None

    def key(self, k, s):
        self.note = ""
        if self.field:
            if k == "ESC":
                if self.field == "task" and self.add_from_home:
                    self.switch("home")
                self.field = None
            elif k == "ENTER":
                self.submit()
            elif k == "BACK":
                self.entry = self.entry[:-1]
            elif len(k)==1 and k.isprintable() and len(self.entry)<160:
                self.entry += k
            return True
        if k in ("ESC","q") and self.screen != "home":
            if self.screen=="finish":
                self.switch("settings",self.pos)
            else:
                self.switch("home")
        elif k == "m" and self.screen in ("home","atlas"):
            enable = self.force_still or not s["motion"]
            self.force_still = False
            self.store.change(lambda d,_: d.update(motion=enable))
        elif self.screen == "home":
            if k == "q":
                return False
            if k == " ":
                self.store.change(toggle, expected=s["clock"])
            elif k in ("t","a"):
                pos = next((i for i,t in enumerate(s["tasks"]) if t["id"]==s["selected"]),0)
                self.switch("tasks",pos)
                if k == "a":
                    self.field, self.entry, self.add_from_home = "task", "", True
            elif k == "x":
                task = focus_task(s)
                if task and not task["done"]:
                    self.store.change(lambda d,_: task_action(d,task["id"],"done"))
                    self.tell("✓ Task complete  ·  t to reopen")
                else:
                    self.tell("t  Choose a task")
            elif k in ("c","s","?"):
                self.switch({"c":"settings","s":"stats","?":"help"}[k])
            elif k == "g":
                self.switch("atlas",stage_for(s["sessions"]))
            elif k == "r" and s["clock"]["status"] != "ready":
                self.confirm_clock = s["clock"].copy()
                self.switch("reset")
            elif k == "n":
                if active_focus(s):
                    self.confirm_clock = s["clock"].copy()
                    self.switch("skip")
                else:
                    self.store.change(skip_phase, expected=s["clock"])
        elif self.screen in ("reset","skip","finish") and k == "y":
            def confirm(d, now):
                if self.screen=="skip":
                    skip_phase(d,now)
                elif self.screen=="finish":
                    key, value = self.pending_setting
                    configure(d,{key:value},now,finish=True)
                else:
                    d["clock"] = idle(d["clock"]["phase"],d["settings"])
            self.store.change(confirm,expected=self.confirm_clock)
            self.switch("home")
        elif self.screen == "atlas":
            if k == "z":
                self.immersive = not self.immersive
            elif k in ("LEFT","h","RIGHT","l"):
                self.pos = (self.pos+(1 if k in ("RIGHT","l") else -1))%len(STAGES)
            elif len(k)==1 and k in ATLAS_KEYS:
                self.pos = ATLAS_KEYS.index(k)
        elif self.screen == "stats":
            if k in ("LEFT","UP","h","k"):
                self.pos = min(6,self.pos+1)
            elif k in ("RIGHT","DOWN","l","j"):
                self.pos = max(0,self.pos-1)
            elif k=="0":
                self.pos = 0
        elif self.screen in ("tasks","settings"):
            items = s["tasks"] if self.screen=="tasks" else list(LIMITS)
            self.pos = max(0,min(self.pos,max(0,len(items)-1)))
            if k in ("UP","k","DOWN","j"):
                self.pos = max(0,min(len(items)-1,self.pos+(1 if k in ("DOWN","j") else -1)))
            elif self.screen == "tasks":
                if k == "a":
                    self.field, self.entry, self.add_from_home = "task", "", False
                elif items:
                    task = items[self.pos]
                    number = task["id"]
                    if k == "e":
                        self.field, self.entry, self.edit_id = "rename",task["title"],number
                    elif k in ("+","=","-"):
                        delta = -1 if k=="-" else 1
                        self.store.change(lambda d,_: task_action(d,number,"goal",delta))
                    elif k in ("ENTER","x"):
                        action = "select" if k=="ENTER" else ("reopen" if task["done"] else "done")
                        self.store.change(lambda d,_: task_action(d,number,action))
                        if k == "ENTER":
                            self.switch("home")
                            self.tell("Focus assigned" if active_focus(s) else "Task selected")
            else:
                setting = items[self.pos]
                if k == "ENTER":
                    self.field, self.entry = setting,""
                elif k in ("LEFT","h","RIGHT","l"):
                    delta = 1 if k in ("RIGHT","l") else -1
                    self.adjust(setting,delta=delta)
        return True


class Keyboard:
    """Decode split terminal key sequences and treat pasted text as one field value."""
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")
        self.pending = ""
        self.paste = None

    def feed(self, data):
        self.pending += self.decoder.decode(data)
        arrows = {"A":"UP","B":"DOWN","C":"RIGHT","D":"LEFT"}
        keys = {"\033":"ESC", "\n":"ENTER", "\r":"ENTER","\x7f":"BACK","\b":"BACK"}
        while self.pending:
            if self.paste is not None:
                end = self.pending.find("\033[201~")
                if end < 0:
                    # Preserve a possible partial terminator between reads.
                    self.paste = (self.paste + self.pending[:-5])[:512]
                    self.pending = self.pending[-5:]
                    break
                value = self.paste+self.pending[:end]
                self.pending = self.pending[end+6:]
                self.paste = None
                yield ("paste", clean(" ".join(value.splitlines())))
            elif self.pending.startswith(("\033[","\033O")):
                stop = next((i for i in range(2,len(self.pending)) if "@"<=self.pending[i]<="~"),None)
                if stop is None:
                    break
                sequence, self.pending = self.pending[:stop+1], self.pending[stop+1:]
                if sequence == "\033[200~":
                    self.paste = ""
                elif sequence in ("\033[I","\033[O"):
                    yield "FOCUS_IN" if sequence.endswith("I") else "FOCUS_OUT"
                elif sequence[-1] in arrows:
                    yield arrows[sequence[-1]]
            elif self.pending == "\033" and data:
                break
            else:
                char, self.pending = self.pending[0], self.pending[1:]
                yield keys.get(char,char)


@contextlib.contextmanager
def terminal_mode(fd):
    old = termios.tcgetattr(fd)
    def stop(*_):
        raise KeyboardInterrupt
    previous = {sig: signal.signal(sig,stop) for sig in (signal.SIGTERM,signal.SIGHUP)}
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\033[?1049h\033[?25l\033[?7l\033[?2004h\033[?1004h\033[2J")
        sys.stdout.flush()
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig,handler)
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd,termios.TCSANOW,old)
        sys.stdout.write(RESET+"\033[?1004l\033[?2004l\033[?7h\033[?25h\033[?1049l")
        sys.stdout.flush()


def transition(previous, canvas, fraction):
    # Wipe whole rows so a wide character can never be split across frames.
    edge = int(canvas.h * smooth(fraction))
    canvas.rows[edge:] = previous[edge:]


def interactive(store, still, blocks=False, showcase=None, preview_count=0, eco=False):
    fd = sys.stdin.fileno()
    app = UI(store, still)
    keyboard = Keyboard()
    data_version = store.data_version() if store else None
    state = store.current() if store else initial()
    default_fps = 4 if eco else FPS
    focused = True
    tour = showcase == "demo"
    if showcase is not None:
        state["sessions"] = preview_count
        app.switch("atlas", 0 if tour else showcase)
        app.preview = True
        app.tour = tour
        if tour:
            app.atlas_motion.duration = 2.3
    previous_rows = []
    previous_screen = app.screen
    wipe_rows = None
    last_draw = None
    last_tick = time.monotonic()
    sky_time = 5. if still or not state["motion"] else 0.
    next_poll = 0.
    next_stage = sky_time + TOUR_SECONDS
    color = "NO_COLOR" not in os.environ
    with terminal_mode(fd):
        while True:
            tick, now = time.monotonic(), time.time()
            if store and tick >= next_poll:
                before = state["clock"]
                version = store.data_version()
                expired = before["status"] == "running" and now >= before["due"]
                if expired or version != data_version:
                    data_version = version
                    state = store.current()
                if before["phase"] != state["clock"]["phase"] and before["status"] == "running":
                    sys.stdout.write("\a")
                    sys.stdout.flush()
                next_poll = tick + (.35 if focused else 1.)
            w,h = viewport()
            resized = last_draw is None or last_draw[:2] != (w,h)
            animated = focused and state["motion"] and not app.force_still
            if resized or not animated:
                wipe_rows = None
            elif previous_screen != app.screen:
                wipe_rows, wipe_start = previous_rows, tick
            previous_screen = app.screen
            moving = animated and app.screen in ("home","atlas")
            if moving:
                sky_time += tick - last_tick
            last_tick = tick
            if tour and sky_time >= next_stage:
                app.pos = (app.pos + 1) % len(STAGES)
                next_stage = sky_time + TOUR_SECONDS
            fps = default_fps
            if moving:
                stage = app.pos if app.screen=="atlas" else stage_for(state["sessions"])
                if STAGES[stage][0] == "aurora":
                    # A dense sky sends more ink per frame. Bound its refresh rate
                    # separately from the clock and keyboard on large displays.
                    fps = min(fps, max(2, min(10, 60000//(w*h))))
            frame = math.floor(sky_time * fps) / fps
            # In idle or still views only repaint on an event, a new day or a clock tick.
            date_key = date.fromtimestamp(now)
            draw_key = (w,h,frame,date_key,app.screen,app.field,app.entry,app.note,
                        bool(app.note and tick >= app.expires),app.pos,
                        state["revision"],state["motion"],app.force_still,remaining(state["clock"],now))
            if draw_key != last_draw or wipe_rows is not None:
                canvas = app.draw(state,w,h,now,frame,color,blocks)
                if wipe_rows is not None:
                    fraction = (tick-wipe_start)/.20
                    if fraction >= 1:
                        wipe_rows = None
                    else:
                        transition(wipe_rows,canvas,fraction)
                if resized:
                    previous_rows = []
                lines = ["\033[2J"] if resized else []
                lines.extend(frame_diff(previous_rows,canvas.rows,color))
                if lines:
                    sys.stdout.write("".join(lines))
                    sys.stdout.flush()
                previous_rows = canvas.rows
                last_draw = draw_key
            timeout = max(.005,frame+1/fps-sky_time-(time.monotonic()-tick)) if moving else (.2 if focused else 1.)
            if wipe_rows is not None:
                timeout = min(timeout,.025)
            if keyboard.pending == "\033" and keyboard.paste is None:
                timeout = .035
            if select.select([fd], [], [], timeout)[0]:
                data = os.read(fd,4096)
                if not data:
                    return
            elif keyboard.pending == "\033" and keyboard.paste is None:
                data = b""
            else:
                continue
            for key in keyboard.feed(data):
                try:
                    if key in ("FOCUS_IN","FOCUS_OUT"):
                        focused = key == "FOCUS_IN"
                        next_poll = 0.
                        last_tick = time.monotonic()
                        continue
                    if isinstance(key,tuple):
                        if app.field:
                            app.entry = (app.entry + key[1])[:160]
                    elif showcase is not None:
                        if key in ("q","ESC"):
                            return
                        if key == "m":
                            app.force_still = not app.force_still
                        else:
                            app.key(key,state)
                            next_stage = sky_time + TOUR_SECONDS
                    else:
                        if not app.key(key,state):
                            return
                        if not app.field:
                            state = store.current()
                except ValueError as err:
                    app.tell(str(err))
            last_draw = (w,h,"changed")


def arguments():
    p = argparse.ArgumentParser(prog="starpomo", description=TAGLINE,
                                epilog="Space starts or pauses, a adds a task, t shows tasks, ? shows shortcuts.")
    p.add_argument("--version",action="version",version="StarPomo "+VERSION)
    p.add_argument("--eco",action="store_true",help="limit animation to four frames per second")
    p.add_argument("--static",action="store_true",help="freeze the sky and screen transitions")
    p.add_argument("--blocks",action="store_true",help="use block characters for particles")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("status",help="show timer and progress")
    sub.add_parser("tasks",help="list tasks, IDs, and targets")
    sub.add_parser("stats",help="show the past seven days")
    backup = sub.add_parser("backup",help="save a separate copy of your progress")
    backup.add_argument("path",nargs="?",help="new SQLite file (defaults to your StarPomo backups folder)")
    add = sub.add_parser("add",help="add a task")
    add.add_argument("title",nargs="+")
    add.add_argument("--goal",type=int,default=1,help="target number of focus sessions")
    for key, desc in (("use","select a task for the entire current focus"),("done","complete a task"),
                      ("reopen","reopen a completed task")):
        command = sub.add_parser(key,help=desc)
        command.add_argument("id",type=int)
    config = sub.add_parser("config",help="show or change defaults")
    config.add_argument("--finish",action="store_true",help="confirm a new duration shorter than elapsed time")
    for key,limit in LIMITS.items():
        unit = "minutes" if key in PHASE else "sessions"
        config.add_argument("--"+key,type=int,metavar="N",help="1–%d %s"%(limit,unit))
    sub.add_parser("demo",help="watch every sky without recording progress")
    sky = sub.add_parser("sky",help="watch a sky (use --static for a still)")
    sky.add_argument("stage",nargs="?",choices=[stage[0] for stage in STAGES])
    return p


def show_sky(args, is_tty):
    if args.cmd == "demo":
        index, count = 0, 0
    elif args.stage:
        index = next(i for i,st in enumerate(STAGES) if st[0]==args.stage)
        count = STAGES[index][2]
    else:
        count = Store().current()["sessions"]
        index = stage_for(count)
    if is_tty and sys.stdin.isatty() and not args.static:
        interactive(None,False,args.blocks,showcase="demo" if args.cmd=="demo" else index,preview_count=count,eco=args.eco)
        return
    cols,rows = shutil.get_terminal_size((78,26))
    w,h = min(110,max(8,cols-1)),min(30,max(4,rows-4))
    c = Canvas(w,h,blocks=args.blocks,still=True)
    c.art(0,0,w,h,index,5.,count)
    print("✦  StarPomo  /  "+STAGES[index][1])
    for row in c.rows:
        print(ansi_row(row,is_tty and "NO_COLOR" not in os.environ))


def main():
    args = arguments().parse_args()
    is_tty = sys.stdout.isatty()
    if args.cmd in ("demo","sky"):
        show_sky(args,is_tty)
        return
    store = Store()
    s = store.current()
    if args.cmd == "add":
        title = " ".join(args.title)
        s = store.change(lambda d,_: add_task(d,title,args.goal))
        print("Added #%d  %s" % (s["tasks"][-1]["id"],clean(title)))
    elif args.cmd in ("use","done","reopen"):
        action = "select" if args.cmd == "use" else args.cmd
        s = store.change(lambda d,_: task_action(d,args.id,action))
        print("%s  #%d  %s" % ({"select":"Selected","done":"Completed","reopen":"Reopened"}[action],
                              args.id,get_task(s,args.id)["title"]))
    elif args.cmd == "tasks":
        if not s["tasks"]:
            print("No tasks yet. Try starpomo add Read chapter 1")
        for task in s["tasks"]:
            mark = "✓" if task["done"] else ("◆" if task["id"] == s["selected"] else "○")
            print("%s  #%d  %s  %d/%d" % (mark,task["id"],task["title"],task["sessions"],task["goal"]))
    elif args.cmd == "backup":
        print("Backup saved to",store.backup(args.path))
    elif args.cmd == "stats":
        for i in range(6,-1,-1):
            dt = date.today()-timedelta(days=i)
            record = day_record(s,dt)
            print("%s   %2d sessions   %3d min" % (dt.isoformat(),record["rounds"],record["seconds"]//60))
        print(daily_note(s,date.today()))
        print("Streak   %d days" % streak(s,date.today()))
        print("All time   %d sessions   %d min"%(s["sessions"],s["seconds"]//60))
    elif args.cmd == "config":
        changes = {k:getattr(args,k) for k in LIMITS if getattr(args,k) is not None}
        if changes:
            s = store.change(lambda d,now: configure(d,changes,now,finish=args.finish))
        print(("Focus {focus} min · Short break {short} min · Long break {long} min "
               "after {every} focus sessions · Daily goal {daily}").format(**s["settings"]))
    elif args.cmd == "status" or not (is_tty and sys.stdin.isatty()):
        c = s["clock"]
        print("%s · %s · %s"%(PHASE[c["phase"]],c["status"],clock_text(remaining(c,time.time()))))
        print("Task · "+current_task(s))
        print("Today · %d/%d sessions · %d min" % day_summary(s,date.today()))
        print("%s · %d focus sessions · %d min"%(STAGES[stage_for(s["sessions"])][1],s["sessions"],s["seconds"]//60))
    else:
        interactive(store,args.static,args.blocks,eco=args.eco)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt,EOFError,BrokenPipeError):
        pass
    except (sqlite3.Error,OSError,ValueError) as err:
        print("StarPomo: "+str(err),file=sys.stderr)
        sys.exit(1)
