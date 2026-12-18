"""BaoCut 借鉴层回归：skill install + 字幕单句增量改（人机同改）。
概念借鉴 JimLiu/baocut（source-available），实现自研，零代码复制。"""
import copy, json, os, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import engine
import canvaspr as cli

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def proj_with_subs():
    p = engine.new_project("同改测试", 640, 360, 30)
    engine.add_subtitle(p, "第一句", 0, 2)
    engine.add_subtitle(p, "第二句有错字", 2, 2)
    engine.add_subtitle(p, "第三句", 4, 2)
    engine.add_title(p, "标题不动", 0, 3)
    return p


def subs(p):
    t = next(x for x in p["tracks"] if x["kind"] == "subtitle")
    return sorted(t["clips"], key=lambda z: z["start_f"])


class EditSubtitle(unittest.TestCase):
    def test_only_one_sentence_changes(self):
        p = proj_with_subs()
        before = copy.deepcopy(p["tracks"])
        r = engine.edit_subtitle(p, index=2, text="第二句改好了")
        self.assertEqual(r["changed"]["text"],
                         {"from": "第二句有错字", "to": "第二句改好了"})
        self.assertEqual(r["unchanged_clips"], 3)  # 2 字幕 + 1 标题
        after = subs(p)
        self.assertEqual([c["text"] for c in after],
                         ["第一句", "第二句改好了", "第三句"])
        # 其余轨道逐字节不变
        for bt, at in zip(before, p["tracks"]):
            if bt["kind"] != "subtitle":
                self.assertEqual(bt, at)

    def test_by_id_and_undo(self):
        p = proj_with_subs()
        cid = subs(p)[0]["id"]
        engine.edit_subtitle(p, clip_id=cid, text="改过的第一句")
        self.assertEqual(subs(p)[0]["text"], "改过的第一句")
        engine.undo(p)
        self.assertEqual(subs(p)[0]["text"], "第一句")

    def test_noop_no_history(self):
        p = proj_with_subs()
        depth = len(p["_undo"])
        r = engine.edit_subtitle(p, index=1, text="第一句")
        self.assertTrue(r["noop"])
        self.assertEqual(len(p["_undo"]), depth)

    def test_overlap_rejected_nothing_moves(self):
        p = proj_with_subs()
        with self.assertRaises(ValueError):
            engine.edit_subtitle(p, index=2, start=1.0)  # 撞第一句
        self.assertEqual([c["text"] for c in subs(p)],
                         ["第一句", "第二句有错字", "第三句"])
        self.assertEqual(subs(p)[1]["start_f"], 60)

    def test_bad_index_and_empty_text(self):
        p = proj_with_subs()
        with self.assertRaises(ValueError):
            engine.edit_subtitle(p, index=9, text="x")
        with self.assertRaises(ValueError):
            engine.edit_subtitle(p, index=1, text="  ")
        with self.assertRaises(ValueError):
            engine.edit_subtitle(p, clip_id="不存在", text="x")

    def test_patch_op_edit_subtitle(self):
        p = proj_with_subs()
        r = engine.apply_patch(p, [{"op": "edit_subtitle", "index": 3,
                                    "text": "第三句也改"}])
        self.assertEqual(r["applied"], 1)
        self.assertEqual(subs(p)[2]["text"], "第三句也改")

    def test_revision_conflict_on_save(self):
        # 人机同改防撞：两人基于同一 revision，第二个保存被拒
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            p = proj_with_subs()
            engine.save_project(p, path)
            a = engine.load_project(path)
            b = engine.load_project(path)
            engine.edit_subtitle(a, index=1, text="人改的")
            engine.save_project(a, path)
            engine.edit_subtitle(b, index=2, text="agent 改的")
            with self.assertRaises(engine.ConflictError):
                engine.save_project(b, path)
            # 重读后增量改成功，两句都在
            b2 = engine.load_project(path)
            engine.edit_subtitle(b2, index=2, text="agent 改的")
            engine.save_project(b2, path)
            final = engine.load_project(path)
            self.assertEqual([c["text"] for c in subs(final)][:2],
                             ["人改的", "agent 改的"])


class SkillInstall(unittest.TestCase):
    def test_install_status_upgrade_refuse_foreign(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "skills")
            r = cli.install_skill([root])
            dest = os.path.join(root, "daycut")
            self.assertTrue(os.path.isfile(os.path.join(dest, "SKILL.md")))
            self.assertEqual(r["installed"][0]["mode"], "copy")
            with open(os.path.join(dest, "SKILL.md"), encoding="utf-8") as f:
                self.assertIn("name: daycut", f.read(512))
            st = cli.skill_status([root])
            self.assertTrue(st["targets"][0]["installed"])
            self.assertTrue(st["targets"][0]["up_to_date"])
            cli.install_skill([root])  # 重跑=升级，不报错
            # 外来内容拒绝覆盖，--force 才行
            foreign = os.path.join(d, "other")
            os.makedirs(os.path.join(foreign, "daycut"))
            with open(os.path.join(foreign, "daycut", "SKILL.md"), "w") as f:
                f.write("别人的手册")
            with self.assertRaises(ValueError):
                cli.install_skill([foreign])
            cli.install_skill([foreign], force=True)
            self.assertTrue(cli.skill_status([foreign])["targets"][0]
                            ["up_to_date"])


class CliEndToEnd(unittest.TestCase):
    def run_cli(self, *args):
        out = subprocess.run(
            [sys.executable, os.path.join(ROOT, "agent-cli", "canvaspr.py"),
             "--json", *args], capture_output=True, text=True, timeout=60)
        return out.returncode, json.loads(out.stdout)

    def test_skill_and_subtitle_edit_cli(self):
        with tempfile.TemporaryDirectory() as d:
            rc, j = self.run_cli("skill", "install", "--dir",
                                 os.path.join(d, "skills"))
            self.assertEqual(rc, 0)
            self.assertTrue(j["ok"])
            path = os.path.join(d, "p.json")
            p = proj_with_subs()
            rev = engine.save_project(p, path)["revision"]
            rc, j = self.run_cli("--project", path, "subtitle", "edit",
                                 "--index", "2", "--text", "CLI 改的第二句",
                                 "--revision", str(rev))
            self.assertEqual(rc, 0, j)
            r = j["subtitle_edit"]
            self.assertEqual(r["changed"]["text"]["to"], "CLI 改的第二句")
            self.assertEqual(r["revision"], rev + 1)
            # 过期 revision 被拒
            rc, j = self.run_cli("--project", path, "subtitle", "edit",
                                 "--index", "2", "--text", "不该写进去",
                                 "--revision", str(rev))
            self.assertNotEqual(rc, 0)
            self.assertFalse(j["ok"])
            final = engine.load_project(path)
            self.assertEqual(subs(final)[1]["text"], "CLI 改的第二句")


if __name__ == "__main__":
    unittest.main()
