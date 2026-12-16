# ✦ StarPomo

A Pomodoro timer for your terminal. Pick a task, give it a target, and watch a starfield turn into a galaxy as you finish focus sessions.

![Animated StarPomo timer showing a solar system becoming a galaxy, followed by the task list](preview.gif)

The preview skips ahead to the end of a session. StarPomo draws and animates the sky with terminal characters. It uses Python's standard library and saves to a local SQLite database.

## Try it

Use Python 3.9 or newer on macOS or Linux with a UTF-8 terminal. A window of 80 columns by 24 rows works well. The compact view fits 32 by 14.

```sh
git clone https://github.com/omgkimen/starpomo.git
cd starpomo
python3 starpomo.py demo
```

Press `q` to close the preview. Run `python3 starpomo.py` for the timer. To make the `starpomo` command available in every folder, install the single script in a directory on your PATH.

```sh
mkdir -p ~/.local/bin
install -m 755 starpomo.py ~/.local/bin/starpomo
```

If your shell cannot find the command, add `export PATH="$HOME/.local/bin:$PATH"` to your shell startup file, then open a new terminal.

## First session

1. Press **a**, type a task and press **Enter**.
2. Press **t**, then **+** or **-** to set the number of sessions you expect. **Enter** selects the highlighted task.
3. Press **Space** to start. **Space** also pauses and resumes.
4. At the end of focus, StarPomo credits one session and queues a break. Press **Space** to take it or **n** to skip it. Mark the task done with **x** when the work is finished.

The defaults are 25 minutes of focus, 5 minutes of rest and a 15 minute break every four focus sessions. Press **c** to change them or set a daily goal. Changes to lengths apply to the next timer. Each phase waits for you to start it.

| Key | Action |
| --- | --- |
| **a** | Add a task. During an assigned focus session, a new dashboard task goes next. |
| **t** | Browse tasks with the arrow keys. Press **Enter** to assign the entire current focus, including time already spent. |
| **e** in Tasks | Edit the highlighted task name |
| **x** | Finish a task. Press **x** in Tasks to reopen it. |
| **s** | See the last seven days of completed focus sessions |
| **g** | Explore the sky atlas with the arrow keys or **1** through **4** |
| **m** | Toggle animation |
| **r** | Reset the current timer after confirmation |
| **?** | Show shortcuts |
| **Esc** | Cancel an edit or go back |
| **q** | Close the current screen or quit from the dashboard |

A task target is an estimate. Reaching it leaves the task open until you finish it. Checking off an active task keeps its current round assigned until it ends or you reassign it.

## The sky

Start with a constellation. The first completed focus session forms a ringed planet. Four sessions unlock a solar system and twelve unlock a spiral galaxy. Later sessions add stars to its arms. Previews never award sessions.

```sh
starpomo demo
starpomo sky planet
starpomo --static sky galaxy
starpomo --blocks
```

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

Windows using the same local database share the timer, tasks and goals. Quitting preserves a running deadline. When you reopen the app, a finished session counts once and the next phase waits. The terminal bell sounds only while the app is open. History records the local date of the deadline, even if you return the next morning.

## Data and development

The database is at `~/Library/Application Support/StarPomo/sky.sqlite3` on macOS and `~/.local/share/StarPomo/sky.sqlite3` on Linux. Setting `XDG_DATA_HOME` overrides the base directory. Earlier saves retain their totals. Daily history begins with the first session completed on this version.

Run `python3 -B -m unittest -v` from the repository root. Tests use temporary databases.

[MIT License](LICENSE)
