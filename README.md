# StarPomo

A cool, short Pomodoro timer in your terminal.

Watch a sky full of stars come together as one after your first focus session. Each focus session takes you closer to a new sky. It's like leveling in a videogame.

![StarPomo running in a terminal with animated skies and a seven-day focus chart](preview.gif)

The preview uses sample tasks and skips ahead between sessions.

## Try it


```sh
git clone https://github.com/omgkimen/starpomo.git
cd starpomo
python3 starpomo.py demo
```

Press `q` to leave the tour. Run `python3 starpomo.py` for the timer. To use `starpomo` from any directory, install the single script in a directory on your PATH.

```sh
mkdir -p ~/.local/bin
install -m 755 starpomo.py ~/.local/bin/starpomo
```

If your shell cannot find the command, add `export PATH="$HOME/.local/bin:$PATH"` to your shell startup file, then open a new terminal.

## First session

1. Press **a**, type a task and press **Enter**.
2. Press **t**, then **+** or **-** to estimate how many sessions you need. **Enter** selects the highlighted task.
3. Press **Space** to start, pause or resume.
4. At the end StarPomo credits the task and queues a break. **Space** starts it. **n** skips it. Mark the task done with **x** when you finish the work.

The defaults are 25 minutes of focus, a 5 minute break, and a 15 minute break every four completed focus sessions. Each phase waits for you to start it.

### Change a timer while it's running

Press **c** and select a setting with **↑ ↓**. Press **Enter**, type a new value and press **Enter** again. **← →** adjust one minute at a time. The change applies immediately, including when paused. For example, after 10 minutes of a 60 minute focus, changing its length to 30 leaves 20 minutes. If the new length has already elapsed, **y** ends the phase and applies the shorter length. **Esc** keeps the original timer.

| Key | Action |
| --- | --- |
| **n** | Skip a phase. A running or paused focus asks for **y** first. Skipped focus goes to a short break with no credit or change to the long break cycle. |
| **r** | Reset the current timer after confirmation |
| **a** | Add a task. During an assigned focus session, a new dashboard task goes next. |
| **t** | Browse tasks with **↑ ↓**. **Enter** assigns the entire current focus, including time already spent. |
| **e** in Tasks | Edit the highlighted task name |
| **x** | Finish a task. Press **x** in Tasks to reopen it. |
| **s** | Compare days with **← →**. Press **0** to jump to today. |
| **g** | Explore the sky atlas with the arrow keys. Press **z** for a full-screen sky |
| **m** | Toggle animation |
| **?** | Show shortcuts |
| **Esc** | Cancel an edit or go back |
| **q** | Close the current screen or quit from the dashboard |

A task target is an estimate. Reaching it leaves the task open until you finish it. Checking off an active task keeps its current round assigned until it ends or you reassign it.

## Focus history

The dashboard tracks today's session goal. Press **s** for a seven-day chart of completed minutes, session counts, total time and your current streak. Each selected day compares with the day before it. A streak counts consecutive days with at least one completed focus. Yesterday's streak stays available all day while you work toward today's first session. Missing a day never removes a sky.

## Sky atlas

| Level | Sky | Completed sessions | Preview |
| --- | --- | ---: | --- |
| 1 | First light | 0 | `starpomo sky stars` |
| 2 | Lone star | 1 | `starpomo sky star` |
| 3 | Ringed planet | 2 | `starpomo sky planet` |
| 4 | Solar system | 4 | `starpomo sky system` |
| 5 | Constellation | 6 | `starpomo sky constellation` |
| 6 | Butterfly nebula | 9 | `starpomo sky nebula` |
| 7 | Spiral galaxy | 12 | `starpomo sky galaxy` |
| 8 | Black hole | 24 | `starpomo sky blackhole` |
| 9 | Galaxy merger | 40 | `starpomo sky merger` |
| 10 | Cosmic web | 64 | `starpomo sky web` |
| 11 | Galaxy Aurora | 100 | `starpomo sky aurora` |

Press **1** through **9** to jump to those skies, **0** for Cosmic web or **f** for Galaxy Aurora. Press **z** to hide the controls and fill your terminal, then **z** again to bring them back. If a timer is running, it keeps counting down. The tour and previews never award sessions.

Watch a crescent moon drift across the aurora, with a galaxy spinning above the curve of a planet, with `starpomo sky aurora`. Use `starpomo --eco` for up to four animation frames per second, `starpomo --static` for a still sky or `starpomo --blocks` for chunky particles. Animation pauses when the terminal reports a loss of focus. The timer keeps running.

## Work across tabs

Run these from a second terminal while the timer is open. Substitute a task ID from your list for `1`.

```sh
starpomo add "Review graphs" --goal 3
starpomo tasks
starpomo use 1
starpomo status
starpomo done 1
starpomo reopen 1
starpomo stats
starpomo config --focus 30 --short 5 --long 20 --every 4 --daily 6
```

For a command-line edit that would end a phase immediately, review the time first. Add `--finish` to the config command to confirm.

## Saves and backups

StarPomo automatically saves your timer, tasks, settings and progress to a local SQLite database. Windows using that database share changes. Quitting preserves a running deadline. When you reopen the app, a finished session counts once and the next phase waits. The terminal bell sounds only while the app is open. History records the local date of the deadline.

Run `starpomo backup` to create a timestamped snapshot in the app's backups folder. You can also specify a new file such as `starpomo backup ~/starpomo-save.sqlite3`. Backups include task names, so keep them private. To restore, close all StarPomo windows, keep a copy of the current database and replace it with the selected backup named `sky.sqlite3`.

On macOS the file is `~/Library/Application Support/StarPomo/sky.sqlite3`. On Linux it's `~/.local/share/StarPomo/sky.sqlite3`. If set, `XDG_DATA_HOME` overrides the base directory. Previous saves retain their totals. Day comparisons start with the first recorded day.

Run `python3 -B -m unittest -v` from the repository root. Tests use temporary databases.

[MIT License](LICENSE)
