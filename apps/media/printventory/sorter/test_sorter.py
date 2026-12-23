import os, tempfile, unittest, zipfile
from pathlib import Path
from sorter import Sorter, valid_new, CATEGORIES


class SorterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.inbox, self.lib = root / "inbox", root / "lib"
        for d in (self.inbox, self.lib / "Prints", self.lib / "CAD"):
            d.mkdir(parents=True)
        self.s = Sorter(self.inbox, self.lib)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, data=b"x"):
        (self.inbox / name).write_bytes(data)

    def zip(self, name, members):
        with zipfile.ZipFile(self.inbox / name, "w") as z:
            for k, v in members.items():
                z.writestr(k, v)

    def tree(self, top):
        return sorted(str(p.relative_to(self.lib / top)) for p in (self.lib / top).rglob("*") if p.is_file())

    def run_once(self):
        self.s.run_once(settle=0)

    def test_keyword_and_unsorted(self):
        self.put("Gridfinity+bin+2x1.stl", b"a")
        self.put("mystery.3mf", b"b")
        self.run_once()
        self.assertEqual(self.tree("Prints"), ["Gridfinity/Bins/Gridfinity bin 2x1/Gridfinity+bin+2x1.stl",
                                               "_Unsorted/mystery/mystery.3mf"])
        self.assertEqual(os.listdir(self.inbox), [])

    def test_group_and_later_arrival(self):
        self.put("cosmotyl-south-caseleft.stl", b"a")
        self.put("cosmotyl-south-caseright.stl", b"b")
        self.run_once()
        self.put("cosmotyl-south-plateleft.stl", b"c")
        self.run_once()
        self.assertEqual({str(Path(p).parent) for p in self.tree("Prints")}, {"_Unsorted/cosmotyl-south-case"})
        self.assertEqual(len(self.tree("Prints")), 3)

    def test_generic_prefix_not_grouped(self):
        self.put("wall mount drill.stl", b"a")
        self.put("wall mount saw.stl", b"b")
        self.run_once()
        self.assertEqual(len({str(Path(p).parent) for p in self.tree("Prints")}), 2)

    def test_zip_splits_cad_and_prints(self):
        self.zip("din-rail-clip-model_files.zip", {"clip.stl": "a", "clip.step": "b", "readme.pdf": "c", "__MACOSX/x": "d"})
        self.run_once()
        base = "Mounts & Brackets/DIN Rail/din-rail-clip"
        self.assertEqual(self.tree("Prints"), [f"{base}/clip.stl", f"{base}/readme.pdf"])
        self.assertEqual(self.tree("CAD"), [f"{base}/clip.step"])

    def test_cad_only(self):
        self.put("bracket.f3d")
        self.run_once()
        self.assertEqual(self.tree("CAD"), ["_Unsorted/bracket/bracket.f3d"])
        self.assertEqual(self.tree("Prints"), [])

    def test_duplicate_and_collision(self):
        self.put("thing.stl", b"a")
        self.run_once()
        self.put("thing(1).stl", b"a")
        self.run_once()
        self.assertEqual(len(self.tree("Prints")), 1)
        self.put("thing.stl", b"different")
        self.run_once()
        self.assertEqual(self.tree("Prints"), ["_Unsorted/thing/thing (2).stl", "_Unsorted/thing/thing.stl"])

    def test_zip_slip_rejected(self):
        self.zip("bad.zip", {"../../escape.stl": "a"})
        self.run_once()
        self.assertTrue((self.inbox / "_Failed" / "bad.zip").exists())
        self.assertEqual(self.tree("Prints"), [])
        self.assertFalse((Path(self.tmp.name) / "escape.stl").exists())

    def test_zip_without_models_is_kept(self):
        self.zip("photos.zip", {"a.jpg": "a", ".hidden/x.stl": "b"})
        self.run_once()
        self.assertTrue((self.inbox / "_Failed" / "photos.zip").exists())
        self.assertEqual(self.tree("Prints"), [])

    def test_late_sidecar_logged_and_removed(self):
        self.put("gone.stl.source-url", b"https://example.com/m")
        self.s.late_sidecars(age=0)
        self.assertEqual(os.listdir(self.inbox), [])
        self.assertIn("example.com", (self.lib / ".sorter" / "moves.jsonl").read_text())

    def test_single_top_folder_is_flattened(self):
        self.zip("lib-master.zip", {"lib-master/a.scad": "a", "lib-master/sub/b.scad": "b"})
        self.run_once()
        self.assertEqual(self.tree("CAD"), ["_Unsorted/lib-master/a.scad", "_Unsorted/lib-master/sub/b.scad"])

    def test_llm_category_used(self):
        self.s.llm = lambda name, files, cats: {"category": "Household & Decor"}
        self.put("vase.stl")
        self.run_once()
        self.assertEqual(self.tree("Prints"), ["Household & Decor/vase/vase.stl"])

    def test_llm_down_files_unsorted_then_review_moves_it(self):
        def down(*a):
            raise OSError("down")
        self.s.llm = down
        self.put("vase.stl")
        self.run_once()
        self.assertEqual(self.tree("Prints"), ["_Unsorted/vase/vase.stl"])
        self.s.llm = lambda name, files, cats: {"category": "Household & Decor"}
        self.s.review_unsorted()
        self.assertEqual(self.tree("Prints"), ["Household & Decor/vase/vase.stl"])

    def test_new_category_waits_for_approval(self):
        self.s.llm = lambda name, files, cats: {"new_category": "Garden"}
        self.put("planter.stl")
        self.run_once()
        self.assertEqual(self.tree("Prints"), ["_Unsorted/planter/planter.stl"])
        self.s.apply_decisions()
        self.assertEqual(self.tree("Prints"), ["_Unsorted/planter/planter.stl"])
        self.s.write_state("decisions.json", {"Garden": "Outdoor"})
        self.s.apply_decisions()
        self.assertEqual(self.tree("Prints"), ["Outdoor/planter/planter.stl"])
        self.assertIn("Outdoor", self.s.categories())

    def test_unsafe_category_names(self):
        for bad in ("../x", "a/b/c", ".hidden", "Nope/Sub", "Keycaps", "x" * 60, None):
            self.assertFalse(valid_new(bad, CATEGORIES), bad)
        self.assertTrue(valid_new("Electronics/Sensors", CATEGORIES))

    def test_corrupt_zip_rejected(self):
        self.put("broken.zip", b"not a zip")
        self.run_once()
        self.assertTrue((self.inbox / "_Failed" / "broken.zip").exists())


if __name__ == "__main__":
    unittest.main()
