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
        for n in range(1,102):
            sp.toggle(s,0)
            sp.settle(s,1500)
            self.assertEqual(s["clock"]["phase"],"short" if n%4 else "long")
            self.assertEqual(sp.stage_for(s["sessions"]),sum(n>=t for t in (1,2,4,6,9,12,24,40,64,100)))
            sp.skip_phase(s,1600)
        self.assertEqual(s["sessions"],101)

    def test_live_edit_preserves_elapsed_and_task(self):
        s=sp.initial()
        sp.add_task(s,"Lab")
        sp.configure(s,{"focus":60},0)
        sp.toggle(s,100)
        sp.configure(s,{"focus":30},700)
        c=s["clock"]
        self.assertEqual((c["due"], c["duration"], c["task"]),(1900,1800,1))
        self.assertEqual(sp.remaining(c,700),1200)
        sp.toggle(s,760.25)
        sp.configure(s,{"focus":35},2000)
        self.assertAlmostEqual(c["left"],1439.75)
        self.assertEqual(c["status"],"paused")
        sp.toggle(s,4000)
        sp.settle(s,5439.75)
        self.assertEqual(s["seconds"],2100)
        self.assertEqual(s["tasks"][0]["sessions"],1)
        sp.toggle(s,5500)
        sp.configure(s,{"short":2},5510)
        self.assertEqual(s["clock"]["due"],5620)

    def test_edit_below_elapsed_requires_confirmation(self):
        s=sp.initial()
        sp.toggle(s,0)
        before=json.dumps(s)
        with self.assertRaises(sp.WouldFinish):
            sp.configure(s,{"focus":10},650)
        self.assertEqual(before,json.dumps(s))
        sp.configure(s,{"focus":10},650,finish=True)
        self.assertEqual((s["sessions"],s["seconds"]),(1,600))
        self.assertEqual(s["clock"]["phase"],"short")

    def test_ui_skip_never_gives_credit(self):
        for k in ("a","A","ENTER"," ","n","ESC"," ","n"):
            self.ui.key(k,self.store.read())
        self.assertEqual(self.ui.screen,"skip")
        self.ui.key("y",self.store.read())
        self.assertEqual(self.store.read()["clock"]["phase"],"short")
        self.ui.key("n",self.store.read())
        s=self.store.read()
        self.assertEqual(s["clock"]["phase"],"focus")
        self.assertEqual((s["sessions"],s["cycle"],s["tasks"][0]["sessions"],s["days"]),(0,0,0,{}))

    def test_clock_change_while_skip_prompt_open(self):
        self.ui.key(" ",self.store.read())
        self.ui.key("n",self.store.read())
        self.store.change(lambda d,stamp:sp.configure(d,{"focus":45},stamp))
        self.ui.key("y",self.store.read())
        c=self.store.read()["clock"]
        self.assertEqual((c["phase"],c["duration"]),("focus",2700))

    def test_backup_round_trip_does_not_replace_files(self):
        self.store.change(lambda d,_:sp.add_task(d,"Practice"))
        dest=self.store.backup(self.path/"saved.sqlite3")
        with self.assertRaises(FileExistsError):
            self.store.backup(dest)
        copy=sp.sqlite3.connect(str(dest))
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.assertEqual(json.loads(copy.execute("SELECT data FROM observatory").fetchone()[0]),self.store.read())

    def test_daily_comparison_and_streak(self):
        s=sp.initial()
        today=date(2026,1,1)
        self.assertIsNone(sp.compare_day(s,today))
        s["days"]={"2025-12-30":{"rounds":1,"seconds":1200},
                   "2025-12-31":{"rounds":1,"seconds":1800}}
        self.assertEqual(sp.streak(s,today),2)
        self.assertEqual(sp.compare_day(s,today),-30)
        s["days"]["2026-01-01"]={"rounds":1,"seconds":3600}
        self.assertEqual(sp.streak(s,today),3)
        self.assertEqual(sp.compare_day(s,today),30)
        self.assertEqual(sp.streak(s,date(2026,1,3)),0)
        self.ui.switch("stats")
        self.ui.key("LEFT",s)
        self.assertEqual(self.ui.pos,1)
        self.ui.key("0",s)
        self.assertEqual(self.ui.pos,0)

    def test_atlas_navigation_and_animation(self):
        s=sp.initial()
        self.ui.switch("atlas")
        self.ui.key("LEFT",s)
        self.assertEqual(self.ui.pos,len(sp.STAGES)-1)
        self.ui.key("RIGHT",s)
        self.assertEqual(self.ui.pos,0)
        for i, (name,_,threshold) in enumerate(sp.STAGES):
            self.assertEqual(sp.stage_for(threshold),i)
            if threshold:
                self.assertEqual(sp.stage_for(threshold-1),i-1)
            self.ui.key("1234567890f"[i],s)
            self.assertEqual(self.ui.pos,i)
            self.ui.draw(s,94,26,0,0)
            frames=[self.ui.draw(s,94,26,0,t).rows for t in (3,4)]
            self.assertNotEqual(*frames,msg=name)
        self.assertEqual(s["sessions"],0)

    def test_first_light_contracts_into_lone_star(self):
        motion = sp.SkyMotion(2)
        def draw(index,t):
            canvas = sp.Canvas(122,34,motion=motion)
            canvas.art(0,0,122,34,index,t,0)
            return {(x,y) for y,row in enumerate(canvas.rows)
                    for x,cell in enumerate(row) if cell[0]!=" "}
        outer = lambda cells: sum(abs(x-61)>42 for x,y in cells)
        stars = draw(0,0)
        self.assertGreater(outer(stars),20)
        self.assertEqual(draw(1,0),stars)
        self.assertGreater(outer(stars),outer(draw(1,1)))
        self.assertIn((60,16),draw(1,2))
        self.assertEqual(outer(draw(1,3)),0)

    def test_aurora_fullscreen_and_offset(self):
        state = sp.initial()
        self.ui.key("g",state)
        self.ui.key("0",state)
        self.assertEqual(sp.STAGES[self.ui.pos][0],"web")
        self.ui.key("f",state)
        self.ui.key("z",state)
        self.assertTrue(self.ui.immersive)
        for w,h in [(32,14),(80,24),(188,50),(249,72)]:
            canvas = self.ui.draw(state,w,h,0,5)
            rows = [sp.ansi_row(row,False) for row in canvas.rows]
            self.assertNotIn("StarPomo",rows[0])
            self.assertTrue(all(len(line)==w for line in rows))
            self.assertGreater(sum(len(line.replace(" ","")) for line in rows),w*h*.4)
            self.assertTrue(any("*" in line for line in rows))
            self.assertTrue(rows[-1].strip())
        self.ui.key("z",state)
        self.assertIn("StarPomo",sp.ansi_row(self.ui.draw(state,80,24,0,6).rows[0],False))
        self.ui.key("z",state)
        self.ui.key("q",state)
        self.assertFalse(self.ui.immersive)
        self.assertEqual(state["sessions"],0)
        for h in (1,3,10,50):
            c = sp.Canvas(84,h+2,blocks=True)
            c.art(2,1,80,h,10,4,100)
            for row in (c.rows[0],c.rows[-1]):
                self.assertEqual(sp.ansi_row(row,False)," "*84)
            for row in c.rows:
                self.assertEqual(sp.ansi_row(row[:2]+row[-2:],False),"    ")

    def test_sky_unlocks_and_preview_fade(self):
        for before,unlock in [(0,"Lone star"),(1,"Ringed planet"),(63,"Cosmic web"),(99,"Galaxy Aurora")]:
            state=sp.initial()
            state["sessions"]=before
            sp.toggle(state,0)
            sp.settle(state,1500)
            self.assertEqual(state["last"],"Unlocked "+unlock)
        self.ui.switch("atlas",9)
        self.ui.draw(state,96,30,0,0)
        self.ui.key("RIGHT",state)
        frames=[self.ui.draw(state,96,30,0,t).rows for t in (1,1.5,3)]
        self.assertNotEqual(frames[0],frames[1])
        self.assertNotEqual(frames[1],frames[2])
        self.ui.key("RIGHT",state)
        self.assertEqual(self.ui.pos,0)
        self.ui.draw(state,96,30,0,3)
        self.ui.draw(state,96,30,0,3.4)
        self.ui.force_still=True
        frozen = self.ui.draw(state,96,30,0,4)
        self.assertTrue(frozen.still)
        self.assertEqual(frozen.rows, self.ui.draw(state,96,30,5,4).rows)

    def test_terminal_diff_and_focus_events(self):
        keys=sp.Keyboard()
        self.assertEqual(list(keys.feed(b"\x1b[O\x1b[I")),["FOCUS_OUT","FOCUS_IN"])
        a,b=sp.Canvas(100,20),sp.Canvas(100,20)
        a.text(48,2,"試")
        b.text(49,2,"x")
        self.assertEqual(sp.frame_diff(a.rows,b.rows,False),["\x1b[3;49H x"])
        self.assertEqual(sp.frame_diff(a.rows,a.rows,True),[])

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
            for w,h in [(18,6),(32,14),(43,16),(72,19),(94,26),(130,38),(188,50),(252,80)]:
                canvas = self.ui.draw(s,w,h,0,3)
                self.assertEqual(len(canvas.rows),h)
                for row in canvas.rows:
                    self.assertEqual(sum(sp.cellwidth(ch) for cell in row for ch in cell[0]),w)
        self.ui.switch("home")
        self.assertNotEqual(self.ui.draw(s,80,24,0,4).rows,self.ui.draw(s,80,24,0,7).rows)


if __name__ == "__main__":
    unittest.main()
