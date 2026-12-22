"""Storage: drive and pool parsing, SMART, big files, delete safety, and the tab headless."""
import json
import unittest

from picc import actions as A
from picc.storage import (BigItem, StorageSource, big_files_cmd, parse_big, parse_cleanup, parse_drives,
                          parse_smart)
from picc.source import Result

try:
    from picc.app import CommandCenter, ListPane
    from picc.demo import DemoSource
    from picc.storage import DemoStorage
    HAVE_TEXTUAL = True
except ImportError:
    HAVE_TEXTUAL = False

LSBLK = json.dumps({"blockdevices": [
    {"name": "mmcblk0", "path": "/dev/mmcblk0", "type": "disk", "tran": None, "rota": False, "model": None,
     "children": [{"name": "mmcblk0p2", "path": "/dev/mmcblk0p2", "type": "part", "fstype": "ext4"}]},
    {"name": "sda", "path": "/dev/sda", "type": "disk", "tran": "usb", "rota": True, "model": "WD Elements ",
     "children": [{"name": "sda1", "path": "/dev/sda1", "type": "part", "fstype": "ext4", "label": "HDD"}]},
]})
DF = """Filesystem 1-blocks Used Available Capacity Mounted on
/dev/mmcblk0p2 62000000000 20000000000 40000000000 34% /
/dev/sda1 2000000000000 1800000000000 200000000000 90% /mnt/HDD
disk1:disk2 8000000000000 5000000000000 3000000000000 63% /storage/movies
tmpfs 100 0 100 0% /run
overlay 100 50 50 50% /var/lib/docker/overlay2/x/merged
"""
DFI = """Filesystem Inodes IUsed IFree IUse% Mounted on
/dev/mmcblk0p2 100 12 88 12% /
/dev/sda1 100 3 97 3% /mnt/HDD
"""
MOUNTS = """/dev/mmcblk0p2 / ext4 rw 0 0
/dev/sda1 /mnt/HDD ext4 rw 0 0
/mnt/disk1/movies:/mnt/disk2/movies /storage/movies fuse.mergerfs rw 0 0
tmpfs /run tmpfs rw 0 0
overlay /var/lib/docker/overlay2/x/merged overlay rw 0 0
"""


class Parsing(unittest.TestCase):
    def test_drives_and_pools(self):
        ds = parse_drives("\n@@PICC@@\n".join([LSBLK, DF, DFI, MOUNTS]))
        self.assertEqual([d.mount for d in ds], ["/", "/storage/movies", "/mnt/HDD"])
        root, pool, hdd = ds
        self.assertEqual(root.what, "SD card")
        self.assertTrue(pool.pool)
        self.assertEqual(pool.branches, ["/mnt/disk1/movies", "/mnt/disk2/movies"])
        self.assertEqual(hdd.what, "USB HDD · WD Elements")
        self.assertEqual(hdd.disk, "/dev/sda")
        self.assertEqual(hdd.level, "bad")

    def test_smart(self):
        s = parse_smart(json.dumps({"smart_status": {"passed": True}, "temperature": {"current": 41},
                                    "power_on_time": {"hours": 1000},
                                    "ata_smart_attributes": {"table": [{"id": 197, "raw": {"value": 3}}]}}))
        self.assertEqual(s.level, "bad")
        self.assertIn("3 sectors waiting", s.summary())
        self.assertIn("smartmontools", parse_smart("sh: smartctl: not found").error)

    def test_big_and_cleanup(self):
        files = parse_big("100\t1700000000.5\t/a/x y.mkv\n900\t1700000000\t/a/b.img\n", False)
        self.assertEqual([f.path for f in files], ["/a/b.img", "/a/x y.mkv"])
        dirs = parse_big("10\t/a\n20\t/b\n", True)
        self.assertEqual(dirs[0].size, 20 * 1024)
        sizes = parse_cleanup('{"Type":"Images","Reclaimable":"2.5GB (40%)"}\n@@PICC@@\n'
                              'Archived and active journals take up 400.0M in the file system.\n@@PICC@@\n'
                              '160000\t/var/cache/apt/archives\n')
        self.assertEqual(sizes["docker"], int(2.5 * 1024 ** 3))
        self.assertEqual(sizes["journal"], 400 * 1024 ** 2)
        self.assertEqual(sizes["apt"], 160000 * 1024)

    def test_scan_path_is_quoted_and_gentle(self):
        cmd = big_files_cmd("/storage/my movies; rm -rf /")
        self.assertIn("'/storage/my movies; rm -rf /'", cmd)
        self.assertTrue(cmd.startswith("nice -n 19 ionice -c3 find"))


