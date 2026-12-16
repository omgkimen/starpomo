import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import starpomo as sp


class StarPomoTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        self.store = sp.Store(self.path)
        self.addCleanup(self.store.db.close)
        self.ui = sp.UI(self.store, False)

    def test_precise_pause_resume(self):
        s = sp.initial()
        sp.toggle(s, 100.)
        sp.toggle(s, 100.65)
        sp.toggle(s, 130.)
        self.assertAlmostEqual(s["clock"]["due"], 1629.35)
        self.assertEqual(sp.remaining(s["clock"], 130.), 1500)
        sp.settle(s, 1629.36)
        self.assertEqual(s["sessions"], 1)

    def test_pre_daily_save(self):
        s = sp.initial()
        sp.add_task(s, "Read notes")
        sp.toggle(s, 100)
        for obj, key in [(s,"revision"), (s,"days"), (s["settings"],"daily"),
                         (s["tasks"][0],"goal"), (s["clock"],"id")]:
            del obj[key]
        self.store.db.execute("UPDATE observatory SET data=?", (json.dumps(s),))
        newer = self.store.change(now=103)
        self.assertEqual(newer["clock"]["due"], 1600)
        self.assertEqual(newer["settings"]["daily"], 4)
        final = self.store.change(now=1700)
        self.assertEqual(final["tasks"][0]["sessions"], 1)

    def test_reassign_while_paused(self):
        s = sp.initial()
        sp.add_task(s,"A")
        sp.add_task(s,"B",goal=3)
        sp.toggle(s,0)
        sp.toggle(s,1.5)
        sp.task_action(s,2,"select")
        self.assertEqual(sp.current_task(s),"B")
        sp.toggle(s,4)
        sp.settle(s,1600)
        self.assertEqual([t["sessions"] for t in s["tasks"]],[0,1])
        self.assertEqual(s["tasks"][1]["goal"],3)

    def test_queue_and_finish(self):
        s = sp.initial()
        sp.add_task(s,"A")
        sp.toggle(s,0)
        sp.add_task(s,"B",select=True)
        self.assertEqual(sp.current_task(s),"A")
        sp.task_action(s,1,"done")
        sp.settle(s,1500)
        self.assertEqual(s["tasks"][0]["sessions"],1)
        self.assertEqual(sp.current_task(s),"B")
        sp.task_action(s,1,"reopen")
        self.assertFalse(s["tasks"][0]["done"])

    def test_stale_space_during_expiry(self):
        old = self.store.change(sp.toggle,now=100)
        state = self.store.change(sp.toggle,now=1600,expected=old["clock"])
        self.assertEqual(state["clock"]["phase"],"short")
        self.assertEqual(state["clock"]["status"],"ready")

    def test_multiple_tabs_settle_once(self):
        self.store.change(sp.toggle,now=100)
        gate = threading.Barrier(4)
        def finish(_):
            db = sp.Store(self.path)
            try:
                gate.wait(timeout=5)
                return db.change(now=1800)["sessions"]
            finally:
                db.db.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(finish,range(4))),[1]*4)
        self.assertEqual(self.store.read()["seconds"],1500)

    def test_day_is_completion_date(self):
        s = sp.initial()
        sp.toggle(s, 100)
        due = s["clock"]["due"]
        sp.settle(s,due+100000)
        self.assertEqual(sp.day_record(s,date.fromtimestamp(due))["rounds"],1)
        self.assertEqual(sp.day_record(s,date.fromtimestamp(due+100000))["rounds"],0)

    def test_all_formations_and_long_breaks(self):
        s = sp.initial()
        for n in range(1,14):
            sp.toggle(s,0)
            sp.settle(s,1500)
            self.assertEqual(s["clock"]["phase"],"short" if n%4 else "long")
            self.assertEqual(sp.stage_for(s["sessions"]),1 if n<4 else 2 if n<12 else 3)
            sp.skip_break(s,1600)
        self.assertEqual(s["sessions"],13)

    def test_controls_and_task_goal(self):
        for k in ["a", *"Lab", "ENTER","t","+","e","2","ENTER","ENTER"]:
            self.ui.key(k,self.store.read())
        self.assertEqual(self.ui.screen,"home")
        self.assertEqual(sp.current_task(self.store.read()),"Lab2")
        self.assertEqual(self.store.read()["tasks"][0]["goal"],2)
        self.ui.key("x",self.store.read())
        self.assertTrue(self.store.read()["tasks"][0]["done"])

    def test_paste_cannot_trigger_keys(self):
        keyboard = sp.Keyboard()
        events = []
        for piece in (b"\x1b[2", b"00~A\nqr", b"y\x1b[2", b"01~"):
            events.extend(keyboard.feed(piece))
        self.assertEqual(events,[("paste","A qry")])

    def test_terminal_sizes_and_freeze(self):
        s = sp.initial()
        sp.add_task(s,"資料"*50)
        for screen in ["home","tasks","settings","stats","atlas","help","reset"]:
            self.ui.switch(screen)
            for w,h in [(18,6),(32,14),(43,16),(72,19),(94,26),(130,38)]:
                canvas = self.ui.draw(s,w,h,0,3)
                self.assertEqual(len(canvas.rows),h)
                for row in canvas.rows:
                    self.assertEqual(sum(sp.cellwidth(ch) for cell in row for ch in cell[0]),w)
        self.ui.switch("home")
        self.assertNotEqual(self.ui.draw(s,80,24,0,4).rows,self.ui.draw(s,80,24,0,7).rows)


if __name__ == "__main__":
    unittest.main()
