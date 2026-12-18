"""百新创新单测：100 条逐条跑，断言计划非空、只读、元数据齐。"""
import copy, os, sys, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import engine


def rich_project():
    p = engine.new_project("百新测试", 1280, 720, 30)
    for t in p["tracks"]:
        if t["id"] == "V1":
            t["clips"] = [
                {"id": f"v{i}", "start_f": i * 90, "duration_f": 90,
                 "in_f": 0, "out_f": 90, "media_id": f"m{i}"} for i in range(6)]
        if t["id"] == "S1":
            t["clips"] = [
                {"id": f"s{i}", "start_f": i * 90, "duration_f": 80, "in_f": 0, "out_f": 80,
                 "text": txt, "speaker_label": f"SPEAKER_0{i % 2}"}
                for i, txt in enumerate(
                    ["今天我们去看海，真的太开心了！", "可是风浪很大怎么办？",
                     "别怕，我们一起想办法解决", "看，太阳出来了，好美",
                     "这是秘密结局不要剧透", "最后一起回家吃饭"])]
        if t["id"] == "A1":
            t["clips"] = [{"id": "a0", "start_f": 0, "duration_f": 540, "in_f": 0, "out_f": 540,
                           "media_id": "ma"}]
    p["media"] = [{"id": f"m{i}", "kind": "video", "duration_s": 3.0}
                  for i in range(6)]
    return p


class HundredInnovations(unittest.TestCase):
    def test_catalog_100(self):
        self.assertEqual(len(engine.INNOVATIONS), 100)
        self.assertEqual(len(engine.INNOVATION_META), 100)
        groups = {m["group"] for m in engine.INNOVATION_META.values()}
        self.assertEqual(len(groups), 10)

    def test_each_innovation(self):
        p = rich_project()
        before = copy.deepcopy(p)
        for id_, fn in sorted(engine.INNOVATIONS.items()):
            with self.subTest(innovation=id_):
                t0 = time.time()
                r = fn(p, seed=53)
                ms = (time.time() - t0) * 1000
                self.assertEqual(r["innovation"], id_)
                self.assertTrue(r["name"] and r["play"] and r["why_new"])
                self.assertTrue(r["plan"], f"{id_} plan 为空")
                self.assertTrue(r["readonly"])
                self.assertLess(ms, 1000)
        self.assertEqual(p, before, "创新函数不得改工程（只读）")

    def test_restricted_marked(self):
        p = rich_project()
        for id_ in ("sign_language_hint_plan", "qr_chapter_anchor_plan",
                    "audio_description_draft_plan"):
            self.assertIn("restricted", engine.INNOVATIONS[id_](p))

    def test_seed_reproducible(self):
        p = rich_project()
        a = engine.INNOVATIONS["dream_montage_seed"](p, seed=7)["plan"]
        b = engine.INNOVATIONS["dream_montage_seed"](p, seed=7)["plan"]
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