class DeleteSafety(unittest.TestCase):
    def test_only_media_files_can_be_deleted(self):
        for p in ("/etc/passwd", "/mnt/HDD/appdata/plex/db", "/usr/lib/x.so", "/var/lib/docker/x", "/big.img"):
            self.assertFalse(BigItem(p, 10).deletable, p)
            self.assertNotIn("delete", [a.id for a in A.bigitem_actions(BigItem(p, 10))])
        self.assertFalse(BigItem("/storage/movies", 10, is_dir=True).deletable)
        acts = A.bigitem_actions(BigItem("/storage/movies/a b.mkv", 10))
        d = next(a for a in acts if a.id == "delete")
        self.assertEqual(d.risk, A.DANGEROUS)
        self.assertEqual(d.target, "a b.mkv")
        self.assertEqual(d.command, "rm -- '/storage/movies/a b.mkv'")
        self.assertEqual(d.confirmation, "confirm")
        self.assertIn("File to delete: /storage/movies/a b.mkv", d.warning)
        self.assertEqual(A.actions_for("bigfile", BigItem("/storage/movies/a.mkv", 1), read_only=True)[0].id,
                         "browse")

    def test_smart_tries_sat_when_usb_hides_it(self):
        class R:
            def __init__(self):
                self.calls = []

            def run(self, cmd, timeout=15, input=None):
                self.calls.append(cmd)
                if "-d sat" in cmd:
                    return Result(0, json.dumps({"smart_status": {"passed": True}}))
                return Result(1, json.dumps({"smartctl": {"messages": [{"string": "Unknown USB bridge"}]}}))
        r = R()
        s = StorageSource(r, sudo=True).smart("/dev/sda")
        self.assertTrue(s.ok)
        self.assertTrue(r.calls[0].startswith("sudo -n smartctl -j -H"))


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class Tab(unittest.IsolatedAsyncioTestCase):
    async def test_scan_and_delete_needs_confirm_word(self):
        src, st = DemoSource(seed=1), DemoStorage()
        app = CommandCenter(src, refresh_s=60, storage=st)
        async with app.run_test(size=(150, 45)) as pilot:
            await pilot.pause(0.4)
            await pilot.press("7")
            await pilot.pause(0.5)
            drives = app.query_one("#pane-storage-drives", ListPane)
            self.assertEqual(len(drives.items), 5)
            self.assertTrue(app.check_action("st_files", ()))
            drives.select_key("drive:/mnt/disk1")
            await pilot.pause(0.2)
            await pilot.press("f")
            await pilot.pause(0.6)
            files = app.query_one("#pane-storage-files", ListPane)
            self.assertTrue(files.table.has_focus)
            n = len(files.items)
            self.assertGreater(n, 0)
            files.select_key(files.items[0][0])
            await pilot.pause(0.2)
            await pilot.press("enter")
            await pilot.pause(0.2)
            await pilot.press("end", "enter")             # Delete is the last entry
            await pilot.pause(0.3)
            self.assertEqual(type(app.screen).__name__, "ConfirmScreen")
            self.assertTrue(app.screen.query_one("#ok").disabled)
            self.assertIn(files.items[0][2].path, app.screen.query_one(".warning").render().plain)
            app.screen.query_one("#typed").value = files.items[0][2].path.rsplit("/", 1)[-1]
            await pilot.pause(0.1)
            self.assertTrue(app.screen.query_one("#ok").disabled)
            self.assertEqual(src.performed, [])
            app.screen.query_one("#typed").value = "confirm"
            await pilot.pause(0.1)
            self.assertFalse(app.screen.query_one("#ok").disabled)
            app.screen.query_one("#ok").press()
            await pilot.pause(0.6)
            self.assertEqual([a.id for a in src.performed], ["delete"])
            self.assertEqual(len(files.items), n - 1)

    async def test_browse_select_several_and_delete(self):
        src, st = DemoSource(seed=1), DemoStorage()
        app = CommandCenter(src, refresh_s=60, storage=st)
        async with app.run_test(size=(150, 45)) as pilot:
            await pilot.pause(0.4)
            await pilot.press("7")
            await pilot.pause(0.5)
            app.query_one("#pane-storage-drives", ListPane).select_key("drive:/mnt/HDD")
            await pilot.pause(0.2)
            await pilot.press("enter")                    # browse the drive
            await pilot.pause(0.6)
            self.assertEqual(app.browse_path, "/mnt/HDD")
            pane = app.query_one("#pane-storage-browse", ListPane)
            pane.select_key("e:/mnt/HDD/downloads")
            await pilot.pause(0.2)
            await pilot.press("enter")                    # into downloads
            await pilot.pause(0.6)
            self.assertEqual(app.browse_path, "/mnt/HDD/downloads")
            pane.select_key("e:/mnt/HDD/downloads/Old.Show.S01.720p")
            await pilot.pause(0.2)
            await pilot.press("space")                    # select, moves down
            await pilot.pause(0.2)
            pane.select_key("e:/mnt/HDD/downloads/sample.mkv")
            await pilot.pause(0.2)
            await pilot.press("space")
            await pilot.pause(0.2)
            self.assertEqual(set(app.marked), {"/mnt/HDD/downloads/Old.Show.S01.720p", "/mnt/HDD/downloads/sample.mkv"})
            await pilot.press("delete")
            await pilot.pause(0.3)
            self.assertEqual(type(app.screen).__name__, "ConfirmScreen")
            self.assertTrue(app.screen.query_one("#ok").disabled)
            warning = app.screen.query_one(".warning").render().plain
            self.assertIn("/mnt/HDD/downloads/Old.Show.S01.720p", warning)
            self.assertIn("/mnt/HDD/downloads/sample.mkv", warning)
            app.screen.query_one("#typed").value = "2 items"
            await pilot.pause(0.1)
            self.assertTrue(app.screen.query_one("#ok").disabled)
            self.assertEqual(src.performed, [])
            app.screen.query_one("#typed").value = "confirm"
            await pilot.pause(0.1)
            self.assertFalse(app.screen.query_one("#ok").disabled)
            app.screen.query_one("#ok").press()
            await pilot.pause(0.8)
            self.assertEqual(src.performed[-1].command,
                             "rm -r -- /mnt/HDD/downloads/Old.Show.S01.720p /mnt/HDD/downloads/sample.mkv")
            self.assertEqual(app.marked, {})
            self.assertNotIn("e:/mnt/HDD/downloads/sample.mkv", pane.objects)
            await pilot.press("backspace")                # up again, cursor on downloads
            await pilot.pause(0.6)
            self.assertEqual(app.browse_path, "/mnt/HDD")
            self.assertEqual(pane._current_key, "e:/mnt/HDD/downloads")

    async def test_browse_refuses_appdata_and_drives(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, storage=DemoStorage())
        async with app.run_test(size=(150, 45)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("7")
            await pilot.pause(0.5)
            app.open_dir("/mnt/HDD")
            await pilot.pause(0.6)
            app.marked["/mnt/HDD/appdata"] = BigItem("/mnt/HDD/appdata", 1, is_dir=True)
            app.action_br_delete()
            await pilot.pause(0.2)
            self.assertNotEqual(type(app.screen).__name__, "ConfirmScreen")
        self.assertIn("system or app data", str(A.delete_many_action([BigItem("/mnt/HDD/appdata", 1, is_dir=True)])))
        self.assertIn("drive or pool", A.delete_many_action([BigItem("/mnt/disk1/movies", 1, is_dir=True)],
                                                            ["/mnt/disk1/movies"]))

    async def test_read_only_has_no_clean_up(self):
        app = CommandCenter(DemoSource(seed=1), refresh_s=60, read_only=True, storage=DemoStorage())
        async with app.run_test(size=(150, 45)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("7")
            await pilot.pause(0.3)
            self.assertFalse(app.check_action("st_clean", ()))
            self.assertTrue(app.check_action("st_dirs", ()))


if __name__ == "__main__":
    unittest.main()
