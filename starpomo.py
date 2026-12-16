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

VERSION = "1.0.0"
STAGES = (("star", "First light", 0), ("planet", "Ringed planet", 1),
          ("system", "Solar system", 4), ("galaxy", "Spiral galaxy", 12))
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


def skip_break(s, now):
    if s["clock"]["phase"] != "focus":
        s["clock"] = idle("focus", s["settings"])
        s["last"] = "Break skipped"


def configure(s, changes):
    for key, value in changes.items():
        if key not in LIMITS or not 1 <= value <= LIMITS[key]:
            raise ValueError("Choose a value from 1 to %d." % LIMITS.get(key, 1))
    s["settings"].update(changes)
    if s["clock"]["status"] == "ready" and s["clock"]["phase"] in changes:
        s["clock"] = idle(s["clock"]["phase"], s["settings"])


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
        self.db = sqlite3.connect(str(folder / "sky.sqlite3"), timeout=5, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS observatory (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute("INSERT OR IGNORE INTO observatory VALUES (1, ?)", (json.dumps(initial()),))

    def read(self):
        return upgrade(json.loads(self.db.execute("SELECT data FROM observatory WHERE id=1").fetchone()[0]))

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


@functools.lru_cache(maxsize=128)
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


def star_particle(index, seed, t):
    u, v, k, a = seed
    period = 3.2 + 4.8 * k
    clock = t / period + u * 11
    life = clock % 1
    # Each new generation ignites somewhere else, then drifts and burns out.
    cycle = int(clock)
    x0 = ((u + cycle * .38197) % 1 - .5) * 2.05
    y0 = ((v + cycle * .23607) % 1 - .5) * 1.32
    x = x0 + (life - .5) * (.18 + .22 * a)
    y = y0 - life * (.09 + .13 * v) + .036 * math.sin(6 * life + a * 8)
    pulse = math.sin(math.pi * life) ** 1.6
    return x, y, pulse * (.29 + .69 * a), (ICE, LILAC, MINT, PEARL)[index % 4]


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


FORMATIONS = (star_particle, planet_particle, system_particle, galaxy_particle)


class SkyMotion:
    """Keep the source and age of a formation independent of timer deadlines."""
    def __init__(self):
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
        blend = min(1., age / FORMATION_SECONDS)
        return self.source if blend < 1 else None, blend, age


class Starfield:
    def __init__(self, canvas, x, y, w, h):
        self.canvas, self.x, self.y = canvas, x, y
        self.w, self.h = w, h
        self.scale = min(w * .45, h * 1.22)
        self.levels = [[-1.] * w for _ in range(h)]

    def light(self, x, y, strength, color, glyph=None):
        col = round((self.w - 1) * .5 + x * self.scale)
        row = round((self.h - 1) * .5 + y * self.scale * .49)
        if strength < .085 or not (0 <= col < self.w and 0 <= row < self.h):
            return
        if strength < self.levels[row][col]:
            return
        self.levels[row][col] = strength
        if glyph is None:
            palette = ("·", "░", "▒", "▓", "█") if self.canvas.blocks else ("·", ".", "•", "+", "✦")
            glyph = palette[sum(strength >= cut for cut in (.33, .54, .76, .94))]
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
        pulse = .70 + .29*math.cos(t*1.6 + i*2.5)
        field.flare(x, y, opacity * pulse, (ICE, LILAC, MINT, GOLD)[i % 4])
        if i == 0:
            continue
        start_x, start_y = points[i-1]
        steps = max(2, round(field.scale * math.hypot(x-start_x, y-start_y)))
        for j in range(1, steps):
            u = j / steps
            delay = cursor - (i-1+u)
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
    if opacity < .1:
        return
    if stage == 0:
        constellation(field, t, opacity)
        # These larger stars bloom on alternate beats. Nearby sparks share their drift.
        for i in range(5):
            period = 3.7 + i * .31
            life = (t / period + i * .219) % 1
            generation = int(t / period + i * .219)
            x = ((i * .618 + generation * .38 + .32) % 1 - .5) * 1.84 + life * .11
            y = ((i * .414 + generation * .24 + .67) % 1 - .5) * 1.20 - life * .13
            field.flare(x, y, opacity * math.sin(life * math.pi)**1.3, SKY_COLORS[i])
    elif stage == 1:
        x, y = ellipse(.92, t * .49 + 1.1, .57, -.32)
        field.flare(x, y, opacity, PEARL)
    elif stage == 2:
        field.flare(0, 0, opacity * (1. + .12 * math.sin(t * 2)), GOLD)
        for i, (radius, speed, start) in enumerate(zip((.27,.49,.73,.98),(.67,.45,.30,.20),(1.1,3.2,5.2,2.4))):
            x, y = ellipse(radius, start + speed * t, .48, -.24)
            field.light(x, y, opacity * 1.1, (MINT,GOLD,ICE,LILAC)[i], "●")
    else:
        field.flare(0, 0, opacity * 1.12, PEARL)


def paint_sky(canvas, x, y, w, h, stage, t, count):
    field = Starfield(canvas, x, y, w, h)
    old, blending, age = canvas.motion.sample(stage, t, canvas.still)
    # A sparse, slowly twinkling layer gives fast particles a fixed point of reference.
    seeds = dust_seeds(max(32, min(2600, int(w * h * .87))))
    for u, v, k, a in seeds[:max(6, len(seeds)//12)]:
        field.light((2*u-1)*w/(2*field.scale), (2*v-1)*h/(.98*field.scale),
                    .12 + .16*(.5+.5*math.sin(t + k*8)), DUST, "·")
    target = FORMATIONS[stage]
    source = FORMATIONS[old] if old is not None else None
    for index, seed in enumerate(seeds):
        if stage == 0 and old is None and index % 5:
            continue
        # The same particle ID travels between its old and new positions.
        px, py, power, color = target(index, seed, t)
        if source:
            ox, oy, old_power, old_color = source(index, seed, t)
            mix = smooth((blending - seed[1] * .20) / .80)
            arc = math.sin(mix * math.pi) * (seed[2] - .5) * .53
            px, py = ox+(px-ox)*mix+arc, oy+(py-oy)*mix-arc*.65
            power = old_power + (power-old_power)*mix
            color = old_color if mix < .5 else color
        elif age < 2.7:
            power *= smooth((age - seed[1]*2.1 + .15)/.62)
        if old == 0 and index % 5:
            power *= smooth(blending)
        if stage == 0 and source and index % 5:
            power *= 1 - smooth(blending)
        field.light(px, py, power, color)
    if source:
        landmarks(field, old, t, 1-smooth(blending))
    landmarks(field, stage, t, smooth(blending) * smooth((age+.1)/.8))
    if stage == 3:
        for i in range(min(count, 72)):
            r = .30 + (i * .618 % 1) * .65
            angle = i % 3 * math.tau / 3 + 4.7*r + t*(.14+.075/(.3+r))
            xx, yy = ellipse(r, angle, .54, -.40)
            field.light(xx, yy, (.68+.25*math.sin(t*1.4+i))*smooth(blending), PEARL)
    if 0 <= canvas.burst < 2:
        celebrate(field, canvas.burst)
    # A comet crosses diagonally every few seconds, with a finite, fading tail.
    cycle = int((t + 1.1) / 6.5)
    flight = ((t + 1.1) % 6.5) / 2.35
    if flight <= 1.25:
        side = 1 if cycle % 2 == 0 else -1
        for n in reversed(range(8)):
            d = flight - n*.022
            xx = side * (d*2.65-1.33)
            yy = (cycle*.47 % .55) - .60 + d*.83
            strength = (1-n/8)**1.45 * smooth(d*10) * smooth((1.18-d)*8)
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


def ansi_row(row,color):
    if not color:
        return "".join(c for c,_,_ in row)
    pieces, fg, bg = [],None,None
    for char,f,b in row:
        if not char:
            continue
        if b != bg or (char != " " and f != fg):
            codes=[]
            if b != bg:
                codes.append("48;2;%d;%d;%d" % b)
                bg=b
            if char != " " and f != fg:
                codes.append("38;2;%d;%d;%d" % f)
                fg=f
            pieces.append("\033["+";".join(codes)+"m")
        pieces.append(char)
    return "".join(pieces)+RESET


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
        return "Galaxy   ·   %d sessions" % count, 1.
    name, goal = STAGES[current+1][1:]
    start = STAGES[current][2]
    return "Next   %s    %d/%d" % (name, count, goal), (count-start)/(goal-start)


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
    action = {"ready": "Start", "running": "Pause", "paused": "Resume"}[status]
    stage = stage_for(s["sessions"])
    left = clock_text(remaining(clock, now))
    rounds, target, minutes = day_summary(s, date.fromtimestamp(now))
    task = focus_task(s)
    message = note or s["last"]
    if phase != "focus" and not note:
        message = (s["last"] + "   ·   " if s["last"] else "") + "n  Skip break"
    c.text(2, 0, "✦  S T A R P O M O", LILAC)
    badge = "STILL" if c.still else "LIVE"
    if w >= 62:
        total = s["seconds"] // 60
        badge = "%d h %02d min focused    %s" % (total//60, total%60, badge)
        if h < 22:
            badge = "Today  %d/%d   ·   %d min    %s" % (rounds, target, minutes, "STILL" if c.still else "LIVE")
    c.text(w-len(badge)-2, 0, badge, MUTED)
    c.hline(0, 1, w)
    if w >= 72 and h >= 19:
        side = min(43, max(30, w//3+2))
        split = w-side-1
        c.fill(split+1, 2, side, h-4, PANEL)
        for y in range(2, h-2):
            c.text(split, y, "│", RULE)
        c.text(2, 3, STAGES[stage][1], WHITE)
        c.text(split-8, 3, "%02d / 04"%(stage+1), MUTED)
        c.art(1, 4, split-2, h-10, stage, frame, s["sessions"])
        label, fraction = next_stage_info(s)
        c.text(2, h-6, clip(label, split-4), LILAC)
        bar(c, 2, h-5, split-4, fraction, LILAC)
        hint = "a  Add a task" if not task else "x  Mark task done"
        if task and task["done"]:
            hint = "✓ Done  ·  t  Choose next task"
        if phase != "focus":
            hint = "n  Skip break"
        if active_focus(s) and clock["task"] != s["selected"] and s["selected"]:
            hint = "Next  " + get_task(s, s["selected"])["title"]
        if message and len(message) > split-4 and phase != "focus" and not note:
            message = "Focus complete  ·  n  Skip break"
        c.text(2, h-3, clip(message or hint, split-4), GOLD if message else MUTED)
        px, pw = split+3, side-4
        c.text(px, 3, PHASE[phase].upper(), accent, PANEL)
        c.text(w-2-len(status), 3, status.upper(), MUTED, PANEL)
        big_time(c, px+(pw-(4*len(left)-3))//2, 5, left, WHITE, PANEL)
        timer_bar(c, px, 11, pw, clock, now, frame, accent, PANEL)
        c.text(px, 13, "UP NEXT" if phase != "focus" else "CURRENT TASK", MUTED, PANEL)
        c.text(px, 14, clip(task_caption(s), pw), WHITE, PANEL)
        if task:
            meter(c, px, 15, pw, task["sessions"], task["goal"], LILAC)
        else:
            c.text(px, 15, "a  Add a task", LILAC, PANEL)
        if h >= 22:
            c.text(px, 17, "TODAY", MUTED, PANEL)
            c.text(px+pw-len(str(minutes))-4, 17, "%d min" % minutes, WHITE, PANEL)
            meter(c, px, 18, pw, rounds, target, MINT)
        if h >= 25:
            until = max(1, s["settings"]["every"] - s["cycle"])
            c.text(px, 20, "NEXT LONG BREAK", MUTED, PANEL)
            c.text(px, 21, "In %d session%s" % (until, "" if until == 1 else "s"), WHITE, PANEL)
        if h >= 29:
            upcoming = get_task(s, s["selected"])
            if upcoming is None or upcoming == task:
                upcoming = next((t for t in s["tasks"] if t != task and not t["done"]), None)
            c.text(px, 24, "IN QUEUE", MUTED, PANEL)
            c.text(px, 25, clip(upcoming["title"] if upcoming else "a  Add a task", pw), LILAC, PANEL)
    else:
        c.text(2, 2, STAGES[stage][1], LILAC)
        c.text(w-6, 2, "%d/4" % (stage+1), MUTED)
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
    if w < 44:
        keys = [("Space",action), ("t","Tasks"), ("?","Help")]
    keyline(c,h-1,keys)


def stats_panel(c, s, today):
    w = c.w
    rounds, goal, minutes = day_summary(s, today)
    c.text(2, 3, "Focus history", WHITE)
    if w >= 58:
        c.text(w-28, 3, ("%d min today" % minutes).rjust(26), MINT)
    days = [today-timedelta(days=i) for i in range(6, -1, -1)]
    peak = max([goal] + [day_record(s, dt)["rounds"] for dt in days])
    for i, dt in enumerate(days):
        n = day_record(s,dt)["rounds"]
        y = 4+i
        color = MINT if dt == today else LILAC
        c.text(2, y, "Today" if dt==today else dt.strftime("%a"), color)
        width = w-17
        bar(c, 9, y, width, n/peak, color)
        c.text(w-7, y, str(n).rjust(4), color)
    if c.h >= 16:
        c.text(2,12,clip("Today   %d/%d sessions  ·  %d min" % (rounds, goal, minutes), w-4), MINT)
    if c.h >= 18:
        c.text(2,14,clip("All time   %d sessions  ·  %d min" % (s["sessions"],s["seconds"]//60),w-4), WHITE)
    if c.h >= 21:
        c.text(2,16,"Daily history starts with this version.",MUTED,limit=w-4)


class UI:
    def __init__(self, store, still):
        self.store = store
        self.force_still = still
        self.motion = SkyMotion()
        self.atlas_motion = SkyMotion()
        self.preview = self.tour = False
        self.screen = "home"
        self.pos = 0
        self.field = None
        self.add_from_home = False
        self.entry = self.note = ""
        self.expires = 0.
        self.celebration = None
        self.previous_sessions = None
        self.confirm_clock = None
        self.edit_id = None

    def switch(self, name, pos=0):
        self.screen, self.pos = name, pos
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
        if self.screen == "home":
            if self.previous_sessions is not None and s["sessions"] > self.previous_sessions and not still:
                self.celebration = frame
            self.previous_sessions = s["sessions"]
            if self.celebration is not None and not still:
                c.burst = frame-self.celebration
            dashboard(c, s, now, frame, self.note)
            return c
        c.text(2, 0, "✦  S T A R P O M O", LILAC)
        if not self.preview and w >= 55:
            c.text(23,0,PHASE[s["clock"]["phase"]] + "  " + clock_text(remaining(s["clock"],now)), MINT)
        c.text(w-11, 0, "q   Close" if self.preview else "Esc  Back", MUTED)
        c.hline(0, 1, w)
        hint = [("Esc","Back")]
        if self.screen == "atlas":
            stage = self.pos
            title = STAGES[stage][1]
            threshold = STAGES[stage][2]
            c.text(2,3,"Sky atlas",WHITE)
            c.text(2,5,"%02d / 04   %s" % (stage+1,title),LILAC)
            detail = "Unlocks at %d focus session%s" % (threshold, "" if threshold == 1 else "s")
            if self.preview and stage == 0:
                detail = "Starting sky"
            elif not self.preview and s["sessions"] >= threshold:
                detail = "Discovered"
            c.text(2,6,detail,MUTED)
            c.art(1,7,w-2,h-10,stage,frame,max(s["sessions"],threshold))
            hint = [("← →","Browse"), ("1–4","Jump"), ("m","Motion"), ("q","Close")]
            if self.tour and w > 60:
                c.text(w-19,3,"Evolution tour",MINT)
        elif self.screen == "tasks":
            self.task_panel(c, s)
            hint = [("a","Add"), ("x","Done"), ("+/-","Goal"), ("e","Rename"), ("Enter","Select"), ("↑ ↓","Move")]
        elif self.screen == "stats":
            stats_panel(c, s, date.fromtimestamp(now))
        elif self.screen == "settings":
            c.text(2,3,"Timer settings",WHITE)
            for i, key in enumerate(LIMITS):
                y = 5+i
                bg = SELECT if i==self.pos else BG
                c.fill(1,y,w-2,1,bg)
                c.text(2,y,("› " if i==self.pos else "  ")+LABELS[key],WHITE,bg)
                suffix = " min" if key in PHASE else " rounds"
                val = str(s["settings"][key])+suffix
                c.text(w-len(val)-2,y,val,MINT,bg)
            if h >= 17:
                c.text(2,11,"New lengths take effect on the next timer.",MUTED,limit=w-4)
            hint = [("← →","Adjust"), ("Enter","Type"), ("↑ ↓","Move")]
        elif self.screen == "help":
            c.text(2,3,"Keyboard guide",WHITE)
            keys = [("Space","Start, pause or resume"), ("a / t","Add or view tasks"),
                    ("x","Finish current task"), ("c / s","Timer or history"), ("g / m","Sky or motion"),
                    ("r / n","Reset or skip break"), ("q","Quit, keep timing")]
            for i,(key,desc) in enumerate(keys):
                c.text(2,4+i,key,MINT)
                c.text(10,4+i,desc,WHITE)
            if h >= 18:
                c.text(2,12,"Tasks    + / −  set target    e  rename    x  done / reopen",LILAC,limit=w-4)
                c.text(2,13,"Selecting a task assigns the entire current focus to it.",MUTED,limit=w-4)
        elif self.screen == "reset":
            c.text(2,3,"Reset this timer?",WHITE)
            c.text(2,5,"Elapsed time in this timer will be lost.",MUTED)
            hint = [("y","Reset"), ("Esc","Cancel")]
        if self.field:
            label = {"task":"New task", "rename":"Rename task"}.get(self.field, LABELS.get(self.field))
            c.fill(0,h-4,w,3,PANEL)
            c.text(2,h-4,label,MINT,PANEL)
            c.text(2,h-3,clip(self.entry,w-6,tail=True)+"▏",WHITE,PANEL,w-4)
            hint = [("Enter","Save"),("Esc","Cancel")]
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
            self.store.change(lambda d,_: configure(d,{self.field:int(self.entry)}))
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
                self.store.change(skip_break, expected=s["clock"])
        elif self.screen == "reset" and k == "y":
            self.store.change(lambda d,_: d.update(clock=idle(d["clock"]["phase"],d["settings"])),
                              expected=self.confirm_clock)
            self.switch("home")
        elif self.screen == "atlas":
            if k in ("LEFT","h","RIGHT","l"):
                self.pos = (self.pos+(1 if k in ("RIGHT","l") else -1))%4
            elif k in ("1","2","3","4"):
                self.pos = int(k)-1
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
                    def adjust(d, _):
                        value = d["settings"][setting] + delta
                        configure(d,{setting:max(1,min(LIMITS[setting],value))})
                    self.store.change(adjust)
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
        sys.stdout.write("\033[?1049h\033[?25l\033[?7l\033[?2004h\033[2J")
        sys.stdout.flush()
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig,handler)
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd,termios.TCSANOW,old)
        sys.stdout.write(RESET+"\033[?2004l\033[?7h\033[?25h\033[?1049l")
        sys.stdout.flush()


def transition(previous, canvas, fraction):
    # Wipe whole rows so a wide character can never be split across frames.
    edge = int(canvas.h * smooth(fraction))
    canvas.rows[edge:] = previous[edge:]


def interactive(store, still, blocks=False, showcase=None, preview_count=0):
    fd = sys.stdin.fileno()
    app = UI(store, still)
    keyboard = Keyboard()
    state = store.current() if store else initial()
    tour = showcase == "demo"
    if showcase is not None:
        state["sessions"] = preview_count
        app.switch("atlas", 0 if tour else showcase)
        app.preview = True
        app.tour = tour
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
                state = store.current()
                if before["phase"] != state["clock"]["phase"] and before["status"] == "running":
                    sys.stdout.write("\a")
                next_poll = tick + .35
            size = shutil.get_terminal_size((80, 24))
            w, h = max(1,min(180,size.columns)), max(1,min(60,size.lines))
            resized = last_draw is None or last_draw[:2] != (w,h)
            animated = state["motion"] and not app.force_still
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
            frame = math.floor(sky_time * FPS) / FPS
            draw_key = (w,h,frame,int(now),app.screen,app.field,app.entry,app.note,app.pos,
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
                for y, row in enumerate(canvas.rows):
                    if y < len(previous_rows) and previous_rows[y] == row:
                        continue
                    lines.append("\033[%d;1H" % (y+1) + ansi_row(row,color))
                if lines:
                    sys.stdout.write("".join(lines))
                    sys.stdout.flush()
                previous_rows = canvas.rows
                last_draw = draw_key
            timeout = max(.002, frame + 1/FPS - sky_time - (time.monotonic()-tick)) if moving else .18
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
    p = argparse.ArgumentParser(prog="starpomo", description="A focus timer with an evolving sky.",
                                epilog="Space starts or pauses, a adds a task, t shows tasks, ? shows shortcuts.")
    p.add_argument("--version",action="version",version="StarPomo "+VERSION)
    p.add_argument("--static",action="store_true",help="freeze the sky and screen transitions")
    p.add_argument("--blocks",action="store_true",help="use block characters for particles")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("status",help="show timer and progress")
    sub.add_parser("tasks",help="list tasks, IDs, and targets")
    sub.add_parser("stats",help="show the past seven days")
    add = sub.add_parser("add",help="add a task")
    add.add_argument("title",nargs="+")
    add.add_argument("--goal",type=int,default=1,help="target number of focus sessions")
    for key, desc in (("use","select a task for the entire current focus"),("done","complete a task"),
                      ("reopen","reopen a completed task")):
        command = sub.add_parser(key,help=desc)
        command.add_argument("id",type=int)
    config = sub.add_parser("config",help="show or change defaults")
    for key,limit in LIMITS.items():
        unit = "minutes" if key in PHASE else "sessions"
        config.add_argument("--"+key,type=int,metavar="N",help="1–%d %s"%(limit,unit))
    sub.add_parser("demo",help="watch all four skies without recording progress")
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
        interactive(None,False,args.blocks,showcase="demo" if args.cmd=="demo" else index,preview_count=count)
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
    elif args.cmd == "stats":
        for i in range(6,-1,-1):
            dt = date.today()-timedelta(days=i)
            record = day_record(s,dt)
            print("%s   %2d sessions   %3d min" % (dt.isoformat(),record["rounds"],record["seconds"]//60))
        print("All time   %d sessions   %d min"%(s["sessions"],s["seconds"]//60))
    elif args.cmd == "config":
        changes = {k:getattr(args,k) for k in LIMITS if getattr(args,k) is not None}
        if changes:
            s = store.change(lambda d,_: configure(d,changes))
        print(("Focus {focus} min · Short break {short} min · Long break {long} min "
               "after {every} focus sessions · Daily goal {daily}").format(**s["settings"]))
    elif args.cmd == "status" or not (is_tty and sys.stdin.isatty()):
        c = s["clock"]
        print("%s · %s · %s"%(PHASE[c["phase"]],c["status"],clock_text(remaining(c,time.time()))))
        print("Task · "+current_task(s))
        print("Today · %d/%d sessions · %d min" % day_summary(s,date.today()))
        print("%s · %d focus sessions · %d min"%(STAGES[stage_for(s["sessions"])][1],s["sessions"],s["seconds"]//60))
    else:
        interactive(store,args.static,args.blocks)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt,EOFError,BrokenPipeError):
        pass
    except (sqlite3.Error,OSError,ValueError) as err:
        print("StarPomo: "+str(err),file=sys.stderr)
        sys.exit(1)
